"""
Model lifecycle management for Whisper models.

Handles loading, unloading, and cleanup scheduling with proper
resource management and thread safety.

Extracted from: subgen.py:204-206, 1143-1213

Critical fixes:
- Timer cancellation leak prevention (legacy bug at subgen.py:1149-1163)
- Race condition prevention with proper locking
- Memory leak prevention with proper cleanup
- Thread-safe operations throughout
"""

import logging
import time
import os
import gc
import ctypes
import ctypes.util
from contextlib import contextmanager
from threading import RLock, Timer, Event
from typing import Optional, Any, Callable
from dataclasses import dataclass, field
from types import TracebackType

import stable_whisper
import torch

logger = logging.getLogger(__name__)


@dataclass
class ModelConfig:
    """
    Configuration for Whisper model.

    Attributes:
        model_name: Whisper model name (tiny, base, small, medium, large, distil-*)
        model_path: Path to model storage directory
        device: Device to use (cpu, cuda, gpu)
        cpu_threads: Number of CPU threads for computation
        num_workers: Number of worker threads
        compute_type: Computation type (auto, int8, int8_float16, float16, float32)
        cleanup_delay: Delay in seconds before cleanup (default: 30)
        clear_vram: Whether to clear VRAM on cleanup (default: True)
        unload_on_idle: Whether to unload the model after the cleanup delay.
            None (default) = auto: unload only on CUDA devices. Repeated
            load/unload cycles on CPU fragment the native heap and cause RSS
            to ratchet upward (~20MB+ per cycle); keeping the model resident
            on CPU keeps memory flat. Set True to force unloading on CPU
            (e.g. memory-constrained deployments with sparse jobs), False to
            never unload.
    """

    model_name: str = "medium"
    model_path: str = "./models"
    device: str = "cpu"
    cpu_threads: int = 4
    num_workers: int = 2
    compute_type: str = "auto"
    cleanup_delay: int = 30
    clear_vram: bool = True
    unload_on_idle: Optional[bool] = None
    # Per-language model overrides, "code:model,code:model" (WHISPER_MODEL_OVERRIDES)
    model_overrides: str = ""

    def model_for_language(self, language: Optional[str]) -> str:
        """Whisper model for a language: model_overrides match (prefix
        match) or the default model_name. Mirrors WhisperConfig."""
        if not language:
            return self.model_name
        lang = language.lower().strip()
        for pair in self.model_overrides.split(","):
            pair = pair.strip()
            if not pair or ":" not in pair:
                continue
            code, model = pair.split(":", 1)
            code = code.strip().lower()
            if code and (lang == code or lang.startswith(code)):
                return model.strip()
        return self.model_name


class ModelManager:
    """
    Manages Whisper model lifecycle with lazy loading and cleanup.

    Extracted from: subgen.py:204-206, 1143-1213

    Features:
    - Lazy loading (loads on first use)
    - Scheduled cleanup with configurable delay
    - Thread-safe operations with RLock
    - CUDA cache management
    - Integration with task queue for idle detection
    - Context manager support for automatic cleanup
    - Memory leak prevention with proper timer cleanup

    Usage:
        config = ModelConfig(model_name="medium", device="cuda")
        manager = ModelManager(config)

        # Option 1: Manual lifecycle
        model = manager.load()
        result = model.transcribe(audio)
        manager.schedule_cleanup_if_idle(task_queue)

        # Option 2: Context manager (auto cleanup)
        with manager as model:
            result = model.transcribe(audio)

    Thread Safety:
        All public methods are thread-safe. Multiple threads can safely
        call load(), unload(), schedule_cleanup() etc. simultaneously.
    """

    def __init__(self, config: ModelConfig):
        """
        Initialize ModelManager with ModelConfig.

        Args:
            config: ModelConfig instance with model settings
        """
        self.config = config
        self._model: Optional[Any] = None
        self._loaded_model_name: Optional[str] = None
        self._lock = RLock()
        self._cleanup_timer: Optional[Timer] = None
        self._cleanup_event = Event()
        self._context_depth = 0  # For nested context managers
        # Usage pinning for model swaps (WHISPER_MODEL_OVERRIDES): jobs
        # pin the model via acquire_model()/release_model(); a swap with
        # active users parks the old model and tears it down at the last
        # release instead of mid-job.
        self._active_users = 0
        self._pending_victim: Optional[Any] = None
        self._pending_victim_name: Optional[str] = None
        # Bumped on every load call; lets a firing cleanup timer detect that
        # the model it was scheduled for was since reloaded/reused, so a
        # stale timer can never unload a model a newer job is using.
        self._load_generation = 0

        # Optional callback invoked after the model has been unloaded,
        # so owners (e.g. TranscriptionEngine) can drop stale references.
        self.on_unload: Optional[Callable[[], None]] = None

        # Statistics
        self._load_count = 0
        self._cleanup_count = 0
        self._total_cleanup_time = 0.0

        logger.debug(
            f"ModelManager initialized: model={config.model_name}, "
            f"device={config.device}, cleanup_delay={config.cleanup_delay}s, "
            f"unload_on_idle={self._should_unload_on_idle()}"
        )

    def _should_unload_on_idle(self) -> bool:
        """Whether the model should be unloaded after the cleanup delay.

        Auto mode (unload_on_idle=None): only on CUDA devices, where the
        model occupies scarce VRAM. On CPU, load/unload churn fragments the
        native heap and RSS ratchets upward with each cycle.
        """
        if self.config.unload_on_idle is not None:
            return self.config.unload_on_idle
        return self.config.device.lower() in ("cuda", "gpu")

    def load(self, language: Optional[str] = None) -> Any:
        """
        Load Whisper model if not already loaded.

        Extracted from: subgen.py:1143-1147 (start_model)

        This method is idempotent - calling it multiple times returns
        the same model instance without reloading.

        Returns:
            Loaded stable_whisper model instance

        Raises:
            RuntimeError: If model fails to load

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        return self._load_model(self.config.model_for_language(language) if language else None)

    def load_for_language(self, language: Optional[str]) -> Any:
        """Load the model appropriate for a language
        (WHISPER_MODEL_OVERRIDES), swapping out a different loaded model
        if needed."""
        return self._load_model(self.config.model_for_language(language))

    def acquire_model(self, language: Optional[str] = None) -> Any:
        """Load (and pin) the language-appropriate model for use; pair
        with release_model(). While pinned, a concurrent model swap parks
        the resident model instead of tearing it down mid-job."""
        model = self._load_model(self.config.model_for_language(language) if language else None)
        with self._lock:
            self._active_users += 1
        return model

    def release_model(self) -> None:
        """Release one pin taken by acquire_model(). Tearing down a
        parked (swap victim) model when the last pin drops."""
        victim = None
        victim_name = None
        with self._lock:
            if self._active_users > 0:
                self._active_users -= 1
            if self._active_users == 0 and self._pending_victim is not None:
                victim = self._pending_victim
                victim_name = self._pending_victim_name
                self._pending_victim = None
                self._pending_victim_name = None
        if victim is not None:
            self._teardown_model(victim, victim_name)

    @contextmanager
    def use_model(self, language: Optional[str] = None):
        """Context manager: pin the language-appropriate model for the
        enclosed work. Yields the model instance."""
        model = self.acquire_model(language)
        try:
            yield model
        finally:
            self.release_model()

    def _swap_out_resident_locked(self) -> None:
        """Park or unload the resident model before loading a different
        one (model swap). Called with the lock held."""
        if self._model is None:
            return
        if self._active_users > 0:
            # Jobs hold this model mid-transcription: park it. The last
            # release_model() tears it down — never unload under a user.
            logger.info(
                "Model swap: '%s' is in use by %d job(s); deferring its "
                "teardown until they finish",
                self._loaded_model_name,
                self._active_users,
            )
            self._pending_victim = self._model
            self._pending_victim_name = self._loaded_model_name
            self._model = None
            self._loaded_model_name = None
        else:
            logger.info(
                "Model swap requested: '%s' is loaded but a different model "
                "is needed; unloading first",
                self._loaded_model_name,
            )
            self.unload()

    def _teardown_model(self, victim: Any, victim_name: Optional[str]) -> None:
        """Tear down a parked swap victim: native unload + heavyweight
        cleanup + stats. Runs OUTSIDE the manager lock and never fires
        on_unload — the engine may still reference the victim while its
        last job winds down."""
        start_time = time.time()
        logger.info("Releasing parked model '%s'", victim_name)
        try:
            victim.model.unload_model()
        except Exception as e:
            logger.error(f"Failed to unload model: {e}")
        del victim
        self._heavyweight_cleanup(start_time)

    def _load_model(self, requested: Optional[str] = None) -> Any:
        """Core load: idempotent per model name; swaps when a different
        model is requested (WHISPER_MODEL_OVERRIDES language switch).

        The swap path tears down the old model before loading the new one
        — unless jobs still hold it (acquire_model pins), in which case
        the old model is parked and released by the last release_model()
        (see _swap_out_resident_locked). On CPU-resident deployments a
        swap costs an unload+load cycle; that is the documented price of
        per-language model overrides.
        """
        name = requested or self.config.model_name
        with self._lock:
            # Any load call means the model is about to be used: a pending
            # idle-unload timer is stale (it would fire mid-job otherwise)
            # and is cancelled here. The generation bump additionally
            # disarms a timer that already fired and is about to unload.
            self.cancel_cleanup()
            self._load_generation += 1

            if self._model is not None and self._loaded_model_name == name:
                logger.debug("Model '%s' already loaded, reusing existing instance", name)
                return self._model

        if self.is_loaded():
            with self._lock:
                self._swap_out_resident_locked()

        with self._lock:
            if self._model is not None:
                # Another thread loaded while we were unloading; re-evaluate.
                if self._loaded_model_name == name:
                    return self._model
                self._swap_out_resident_locked()

            logger.info(f"Loading Whisper model: {name} on {self.config.device}")
            start_time = time.time()

            try:
                self._model = stable_whisper.load_faster_whisper(
                    name,
                    download_root=self.config.model_path,
                    device=self.config.device,
                    cpu_threads=self.config.cpu_threads,
                    num_workers=self.config.num_workers,
                    compute_type=self.config.compute_type,
                )
                self._loaded_model_name = name

                load_time = time.time() - start_time
                self._load_count += 1

                logger.info(
                    f"Model loaded successfully in {load_time:.2f}s "
                    f"(total loads: {self._load_count})"
                )

                return self._model

            except Exception as e:
                logger.error(f"Failed to load model: {e}", exc_info=True)
                raise RuntimeError(f"Model loading failed: {e}") from e

    def unload(self) -> None:
        """
        Unload model and clear VRAM.

        Extracted from: subgen.py:1165-1197 (perform_model_cleanup)

        Performs:
        1. Unload Whisper model from memory
        2. Clear CUDA cache (if GPU)
        3. Run garbage collection
        4. Return memory to OS (Linux only via malloc_trim)

        This method is idempotent - safe to call multiple times.

        Skips the model teardown while a `with manager:` context is active
        (_context_depth > 0): the context exit owns the unload. This closes
        the TOCTOU where a timer-driven unload could destroy a model that a
        concurrent __enter__ had just loaded.

        Thread Safety:
            Safe to call from multiple threads simultaneously. Model
            reference release is done under the lock; the heavyweight
            cleanup steps (gc.collect / malloc_trim, which can take many
            seconds on a large heap) run OUTSIDE the lock so they never
            block HealthCheck or Transcribe threads.
        """
        with self._lock:
            if self._model is None:
                logger.debug("Model already unloaded, nothing to do")
                return

            if self._context_depth > 0:
                logger.debug(
                    "Model context active (depth %d); deferring unload to context exit",
                    self._context_depth,
                )
                return

            logger.info("Unloading Whisper model from memory")
            start_time = time.time()

            # Step 1: Unload Whisper model
            try:
                self._model.model.unload_model()
            except Exception as e:
                logger.error(f"Failed to unload model: {e}")

            # Always clear model reference even if unload failed
            model = self._model
            self._model = None
            del model

        # ---- lock released: heavyweight cleanup must not block others ----

        self._heavyweight_cleanup(start_time)

        # Notify owners so they can drop stale model references
        # (e.g. TranscriptionEngine.model) that would otherwise pin
        # the unloaded model in memory.
        if self.on_unload is not None:
            try:
                self.on_unload()
            except Exception as e:
                logger.error(f"on_unload callback failed: {e}")

    def _heavyweight_cleanup(self, start_time: float) -> None:
        """CUDA cache clear + gc + malloc_trim + cleanup stats. Must run
        OUTSIDE the manager lock (can take many seconds on a large heap)."""
        try:
            # Clear CUDA cache if using GPU
            if self.config.device.lower() in ("cuda", "gpu") and torch.cuda.is_available():
                try:
                    torch.cuda.empty_cache()
                    logger.debug("CUDA cache cleared")
                except Exception as e:
                    logger.error(f"Failed to clear CUDA cache: {e}")

            # Garbage collection (not on Windows)
            if os.name != "nt":
                gc.collect()

                # Return memory to OS (Linux only)
                try:
                    libc = ctypes.CDLL(ctypes.util.find_library("c"))
                    libc.malloc_trim(0)
                    logger.debug("Memory returned to OS via malloc_trim")
                except Exception as e:
                    logger.debug(f"malloc_trim not available: {e}")
        except Exception as e:
            logger.error(f"Error during model cleanup: {e}", exc_info=True)

        cleanup_time = time.time() - start_time
        with self._lock:
            self._cleanup_count += 1
            self._total_cleanup_time += cleanup_time

        logger.info(
            f"Model cleanup completed in {cleanup_time:.2f}s "
            f"(total cleanups: {self._cleanup_count}, "
            f"avg time: {self._total_cleanup_time / self._cleanup_count:.2f}s"
        )

    def schedule_cleanup(self, delay: Optional[int] = None) -> None:
        """
        Schedule model cleanup after delay.

        Extracted from: subgen.py:1149-1163 (schedule_model_cleanup)

        Properly cancels previous timer to prevent memory leaks.
        This fixes a critical bug in legacy code where cancelled timers
        accumulated without proper cleanup.

        Args:
            delay: Cleanup delay in seconds (uses config default if None)

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        if delay is None:
            delay = self.config.cleanup_delay

        if not self._should_unload_on_idle():
            logger.debug(
                "Idle unload disabled for device=%s (model kept resident to avoid "
                "load/unload memory fragmentation); cancelling any pending cleanup",
                self.config.device,
            )
            self.cancel_cleanup()
            return

        with self._lock:
            # Cancel existing timer (prevents memory leak)
            if self._cleanup_timer is not None:
                self._cleanup_timer.cancel()
                self._cleanup_event.set()  # Signal timer to exit
                logger.debug("Cancelled previous cleanup timer")
                self._cleanup_timer = None

            # Reset event for new timer
            self._cleanup_event.clear()

            # Schedule new cleanup. The timer and the load generation at
            # schedule time are captured so the callback can (a) only clear
            # its OWN timer reference — schedule_cleanup during a long
            # unload creates a newer timer whose reference must not be
            # lost — and (b) skip the unload entirely if the model was
            # reloaded since scheduling (stale timer must not destroy a
            # model a newer job is using).
            generation = self._load_generation
            timer = Timer(delay, lambda: self._perform_cleanup(timer, generation))
            self._cleanup_timer = timer
            self._cleanup_timer.daemon = True
            self._cleanup_timer.start()

            logger.debug(f"Cleanup scheduled in {delay}s")

    def cancel_cleanup(self) -> None:
        """
        Cancel pending cleanup timer.

        Properly cleans up timer resources to prevent memory leak.

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        with self._lock:
            if self._cleanup_timer is not None:
                self._cleanup_timer.cancel()
                self._cleanup_event.set()
                logger.debug("Cleanup timer cancelled")
                self._cleanup_timer = None

    def schedule_cleanup_if_idle(self, task_queue: Any) -> bool:
        """
        Schedule cleanup only if queue is idle.

        Extracted from: subgen.py:1198-1213 (delete_model)

        This prevents unnecessary timer resets when a large batch
        is being processed. Only the last worker finishing the last
        item will trigger cleanup.

        Args:
            task_queue: Queue instance with is_idle() method

        Returns:
            True if cleanup was scheduled, False otherwise

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        if not self.config.clear_vram:
            logger.debug("VRAM clearing disabled, skipping cleanup")
            return False

        if task_queue.is_idle():
            self.schedule_cleanup()
            return True
        else:
            logger.debug("Queue not idle, skipping cleanup scheduling")
            return False

    def _perform_cleanup(self, timer: Optional[Timer] = None, generation: Optional[int] = None) -> None:
        """
        Internal method called by Timer.

        Checks if cleanup event was set (timer cancelled) before proceeding.
        This prevents cleanup from running if timer was cancelled.

        Args:
            timer: The Timer instance that invoked this callback (used to
                only clear our own reference — a schedule_cleanup during the
                unload below creates a newer timer).
            generation: The load generation captured at schedule time; if
                the model was reloaded since, this cleanup is stale and must
                NOT unload (a newer job owns the model now).
        """
        # Check if we were cancelled
        if self._cleanup_event.is_set():
            logger.debug("Cleanup cancelled, timer exiting")
            return

        # Stale timer: the model was reloaded/reused since this cleanup was
        # scheduled (e.g. the next job started before the idle delay
        # elapsed). Unloading would destroy the in-flight job's model.
        if generation is not None and generation != self._load_generation:
            logger.debug(
                "Cleanup stale (scheduled at generation %d, current %d); skipping unload",
                generation,
                self._load_generation,
            )
        else:
            logger.debug("Executing scheduled cleanup")
            self.unload()

        # Clear timer reference ONLY if we are still the current timer
        with self._lock:
            if self._cleanup_timer is timer:
                self._cleanup_timer = None

    @contextmanager
    def lock(self):
        """
        Expose the manager lock to owners that need cross-object atomicity
        (e.g. TranscriptionServicer assigning engine.model under the same
        lock that guards _model, so unload callbacks cannot interleave).

        Yields:
            None (lock held)

        Thread Safety:
            Reentrant for the same thread (RLock).
        """
        with self._lock:
            yield

    def is_loaded(self) -> bool:
        """
        Check if model is currently loaded.

        Returns:
            True if model is loaded, False otherwise

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        with self._lock:
            return self._model is not None

    def get_model(self) -> Optional[Any]:
        """
        Get currently loaded model.

        Returns:
            Loaded model instance or None if not loaded

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        with self._lock:
            return self._model

    def get_stats(self) -> dict:
        """
        Get model manager statistics.

        Returns:
            Dictionary with load/cleanup counts and timing:
            - model_loaded: bool - whether model is currently loaded
            - load_count: int - total number of loads
            - cleanup_count: int - total number of cleanups
            - avg_cleanup_time: float - average cleanup time in seconds
            - cleanup_scheduled: bool - whether cleanup timer is active

        Thread Safety:
            Safe to call from multiple threads simultaneously.
        """
        with self._lock:
            return {
                "model_loaded": self._model is not None,
                "load_count": self._load_count,
                "cleanup_count": self._cleanup_count,
                "avg_cleanup_time": (
                    self._total_cleanup_time / self._cleanup_count
                    if self._cleanup_count > 0
                    else 0.0
                ),
                "cleanup_scheduled": self._cleanup_timer is not None,
            }

    # Context manager support
    def __enter__(self) -> Any:
        """
        Enter context manager - loads model.

        Supports nested context managers by tracking depth.
        Only the outermost exit will unload the model.

        Returns:
            Loaded model instance
        """
        with self._lock:
            self._context_depth += 1

        try:
            return self.load()
        except Exception:
            # A failed load must not leak the depth increment: __exit__ never
            # runs when __enter__ raises, and a leaked depth would suppress
            # every subsequent unload (outermost exit never reached).
            with self._lock:
                self._context_depth -= 1
            raise

    def __exit__(
        self,
        exc_type: Optional[type],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        """
        Exit context manager - unloads model.

        Only unloads on outermost exit (when depth reaches 0).
        Always unloads even if exception occurred.

        Args:
            exc_type: Exception type if exception occurred
            exc_val: Exception value if exception occurred
            exc_tb: Exception traceback if exception occurred
        """
        with self._lock:
            self._context_depth -= 1
            # Decide under the lock; unload() manages its own locking so the
            # heavyweight cleanup runs outside of it.
            should_unload = self._context_depth == 0

        if should_unload:
            self.unload()
