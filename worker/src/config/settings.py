"""
Configuration management using pydantic-settings.
Reads environment variables with type validation and backwards compatibility.
"""

import os
from pathlib import Path
from typing import List, Literal, Optional, Any
from functools import lru_cache

import yaml
from pydantic import (
    Field,
    field_validator,
    model_validator,
    HttpUrl,
    ValidationInfo,
    AliasChoices,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from utils.errors import ConfigurationError


class ServerConfig(BaseSettings):
    """Server integration configuration (Plex/Jellyfin)."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    plex_server: str = Field(
        default="http://192.168.1.111:32400",
        validation_alias=AliasChoices("PLEX_SERVER", "PLEXSERVER"),
        description="Plex server URL",
    )
    plex_token: str = Field(
        default="",
        validation_alias=AliasChoices("PLEX_TOKEN", "PLEXTOKEN"),
        description="Plex authentication token",
    )
    jellyfin_server: str = Field(
        default="http://192.168.1.111:8096",
        description="Jellyfin server URL",
    )
    jellyfin_token: str = Field(
        default="",
        description="Jellyfin authentication token",
    )

    @field_validator("plex_server", "jellyfin_server")
    @classmethod
    def validate_server_url(cls, v: str) -> str:
        """Validate server URLs start with http:// or https://."""
        if not v.startswith(("http://", "https://")):
            raise ValueError("Server URL must start with http:// or https://")
        return v


class WhisperConfig(BaseSettings):
    """Whisper model configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    model_name: Literal[
        "tiny",
        "base",
        "small",
        "medium",
        "large",
        "large-v2",
        "large-v3",
        "distil-small.en",
        "distil-medium.en",
        "distil-large-v2",
        "distil-large-v3",
    ] = Field(
        default="medium",
        validation_alias="WHISPER_MODEL",
        description="Whisper model size",
    )
    device: Literal["cpu", "cuda"] = Field(
        default="cpu",
        validation_alias="TRANSCRIBE_DEVICE",
        description="Device for inference",
    )
    cpu_threads: int = Field(
        default=4,
        validation_alias="WHISPER_THREADS",
        ge=1,
        le=32,
        description="CPU threads for transcription",
    )
    concurrent_transcriptions: int = Field(
        default=2,
        ge=1,
        le=10,
        description="""Max concurrent transcription/language detection jobs.
        
        Each job uses WHISPER_THREADS CPU threads and blocks one gRPC thread.
        Set MAX_WORKERS >= concurrent_transcriptions * 2 + 2 for system buffer.
        """,
    )
    compute_type: Literal["auto", "int8", "int8_float16", "float16", "float32"] = Field(
        default="auto",
        description="Quantization type",
    )
    model_path: Path = Field(
        default=Path("./models"),
        description="Path to model storage",
    )
    model_overrides: str = Field(
        default="",
        validation_alias=AliasChoices("WHISPER_MODEL_OVERRIDES"),
        description='Per-language model overrides, comma-separated "lang:model" pairs '
        '(e.g. "zh:large-v3,ja:large-v3"). Languages not listed use model_name. '
        "Note: on CPU-resident deployments a differing override forces a model "
        "swap for that job (unload + load).",
    )

    def model_for_language(self, language: str) -> str:
        """Whisper model for a language: model_overrides match (2-letter
        prefix-insensitive) or the default model_name."""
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

    @field_validator("device")
    @classmethod
    def validate_cuda_device(cls, v: str) -> str:
        """Validate CUDA device is available if selected."""
        if v == "cuda":
            try:
                # Lazy import to avoid dependency in tests
                import torch  # type: ignore[import-untyped]

                if not torch.cuda.is_available():
                    raise ValueError("CUDA device selected but CUDA is not available")
            except ImportError:
                raise ValueError("CUDA device selected but PyTorch is not installed")
        return v

    @field_validator("model_path")
    @classmethod
    def create_model_path(cls, v: Path) -> Path:
        """Create model path directory if it doesn't exist."""
        v = Path(v)
        v.mkdir(parents=True, exist_ok=True)
        return v


class ProcessingConfig(BaseSettings):
    """Media processing configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
        # Allow custom parsing for list fields from env vars
        str_strip_whitespace=True,
    )

    process_added_media: bool = Field(
        default=True,
        validation_alias=AliasChoices("PROCESS_ADDED_MEDIA", "PROCADDEDMEDIA"),
        description="Process media when added to library",
    )
    process_media_on_play: bool = Field(
        default=True,
        validation_alias=AliasChoices("PROCESS_MEDIA_ON_PLAY", "PROCMEDIAONPLAY"),
        description="Process media when played",
    )
    monitor_folders: str = Field(
        default="",
        validation_alias="TRANSCRIBE_FOLDERS",
        description="Folders to monitor for transcription",
    )

    @field_validator("monitor_folders", mode="after")
    @classmethod
    def parse_folder_list(cls, v: str) -> List[str]:
        """Parse comma or pipe-separated folder list."""
        if not v or not v.strip():
            return []
        # Try pipe first, then comma
        if "|" in v:
            return [f.strip() for f in v.split("|") if f.strip()]
        else:
            return [f.strip() for f in v.split(",") if f.strip()]


class SystemConfig(BaseSettings):
    """System-level configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    grpc_host: str = Field(
        default="0.0.0.0",
        description="gRPC server host",
    )
    grpc_port: int = Field(
        default=50051,
        ge=1024,
        le=65535,
        description="gRPC server port",
    )
    http_port: int = Field(
        default=8080,
        ge=1024,
        le=65535,
        description="HTTP health check server port",
    )
    webhook_port: int = Field(
        default=9000,
        validation_alias="WEBHOOKPORT",
        ge=1024,
        le=65535,
        description="Webhook server port",
    )
    max_workers: int = Field(
        default=10,
        ge=3,  # Minimum: 1 system + 2 work threads
        description="""Total gRPC thread pool size.
        
        Includes both system threads (health checks, metrics) and work threads (transcriptions).
        Recommended: CONCURRENT_TRANSCRIPTIONS * 2 + 2 (system buffer)
        Example: 2 concurrent jobs → 2*2 + 2 = 6 threads minimum
        """,
    )
    memory_threshold_mb: int = Field(
        default=3000,
        ge=100,
        description="Memory threshold for model unload (MB)",
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO",
        description="Logging level",
    )
    log_format: Literal["json", "text"] = Field(
        default="json",
        validation_alias=AliasChoices("LOG_FORMAT"),
        description="Console log output format (json or text)",
    )

    @model_validator(mode="after")
    def validate_threading_config(self) -> "SystemConfig":
        """Validate threading configuration."""
        # Note: cross-config validation (concurrent_transcriptions, cpu_threads)
        # is done at the WorkerSettings level where both whisper and system configs
        # are available.
        return self

    debug: bool = Field(
        default=False,
        description="Enable debug mode",
    )
    use_path_mapping: bool = Field(
        default=False,
        description="Enable path mapping for Docker/containers",
    )
    path_mapping_from: str = Field(
        default="",
        description="Source path for path mapping",
    )
    path_mapping_to: str = Field(
        default="",
        description="Destination path for path mapping",
    )


class TranscriptionConfig(BaseSettings):
    """Transcription configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    task: Literal["transcribe", "translate"] = Field(
        default="transcribe",
        description="Transcription task type",
    )
    word_level_highlight: bool = Field(
        default=False,
        description="Enable word-level highlighting in subtitles",
    )
    lrc_for_audio_files: bool = Field(
        default=True,
        description="Generate LRC format for audio files",
    )
    detect_language_length: int = Field(
        default=30,
        ge=10,
        le=300,
        description="Seconds of audio for language detection",
    )
    detect_language_offset: int = Field(
        default=0,
        ge=0,
        description="Offset in seconds before detecting language",
    )
    asr_timeout: int = Field(
        default=18000,
        ge=60,
        validation_alias=AliasChoices("WORKER_TIMEOUT"),
        description="Seconds before an in-flight transcription is considered timed out",
    )
    custom_regroup: str = Field(
        default="cm_sl=84_sl=42++++++1",
        validation_alias=AliasChoices("CUSTOM_REGROUP"),
        description="stable-ts regroup string controlling line breaks "
        "(e.g. cm_sl=84_sl=42++++++1: max 84 chars, prefer 42 per line)",
    )
    use_model_prompt: bool = Field(
        default=False,
        validation_alias=AliasChoices("USE_MODEL_PROMPT"),
        description="Gate whether the model receives an initial prompt "
        "(from custom_model_prompt) by default",
    )
    custom_model_prompt: str = Field(
        default="",
        validation_alias=AliasChoices("CUSTOM_MODEL_PROMPT"),
        description="Default initial_prompt text passed to Whisper when "
        "use_model_prompt is true and the request does not override it",
    )


class SubtitleConfig(BaseSettings):
    """Subtitle generation configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    language_naming_type: Literal["ISO_639_1", "ISO_639_2_T", "ISO_639_2_B", "NAME", "NATIVE"] = (
        Field(
            default="ISO_639_2_B",
            description="Language code format for subtitle filenames",
        )
    )
    custom_language_name: str = Field(
        default="",
        validation_alias=AliasChoices("NAMESUBLANG", "SUBTITLE_LANGUAGE_NAME"),
        description="Custom language name for subtitles",
    )
    show_subgen_in_filename: bool = Field(
        default=True,
        description="Include 'subgen' marker in subtitle filename",
    )
    show_model_in_filename: bool = Field(
        default=True,
        description="Include model name in subtitle filename",
    )
    append_footer: bool = Field(
        default=False,
        validation_alias=AliasChoices("APPEND"),
        description="Append 'Transcribed by whisperAI' footer",
    )


class SkipConfig(BaseSettings):
    """Skip logic configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
        str_strip_whitespace=True,
    )

    check_embedded_subtitles: bool = Field(
        default=True,
        description="Check for embedded subtitles",
    )
    skip_if_external_subtitles_exist: bool = Field(
        default=False,
        validation_alias="SKIPIFEXTERNALSUB",
        description="Skip if external subtitles exist",
    )
    skip_if_target_subtitles_exist: bool = Field(
        default=True,
        description="Skip if target language subtitles exist",
    )
    skip_if_internal_subtitles_language: str = Field(
        default="",
        validation_alias=AliasChoices(
            "SKIP_IF_INTERNAL_SUBTITLES_LANGUAGE", "SKIP_INTERNAL_SUBTITLE_LANG"
        ),
        description="Skip if embedded subtitles match this language",
    )
    skip_subtitle_languages: str = Field(
        default="",
        validation_alias=AliasChoices("SKIP_SUBTITLE_LANGUAGES", "SKIP_LANG_CODES"),
        description="Subtitle languages to skip (pipe or comma-separated)",
    )
    skip_audio_languages: str = Field(
        default="",
        validation_alias=AliasChoices("SKIP_AUDIO_LANGUAGES", "SKIP_IF_AUDIO_LANGUAGES"),
        description="Audio languages to skip (pipe or comma-separated)",
    )
    preferred_audio_languages: str = Field(
        default="",
        validation_alias=AliasChoices("PREFERRED_AUDIO_LANGUAGES", "AUDIO_LANGUAGES"),
        description="Preferred audio languages (pipe or comma-separated)",
    )
    limit_to_preferred_audio_language: bool = Field(
        default=False,
        validation_alias="LIMIT_TO_PREFERRED_AUDIO_LANGUAGE",
        description="Limit transcription to preferred audio languages only",
    )
    skip_only_subgen_subtitles: bool = Field(
        default=False,
        description="Only skip subgen-generated subtitles",
    )
    skip_unknown_language: bool = Field(
        default=False,
        description="Skip files with unknown language",
    )
    target_languages: str = Field(
        default="",
        validation_alias="TARGET_LANGUAGES",
        description="Target output languages for multi-language subtitle generation (pipe or comma-separated)",
    )
    transcribe_preferred: bool = Field(
        default=True,
        validation_alias="TRANSCRIBE_PREFERRED",
        description="Transcribe when audio matches preferred language (vs always translate)",
    )

    def get_skip_subtitle_languages(self) -> List[str]:
        """Get skip_subtitle_languages as a list."""
        return self._parse_language_string(self.skip_subtitle_languages)

    def get_skip_audio_languages(self) -> List[str]:
        """Get skip_audio_languages as a list."""
        return self._parse_language_string(self.skip_audio_languages)

    def get_preferred_audio_languages(self) -> List[str]:
        """Get preferred_audio_languages as a list."""
        return self._parse_language_string(self.preferred_audio_languages)

    def get_target_languages(self) -> List[str]:
        """Get target_languages as a list."""
        return self._parse_language_string(self.target_languages)

    @staticmethod
    def _parse_language_string(v: str) -> List[str]:
        """Parse pipe or comma-separated language list."""
        if not v or not v.strip():
            return []
        if "|" in v:
            return [lang.strip() for lang in v.split("|") if lang.strip()]
        else:
            return [lang.strip() for lang in v.split(",") if lang.strip()]


class ModelLifecycleConfig(BaseSettings):
    """Model lifecycle management configuration."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    cleanup_delay: int = Field(
        default=30,
        validation_alias=AliasChoices("CLEANUP_DELAY", "MODEL_CLEANUP_DELAY"),
        ge=0,
        description="Seconds to wait before unloading model after last use",
    )
    clear_vram_on_complete: bool = Field(
        default=True,
        description="Clear CUDA VRAM after transcription",
    )
    unload_on_idle: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("UNLOAD_MODEL_ON_IDLE", "MODEL_UNLOAD_ON_IDLE"),
        description="""Whether to unload the Whisper model after cleanup_delay seconds of idle.

        Default (None) = auto: unload only when TRANSCRIBE_DEVICE=cuda. On CPU,
        repeated load/unload cycles fragment the native heap and RSS grows
        ~20-30MB per cycle (measured: +200MB over 10 job cycles with the tiny
        model; worse with medium). Keeping the model resident on CPU keeps
        memory flat at the cost of idle RAM. Set true to force CPU unloads
        (sparse jobs, tight memory), false to never unload.
        """,
    )


class DispatcherConfig(BaseSettings):
    """Webhook dispatcher configuration (single-process mode).

    Replaces the Go orchestrator: webhook listener + in-process queue +
    in-process transcription. Same env var names as the Go orchestrator so
    existing deploy environments keep working.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    webhook_port: int = Field(
        default=9000,
        validation_alias=AliasChoices("WEBHOOK_PORT"),
        ge=1,
        le=65535,
        description="HTTP port for the webhook listener",
    )
    process_added_media: bool = Field(
        default=True,
        validation_alias=AliasChoices("PROCESS_ADDED_MEDIA"),
        description="Transcribe newly added media (Plex library.new, Jellyfin ItemAdded, Tautulli added)",
    )
    process_media_on_play: bool = Field(
        default=True,
        validation_alias=AliasChoices("PROCESS_MEDIA_ON_PLAY"),
        description="Transcribe media when playback starts",
    )
    plex_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("PLEX_ENABLED"),
        description="Accept Plex webhooks and resolve file paths via the Plex API",
    )
    plex_server: str = Field(
        default="http://192.168.1.111:32400",
        validation_alias=AliasChoices("PLEX_SERVER"),
        description="Plex server base URL",
    )
    plex_token: str = Field(
        default="",
        validation_alias=AliasChoices("PLEX_TOKEN"),
        description="Plex token (required when plex_enabled; used for path resolution and metadata refresh)",
    )
    jellyfin_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("JELLYFIN_ENABLED"),
        description="Accept Jellyfin webhooks and resolve file paths via the Jellyfin API",
    )
    jellyfin_server: str = Field(
        default="http://192.168.1.111:8096",
        validation_alias=AliasChoices("JELLYFIN_SERVER"),
        description="Jellyfin server base URL",
    )
    jellyfin_token: str = Field(
        default="",
        validation_alias=AliasChoices("JELLYFIN_TOKEN"),
        description="Jellyfin API token (required when jellyfin_enabled)",
    )
    queue_max_size: int = Field(
        default=1000,
        validation_alias=AliasChoices("QUEUE_MAX_SIZE"),
        ge=1,
        description="Maximum queued tasks; new tasks are rejected with 429 beyond this",
    )
    queue_max_audio_content_size: int = Field(
        default=100 * 1024 * 1024,
        validation_alias=AliasChoices("QUEUE_MAX_AUDIO_CONTENT_SIZE"),
        ge=1,
        description="Maximum /asr audio upload size in bytes",
    )
    asr_timeout: int = Field(
        default=300,
        validation_alias=AliasChoices("ASR_TIMEOUT", "WEBHOOK_ASR_TIMEOUT"),
        ge=1,
        description="Seconds to wait for a blocking /asr request before returning 504",
    )
    monitor_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("MONITOR", "MONITOR_ENABLED"),
        description="Periodically rescan TRANSCRIBE_FOLDERS for media without subtitles",
    )
    transcribe_folders: str = Field(
        default="",
        validation_alias=AliasChoices("TRANSCRIBE_FOLDERS"),
        description="Pipe-separated folders to monitor/scan",
    )
    backfill: bool = Field(
        default=True,
        validation_alias=AliasChoices("BACKFILL", "BACKFILL_ENABLED"),
        description=(
            "Whether scans (startup + monitor) may enqueue PRE-EXISTING "
            "library files. false = only files that appear after dispatcher "
            "startup are scanned (new arrivals via webhooks or rescan); the "
            "existing library is never backfilled. Files with a generated "
            "subtitle are always skipped by the scan either way."
        ),
    )
    scan_on_startup: bool = Field(
        default=True,
        validation_alias=AliasChoices("SCAN_ON_STARTUP"),
        description="Scan transcribe_folders once at startup",
    )
    monitor_interval: int = Field(
        default=3600,
        validation_alias=AliasChoices("MONITOR_INTERVAL"),
        ge=10,
        description="Seconds between monitor rescan passes",
    )
    batch_scan_limit: int = Field(
        default=1000,
        validation_alias=AliasChoices("BATCH_SCAN_LIMIT"),
        ge=0,
        description="Maximum files per scan pass (0 = unlimited)",
    )
    metadata_refresh: bool = Field(
        default=True,
        validation_alias=AliasChoices("METADATA_REFRESH"),
        description="Ask Plex/Jellyfin to refresh metadata after a successful transcription",
    )

    @model_validator(mode="after")
    def validate_dispatcher_config(self) -> "DispatcherConfig":
        if self.plex_enabled and not self.plex_token:
            raise ValueError("PLEX_TOKEN is required when PLEX_ENABLED=true")
        if self.jellyfin_enabled and not self.jellyfin_token:
            raise ValueError("JELLYFIN_TOKEN is required when JELLYFIN_ENABLED=true")
        return self


class TranslationConfig(BaseSettings):
    """Subtitle translation pipeline configuration (self-hosted LLM).

    The pipeline: native transcription first, then a glossary-generation
    first pass over the transcript, then per-target translation with the
    glossary injected as binding term mappings.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    provider: str = Field(
        default="none",
        validation_alias=AliasChoices("TRANSLATION_PROVIDER"),
        description="Translation provider: 'none' (no translation stage; non-English targets logged and skipped) or 'openai' (any OpenAI-compatible endpoint)",
    )
    base_url: str = Field(
        default="",
        validation_alias=AliasChoices("TRANSLATION_BASE_URL"),
        description="OpenAI-compatible base URL, e.g. http://ollama.media.svc:11434/v1",
    )
    model: str = Field(
        default="",
        validation_alias=AliasChoices("TRANSLATION_MODEL"),
        description="Chat model name at the endpoint, e.g. qwen2.5:14b",
    )
    api_key: str = Field(
        default="",
        validation_alias=AliasChoices("TRANSLATION_API_KEY"),
        description="API key (optional for self-hosted endpoints)",
    )
    timeout: int = Field(
        default=300,
        validation_alias=AliasChoices("TRANSLATION_TIMEOUT"),
        ge=5,
        description="Seconds per LLM call before failing the stage",
    )
    temperature: float = Field(
        default=0.0,
        validation_alias=AliasChoices("TRANSLATION_TEMPERATURE"),
        ge=0.0,
        le=2.0,
        description="LLM sampling temperature (0 = deterministic)",
    )
    batch_seconds: int = Field(
        default=45,
        validation_alias=AliasChoices("TRANSLATION_BATCH_SECONDS"),
        ge=10,
        le=300,
        description="Approximate seconds of subtitle text per translation batch (context windowing)",
    )
    max_context_tokens: int = Field(
        default=16384,
        validation_alias=AliasChoices("TRANSLATION_MAX_CONTEXT_TOKENS"),
        ge=1024,
        description=(
            "Token budget for the WHOLE translation prompt (system + glossary "
            "+ overlap context + target segments + the expected translation). "
            "Windows are split automatically to fit; a provider-side "
            "context-overflow rejection additionally halves the window at "
            "runtime. Size to the backend model's context window."
        ),
    )
    overlap_segments: int = Field(
        default=2,
        validation_alias=AliasChoices("TRANSLATION_OVERLAP_SEGMENTS"),
        ge=0,
        le=10,
        description="Neighbouring segments shown before/after each window as clearly-marked CONTEXT (never translated)",
    )
    glossary_dir: str = Field(
        default="/config/glossary",
        validation_alias=AliasChoices("GLOSSARY_DIR"),
        description="Directory of global/show-level glossary YAML files merged into per-media glossaries",
    )
    use_opencc: bool = Field(
        default=True,
        validation_alias=AliasChoices("TRANSLATION_USE_OPENCC"),
        description="Convert zh outputs hans→t (Traditional) with OpenCC as a post-pass",
    )
    max_retranslate: int = Field(
        default=2,
        validation_alias=AliasChoices("TRANSLATION_MAX_RETRANSLATE"),
        ge=0,
        le=5,
        description="Max glossary-violation re-translate passes per batch",
    )

    @model_validator(mode="after")
    def validate_translation_config(self) -> "TranslationConfig":
        if self.provider == "openai" and not self.base_url:
            raise ValueError(
                "TRANSLATION_BASE_URL is required when TRANSLATION_PROVIDER=openai"
            )
        if self.provider == "openai" and not self.model:
            raise ValueError(
                "TRANSLATION_MODEL is required when TRANSLATION_PROVIDER=openai"
            )
        return self


class HardsubConfig(BaseSettings):
    """Burned-in (hardsub) subtitle OCR extraction.

    ASR cannot recover burned-in text (it reads audio — usually the dub),
    so hardsubbed media is OCR'd: frames are sampled, the subtitle band is
    cropped and OCR'd (RapidOCR/onnxruntime), and the resulting SRT feeds
    the standard pipeline (glossary -> translation) as the native source.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
    )

    enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("HARDSUB_OCR"),
        description="Enable burned-in subtitle OCR extraction (requires rapidocr-onnxruntime)",
    )
    sample_fps: float = Field(
        default=2.0,
        validation_alias=AliasChoices("HARDSUB_SAMPLE_FPS"),
        description="Frame sampling rate for OCR (frames/sec)",
    )
    band_start: float = Field(
        default=0.78,
        validation_alias=AliasChoices("HARDSUB_BAND_START"),
        description="Top of the subtitle band as a fraction of frame height",
    )
    side_margin: float = Field(
        default=0.05,
        validation_alias=AliasChoices("HARDSUB_SIDE_MARGIN"),
        description="Fraction of frame width cropped from each side",
    )
    min_confidence: float = Field(
        default=0.6,
        validation_alias=AliasChoices("HARDSUB_MIN_CONFIDENCE"),
        description="Minimum OCR confidence for text to count",
    )
    min_text_length: int = Field(
        default=2,
        validation_alias=AliasChoices("HARDSUB_MIN_TEXT_LENGTH"),
        description="Minimum characters (punctuation excluded) per cue",
    )
    detect_interval_s: float = Field(
        default=6.0,
        validation_alias=AliasChoices("HARDSUB_DETECT_INTERVAL"),
        description="Sparse text-presence probe: seconds between detection samples before committing to the full OCR pass",
    )
    detect_min_ratio: float = Field(
        default=0.1,
        validation_alias=AliasChoices("HARDSUB_DETECT_MIN_RATIO"),
        description="Probe frames with detected text boxes (fraction) needed to treat the video as hardsubbed",
    )
    watermark_ratio: float = Field(
        default=0.9,
        validation_alias=AliasChoices("HARDSUB_WATERMARK_RATIO"),
        description="Cues covering more than this fraction of the video are dropped as watermarks",
    )


class WorkerSettings(BaseSettings):
    """Master configuration for Python transcription worker."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
        populate_by_name=True,
        # Make nested config fields read from environment with section prefixes
        env_nested_delimiter="__",
    )

    version: str = Field(
        default="2026.02.9",
        description="Worker version",
    )
    server: ServerConfig = Field(default_factory=ServerConfig)
    whisper: WhisperConfig = Field(default_factory=WhisperConfig)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    subtitle: SubtitleConfig = Field(default_factory=SubtitleConfig)
    skip: SkipConfig = Field(default_factory=SkipConfig)
    model_lifecycle: ModelLifecycleConfig = Field(default_factory=ModelLifecycleConfig)
    dispatcher: DispatcherConfig = Field(default_factory=DispatcherConfig)
    translation: TranslationConfig = Field(default_factory=TranslationConfig)
    hardsub: HardsubConfig = Field(default_factory=HardsubConfig)

    def to_yaml(self, file_path: Path) -> None:
        """Save configuration to YAML file."""
        data = self.model_dump(mode="python")

        # Convert list fields back to pipe-separated strings for consistency
        if "processing" in data and "monitor_folders" in data["processing"]:
            folders = data["processing"]["monitor_folders"]
            if isinstance(folders, list):
                data["processing"]["monitor_folders"] = "|".join(folders) if folders else ""

        if "skip" in data:
            if "skip_subtitle_languages" in data["skip"]:
                langs = data["skip"]["skip_subtitle_languages"]
                if isinstance(langs, list):
                    data["skip"]["skip_subtitle_languages"] = "|".join(langs) if langs else ""
            if "skip_audio_languages" in data["skip"]:
                langs = data["skip"]["skip_audio_languages"]
                if isinstance(langs, list):
                    data["skip"]["skip_audio_languages"] = "|".join(langs) if langs else ""

        # Convert Path objects to strings
        if "whisper" in data and "model_path" in data["whisper"]:
            model_path = data["whisper"]["model_path"]
            if isinstance(model_path, Path):
                data["whisper"]["model_path"] = str(model_path)

        with open(file_path, "w") as f:
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)


def load_config(
    env_file: Optional[Path] = None, yaml_file: Optional[Path] = None
) -> WorkerSettings:
    """
    Load configuration from environment, .env file, or YAML file.

    Priority (highest to lowest):
    1. Environment variables
    2. YAML file (if provided)
    3. .env file (if provided or default)
    4. Default values

    Args:
        env_file: Path to .env file (optional)
        yaml_file: Path to YAML config file (optional)

    Returns:
        WorkerSettings instance

    Raises:
        ConfigurationError: If configuration is invalid
    """
    try:
        if yaml_file and yaml_file.exists():
            # Load from YAML file
            with open(yaml_file) as f:
                yaml_data = yaml.safe_load(f)

            # Create nested config objects from YAML data
            config_dict = {}
            for section in [
                "server",
                "whisper",
                "processing",
                "system",
                "transcription",
                "subtitle",
                "skip",
                "model_lifecycle",
            ]:
                if section in yaml_data:
                    config_dict[section] = yaml_data[section]

            # Temporarily clear environment variables to prevent them from overriding YAML
            import os

            saved_env = {}
            env_vars_to_clear = [
                "WHISPER_MODEL",
                "TRANSCRIBE_DEVICE",
                "WHISPER_THREADS",
                "GRPC_PORT",
                "WEBHOOKPORT",
                "PLEXTOKEN",
                "PLEXSERVER",
                "PROCADDEDMEDIA",
                "PROCMEDIAONPLAY",
                "TRANSCRIBE_FOLDERS",
                "SKIPIFEXTERNALSUB",
                "SKIP_LANG_CODES",
                "SKIP_IF_AUDIO_LANGUAGES",
                "NAMESUBLANG",
                "PROCESS_ADDED_MEDIA",
                "DEBUG",
            ]

            for var in env_vars_to_clear:
                if var in os.environ:
                    saved_env[var] = os.environ[var]
                    del os.environ[var]

            try:
                result = WorkerSettings(**config_dict)
            finally:
                # Restore environment variables
                for var, value in saved_env.items():
                    os.environ[var] = value

            return result

        elif env_file and env_file.exists():
            # Load from .env file using python-dotenv to set env vars
            from dotenv import load_dotenv

            load_dotenv(env_file, override=True)
            return WorkerSettings()

        else:
            # Load from environment variables
            return WorkerSettings()

    except Exception as e:
        # Convert pydantic validation errors to ConfigurationError
        from pydantic import ValidationError

        if isinstance(e, ValidationError):
            errors = []
            # Map of env var names to config paths for better error messages
            env_to_path_map = {
                "WHISPER_MODEL": "whisper.model_name",
                "TRANSCRIBE_DEVICE": "whisper.device",
                "WHISPER_THREADS": "whisper.cpu_threads",
                "GRPC_PORT": "system.grpc_port",
                "WEBHOOKPORT": "system.webhook_port",
                "PLEXTOKEN": "server.plex_token",
                "PLEXSERVER": "server.plex_server",
                "PROCADDEDMEDIA": "processing.process_added_media",
                "PROCMEDIAONPLAY": "processing.process_media_on_play",
                "TRANSCRIBE_FOLDERS": "processing.monitor_folders",
                "SKIPIFEXTERNALSUB": "skip.skip_if_external_subtitles_exist",
                "SKIP_LANG_CODES": "skip.skip_subtitle_languages",
                "SKIP_IF_AUDIO_LANGUAGES": "skip.skip_audio_languages",
                "NAMESUBLANG": "subtitle.custom_language_name",
            }

            for error in e.errors():
                field_loc = ".".join(str(loc) for loc in error["loc"])
                msg = error["msg"]

                # Try to map env var name to config path
                for env_name, config_path in env_to_path_map.items():
                    if env_name in field_loc or env_name.lower() in field_loc.lower():
                        field_loc = config_path
                        break

                errors.append(f"  - {field_loc}: {msg}")

            error_msg = "Configuration validation failed:\n" + "\n".join(errors)
            raise ConfigurationError(error_msg) from e

        raise ConfigurationError(f"Failed to load configuration: {e}") from e


@lru_cache()
def get_settings() -> WorkerSettings:
    """Get cached settings instance."""
    return load_config()
