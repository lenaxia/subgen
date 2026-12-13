"""Minimal SRT/LRC subtitle readers (for using existing subtitles as
translation source segments)."""

import logging
import os
import re
from dataclasses import dataclass
from typing import List, Tuple

logger = logging.getLogger(__name__)

_SRT_TIME = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


@dataclass
class Segment:
    """Timing + text, mirroring the whisper segment shape used by writers."""

    start: float
    end: float
    text: str

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "text": self.text}


def parse_srt(path: str) -> List[Segment]:
    """Parse an SRT file into segments (timing preserved, text joined)."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()

    segments: List[Segment] = []
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        time_line = None
        for ln in lines:
            if _SRT_TIME.search(ln):
                time_line = ln
                break
        if time_line is None:
            continue
        m = _SRT_TIME.search(time_line)
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in m.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        text_lines = lines[lines.index(time_line) + 1 :]
        text = " ".join(t.strip() for t in text_lines).strip()
        if text:
            segments.append(Segment(start=start, end=end, text=text))

    logger.debug("Parsed %d segments from %s", len(segments), path)
    return segments


# 2-letter query -> ISO-639-2B/2T codes the subtitle files actually carry.
# The writer names files with to_iso_639_2_b() (movie.subgen.medium.chi.srt
# for Chinese), so discovery must accept those codes for 2-letter targets.
_ISO_639_2 = {
    "en": ("eng",),
    "zh": ("chi", "zho"),
    "ja": ("jpn",),
    "ko": ("kor",),
    "de": ("deu", "ger"),
    "fr": ("fra", "fre"),
    "es": ("spa",),
    "it": ("ita",),
    "pt": ("por",),
    "ru": ("rus",),
    "ar": ("ara",),
    "hi": ("hin",),
    "th": ("tha",),
    "vi": ("vie",),
    "nl": ("dut", "nld"),
    "pl": ("pol",),
    "tr": ("tur",),
    "id": ("ind",),
    "sv": ("swe",),
    "no": ("nor",),
    "da": ("dan",),
    "fi": ("fin",),
    "cs": ("ces", "cze"),
    "uk": ("ukr",),
    "he": ("heb",),
    "el": ("ell", "gre"),
    "hu": ("hun",),
    "ro": ("ron", "rum"),
}


# Reverse: ISO-639-2B/2T code -> 2-letter query equivalent.
_ISO_639_2_TO_1 = {code: two for two, codes in _ISO_639_2.items() for code in codes}


def _language_codes(language: str) -> set:
    """All filename codes that satisfy a language query: the query itself,
    its ISO-639-2B/2T equivalents, and — for 3-letter queries — the 2-letter
    form the servicer normalizes output languages to (eng -> en)."""
    lang = language.lower().strip()
    codes = {lang}
    codes.update(_ISO_639_2.get(lang, ()))
    if lang in _ISO_639_2_TO_1:
        codes.add(_ISO_639_2_TO_1[lang])
    return codes


def find_subtitle_for_language(media_path: str, language: str) -> str:
    """Path of an existing subtitle for `language`, or ''.

    Matches the same filename conventions the skip checker accepts:
    <base>.<lang>.srt and <base>.subgen.*.<lang>.srt (case-insensitive).
    `language` may be a 2-letter code; the writer's ISO-639-2B file names
    (chi/zho for zh, eng for en, ...) match too.
    """
    base = os.path.splitext(media_path)[0]
    directory = os.path.dirname(media_path)
    stem = os.path.basename(base)
    candidates = _language_codes(language)
    try:
        for name in os.listdir(directory):
            lowered = name.lower()
            if not (lowered.endswith(".srt") or lowered.endswith(".lrc")):
                continue
            if not lowered.startswith(stem.lower() + "."):
                continue
            # <stem>.<lang>.srt  or  <stem>.subgen.<model>.<lang>.srt
            middle = lowered[len(stem) + 1 :].rsplit(".", 1)[0]
            parts = middle.split(".")
            if parts and parts[-1] in candidates:
                return os.path.join(directory, name)
            if middle in candidates:
                return os.path.join(directory, name)
    except OSError:
        pass
    return ""


def find_hardsub_native(media_path: str) -> Tuple[str, str]:
    """(language, path) of a previously OCR'd hardsub native
    (<stem>.subgen.hardsub.<code>.srt), or ("", "").

    Hardsub OCR is minutes-long: restarts and translation-failure retries
    must reuse the extracted file instead of re-scanning the video.
    """
    base = os.path.splitext(media_path)[0]
    directory = os.path.dirname(media_path)
    stem = os.path.basename(base).lower()
    try:
        for name in sorted(os.listdir(directory)):
            lowered = name.lower()
            if not lowered.endswith(".srt"):
                continue
            if not lowered.startswith(stem + ".subgen.hardsub."):
                continue
            code = lowered[: -len(".srt")].rsplit(".", 1)[-1]
            if code:
                return code, os.path.join(directory, name)
    except OSError:
        pass
    return "", ""


def language_matches(probe: str, configured: str) -> bool:
    """True when a detected 2-letter code satisfies a configured language
    entry (which may be 2-letter or ISO-639-2B/2T): 'en' matches both
    'en' and 'eng'."""
    probe_codes = _language_codes(probe)
    return configured.lower().strip() in probe_codes
