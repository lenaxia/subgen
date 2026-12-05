"""Subtitle pipeline: native-first transcription + glossary + translation.

Implements the two-fold goal end-to-end for the dispatcher:

  1. NATIVE: ensure a native-language subtitle exists (Whisper transcribe
     with the language-appropriate model via WHISPER_MODEL_OVERRIDES).
     An existing native subtitle is used as the translation source.
  2. GLOSSARY FIRST PASS: LLM extracts names/places/orgs + genre/topic
     terminology from the transcript and produces canonical translations
     per target language; persisted as <movie>.glossary.yml (idempotent).
  3. TRANSLATE per missing target: LLM with glossary injected, timing
     carried over from the source segments, OpenCC hans→t for zh.

Each language writes its file as soon as it completes, so a retry after
partial failure resumes where it left off (skip logic sees finished
languages as done). Failure of one target does not block others; if ALL
missing targets fail, the task fails (and is requeued up to max_attempts).
"""

import logging
from typing import Any, Dict, List, Optional

from subtitles.srt_reader import Segment, find_subtitle_for_language, parse_srt
from subtitles.writer import generate_subtitle_path, write_srt
from translation.glossary import GlossaryGenerator, GlossaryStore
from translation.provider import OpenAICompatibleProvider, ProviderError
from translation.translate import SegmentTranslator

logger = logging.getLogger(__name__)


class SubtitlePipeline:
    def __init__(self, servicer, translation_config=None):
        """servicer: the real TranscriptionServicer (engine, skip_checker,
        model_manager, config are reused as-is)."""
        self.servicer = servicer
        # Tolerant construction: unit tests pass lightweight servicer doubles
        # that have no config; config is only needed at run() time.
        self.config = getattr(servicer, "config", None)
        if translation_config is None:
            translation_config = getattr(self.config, "translation", None)
        self.tconf = translation_config
        self.provider = None
        if self.tconf is not None and self.tconf.provider == "openai":
            self.provider = OpenAICompatibleProvider(
                base_url=self.tconf.base_url,
                model=self.tconf.model,
                api_key=self.tconf.api_key,
                timeout=self.tconf.timeout,
                temperature=self.tconf.temperature,
            )
            self.translator = SegmentTranslator(
                provider=self.provider,
                batch_seconds=self.tconf.batch_seconds,
                max_retranslate=self.tconf.max_retranslate,
                use_opencc=self.tconf.use_opencc,
            )
            self.generator = GlossaryGenerator(self.provider)
        self.glossary_store = GlossaryStore(
            global_dir=self.tconf.glossary_dir if self.tconf else ""
        )

    # -- entry point -----------------------------------------------------------

    def run(self, media_path: str, target_languages: List[str]) -> Dict[str, Any]:
        """Run the full pipeline. Returns a result dict compatible with the
        dispatcher's task result handling."""
        from dispatcher.runner import DispatcherAbort, FakeGrpcContext  # local: avoid cycle
        from pb import transcription_pb2

        outcomes: Dict[str, str] = {}

        # 0. native language
        try:
            # Cold worker: the engine has no model until one is loaded
            # (dispatcher mode never starts the gRPC server, so nothing
            # preloads). Mirror the servicer's DetectLanguage prelude.
            model = self.servicer.model_manager.load()
            with self.servicer.model_manager.lock():
                self.servicer.engine.model = model
            detection = self.servicer.engine.detect_language(media_path, 30, 0)
            native = (detection.language_code or "").lower()
        except Exception as e:
            return {"success": False, "error": f"language detection failed: {e}"}
        if not native:
            return {"success": False, "error": "could not determine audio language"}

        targets: List[str] = []
        for t in target_languages or []:
            t = t.lower().strip()
            if t and t not in targets:
                targets.append(t)

        # 1. NATIVE STAGE
        native_sub = find_subtitle_for_language(media_path, native)
        if native_sub:
            outcomes[native] = "exists"
            logger.info("Native (%s) subtitle exists: %s", native, native_sub)
        else:
            request = transcription_pb2.TranscribeRequest(file_path=media_path)
            request.target_languages.append(native)
            try:
                response = self.servicer.Transcribe(request, FakeGrpcContext())
            except DispatcherAbort as e:
                return {"success": False, "error": f"native transcription rejected: {e.details}"}
            if not response.success:
                return {"success": False, "error": f"native transcription failed: {response.error_message}"}
            native_sub = response.subtitle_path
            if not native_sub:
                # success=True with no path means the skip checker skipped the
                # native language (SKIPIFEXTERNALSUB etc.): no source subtitle
                # exists, so translation cannot proceed. Fail loudly instead of
                # parse_srt("") retry-looping.
                return {
                    "success": False,
                    "error": (
                        "native transcription skipped by skip-checker "
                        "(SKIPIFEXTERNALSUB / SKIP_IF_INTERNAL_SUBTITLES_LANGUAGE / "
                        "SKIP_AUDIO_LANGUAGES) and no native-language subtitle "
                        "exists — translation cannot proceed without a source"
                    ),
                }
            outcomes[native] = "generated"
            logger.info("Native (%s) subtitle generated: %s", native, native_sub)

        # nothing else requested?
        missing = []
        for t in targets:
            if t == native:
                continue
            if find_subtitle_for_language(media_path, t):
                outcomes[t] = "exists"  # idempotent: done languages are recorded, never redone
            else:
                missing.append(t)
        if not missing:
            return {
                "success": True,
                "subtitle_path": native_sub,
                "detected_language": native,
                "error": "",
                "segments": [],
                "outcomes": outcomes,
            }

        # 2. source segments from the native subtitle
        try:
            source_segments = parse_srt(native_sub)
        except Exception as e:
            return {"success": False, "error": f"cannot read source subtitle {native_sub}: {e}"}
        if not source_segments:
            return {"success": False, "error": f"source subtitle {native_sub} has no segments"}

        # 3. GLOSSARY FIRST PASS (provider-configured only)
        glossary = None
        if self.provider is not None:
            glossary_path = self.glossary_store.media_glossary_path(media_path)
            import os

            if not os.path.exists(glossary_path):
                transcript_text = " ".join(s.text for s in source_segments)
                try:
                    generated = self.generator.generate(
                        transcript_text, targets, existing=self.glossary_store.load(media_path)
                    )
                    self.glossary_store.save_media_glossary(media_path, generated)
                    logger.info("Glossary generated: %s (%d terms)", glossary_path, len(generated.terms))
                except ProviderError as e:
                    logger.error("Glossary generation failed: %s", e)
                    return {"success": False, "error": f"glossary generation failed: {e}"}
            glossary = self.glossary_store.load(media_path)

        # 4. TRANSLATION STAGE per missing target
        any_failed = False
        for target in missing:
            try:
                if self.provider is None:
                    # No provider: whisper's built-in translate can only
                    # produce English — use it for eng, warn otherwise.
                    if target.startswith("en"):
                        self._whisper_translate(media_path, native, target)
                        outcomes[target] = "generated (whisper translate)"
                    else:
                        outcomes[target] = "skipped: no translation provider configured"
                        logger.warning(
                            "Target %s needs the translation provider "
                            "(TRANSLATION_PROVIDER) — skipping", target,
                        )
                    continue

                translated = self.translator.translate_segments(
                    [s.as_dict() for s in source_segments], target, glossary
                )
                out_path = self._write_translated(media_path, native, target, translated)
                outcomes[target] = f"generated: {out_path}"
                logger.info("Translated %s -> %s (%d segments)", native, target, len(translated))
            except ProviderError as e:
                outcomes[target] = f"failed: {e}"
                any_failed = True
                logger.error("Translation to %s failed: %s", target, e)
            except Exception as e:  # per-target isolation
                outcomes[target] = f"failed: {e}"
                any_failed = True
                logger.exception("Translation to %s failed unexpectedly", target)

        # per-language files already exist for succeeded languages; a retry
        # (requeue) will skip them and only redo failures.
        success = not any_failed
        return {
            "success": success,
            "subtitle_path": native_sub,
            "detected_language": native,
            "error": "; ".join(f"{k}: {v}" for k, v in outcomes.items() if v.startswith("failed")) or "",
            "segments": [],
            "outcomes": outcomes,
        }

    # -- helpers -----------------------------------------------------------------

    def _whisper_translate(self, media_path: str, native: str, target: str) -> str:
        """Whisper's built-in X→English translate (fallback when no provider)."""
        from dispatcher.runner import FakeGrpcContext
        from pb import transcription_pb2

        request = transcription_pb2.TranscribeRequest(file_path=media_path)
        request.target_languages.append(target)
        response = self.servicer.Transcribe(request, FakeGrpcContext())
        if not response.success:
            raise ProviderError(f"whisper translate failed: {response.error_message}")
        return response.subtitle_path

    def _write_translated(
        self,
        media_path: str,
        native: str,
        target: str,
        translated: List[Dict[str, Any]],
    ) -> str:
        is_audio = media_path.lower().endswith(
            (".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".wma", ".aac")
        )
        suffix = ".lrc" if is_audio else ".srt"
        out_path = generate_subtitle_path(
            media_path,
            native,
            self.config.whisper.model_name,
            show_subgen=self.config.subtitle.show_subgen_in_filename,
            show_model=self.config.subtitle.show_model_in_filename,
            format="srt" if not is_audio else "lrc",
            target_language=target,
        )
        if not out_path.endswith(suffix):
            out_path = out_path.rsplit(".", 1)[0] + suffix

        seg_objects = [
            Segment(start=float(s["start"]), end=float(s["end"]), text=str(s["text"]))
            for s in translated
        ]
        write_srt(iter(seg_objects), out_path, append_footer=False)
        return out_path
