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
from typing import Any, Dict, List, Optional, Tuple

from subtitles.srt_reader import (
    Segment,
    find_hardsub_native,
    find_subtitle_for_language,
    language_matches,
    parse_srt,
)
from subtitles.hardsub import HardsubUnavailable, extract_hardsub_subtitles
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
        self.translator = None
        self.generator = None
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
                progress_callback=lambda _n: self._heartbeat_touch(),
                max_context_tokens=self.tconf.max_context_tokens,
                overlap_segments=self.tconf.overlap_segments,
            )
            self.generator = GlossaryGenerator(self.provider)
        self.glossary_store = GlossaryStore(
            global_dir=self.tconf.glossary_dir if self.tconf else ""
        )

    def _heartbeat_touch(self) -> None:
        """Feed the servicer's liveness watchdog, if one is attached.
        Tolerant of test doubles without a heartbeat attribute."""
        heartbeat = getattr(self.servicer, "heartbeat", None)
        if heartbeat is not None:
            heartbeat.touch()

    def _maybe_extract_hardsub(self, media_path: str, outcomes: dict) -> Tuple[str, str]:
        """Burned-in subtitle path: OCR the subtitle band and write the
        native SRT from the recovered text. Returns (language, srt_path);
        both empty strings when nothing was recovered — the caller then
        falls through to audio transcription (the dub), which is the
        honest fallback when no burned text exists or OCR is unavailable.
        """
        cfg = getattr(self.config, "hardsub", None) if self.config else None
        if cfg is None or not cfg.enabled:
            return "", ""
        from subtitles import hardsub as hs
        from subtitles.writer import generate_subtitle_path, write_srt
        from subtitles.writer import LanguageCode

        try:
            self._heartbeat_touch()
            if not hs.has_burned_subtitles(
                media_path,
                detect_interval_s=cfg.detect_interval_s,
                band_start=cfg.band_start,
                side_margin=cfg.side_margin,
                detect_min_ratio=cfg.detect_min_ratio,
                progress_callback=lambda _n: self._heartbeat_touch(),
            ):
                logger.info(
                    "Detection pre-pass found no burned text; falling back to audio transcription"
                )
                return "", ""
            segments = extract_hardsub_subtitles(
                media_path,
                sample_fps=cfg.sample_fps,
                band_start=cfg.band_start,
                side_margin=cfg.side_margin,
                min_confidence=cfg.min_confidence,
                min_text_length=cfg.min_text_length,
                watermark_ratio=cfg.watermark_ratio,
                progress_callback=lambda _n: self._heartbeat_touch(),
            )
        except HardsubUnavailable as e:
            logger.warning("Hardsub OCR unavailable, falling back to audio: %s", e)
            return "", ""
        except Exception as e:
            # cv2 errors on corrupt frames, onnxruntime failures, unusable
            # video — the dub is still transcribable, so degrade instead of
            # failing the task (the requeue loop would otherwise re-attempt
            # a full OCR pass every time and land in permanent failure).
            logger.warning("Hardsub OCR failed (%s); falling back to audio transcription", e)
            return "", ""
        if not segments:
            logger.info("No burned-in subtitles found; falling back to audio transcription")
            return "", ""

        # The burned text's language IS the native source language — even
        # when the audio is a dub in a different language.
        lang = hs.detect_text_language(" ".join(s.text for s in segments))
        # Model slot says "hardsub", not a whisper model name: no ASR model
        # produced this file, and the distinct name lets restarts/retries
        # find and reuse it (see find_hardsub_native) without re-OCR.
        out_path = generate_subtitle_path(
            media_path,
            LanguageCode.from_iso_639_1(lang),
            "hardsub",
            # The restart contract (find_hardsub_native) requires the
            # literal "<stem>.subgen.hardsub.<lang>.srt" form — always
            # both segments, regardless of the filename cosmetic toggles.
            show_subgen=True,
            show_model=True,
            format="srt",
            target_language=lang,
        )
        write_srt(iter(segments), out_path, append_footer=False)
        outcomes[lang] = "generated (hardsub OCR)"
        logger.info(
            "Hardsub native subtitle (%s): %s — %d cues", lang, out_path, len(segments)
        )
        return lang, out_path

    # -- entry point -----------------------------------------------------------

    def run(self, media_path: str, target_languages: List[str]) -> Dict[str, Any]:
        """Run the full pipeline. Returns a result dict compatible with the
        dispatcher's task result handling."""
        from dispatcher.runner import DispatcherAbort, FakeGrpcContext  # local: avoid cycle
        from pb import transcription_pb2

        outcomes: Dict[str, str] = {}

        def touch() -> None:
            self._heartbeat_touch()

        touch()

        # 0. audio language (best effort — burned-in text can still provide
        # the native language when detection fails)
        native = ""
        detection_error = ""
        try:
            # Cold worker: the engine has no model until one is loaded
            # (dispatcher mode never starts the gRPC server, so nothing
            # preloads). Mirror the servicer's DetectLanguage prelude.
            model = self.servicer.model_manager.load()
            with self.servicer.model_manager.lock():
                self.servicer.engine.model = model
            detection = self.servicer.engine.detect_language(media_path, 30, 0)
            native = (detection.language_code or "").lower()
            # Whisper mislabels music-heavy intros with HIGH confidence
            # (production: Dark Winds, English -> 'nn' @0.94 on the 30s
            # sample). When the probe is not a preferred audio language,
            # always re-probe from a mid-file offset: a preferred match
            # wins; agreement or another non-preferred keeps the first.
            preferred = []
            try:
                preferred = [
                    t.lower() for t in self.config.skip.get_preferred_audio_languages()
                ]
            except Exception:
                preferred = []
            if (
                native
                and preferred
                and not any(language_matches(native, p) for p in preferred)
            ):
                try:
                    second = self.servicer.engine.detect_language(
                        media_path, 30, 600
                    )
                    second_lang = (second.language_code or "").lower()
                    if second_lang and any(
                        language_matches(second_lang, p) for p in preferred
                    ):
                        logger.info(
                            "Detection re-probe: %s (intro sample) -> %s "
                            "(mid-file, preferred); adopting the latter",
                            native,
                            second_lang,
                        )
                        native = second_lang
                except Exception as e:
                    logger.warning(
                        "Detection re-probe failed (%s); keeping first probe %s",
                        e,
                        native,
                    )
        except Exception as e:
            detection_error = str(e)

        targets: List[str] = []
        for t in target_languages or []:
            t = t.lower().strip()
            if t and t not in targets:
                targets.append(t)

        # 1. NATIVE STAGE — precedence: previously OCR'd hardsub native
        # (reuse: the OCR pass is minutes-long) > audio-language subtitle >
        # fresh OCR > transcription.
        self._heartbeat_touch()
        hs_lang, hs_path = find_hardsub_native(media_path)
        self._heartbeat_touch()
        if hs_path:
            native, native_sub = hs_lang, hs_path
            outcomes[native] = "exists (hardsub)"
            logger.info("Hardsub native (%s) exists: %s", native, native_sub)
        else:
            native_sub = find_subtitle_for_language(media_path, native) if native else ""
            if native_sub:
                outcomes[native] = "exists"
                logger.info("Native (%s) subtitle exists: %s", native, native_sub)
            else:
                extracted_lang, native_sub = self._maybe_extract_hardsub(media_path, outcomes)
                if native_sub:
                    native = extracted_lang

        if not native_sub:
            if not native:
                if detection_error:
                    return {"success": False, "error": f"language detection failed: {detection_error}"}
                return {"success": False, "error": "could not determine audio language"}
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
            touch()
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
