"""Burned-in (hardsub) subtitle detection and OCR extraction.

ASR cannot recover burned-in text (it reads audio — usually the dub), so
hardsubbed media needs OCR: sample frames, crop the subtitle band, OCR,
and assemble timed segments. The resulting SRT feeds the standard
pipeline (glossary -> translation) exactly like an ASR native subtitle.

Engine: RapidOCR (onnxruntime) — pip-installable, no paddle framework,
CPU inference, strong on CJK. The engine imports lazily inside get_ocr()
so deployments with HARDSUB_OCR=false never pay the import cost and
environments without the package degrade cleanly (HardsubUnavailable).
"""

import logging
import re
from typing import Callable, List, Optional, Tuple

from subtitles.srt_reader import Segment

logger = logging.getLogger(__name__)


class HardsubUnavailable(RuntimeError):
    """The OCR engine (or its dependencies) is not available."""


_OCR = None  # lazily-initialized engine singleton


def get_ocr():
    """Process-wide RapidOCR instance (model load is expensive)."""
    global _OCR
    if _OCR is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as e:
            raise HardsubUnavailable(f"rapidocr-onnxruntime not installed: {e}") from e
        _OCR = RapidOCR()
    return _OCR


# Characters that only add noise when comparing consecutive frames.
_PUNCT_RE = re.compile(r"[\"'“”‘’「」『』.,!?…~·、。！？：；()（）\[\]【】]+")
_WS_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Lowercase, drop decorative punctuation, collapse whitespace —
    enough to recognize "the same subtitle" across sampled frames."""
    t = _WS_RE.sub(" ", _PUNCT_RE.sub(" ", text.strip().lower()))
    return t.strip()


def assemble_segments(
    samples: List[Tuple[float, Optional[str]]],
    sample_interval: float,
    min_text_length: int = 1,
) -> List[Segment]:
    """Merge per-frame OCR samples into timed cues.

    samples: ascending (timestamp, text-or-None). Consecutive samples with
    equal normalized text extend the current cue; an empty sample ends it.
    The cue's spelling is the FIRST sample's (raw text). end = last seen
    timestamp + sample_interval.
    """
    segments: List[Segment] = []
    current_text: Optional[str] = None
    current_norm = ""
    start = 0.0
    last_ts = 0.0

    def flush() -> None:
        if current_text is None:
            return
        end = max(last_ts + sample_interval, start + 0.1)
        segments.append(Segment(start=start, end=end, text=current_text))

    for ts, text in samples:
        norm = normalize_text(text) if text else ""
        # numeric/symbol-only OCR noise (counters, artifacts) is not
        # subtitle text — treat it as an empty sample
        if len(norm.replace(" ", "")) < min_text_length or not any(
            c.isalpha() for c in norm
        ):
            flush()
            current_text = None
            current_norm = ""
            continue
        if current_text is not None and norm == current_norm:
            last_ts = ts  # same cue persists
            continue
        flush()
        current_text = text
        current_norm = norm
        start = ts
        last_ts = ts
    flush()
    return segments


def filter_watermarks(
    segments: List[Segment],
    video_duration: float,
    watermark_ratio: float = 0.9,
) -> List[Segment]:
    """Drop cues covering (nearly) the whole video: static channel marks
    and logos survive OCR just like dialogue, but dialogue never spans
    the entire runtime."""
    if video_duration <= 0 or not segments:
        return list(segments)
    kept = []
    for s in segments:
        # The final cue's end overshoots the measured duration by up to one
        # sample interval (end = last_seen + interval): clamp coverage so a
        # sampling artifact can't masquerade as a full-video watermark.
        coverage = min((s.end - s.start) / video_duration, 1.0)
        if coverage < watermark_ratio:
            kept.append(s)
    return kept


# Script ranges for text-language detection (OCR text carries no language
# tag; the script is a reliable proxy for zh/ja/ko/ru vs latin).
_HIRAGANA = range(0x3040, 0x30A0)
_KATAKANA = list(range(0x30A0, 0x3100)) + list(range(0xFF66, 0xFF9E))
_HANGUL = range(0xAC00, 0xD7B0)
_CYRILLIC = range(0x0400, 0x0500)
_HAN = list(range(0x4E00, 0xA000)) + list(range(0x3400, 0x4DC0))


def _script_counts(text: str) -> Tuple[int, int, int, int, int]:
    kana = han = hangul = cyrillic = latin = 0
    for ch in text:
        cp = ord(ch)
        if cp in _HIRAGANA or cp in _KATAKANA:
            kana += 1
        elif cp in _HAN:
            han += 1
        elif cp in _HANGUL:
            hangul += 1
        elif cp in _CYRILLIC:
            cyrillic += 1
        elif ch.isalpha():
            latin += 1
    return kana, han, hangul, cyrillic, latin


def detect_text_language(text: str) -> str:
    """Language for OCR'd subtitle text via script ranges. Kana beats Han
    (kanji+kana is Japanese); any Han beats a Latin minority (loanwords)."""
    kana, han, hangul, cyrillic, _latin = _script_counts(text)
    if kana > 0:
        return "ja"
    if hangul > 0:
        return "ko"
    if cyrillic > 0:
        return "ru"
    if han > 0:
        return "zh"
    return "en"


def crop_band(
    width: int, height: int, band_start: float = 0.78, side_margin: float = 0.05
) -> Tuple[int, int, int, int]:
    """The subtitle band: bottom (1 - band_start) of the frame, inset by
    side_margin on each side (letterboxing, player overlays)."""
    x0 = int(width * side_margin)
    x1 = width - x0
    y0 = int(height * band_start)
    return (x0, y0, x1, height)


def _ocr_band_boxes(engine, band, min_confidence: float, min_text_length: int) -> List[str]:
    """OCR box texts in one band image (possibly empty). Multi-line cues
    come back as one box per line; callers join them top-to-bottom."""
    result, _elapsed = engine(band)
    if not result:
        return []
    lines = []
    for box, text, confidence in result:
        if confidence < min_confidence:
            continue
        if len(normalize_text(text).replace(" ", "")) < min_text_length:
            continue
        top = min(point[1] for point in box)
        left = min(point[0] for point in box)
        lines.append((top, left, text))
    lines.sort()
    return [text for _, _, text in lines]


def _drop_overlay_boxes(
    box_samples: List[Tuple[float, List[str]]], watermark_ratio: float
) -> List[Tuple[float, List[str]]]:
    """Remove box texts that persist across (nearly) every sampled frame:
    channel bugs and logos OCR high-confidence and would otherwise be
    prepended to every co-visible dialogue cue and flow into the LLM
    prompts. A box counts as an overlay when it appears in at least
    watermark_ratio of ALL samples — unlike the whole-cue coverage filter,
    this catches overlays interleaved with dialogue."""
    total = len(box_samples)
    if total == 0 or watermark_ratio <= 0:
        return box_samples
    counts: dict = {}
    for _ts, boxes in box_samples:
        seen = set()
        for text in boxes:
            norm = normalize_text(text)
            if norm and norm not in seen:
                seen.add(norm)
                counts[norm] = counts.get(norm, 0) + 1
    overlays = {t for t, n in counts.items() if n / total >= watermark_ratio}
    if not overlays:
        return box_samples
    filtered = []
    for ts, boxes in box_samples:
        kept = [b for b in boxes if normalize_text(b) not in overlays]
        filtered.append((ts, kept))
    return filtered


def extract_hardsub_subtitles(
    video_path: str,
    sample_fps: float = 2.0,
    band_start: float = 0.78,
    side_margin: float = 0.05,
    min_confidence: float = 0.6,
    min_text_length: int = 2,
    watermark_ratio: float = 0.9,
    ocr=None,
    progress_callback: Optional[Callable[[int], None]] = None,
) -> List[Segment]:
    """Extract burned-in subtitles as timed segments.

    Samples the subtitle band at `sample_fps`, OCRs each band, assembles
    cues and filters watermarks. Raises HardsubUnavailable when the OCR
    engine is missing; ValueError when the video cannot be opened.

    progress_callback (optional) is called with the sampled-frame count as
    OCR progresses — a full-feature-film pass runs for a long time and
    callers use it to feed the liveness watchdog.
    """
    try:
        import cv2

        engine = ocr if ocr is not None else get_ocr()
    except ImportError as e:  # includes the cv2/libGL packaging case
        raise HardsubUnavailable(f"OCR engine unavailable: {e}") from e
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError(f"cannot open video: {video_path}")
    try:
        fps = capture.get(cv2.CAP_PROP_FPS) or 24.0
        frame_count = capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        duration = frame_count / fps if fps > 0 else 0.0
        step = max(1, int(round(fps / max(sample_fps, 0.01))))
        sample_interval = step / fps
        x0, y0, x1, y1 = crop_band(width, height, band_start, side_margin)

        box_samples: List[Tuple[float, List[str]]] = []
        index = 0
        sampled = 0
        while True:
            if not capture.grab():
                break
            if index % step == 0:
                ok, frame = capture.retrieve()
                if not ok:
                    break
                band = frame[y0:y1, x0:x1]
                boxes = _ocr_band_boxes(engine, band, min_confidence, min_text_length)
                box_samples.append((index / fps, boxes))
                sampled += 1
                if progress_callback is not None:
                    try:
                        progress_callback(sampled)
                    except Exception as e:  # a watchdog touch must never
                        logger.warning(  # kill the OCR pass
                            "Hardsub progress callback failed: %s", e
                        )
            index += 1
    finally:
        capture.release()

    box_samples = _drop_overlay_boxes(box_samples, watermark_ratio)
    samples = [
        (ts, " ".join(boxes) if boxes else None) for ts, boxes in box_samples
    ]
    segments = assemble_segments(samples, sample_interval, min_text_length)
    segments = filter_watermarks(segments, duration, watermark_ratio)
    logger.info(
        "Hardsub OCR: %d cues from %d samples (%s)", len(segments), len(samples), video_path
    )
    return segments


def has_burned_subtitles(
    video_path: str,
    detect_interval_s: float = 6.0,
    band_start: float = 0.78,
    side_margin: float = 0.05,
    detect_min_ratio: float = 0.1,
    ocr=None,
    progress_callback: Optional[Callable[[int], None]] = None,
) -> bool:
    """Sparse text-presence probe: sample every `detect_interval_s` and run
    the (cheap) detection model only — boxes in at least `detect_min_ratio`
    of probe frames mean burned subtitles are likely and the full
    extraction pass is worth its cost. Clean videos skip it entirely.

    Falls back to a full OCR call per probe frame when the engine does not
    expose its detection stage. progress_callback (optional) receives the
    probe-frame count as the pass advances — callers feed the liveness
    watchdog with it.
    """
    try:
        import cv2

        engine = ocr if ocr is not None else get_ocr()
    except ImportError as e:
        raise HardsubUnavailable(f"OCR engine unavailable: {e}") from e
    det = getattr(engine, "text_det", None)

    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError(f"cannot open video: {video_path}")
    try:
        fps = capture.get(cv2.CAP_PROP_FPS) or 24.0
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        step = max(1, int(round(fps * max(detect_interval_s, 0.01))))
        x0, y0, x1, y1 = crop_band(width, height, band_start, side_margin)

        probes = 0
        hits = 0
        index = 0
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            if index % step == 0:
                probes += 1
                band = frame[y0:y1, x0:x1]
                if det is not None:
                    boxes, _elapse = det(band)
                    # det returns an (N,4,2) ndarray (or None) — bool() on
                    # a multi-element array raises, so size it explicitly
                    found = boxes is not None and len(boxes) > 0
                else:  # defensive: engines without a standalone det stage
                    result, _elapse = engine(band)
                    found = bool(result)
                if found:
                    hits += 1
                if progress_callback is not None:
                    try:
                        progress_callback(probes)
                    except Exception as e:  # a watchdog touch must never
                        logger.warning(  # kill the detection pass
                            "Hardsub probe callback failed: %s", e
                        )
            index += 1
    finally:
        capture.release()

    likely = probes > 0 and (hits / probes) >= detect_min_ratio
    logger.info(
        "Hardsub detection: %d/%d probe frames with text (%s) -> %s",
        hits, probes, video_path, likely,
    )
    return likely
