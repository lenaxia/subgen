"""Real-OCR E2E for the hardsub (burned-in subtitle) path.

Synthetic videos are rendered frame-by-frame with PIL (subtitle text drawn
into the bottom band) and muxed to mkv via the rawvideo demuxer — no
font-dependent ffmpeg drawtext. The full extraction runs the REAL RapidOCR
engine; the pipeline test then feeds the recovered native subtitle through
glossary/translation with stubbed LLM calls.

Skipped when rapidocr is not installed (lean venv), ffmpeg is missing, or
SUBGEN_MOCKED_ML is set.
"""

import os
import shutil
import subprocess
import time
from unittest.mock import MagicMock, Mock

import pytest

from config.settings import (
    DispatcherConfig,
    SkipConfig,
    SubtitleConfig,
    WhisperConfig,
    WorkerSettings,
)
from subtitles.hardsub import (
    HardsubUnavailable,
    detect_text_language,
    extract_hardsub_subtitles,
)
from subtitles.srt_reader import find_subtitle_for_language
from translation.glossary import Glossary

try:
    import rapidocr_onnxruntime  # noqa: F401

    HAS_RAPIDOCR = True
except ImportError:
    HAS_RAPIDOCR = False

FONT_PATH = os.environ.get(
    "HARDSUB_TEST_FONT", "/tmp/opencode/NotoSansSC.ttf"
)
WIDTH, HEIGHT, FPS = 640, 360, 8

pytestmark = [
    pytest.mark.skipif(not HAS_RAPIDOCR, reason="rapidocr-onnxruntime not installed"),
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None, reason="ffmpeg not available"
    ),
    pytest.mark.skipif(
        bool(os.environ.get("SUBGEN_MOCKED_ML")),
        reason="ML modules stubbed in this venv; real-OCR E2E needs a full install",
    ),
]


_FONT = None


def _load_font():
    """Load (once) and return the test font; skip the module cleanly if
    the CJK-capable font is not present."""
    global _FONT
    if _FONT is None:
        from PIL import ImageFont

        if not os.path.exists(FONT_PATH):
            pytest.skip(f"CJK-capable test font not present: {FONT_PATH}")
        _FONT = ImageFont.truetype(FONT_PATH, 28)
        try:
            # variable font defaults to Thin — subtitle-legible weight
            _FONT.set_variation_by_name("Bold")
        except Exception:
            pass
    return _FONT


def _render_frames(cues, duration_s):
    """PIL frames with the active cue's text drawn in the subtitle band."""
    from PIL import Image, ImageDraw

    font = _load_font()

    for t in range(int(duration_s * FPS)):
        img = Image.new("RGB", (WIDTH, HEIGHT), (16, 16, 16))
        draw = ImageDraw.Draw(img)
        draw.text((WIDTH // 4, HEIGHT // 3), f"scene {t // FPS}", fill=(200, 200, 200))
        text = None
        for cue_text, start, end in cues:
            if start <= t / FPS < end:
                text = cue_text
                break
        if text:
            draw.text((60, int(HEIGHT * 0.85)), text, fill=(255, 255, 255), font=font)
        yield img.tobytes()


def make_video(path, cues, duration_s=4.0):
    """Render frames -> ffmpeg rawvideo -> mkv (mpeg4 codec, no audio)."""
    _load_font()  # validate before spawning ffmpeg (skip must not leak it)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-",
        "-c:v", "mpeg4", "-q:v", "2", str(path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for frame in _render_frames(cues, duration_s):
        proc.stdin.write(frame)
    proc.stdin.close()
    assert proc.wait(timeout=60) == 0


class TestHardsubExtraction:
    def test_english_cues_extracted_with_timing(self, tmp_path):
        # sandbox CI note: 2-core cgroup quota -> ~17s per OCR frame;
        # videos kept tiny deliberately (production hardware is unaffected)
        video = tmp_path / "show.mkv"
        make_video(
            video,
            [("Hello world", 0.0, 1.0), ("Second caption", 1.0, 2.0)],  # cue starts exactly at sample t=1.0
            duration_s=2.0,
        )
        segments = extract_hardsub_subtitles(str(video), sample_fps=1.0)
        assert len(segments) == 2
        assert segments[0].text.lower().startswith("hello")
        assert segments[0].end > segments[0].start
        assert detect_text_language(segments[0].text) == "en"

    def test_cjk_cues_extracted_and_detected_as_zh(self, tmp_path):
        video = tmp_path / "anime.mkv"
        make_video(video, [("你好世界", 0.0, 1.5)], duration_s=2.0)
        # watermark_ratio=1.5 (>clamped max): the cue intentionally spans
        # the whole (tiny) video — watermarks are unit-tested in test_hardsub
        segments = extract_hardsub_subtitles(str(video), sample_fps=1.0, watermark_ratio=1.5)
        assert len(segments) == 1
        assert "你好" in segments[0].text
        assert detect_text_language(segments[0].text) == "zh"

class TestHardsubPipelineE2E:
    def _pipeline(self, tmp_path):
        from dispatcher.pipeline import SubtitlePipeline
        from grpc_server.service import TranscriptionServicer

        cfg = WorkerSettings(
            whisper=WhisperConfig(model_name="tiny", model_path="./models", device="cpu", compute_type="int8"),
            skip=SkipConfig(),
            subtitle=SubtitleConfig(show_subgen_in_filename=True, show_model_in_filename=True),
            dispatcher=DispatcherConfig(),
        )
        cfg.hardsub.enabled = True
        servicer = TranscriptionServicer(cfg)
        calls = []
        original = servicer.engine.transcribe

        def counting(*a, **k):
            calls.append(1)
            return original(*a, **k)

        servicer.engine.transcribe = counting
        pipeline = SubtitlePipeline(servicer)
        # stub the LLM boundary (no endpoint in tests)
        pipeline.provider = MagicMock()
        pipeline.generator = MagicMock()
        pipeline.generator.generate.return_value = Glossary(terms={})
        pipeline.translator = MagicMock()
        pipeline.translator.translate_segments.return_value = [
            {"start": 0.0, "end": 1.0, "text": "translated"}
        ]
        return pipeline, servicer, calls

    def test_hardsub_video_translates_from_burned_text(self, tmp_path):
        """Full path: burned zh text -> OCR native SRT -> glossary -> eng
        translation. The audio-less video makes detection fail, proving the
        hardsub recovery; the dub is never transcribed (calls == [])."""
        pipeline, servicer, calls = self._pipeline(tmp_path)
        video = tmp_path / "anime.mkv"
        make_video(video, [("你好世界", 0.0, 1.5)], duration_s=2.0)

        result = pipeline.run(str(video), ["zh", "eng"])

        assert result["success"] is True
        assert "generated (hardsub OCR)" in result["outcomes"]["zh"]
        assert result["outcomes"]["eng"].startswith("generated")
        assert calls == [], "hardsub media must never be audio-transcribed"
        assert find_subtitle_for_language(str(video), "zh")
        assert find_subtitle_for_language(str(video), "eng")

