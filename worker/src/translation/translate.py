"""Segment translation with glossary enforcement.

Design: translate in batches of ~batch_seconds of subtitle text so the
model sees surrounding context (names, tone), inject the glossary entries
relevant to each batch as binding mappings, then verify: any segment whose
glossary terms didn't come out as mandated gets re-translated (up to
max_retranslate passes). zh targets get an OpenCC hans→t pass so the
Traditional script is guaranteed even if the model slips into simplified.
"""

import logging
from typing import Any, Callable, Dict, List, Optional

from translation.glossary import Glossary
from translation.provider import OpenAICompatibleProvider, ProviderError

logger = logging.getLogger(__name__)

TRANSLATE_SYSTEM_PROMPT = (
    "You are a professional subtitle translator. You translate subtitle "
    "segments from their source language into the requested target "
    "language.\n"
    "Rules:\n"
    "- Keep the same number of segments, in the same order. Output ONLY a "
    "JSON array of strings, one translated segment per input segment.\n"
    "- Keep translations concise and subtitle-appropriate.\n"
    "- Glossary mappings are BINDING: use exactly the provided translation "
    "for those terms, consistently, in every segment where they appear.\n"
    "- Do not add explanations, notes, or quotes."
)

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

    def translate_segments(
        self,
        segments: List[Dict[str, Any]],
        target_lang: str,
        glossary: Glossary,
    ) -> List[Dict[str, Any]]:
        """Translate [{start, end, text}, ...] to target_lang, preserving
        timing. Returns new segment dicts with translated text."""
        batches = self._batch(segments)
        translated_all: List[Dict[str, Any]] = []
        for batch in batches:
            translated_all.extend(self._translate_batch(batch, target_lang, glossary))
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

    def _translate_batch(
        self,
        batch: List[Dict[str, Any]],
        target_lang: str,
        glossary: Glossary,
    ) -> List[Dict[str, Any]]:
        texts = [seg["text"] for seg in batch]
        glossary_terms = {}
        for text in texts:
            glossary_terms.update(glossary.relevant_for(text))

        import json

        user = json.dumps(
            {
                "target_language": target_lang,
                "segments": texts,
                "glossary_bindings": glossary_terms or {},
            },
            ensure_ascii=False,
        )

        out_texts = self._ask(user, len(texts))
        out_texts = self._enforce_glossary(user, texts, out_texts, target_lang, glossary)

        result = []
        for seg, text in zip(batch, out_texts):
            result.append({**seg, "text": text})
        return result

    def _ask(self, user: str, expected_count: int) -> List[str]:
        import json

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

            import json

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
