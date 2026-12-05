"""Unit tests for the hardsub (burned-in subtitle) module.

Pure-logic coverage: frame-sample -> segment assembly, watermark
filtering, text-language detection, band cropping. The real OCR path is
covered by the integration suite (synthetic frames -> mkv -> pipeline).
"""

import pytest

from unittest.mock import patch

from subtitles.hardsub import (
    assemble_segments,
    crop_band,
    detect_text_language,
    filter_watermarks,
    has_burned_subtitles,
    normalize_text,
)


class TestNormalizeText:
    def test_collapses_whitespace_and_case(self):
        assert normalize_text("  Hello   World  ") == "hello world"

    def test_strips_surrounding_punctuation(self):
        assert normalize_text('"What?!..",') == "what"

    def test_keeps_inner_punctuation(self):
        assert normalize_text("wait- what?") == "wait- what"

    def test_cjk_untouched_by_casefold(self):
        assert normalize_text("你好，世界。") == "你好，世界"


class TestAssembleSegments:
    def test_consecutive_identical_frames_merge(self):
        samples = [
            (0.0, "Hello world"),
            (0.5, "hello  world!"),   # same after normalization
            (1.0, "HELLO WORLD"),
            (1.5, None),              # band empty -> cue ends
            (2.0, "Next line"),
        ]
        segs = assemble_segments(samples, sample_interval=0.5)
        assert len(segs) == 2
        assert segs[0].text == "Hello world"  # first spelling wins
        assert segs[0].start == pytest.approx(0.0)
        assert segs[0].end == pytest.approx(1.5)  # last seen (1.0) + interval
        assert segs[1].text == "Next line"
        assert segs[1].start == pytest.approx(2.0)
        assert segs[1].end == pytest.approx(2.5)

    def test_gap_of_missing_text_splits_cues(self):
        samples = [(0.0, "a"), (0.5, "a"), (1.0, None), (1.5, "a")]
        segs = assemble_segments(samples, sample_interval=0.5)
        assert len(segs) == 2

    def test_changed_text_starts_new_cue(self):
        samples = [(0.0, "first"), (0.5, "second"), (1.0, "second"), (1.5, None)]
        segs = assemble_segments(samples, sample_interval=0.5)
        assert [s.text for s in segs] == ["first", "second"]

    def test_min_text_length_filters_noise(self):
        samples = [(0.0, "a"), (0.5, "a"), (1.0, "a real line"), (1.5, None)]
        segs = assemble_segments(samples, sample_interval=0.5, min_text_length=4)
        assert [s.text for s in segs] == ["a real line"]

    def test_never_returns_zero_duration(self):
        samples = [(5.0, "once"), (5.001, None)]
        segs = assemble_segments(samples, sample_interval=0.5)
        assert segs[0].end > segs[0].start

    def test_empty_samples(self):
        assert assemble_segments([], sample_interval=0.5) == []


class TestWatermarkFilter:
    def test_persistent_text_dropped_as_watermark(self):
        segs = assemble_segments(
            [(float(i) * 0.5, "CHANNEL 5 NEWS") for i in range(20)], 0.5
        )
        # present for the whole video -> watermark
        filtered = filter_watermarks(segs, video_duration=10.0, watermark_ratio=0.9)
        assert filtered == []

    def test_normal_dialogue_survives(self):
        segs = assemble_segments(
            [(0.0, "hello"), (0.5, "hello"), (1.0, None),
             (30.0, "world"), (30.5, "world"), (31.0, None)],
            0.5,
        )
        filtered = filter_watermarks(segs, video_duration=60.0, watermark_ratio=0.9)
        assert len(filtered) == 2

    def test_end_overshoot_clamped_not_watermark(self):
        """The last cue's end (last_seen + interval) may exceed the video
        duration by one sample interval. Raw coverage would be 2.0; the
        clamp to 1.0 keeps a full-video-length cue out of the watermark
        bucket when the ratio is set above 1."""
        segs = assemble_segments(
            [(0.0, "final line"), (0.5, "final line")], 0.5
        )
        # video measured as 0.5s; cue end = 1.0 -> raw coverage 2.0, clamped 1.0
        kept = filter_watermarks(segs, video_duration=0.5, watermark_ratio=1.5)
        assert len(kept) == 1, "clamped coverage 1.0 < ratio 1.5"
        # and it IS still a watermark at stricter ratios
        assert filter_watermarks(segs, video_duration=0.5, watermark_ratio=0.9) == []

    def test_short_video_watermark_not_filtered(self):
        # a 2s clip with one cue covering it: nothing to distinguish from
        # dialogue in a tiny video — ratio applies to coverage, and the
        # cue IS the whole video; caller's threshold decides.
        segs = assemble_segments([(0.0, "title"), (0.5, "title"), (1.0, None)], 0.5)
        filtered = filter_watermarks(segs, video_duration=2.0, watermark_ratio=0.95)
        assert len(filtered) == 1


class TestDetectTextLanguage:
    def test_han_is_zh(self):
        assert detect_text_language("你好世界，今天天气不错") == "zh"

    def test_kana_is_ja(self):
        assert detect_text_language("こんにちは、世界です") == "ja"

    def test_kana_without_han_still_ja(self):
        assert detect_text_language("ありがとう") == "ja"

    def test_hangul_is_ko(self):
        assert detect_text_language("안녕하세요, 세계입니다") == "ko"

    def test_cyrillic_is_ru(self):
        assert detect_text_language("Привет, мир") == "ru"

    def test_latin_is_en(self):
        assert detect_text_language("Hello world, how are you?") == "en"

    def test_han_beats_latin_minority(self):
        # subtitle with a few latin words inside Chinese text
        assert detect_text_language("你好 world 世界") == "zh"

    def test_japanese_wins_over_chinese_when_kana_present(self):
        # kanji + kana mix is Japanese, not Chinese
        assert detect_text_language("吾輩は猫である。名前はまだ無い。") == "ja"

    def test_empty_defaults_en(self):
        assert detect_text_language("") == "en"
        assert detect_text_language("123 456") == "en"


class TestCropBand:
    def test_returns_bottom_band_with_margins(self):
        box = crop_band(1920, 1080, band_start=0.78, side_margin=0.05)
        x0, y0, x1, y1 = box
        assert y0 == int(1080 * 0.78)
        assert y1 == 1080
        assert x0 == int(1920 * 0.05)
        assert x1 == 1920 - int(1920 * 0.05)

    def test_band_start_zero_is_full_height(self):
        _, y0, _, y1 = crop_band(1000, 500, band_start=0.0, side_margin=0.0)
        assert (y0, y1) == (0, 500)


class TestOverlayBoxFilter:
    """Channel bugs/logos OCR high-confidence and would be prepended to
    every co-visible dialogue cue — the box-level temporal filter drops
    boxes that persist across nearly every sampled frame."""

    def test_persistent_box_dropped_dialogue_kept(self):
        from subtitles.hardsub import _drop_overlay_boxes

        box_samples = []
        for i in range(10):
            boxes = ["CHANNEL 5"]
            if 2 <= i < 5:
                boxes.append("hello there")
            box_samples.append((float(i), boxes))
        filtered = _drop_overlay_boxes(box_samples, watermark_ratio=0.9)
        for ts, boxes in filtered:
            assert "CHANNEL 5" not in boxes
        # dialogue survived
        assert any("hello there" in b for _, b in filtered)

    def test_normal_dialogue_untouched(self):
        from subtitles.hardsub import _drop_overlay_boxes

        box_samples = [
            (0.0, ["line one"]),
            (0.5, ["line one"]),
            (1.0, []),
            (1.5, ["line two"]),
            (2.0, ["line two"]),
        ]
        assert _drop_overlay_boxes(box_samples, watermark_ratio=0.9) == box_samples


class TestNoiseCues:
    def test_numeric_only_cue_dropped(self):
        samples = [(0.0, "0008"), (0.5, "0008"), (1.0, None)]
        assert assemble_segments(samples, 0.5, min_text_length=2) == []

    def test_mixed_numeric_alpha_kept(self):
        samples = [(0.0, "episode 5 begins"), (0.5, "episode 5 begins"), (1.0, None)]
        segs = assemble_segments(samples, 0.5, min_text_length=2)
        assert len(segs) == 1


class TestDetectionPrePass:
    """Sparse det-only probe: clean videos skip the minutes-long OCR pass."""

    class _DetEngine:
        def __init__(self, boxes_every_n=1):
            self._n = boxes_every_n
            self.calls = 0

        def text_det(self, band):
            self.calls += 1
            if self._n and self.calls % self._n == 0:
                return ([[0, 0], [10, 0], [10, 10], [0, 10]], 0.0)
            return ([], 0.0)

    class _FullEngine:
        """Engines without a standalone det stage (defensive fallback)."""

        def __init__(self, hits=True):
            self.hits = hits

        def __call__(self, band):
            if self.hits:
                return (([[[0, 0], [10, 0], [10, 10], [0, 10]], "x", 0.9],), None)
            return (None, None)

    def test_text_everywhere_is_hardsubbed(self, tmp_path):
        # synthetic "video" file: probe loop needs only an openable path;
        # cv2 opens real videos, so drive the logic via a stubbed capture
        with _stub_capture(tmp_path, frames=6):
            engine = self._DetEngine(boxes_every_n=1)
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, ocr=engine) is True

    def test_never_text_skips_extraction(self, tmp_path):
        with _stub_capture(tmp_path, frames=6):
            engine = self._DetEngine(boxes_every_n=0)  # never boxes
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, ocr=engine) is False

    def test_ratio_threshold(self, tmp_path):
        with _stub_capture(tmp_path, frames=32) as _:  # fps 8, interval 1s -> 4 probes
            engine = self._DetEngine(boxes_every_n=2)  # hits every 2nd probe = 50%
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, detect_min_ratio=0.1, ocr=engine) is True
        with _stub_capture(tmp_path, frames=32):
            engine = self._DetEngine(boxes_every_n=2)
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, detect_min_ratio=0.9, ocr=engine) is False

    def test_fallback_engine_without_det_stage(self, tmp_path):
        with _stub_capture(tmp_path, frames=2):
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, ocr=self._FullEngine(hits=True)) is True
        with _stub_capture(tmp_path, frames=2):
            assert has_burned_subtitles(str(tmp_path / "v.mkv"), detect_interval_s=1.0, ocr=self._FullEngine(hits=False)) is False


import contextlib


@contextlib.contextmanager
def _stub_capture(tmp_path, frames=6):
    """Patch cv2 so has_burned_subtitles sees a synthetic capture."""
    import numpy as np

    (tmp_path / "v.mkv").write_bytes(b"fake")

    class _FakeCapture:
        def __init__(self, path):
            self.i = 0
            self.frame = np.zeros((72, 576, 3), dtype=np.uint8)

        def isOpened(self):
            return True

        def get(self, attr):
            return {1: 8.0, 3: 576.0, 4: 72.0, 7: frames}.get(attr, 0.0)  # FPS/W/H/COUNT

        def read(self):
            if self.i >= frames:
                return False, None
            self.i += 1
            return True, self.frame

        def release(self):
            pass

    import sys
    import types

    shim = types.ModuleType("cv2")
    shim.CAP_PROP_FPS = 1
    shim.CAP_PROP_FRAME_WIDTH = 3
    shim.CAP_PROP_FRAME_HEIGHT = 4
    shim.CAP_PROP_FRAME_COUNT = 7
    shim.VideoCapture = lambda path: _FakeCapture(path)

    import subtitles.hardsub as hs

    had_module = "cv2" in sys.modules
    original = sys.modules.get("cv2")
    sys.modules["cv2"] = shim
    try:
        yield
    finally:
        if had_module:
            sys.modules["cv2"] = original
        else:
            sys.modules.pop("cv2", None)
