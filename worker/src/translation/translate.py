"""Segment translation with glossary enforcement, overlapping chunks and
context-budget auto-sizing.

Design: segments are windowed by ~batch_seconds of subtitle time, then the
token budget splits any window whose full prompt (system + glossary +
context + targets + the expected translation) would exceed
max_context_tokens. Every window is translated with OVERLAPPING context —
the tail of the previous window and the head of the next one appear in the
prompt under explicitly-marked CONTEXT sections (reference only, never
translated or output), so the model never translates blind at chunk
boundaries and the section markers make the target range unambiguous.
Glossary entries relevant to the window (including its context) are
injected as binding mappings in every chunk. Verification: any segment
whose glossary terms didn't come out as mandated gets re-translated (up to
max_retranslate passes). zh targets get an OpenCC hans→t pass so the
Traditional script is guaranteed even if the model slips into simplified.

Runtime adaptation: a provider-side context-overflow rejection ("maximum
context length", ...) splits the window in half and retries — the split is
recursive, so any single-window overflow converges without operator input.
"""

import json
import logging
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from translation.glossary import Glossary
from translation.provider import OpenAICompatibleProvider, ProviderError

logger = logging.getLogger(__name__)

TRANSLATE_SYSTEM_PROMPT = (
    "You are a professional subtitle translator. You translate subtitle "
    "segments from their source language into the requested target "
    "language.\n"
    "Rules:\n"
    "- The user prompt has sections. ONLY the segments under 'SEGMENTS TO "
    "TRANSLATE' are translated; blocks marked CONTEXT (BEFORE/AFTER) exist "
    "for narrative continuity — never translate them and never include them "
    "in your output.\n"
    "- Keep the same number of segments, in the same order. Output ONLY a "
    "JSON array of strings, one translated segment per SEGMENTS TO "
    "TRANSLATE entry (context entries do not count).\n"
    "- Keep translations concise and subtitle-appropriate.\n"
    "- Glossary mappings are BINDING: use exactly the provided translation "
    "for those terms, consistently, in every segment where they appear.\n"
    "- Do not add explanations, notes, or quotes."
)

# Substrings that identify a provider-side context-overflow rejection. When
# one comes back the window is split in half and retried (adaptive shrink).
_CONTEXT_OVERFLOW_MARKERS = (
    "maximum context length",
    "context length",
    "context window",
    "too many tokens",
    "input length exceeds",
    "reduce the length",
    "prompt is too long",
)

# CJK-ish ranges: characters that cost ~1 token each (vs ~4 latin chars).
_CJK_RANGES = (
    (0x3000, 0x9FFF),   # CJK symbols/punctuation + ideographs
    (0x3040, 0x30FF),   # hiragana/katakana
    (0xAC00, 0xD7AF),   # hangul
    (0xF900, 0xFAFF),   # CJK compatibility ideographs
    (0xFF00, 0xFFEF),   # fullwidth forms
)


def estimate_tokens(text: str) -> int:
    """Rough prompt-token estimate for budgeting: CJK ≈ 1.33 tokens/char
    (conservative; real cl100k ≈ 1.0-1.5), latin/other ≈ 4 chars/token.
    Deliberately over-estimates slightly — an oversized window wastes one
    retry, an undersized estimate overflows the engine."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if any(lo <= ord(ch) <= hi for lo, hi in _CJK_RANGES))
    other = len(text) - cjk
    return cjk + (cjk + 2) // 3 + (other + 3) // 4


def is_context_overflow(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _CONTEXT_OVERFLOW_MARKERS)

# OpenCC conversion for Chinese targets; imported lazily so the dependency
# is only required when translating INTO Chinese.
_ZH_TARGET_PREFIXES = ("zh", "zho")
# Only Traditional-Chinese targets get the s2t pass — a plain "zh" or an
# explicit "zh-cn"/"zh-hans" must stay Simplified.
_TRADITIONAL_MARKERS = ("-tw", "-hk", "-mo", "-hant")


def _wants_traditional(target: str) -> bool:
    t = target.lower().strip()
    return t.startswith(_ZH_TARGET_PREFIXES) and any(m in t for m in _TRADITIONAL_MARKERS)


def _opencc_available() -> bool:
    try:
        import opencc  # noqa: F401

        return True
    except ImportError:
        return False


def to_traditional(text: str) -> str:
    """Simplified→Traditional conversion; unchanged if OpenCC is missing.

    Config names differ between OpenCC builds ("hans→t" on the C library,
    "s2tw"/"s2t" on opencc-python-reimplemented); try them in order.
    """
    try:
        from opencc import OpenCC
    except ImportError:
        logger.warning("OpenCC not installed; skipping hans→t conversion")
        return text

    last_error = None
    for config in ("hans\u2192t", "s2tw", "s2t"):
        try:
            return OpenCC(config).convert(text)
        except (FileNotFoundError, ValueError) as e:
            last_error = e
    logger.warning("OpenCC conversion unavailable (%s); text unchanged", last_error)
    return text


class SegmentTranslator:
    def __init__(
        self,
        provider: OpenAICompatibleProvider,
        batch_seconds: int = 45,
        max_retranslate: int = 2,
        use_opencc: bool = True,
        progress_callback: Optional[Callable[[int], None]] = None,
        max_context_tokens: int = 16384,
        overlap_segments: int = 2,
    ):
        self.provider = provider
        self.batch_seconds = batch_seconds
        self.max_retranslate = max_retranslate
        self.use_opencc = use_opencc
        # Optional per-batch liveness hook: a full-target translation is
        # dozens of provider calls (45s batches, retries) that can run for
        # many minutes — callers feed the process watchdog with it so a
        # slow-but-healthy LLM never reads as a wedge (pipeline passes a
        # heartbeat touch).
        self.progress_callback = progress_callback
        # Prompt budget: system + glossary + context + targets + instructions
        # AND the expected translation output must fit inside this. Windows
        # are split automatically to comply; a provider-side context-overflow
        # rejection halves the window at runtime (adaptive shrink).
        self.max_context_tokens = max_context_tokens
        # Source segments shown before/after each window as clearly-marked
        # CONTEXT (never translated, never output) — narrative continuity
        # across chunk boundaries.
        self.overlap_segments = max(0, overlap_segments)

    def translate_segments(
        self,
        segments: List[Dict[str, Any]],
        target_lang: str,
        glossary: Glossary,
    ) -> List[Dict[str, Any]]:
        """Translate [{start, end, text}, ...] to target_lang, preserving
        timing. Returns new segment dicts with translated text.

        Chunks are time-windowed (batch_seconds) and additionally bounded
        by the token budget; each chunk's prompt carries overlapping
        before/after CONTEXT blocks (clearly marked, never translated) plus
        the binding glossary entries relevant to the chunk."""
        batches = self._batch(segments)
        translated_all: List[Dict[str, Any]] = []
        global_index = 0
        for batch in batches:
            before = segments[max(0, global_index - self.overlap_segments):global_index]
            after_start = global_index + len(batch)
            after = segments[after_start:after_start + self.overlap_segments]
            translated_all.extend(
                self._translate_batch(
                    batch,
                    target_lang,
                    glossary,
                    before=before,
                    after=after,
                    first_index=global_index,
                    before_global_start=global_index - len(before),
                    after_global_start=after_start,
                )
            )
            global_index += len(batch)
            if self.progress_callback is not None:
                try:
                    self.progress_callback(len(translated_all))
                except Exception as e:  # a watchdog touch must never
                    logger.warning(  # kill the translation pass
                        "Translation progress callback failed: %s", e
                    )
        if self.use_opencc and _wants_traditional(target_lang):
            for seg in translated_all:
                seg["text"] = to_traditional(seg["text"])
        return translated_all

    # -- internals -------------------------------------------------------------

    def _batch(self, segments: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        batches: List[List[Dict[str, Any]]] = []
        current: List[Dict[str, Any]] = []
        batch_start: float = 0.0
        for seg in segments:
            if current and seg["start"] - batch_start >= self.batch_seconds:
                batches.append(current)
                current = []
                batch_start = seg["start"]
            if not current:
                batch_start = seg["start"]
            current.append(seg)
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _timecode(seg: Dict[str, Any]) -> str:
        def fmt(seconds: float) -> str:
            s = int(seconds)
            return f"{s // 60:02d}:{s % 60:02d}"
        return f"{fmt(seg['start'])}-{fmt(seg['end'])}"

    def _build_user_prompt(
        self,
        target_texts: List[str],
        target_timecodes: List[str],
        first_index: int,
        glossary_terms: Dict[str, str],
        before: Sequence[Dict[str, Any]],
        after: Sequence[Dict[str, Any]],
        target_lang: str,
        before_global_start: int,
        after_global_start: int,
    ) -> str:
        """Prompt with UNAMBIGUOUS section boundaries: only the numbered
        SEGMENTS TO TRANSLATE block is translated; CONTEXT blocks carry the
        overlapping neighbouring lines for continuity and must never be
        translated or echoed."""
        parts: List[str] = []
        if glossary_terms:
            entries = "\n".join(
                f'- "{term}" => "{translation}"'
                for term, translation in sorted(glossary_terms.items())
            )
            parts.append(f"### GLOSSARY (BINDING)\n{entries}")
        if before:
            ctx = "\n".join(
                f"[#{before_global_start + i}] ({self._timecode(seg)}) {seg['text']}"
                for i, seg in enumerate(before)
            )
            parts.append(
                "### CONTEXT BEFORE — already-handled lines shown ONLY for "
                "narrative continuity. Do NOT translate them and do NOT "
                f"include them in your output.\n{ctx}"
            )
        targets = "\n".join(
            f"[{i + 1}] #{first_index + i} ({target_timecodes[i]}) {text}"
            for i, text in enumerate(target_texts)
        )
        parts.append(
            f"### SEGMENTS TO TRANSLATE — return a JSON array of exactly "
            f"{len(target_texts)} strings (translations of these {len(target_texts)} "
            f"segments, in this order, into {target_lang}).\n{targets}"
        )
        if after:
            ctx = "\n".join(
                f"[#{after_global_start + i}] ({self._timecode(seg)}) {seg['text']}"
                for i, seg in enumerate(after)
            )
            parts.append(
                "### CONTEXT AFTER — upcoming lines shown ONLY for narrative "
                "continuity. Do NOT translate them and do NOT include them in "
                f"your output.\n{ctx}"
            )
        return "\n\n".join(parts)

    def _translate_batch(
        self,
        batch: List[Dict[str, Any]],
        target_lang: str,
        glossary: Glossary,
        before: Sequence[Dict[str, Any]] = (),
        after: Sequence[Dict[str, Any]] = (),
        first_index: int = 0,
        before_global_start: int = 0,
        after_global_start: int = 0,
        _depth: int = 0,
    ) -> List[Dict[str, Any]]:
        """Translate one window with automatic prompt-size adjustment.

        Order of preference when the prompt would exceed max_context_tokens
        (system + glossary + context + targets + the expected translation):
        1. trim the OVERLAP CONTEXT (it is a nicety, never essential);
        2. split the target window in half (recursively — a single segment
           that still cannot fit goes out alone with a logged warning);
        3. a provider-side context-overflow rejection re-enters the same
           ladder (adaptive shrink, no prompt-size guessing needed).
        """
        texts = [seg["text"] for seg in batch]
        timecodes = [self._timecode(seg) for seg in batch]

        # Glossary coverage includes the overlapping context: a term that
        # appears on both sides of a boundary gets its binding in BOTH
        # chunks, keeping the rendering consistent across the seam.
        glossary_terms: Dict[str, str] = {}
        for seg in list(before) + list(batch) + list(after):
            for term, translations in glossary.relevant_for(seg["text"]).items():
                glossary_terms[term] = translations.get(target_lang, "")
        glossary_terms = {t: tr for t, tr in glossary_terms.items() if tr}

        def _build(
            ctx_before: Sequence[Dict[str, Any]],
            ctx_after: Sequence[Dict[str, Any]],
            b_start: int,
            a_start: int,
        ) -> str:
            return self._build_user_prompt(
                texts,
                timecodes,
                first_index,
                glossary_terms,
                ctx_before,
                ctx_after,
                target_lang,
                b_start,
                a_start,
            )

        def _over_budget(prompt: str) -> bool:
            total = (
                estimate_tokens(TRANSLATE_SYSTEM_PROMPT)
                + estimate_tokens(prompt)
                + 2 * estimate_tokens("".join(texts))
            )
            return total > self.max_context_tokens

        user = _build(before, after, before_global_start, after_global_start)

        # 1. trim the overlap context while the prompt is over budget
        while _over_budget(user) and (before or after):
            if after:
                after = after[:-1]
            elif before:
                before = before[1:]
                before_global_start += 1
            user = _build(before, after, before_global_start, after_global_start)

        # 2. split the target window when even a context-free prompt
        #    cannot fit (or the window holds multiple segments)
        if (
            len(batch) > 1
            and _depth < 8
            and _over_budget(user)
        ):
            mid = len(batch) // 2
            logger.info(
                "Translation window of %d segments exceeds the "
                "%d-token budget — splitting into %d + %d",
                len(batch),
                self.max_context_tokens,
                mid,
                len(batch) - mid,
            )
            return (
                self._translate_batch(
                    batch[:mid],
                    target_lang,
                    glossary,
                    before=before,
                    after=batch[mid:],
                    first_index=first_index,
                    before_global_start=before_global_start,
                    after_global_start=first_index + mid,
                    _depth=_depth + 1,
                )
                + self._translate_batch(
                    batch[mid:],
                    target_lang,
                    glossary,
                    before=batch[:mid],
                    after=after,
                    first_index=first_index + mid,
                    before_global_start=first_index,
                    after_global_start=after_global_start,
                    _depth=_depth + 1,
                )
            )
        if _over_budget(user):
            logger.warning(
                "Single-segment translation prompt still exceeds the "
                "%d-token budget (%d estimated) — sending anyway",
                self.max_context_tokens,
                estimate_tokens(TRANSLATE_SYSTEM_PROMPT) + estimate_tokens(user),
            )

        try:
            out_texts = self._ask(user, len(texts))
        except ProviderError as e:
            if _depth < 8 and is_context_overflow(e):
                # 3. adaptive shrink: the provider rejected the prompt as
                #    context overflow — trim context, then split targets,
                #    exactly like the build-time ladder above.
                if after or before:
                    if after:
                        after = after[:-1]
                    elif before:
                        before = before[1:]
                        before_global_start += 1
                    logger.warning(
                        "Provider context overflow on a %d-segment window "
                        "— trimming overlap context and retrying",
                        len(batch),
                    )
                    return self._translate_batch(
                        batch,
                        target_lang,
                        glossary,
                        before=before,
                        after=after,
                        first_index=first_index,
                        before_global_start=before_global_start,
                        after_global_start=after_global_start,
                        _depth=_depth + 1,
                    )
                if len(batch) > 1:
                    mid = len(batch) // 2
                    logger.warning(
                        "Provider context overflow on a %d-segment window "
                        "— splitting into %d + %d and retrying",
                        len(batch),
                        mid,
                        len(batch) - mid,
                    )
                    return (
                        self._translate_batch(
                            batch[:mid],
                            target_lang,
                            glossary,
                            before=before,
                            after=batch[mid:],
                            first_index=first_index,
                            before_global_start=before_global_start,
                            after_global_start=first_index + mid,
                            _depth=_depth + 1,
                        )
                        + self._translate_batch(
                            batch[mid:],
                            target_lang,
                            glossary,
                            before=batch[:mid],
                            after=after,
                            first_index=first_index + mid,
                            before_global_start=first_index,
                            after_global_start=after_global_start,
                            _depth=_depth + 1,
                        )
                    )
            raise

        out_texts = self._enforce_glossary(user, texts, out_texts, target_lang, glossary)

        result = []
        for seg, text in zip(batch, out_texts):
            result.append({**seg, "text": text})
        return result

    def _ask(self, user: str, expected_count: int) -> List[str]:
        # LLMs occasionally merge/drop segments in a batch; one retranslate
        # recovers the common case without re-sending the whole batch loop.
        last_error: Optional[ProviderError] = None
        for attempt in (1, 2):
            content = self.provider.chat(TRANSLATE_SYSTEM_PROMPT, user, expect_json=True)
            try:
                parsed = json.loads(self.provider._strip_code_fence(content))
            except ValueError as e:
                last_error = ProviderError(f"translation response was not JSON: {e}")
                logger.warning("Batch parse failed (attempt %d/2): %s", attempt, e)
                continue
            if isinstance(parsed, list) and len(parsed) == expected_count:
                return [str(t) for t in parsed]
            got = len(parsed) if isinstance(parsed, list) else type(parsed).__name__
            last_error = ProviderError(
                f"Translation returned {got} segments, expected {expected_count}"
            )
            logger.warning("Batch count mismatch (attempt %d/2): %s", attempt, last_error)
        raise last_error

    def _enforce_glossary(
        self,
        user: str,
        source_texts: List[str],
        translated: List[str],
        target_lang: str,
        glossary: Glossary,
    ) -> List[str]:
        """Re-translate the batch with explicit correction instructions when
        glossary terms came out wrong."""
        for _ in range(self.max_retranslate):
            violations = []
            for src, out in zip(source_texts, translated):
                for term in glossary.violations(src, out, target_lang):
                    violations.append({"segment": out, "term": term})
            if not violations:
                return translated

            corrections = {
                t["term"]: glossary.terms[t["term"]].get(target_lang, "")
                for t in violations
            }
            fix_user = (
                f"{user}\n\nYour previous translation violates the binding "
                f"glossary. Re-translate ALL segments, using these exact "
                f"replacements: {json.dumps(corrections, ensure_ascii=False)}"
            )
            try:
                translated = self._ask(fix_user, len(source_texts))
            except ProviderError as e:
                logger.warning("Glossary re-translate failed, keeping prior output: %s", e)
                return translated
        remaining = glossary.violations(
            " ".join(source_texts), " ".join(translated), target_lang
        )
        if remaining:
            logger.warning(
                "Glossary still violated after %d passes: %s",
                self.max_retranslate,
                remaining[:5],
            )
        return translated
