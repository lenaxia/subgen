"""Integration tests for the subtitle pipeline (native → glossary → translate).

Uses a fake servicer + mocked LLM endpoint: verifies orchestration, skip
semantics, per-target failure isolation, and idempotent resume. The
real-model E2E lives in tests/integration/.
"""

import json
import os
import threading
from unittest.mock import MagicMock, Mock

import pytest

from config.settings import (
    DispatcherConfig,
    SkipConfig,
    SubtitleConfig,
    WhisperConfig,
    WorkerSettings,
)
from dispatcher.pipeline import SubtitlePipeline
from translation.glossary import Glossary


class FakeModelManager:
    """Mirrors the model-manager surface the pipeline uses: load() before
    detection (cold-worker requirement) + lock(). Counts loads so tests
    can assert no redundant work on resume."""

    def __init__(self):
        self.loads = 0
        self.model = object()
        self._lock = threading.RLock()

    def load(self):
        self.loads += 1
        return self.model

    def load_for_language(self, language=None):
        return self.model

    def lock(self):
        return self._lock


class FakeServicer:
    """Mimics the servicer surface the pipeline touches: detect_language,
    Transcribe (writes a real srt), skip_checker, config, model_manager."""

    def __init__(self, tmp_path, native_lang="zh", skip_native=False, config=None):
        self.skip_native = skip_native  # M2: skip-checker -> success+empty path
        if config is None:
            config = WorkerSettings(
                whisper=WhisperConfig(model_name="medium"),
                subtitle=SubtitleConfig(
                    show_subgen_in_filename=True, show_model_in_filename=True
                ),
                skip=SkipConfig(skip_if_target_subtitles_exist=True),
            )
        self.config = config
        self.tmp_path = str(tmp_path)
        self.native_lang = native_lang
        self.transcribe_calls = []
        self.model_manager = FakeModelManager()
        self.engine = Mock()
        self.engine.detect_language = Mock(
            return_value=Mock(language_code=self.native_lang)
        )
        self.skip_checker = MagicMock()
        self.skip_checker.check.return_value = Mock(
            should_skip=False, reason=None, details=""
        )

    def _write_srt(self, media_path, lang):
        base = os.path.splitext(media_path)[0]
        path = f"{base}.{lang}.srt"
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                "1\n00:00:00,000 --> 00:00:02,000\nXavier entered the room.\n\n"
                "2\n00:00:02,500 --> 00:00:04,000\nHe sat down.\n"
            )
        return path

    def Transcribe(self, request, context):
        self.transcribe_calls.append(request)
        file_path = request.file_path
        langs = list(request.target_languages) or [self.native_lang]
        if self.skip_native:
            return Mock(
                success=True, subtitle_path="", detected_language=langs[0],
                error_message="", segment_count=0, duration_seconds=0.0,
                transcription_time_ms=0, peak_memory_mb=0, segments=[],
            )
        path = self._write_srt(file_path, langs[0])
        return Mock(
            success=True, subtitle_path=path, detected_language=langs[0],
            error_message="", segment_count=2, duration_seconds=4.0,
            transcription_time_ms=4000, peak_memory_mb=1, segments=[],
        )


@pytest.fixture
def env(tmp_path):
    media = tmp_path / "movie.mkv"
    media.write_bytes(b"\x00" * 16)
    servicer = FakeServicer(tmp_path)
    pipeline = SubtitlePipeline(servicer)
    return pipeline, servicer, str(media), tmp_path


class TestNativeStage:
    def test_native_generated_when_missing(self, env):
        pipeline, servicer, media, tmp = env
        result = pipeline.run(media, ["zh", "eng"])
        assert result["success"] is True
        assert result["outcomes"]["zh"] == "generated"
        # call 1 = native (zh); call 2 = eng via the whisper-translate fallback
        # (no translation provider configured in this test)
        assert len(servicer.transcribe_calls) == 2
        assert list(servicer.transcribe_calls[0].target_languages) == ["zh"]
        assert list(servicer.transcribe_calls[1].target_languages) == ["eng"]

    def test_native_reused_when_exists(self, env):
        pipeline, servicer, media, tmp = env
        # pre-create the native subtitle
        base = os.path.splitext(media)[0]
        (tmp / "movie.zh.srt").write_text(
            "1\n00:00:00,000 --> 00:00:02,000\n澤維爾進入房間\n"
        )
        result = pipeline.run(media, ["zh", "eng"])
        assert result["outcomes"]["zh"] == "exists"
        # only the eng whisper-translate fallback ran (no provider configured)
        assert len(servicer.transcribe_calls) == 1
        assert list(servicer.transcribe_calls[0].target_languages) == ["eng"]

    def test_detection_failure_fails_task(self, env):
        pipeline, servicer, media, tmp = env
        servicer.engine.detect_language.side_effect = RuntimeError("probe boom")
        result = pipeline.run(media, ["eng"])
        assert result["success"] is False
        assert "detection failed" in result["error"]


class TestTranslationStage:
    def _provider_mock(self, translations):
        provider = MagicMock()
        provider.chat.side_effect = [
            json.dumps({"terms": [{"source": "Xavier", "translations": {"eng": "Xavier"}}]}),
            json.dumps(translations, ensure_ascii=False),
        ]
        return provider

    def test_target_translated_with_glossary(self, env):
        pipeline, servicer, media, tmp = env
        pipeline.provider = self._provider_mock(["Xavier entered the room.", "He sat down."])
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [
            {"start": 0.0, "end": 2.0, "text": "Xavier entered the room."},
            {"start": 2.5, "end": 4.0, "text": "He sat down."},
        ]
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={"Xavier": {"eng": "Xavier"}})
        result = pipeline.run(media, ["zh", "eng"])
        assert result["success"] is True
        assert "generated" in result["outcomes"]["eng"]
        # translated srt written next to the media
        written = [p for p in os.listdir(tmp) if p.endswith(".eng.srt")]
        assert written, "translated subtitle not written"
        with open(os.path.join(tmp, written[0])) as f:
            content = f.read()
        assert "Xavier entered the room." in content
        assert "-->" in content
        # glossary persisted
        assert os.path.exists(os.path.join(tmp, "movie.glossary.yml"))

    def test_existing_target_not_regenerated(self, env):
        pipeline, servicer, media, tmp = env
        base = os.path.splitext(media)[0]
        (tmp / "movie.zh.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n已有的字幕\n")
        (tmp / "movie.eng.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nExisting\n")
        result = pipeline.run(media, ["zh", "eng"])
        assert result["success"] is True
        assert servicer.transcribe_calls == []  # nothing to do at all
        assert len(os.listdir(tmp)) == 3  # media + 2 subs, nothing new

    def test_provider_failure_isolates_target(self, env):
        pipeline, servicer, media, tmp = env
        pipeline.provider = MagicMock()
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.side_effect = [
            [{"start": 0.0, "end": 2.0, "text": "ok"}],  # eng succeeds
            RuntimeError("llm hung"),  # zh... wait zh is native; second target fails
        ]
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})
        # targets: zh native + eng + ko (ko will fail on second call)
        result = pipeline.run(media, ["zh", "eng", "ko"])
        assert result["success"] is False  # one target failed
        assert "ko" in result["outcomes"] and result["outcomes"]["ko"].startswith("failed")
        assert "generated" in result["outcomes"]["eng"]  # sibling unaffected
        # eng file exists -> a retry would skip it
        assert any(p.endswith(".eng.srt") for p in os.listdir(tmp))

    def test_idempotent_resume(self, env):
        """First run completes eng; second run (retry) skips both done languages."""
        pipeline, servicer, media, tmp = env
        pipeline.provider = MagicMock()
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [
            {"start": 0.0, "end": 2.0, "text": "Xavier entered the room."}
        ]
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={"Xavier": {"eng": "Xavier"}})
        r1 = pipeline.run(media, ["zh", "eng"])
        assert r1["success"] is True
        calls_after_first = len(servicer.transcribe_calls)
        r2 = pipeline.run(media, ["zh", "eng"])
        assert r2["success"] is True
        assert len(servicer.transcribe_calls) == calls_after_first  # no rework
        assert r2["outcomes"]["eng"] == "exists"


class TestNoProviderFallback:
    def test_eng_whisper_fallback_noneng_skipped(self, env):
        pipeline, servicer, media, tmp = env
        pipeline.provider = None
        result = pipeline.run(media, ["zh", "eng", "ko"])
        assert result["success"] is True
        assert "whisper translate" in result["outcomes"]["eng"]
        assert "no translation provider" in result["outcomes"]["ko"]


class TestSkipCheckerInteraction:
    """M2: the skip checker returns success=True with an EMPTY subtitle_path
    when the native language is skipped (SKIPIFEXTERNALSUB etc.). The
    pipeline must fail loudly instead of parse_srt("")-retry-looping."""

    def test_skip_checker_skip_fails_loudly(self, tmp_path):
        media = tmp_path / "movie.mkv"
        media.write_bytes(b"\x00" * 16)
        servicer = FakeServicer(tmp_path, skip_native=True)
        pipeline = SubtitlePipeline(servicer)

        result = pipeline.run(str(media), ["zh", "eng"])

        assert result["success"] is False
        assert "skip-checker" in result["error"]
        assert "eng" not in result.get("outcomes", {})  # no translation attempted


@pytest.fixture
def hardsub_env(tmp_path):
    media = tmp_path / "anime.mkv"
    media.write_bytes(b"\x00" * 16)
    cfg = WorkerSettings(
        whisper=WhisperConfig(model_name="medium"),
        skip=SkipConfig(preferred_audio_languages="eng,jpn,zh-tw"),
        subtitle=SubtitleConfig(),
        dispatcher=DispatcherConfig(),
    )
    cfg.hardsub.enabled = True
    servicer = FakeServicer(tmp_path, native_lang="en", config=cfg)
    pipeline = SubtitlePipeline(servicer)
    return pipeline, servicer, str(media), tmp_path


class TestHardsubNativeStage:
    """Burned-in subtitles: OCR extraction replaces audio transcription as
    the native source, so the dub is never transcribed and translation
    proceeds from the burned text."""

    @staticmethod
    def _stub_extract(monkeypatch, segments, detection=True):
        import dispatcher.pipeline as pl

        calls = []
        import subtitles.hardsub as hs

        monkeypatch.setattr(hs, "has_burned_subtitles", lambda path, **k: detection)

        def fake_extract(media_path, **kwargs):
            calls.append(media_path)
            return list(segments)

        monkeypatch.setattr(pl, "extract_hardsub_subtitles", fake_extract)
        return calls

    @staticmethod
    def _stub_translation(pipeline, translated):
        pipeline.provider = MagicMock()
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = list(translated)

    def test_ocr_text_becomes_native_and_translates(self, hardsub_env, monkeypatch):
        from subtitles.srt_reader import Segment

        pipeline, servicer, media, tmp = hardsub_env
        segs = [
            Segment(start=0.0, end=2.0, text="你好世界"),
            Segment(start=2.0, end=4.0, text="再見"),
        ]
        TestHardsubNativeStage._stub_extract(monkeypatch, segs)
        self._stub_translation(pipeline, [{"start": 0.0, "end": 2.0, "text": "hello world"}])

        result = pipeline.run(media, ["zh", "eng"])

        assert result["success"] is True
        assert result["outcomes"]["zh"].startswith("generated (hardsub OCR)")
        # translation source = the OCR'd segments, not any transcription
        assert [s["text"] for s in pipeline.translator.translate_segments.call_args[0][0]] == [
            "你好世界", "再見"
        ]
        # native srt written with the TEXT language, discoverable
        from subtitles.srt_reader import find_subtitle_for_language

        assert find_subtitle_for_language(media, "zh")
        assert servicer.transcribe_calls == []  # the dub was never transcribed

    def test_ocr_language_wins_over_dub_language(self, hardsub_env, monkeypatch):
        """Audio detects the dub ('en') but the burned text is zh — the
        native source must be the burned text's language."""
        from subtitles.srt_reader import Segment

        pipeline, servicer, media, tmp = hardsub_env
        TestHardsubNativeStage._stub_extract(monkeypatch, [Segment(start=0.0, end=2.0, text="你好世界")])
        self._stub_translation(pipeline, [{"start": 0.0, "end": 2.0, "text": "hello"}])
        result = pipeline.run(media, ["zh", "eng"])
        assert result["success"] is True
        assert "zh" in result["outcomes"] and "generated (hardsub OCR)" in result["outcomes"]["zh"]
        assert servicer.transcribe_calls == []

    def test_no_ocr_text_falls_through_to_transcription(self, hardsub_env, monkeypatch):
        pipeline, servicer, media, tmp = hardsub_env
        TestHardsubNativeStage._stub_extract(monkeypatch, [])
        result = pipeline.run(media, ["en"])
        assert result["success"] is True
        assert len(servicer.transcribe_calls) == 1  # transcription path

    def test_ocr_unavailable_falls_through_to_transcription(self, hardsub_env, monkeypatch):
        import dispatcher.pipeline as pl

        pipeline, servicer, media, tmp = hardsub_env

        def raise_unavailable(media_path, **kwargs):
            raise pl.HardsubUnavailable("rapidocr missing")

        monkeypatch.setattr(pl, "extract_hardsub_subtitles", raise_unavailable)
        result = pipeline.run(media, ["en"])
        assert result["success"] is True
        assert len(servicer.transcribe_calls) == 1

    def test_detection_failure_recovered_by_ocr(self, hardsub_env, monkeypatch):
        """Audio detection fails; the burned text still provides the
        native language and the pipeline completes."""
        from subtitles.srt_reader import Segment

        pipeline, servicer, media, tmp = hardsub_env
        servicer.engine.detect_language = Mock(side_effect=RuntimeError("boom"))
        TestHardsubNativeStage._stub_extract(monkeypatch, [Segment(start=0.0, end=2.0, text="你好世界")])
        self._stub_translation(pipeline, [{"start": 0.0, "end": 2.0, "text": "hello"}])
        result = pipeline.run(media, ["zh", "eng"])
        assert result["success"] is True
        assert "zh" in result["outcomes"]

    def test_disabled_leaves_behavior_unchanged(self, tmp_path):
        media = tmp_path / "movie.mkv"
        media.write_bytes(b"\x00" * 16)
        cfg = WorkerSettings(
            whisper=WhisperConfig(model_name="medium"),
            skip=SkipConfig(),
            subtitle=SubtitleConfig(),
            dispatcher=DispatcherConfig(),
        )
        cfg.hardsub.enabled = False
        servicer = FakeServicer(tmp_path, native_lang="en", config=cfg)
        pipeline = SubtitlePipeline(servicer)
        result = pipeline.run(str(media), ["en"])
        assert result["success"] is True
        assert len(servicer.transcribe_calls) == 1


class TestHardsubRestartAndFallback:
    """Review findings: restarts/retries must reuse the OCR'd native file
    (the scan is minutes-long), the audio language's TRANSLATION file must
    never be mistaken for the native, and unexpected OCR failures degrade
    to transcription instead of failing the task."""

    def _env(self, tmp_path):
        media = tmp_path / "anime.mkv"
        media.write_bytes(b"\x00" * 16)
        cfg = WorkerSettings(
            whisper=WhisperConfig(model_name="medium"),
            skip=SkipConfig(),
            subtitle=SubtitleConfig(),
            dispatcher=DispatcherConfig(),
        )
        cfg.hardsub.enabled = True
        servicer = FakeServicer(tmp_path, native_lang="en", config=cfg)
        pipeline = SubtitlePipeline(servicer)
        return pipeline, servicer, str(media), tmp_path

    def test_restart_reuses_hardsub_native_without_reocr(self, tmp_path, monkeypatch):
        from subtitles.srt_reader import Segment

        pipeline, servicer, media, tmp = self._env(tmp_path)

        calls = TestHardsubNativeStage._stub_extract(
            monkeypatch, [Segment(start=0.0, end=2.0, text="你好世界")]
        )

        pipeline.provider = MagicMock()
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [
            {"start": 0.0, "end": 2.0, "text": "hi"}
        ]

        r1 = pipeline.run(media, ["zh", "eng"])
        assert r1["success"] is True
        assert len(calls) == 1

        # restart: the hardsub SRT exists — no re-OCR, translation resumes
        r2 = pipeline.run(media, ["zh", "eng"])
        assert r2["success"] is True
        assert len(calls) == 1, "run 2 must not re-OCR"
        assert r2["outcomes"]["zh"] == "exists (hardsub)"
        assert "exists" in r2["outcomes"]["eng"]

    def test_translation_file_never_taken_as_native(self, tmp_path, monkeypatch):
        """Variant bug: run 1 wrote a hardsub zh native + eng translation;
        run 2 (audio detects en) must still treat zh as the source, not the
        eng translation file."""
        import dispatcher.pipeline as pl
        from subtitles.srt_reader import Segment

        pipeline, servicer, media, tmp = self._env(tmp_path)
        calls = TestHardsubNativeStage._stub_extract(
            monkeypatch, [Segment(start=0.0, end=2.0, text="你好世界")]
        )
        pipeline.provider = MagicMock()
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [
            {"start": 0.0, "end": 2.0, "text": "x"}
        ]

        r1 = pipeline.run(media, ["zh", "eng"])
        assert r1["success"] is True
        r2 = pipeline.run(media, ["zh", "ko"])
        assert r2["success"] is True
        # the translation source must be the zh OCR text, not eng output
        langs = [c.args[1] for c in pipeline.translator.translate_segments.call_args_list]
        assert langs == ["eng", "ko"], langs
        assert "en" not in r2["outcomes"], "audio dub must not be treated as native"

    def test_unexpected_ocr_error_falls_through_to_transcription(self, tmp_path, monkeypatch):
        import dispatcher.pipeline as pl
        import subtitles.hardsub as hs

        pipeline, servicer, media, tmp = self._env(tmp_path)

        monkeypatch.setattr(hs, "has_burned_subtitles", lambda path, **kw: True)

        def boom(path, **kw):
            raise RuntimeError("cv2 error: corrupt frame")

        monkeypatch.setattr(pl, "extract_hardsub_subtitles", boom)
        result = pipeline.run(media, ["en"])
        assert result["success"] is True
        assert len(servicer.transcribe_calls) == 1, "must degrade to transcription"


    def test_clean_video_skips_ocr(self, hardsub_env, monkeypatch):
        """Sparse det-only pre-pass: clean videos (no burned text detected)
        skip the minutes-long OCR pass and go straight to transcription."""
        pipeline, servicer, media, tmp = hardsub_env
        calls = TestHardsubNativeStage._stub_extract(monkeypatch, [], detection=False)
        result = pipeline.run(media, ["en"])
        assert result["success"] is True
        assert len(servicer.transcribe_calls) == 1  # transcription, not OCR
        assert calls == [], "the gate must prevent extraction entirely"


class TestDetectionFallback:
    """Whisper mislabels music-heavy intros (production: Dark Winds, an
    English show, detected 'nn' at 0.94 on the 30s sample). Policy: when
    the first probe's language is NOT a preferred audio language, always
    re-probe from a mid-file offset — a preferred match wins."""

    def test_nonpreferred_first_probe_reprobed_preferred_wins(self, hardsub_env, monkeypatch):
        pipeline, servicer, media, tmp = hardsub_env
        results = [
            Mock(language_code="nn", confidence=0.94),   # intro: mislabel, high conf
            Mock(language_code="en", confidence=0.85),   # mid-file: truth
        ]
        offsets = []
        servicer.engine.detect_language = Mock(
            side_effect=lambda path, length, offset: offsets.append(offset) or results[len(offsets) - 1]
        )
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [{"start": 0.0, "end": 1.0, "text": "hi"}]
        pipeline.provider = MagicMock()
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})

        result = pipeline.run(media, ["en"])

        assert result["success"] is True
        assert result["detected_language"] == "en"
        assert offsets == [0, 600], "second probe must come from a mid-file offset"

    def test_preferred_first_probe_no_reprobe(self, hardsub_env):
        pipeline, servicer, media, tmp = hardsub_env
        servicer.engine.detect_language = Mock(return_value=Mock(language_code="en", confidence=0.95))
        result = pipeline.run(media, ["en"])
        assert result["success"] is True
        assert servicer.engine.detect_language.call_count == 1

    def test_legitimate_nonpreferred_kept_when_reprobe_agrees(self, hardsub_env):
        """A genuinely Norwegian show: re-probe also says nn — keep it."""
        pipeline, servicer, media, tmp = hardsub_env
        servicer.engine.detect_language = Mock(
            side_effect=[Mock(language_code="nn", confidence=0.94), Mock(language_code="nn", confidence=0.91)]
        )
        result = pipeline.run(media, ["nn", "en"])
        assert result["success"] is True
        assert result["detected_language"] == "nn"
        assert servicer.engine.detect_language.call_count == 2

    def test_second_probe_failure_keeps_first(self, hardsub_env):
        pipeline, servicer, media, tmp = hardsub_env
        servicer.engine.detect_language = Mock(
            side_effect=[Mock(language_code="nn", confidence=0.94), RuntimeError("offset beyond EOF")]
        )
        result = pipeline.run(media, ["nn", "en"])
        assert result["success"] is True
        assert result["detected_language"] == "nn"
