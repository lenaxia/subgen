"""Integration tests for the subtitle pipeline (native → glossary → translate).

Uses a fake servicer + mocked LLM endpoint: verifies orchestration, skip
semantics, per-target failure isolation, and idempotent resume. The
real-model E2E lives in tests/integration/.
"""

import json
import os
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


class FakeServicer:
    """Mimics the servicer surface the pipeline touches: detect_language,
    Transcribe (writes a real srt), skip_checker, config."""

    def __init__(self, tmp_path, native_lang="zh"):
        self.config = WorkerSettings(
            whisper=WhisperConfig(model_name="medium"),
            subtitle=SubtitleConfig(
                show_subgen_in_filename=True, show_model_in_filename=True
            ),
            skip=SkipConfig(skip_if_target_subtitles_exist=True),
        )
        self.tmp_path = str(tmp_path)
        self.native_lang = native_lang
        self.transcribe_calls = []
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
