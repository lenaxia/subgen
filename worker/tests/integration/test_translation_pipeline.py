"""Real-model E2E for the translation pipeline (native-first -> glossary ->
translate). Skipped like test_dispatcher_e2e when the tiny model or the
speech wav is unavailable.

The full dispatcher stack runs (queue -> runner -> SubtitlePipeline ->
real TranscriptionServicer -> cached tiny model). Translation itself is
stubbed at the provider/translator boundary — no LLM endpoint required;
that boundary is covered exhaustively in tests/unit/test_translation.py.
"""

import os
import shutil
import time
from unittest.mock import MagicMock, Mock

import pytest

from config.settings import DispatcherConfig, ModelLifecycleConfig, SkipConfig, WhisperConfig, WorkerSettings
from dispatcher.pathmap import PathMapper
from dispatcher.queue import Task, TaskQueue
from dispatcher.runner import Dispatcher
from dispatcher.webhooks import WebhookServer
from grpc_server.service import TranscriptionServicer
from subtitles.srt_reader import find_subtitle_for_language
from translation.glossary import Glossary

MODELS_DIR = os.environ.get("SUBGEN_TEST_MODELS", os.path.join(os.getcwd(), "models"))
TINY_MARKER = os.path.join(MODELS_DIR, "models--Systran--faster-whisper-tiny")
SPEECH_WAV = "/tmp/opencode/e2e_review/input_speech.wav"

pytestmark = [
    pytest.mark.skipif(
        not os.path.isdir(TINY_MARKER), reason="tiny model not cached locally"
    ),
    pytest.mark.skipif(
        not os.path.exists(SPEECH_WAV), reason="test speech wav not present"
    ),
    pytest.mark.skipif(
        bool(os.environ.get("SUBGEN_MOCKED_ML")),
        reason=f"ML modules stubbed in this venv ({os.environ.get('SUBGEN_MOCKED_ML')}); real-model E2E needs a full install",
    ),
]


def make_config(media_dir) -> WorkerSettings:
    d = DispatcherConfig(
        plex_enabled=False,
        jellyfin_enabled=False,
        scan_on_startup=False,
        monitor_enabled=False,
        metadata_refresh=False,
        queue_max_size=10,
    )
    return WorkerSettings(
        dispatcher=d,
        whisper=WhisperConfig(
            model_name="tiny",
            model_path=MODELS_DIR,
            device="cpu",
            compute_type="int8",
        ),
        model_lifecycle=ModelLifecycleConfig(cleanup_delay=1, unload_on_idle=False),
        skip=SkipConfig(target_languages="eng"),
    )


@pytest.fixture
def pipe(tmp_path):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    config = make_config(media_dir)
    servicer = TranscriptionServicer(config)
    q = TaskQueue(max_size=10)
    dispatcher = Dispatcher(config, servicer, q, max_attempts=2)

    # Count real transcriptions at the engine boundary (catches redundant
    # native re-transcription without depending on filename conventions).
    calls = []
    original_transcribe = servicer.engine.transcribe

    def counting_transcribe(*args, **kwargs):
        calls.append(1)
        return original_transcribe(*args, **kwargs)

    servicer.engine.transcribe = counting_transcribe

    dispatcher.start()
    yield config, q, dispatcher, media_dir, calls
    dispatcher.stop()


def wait_done(q: TaskQueue, expected_history: int, timeout: int = 180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        history = q.history()
        if len(history) >= expected_history and q.is_idle():
            return history
        time.sleep(0.5)
    raise AssertionError(f"queue did not settle: history={q.history()}")


class TestPipelineE2E:
    def test_native_first_then_idempotent_resume(self, pipe):
        """Run 1: real transcription of the native (eng) language. Run 2:
        everything exists — zero additional transcriptions."""
        config, q, dispatcher, media_dir, calls = pipe
        media = media_dir / "speech.mkv"
        shutil.copy(SPEECH_WAV, media)

        q.enqueue(Task(file_path=str(media), target_languages=["eng"]))
        history = wait_done(q, 1)
        assert history[-1]["status"] == "done"
        assert calls == [1], "run 1 must transcribe the native exactly once"

        native_sub = find_subtitle_for_language(str(media), "eng")
        assert native_sub, "native eng subtitle must exist after run 1"
        assert os.path.getsize(native_sub) > 0

        # Run 2 (fresh task, same media): idempotent — nothing redone.
        q.enqueue(Task(file_path=str(media), target_languages=["eng"]))
        history = wait_done(q, 2)
        assert history[-1]["status"] == "done"
        assert calls == [1], "resume must not re-transcribe an existing native"

    def test_provider_failure_isolates_target_never_retranscribes(self, pipe):
        """A translation provider failure on one target must not abort the
        sibling target, must not re-transcribe the native, and must
        exhaust attempts into an explicit failure."""
        config, q, dispatcher, media_dir, calls = pipe
        media = media_dir / "speech.mkv"
        shutil.copy(SPEECH_WAV, media)  # real container: detection must succeed

        # Seed the native eng subtitle (the servicer normalizes eng -> en):
        # the native stage must reuse it, never transcribe (calls stays
        # empty for the whole test).
        with open(media_dir / "speech.en.srt", "w") as f:
            f.write("1\n00:00:00,000 --> 00:00:02,000\nhello world\n")

        # Stub the LLM boundary: eng translates fine, ko always hangs.
        dispatcher.pipeline.provider = MagicMock()
        dispatcher.pipeline.generator = MagicMock()
        dispatcher.pipeline.generator.generate.return_value = Glossary(terms={})
        dispatcher.pipeline.translator = MagicMock()
        dispatcher.pipeline.translator.translate_segments.side_effect = [
            RuntimeError("llm hung"),                              # attempt 1: ko fails
            [{"start": 0.0, "end": 2.0, "text": "hallo welt"}],    # attempt 1: de ok
            RuntimeError("llm hung"),                              # attempt 2: ko fails
        ]

        q.enqueue(Task(file_path=str(media), target_languages=["en", "ko", "de"]))
        history = wait_done(q, 1)

        assert history[-1]["status"] == "failed", "ko failure must surface as task failure"
        assert calls == [], "provider failure must never re-transcribe the native"
        assert find_subtitle_for_language(str(media), "de"), "de sibling must survive"
        assert not find_subtitle_for_language(str(media), "ko"), "ko must not half-write"
