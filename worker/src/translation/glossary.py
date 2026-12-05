"""Glossary generation and management for consistent subtitle translation.

The pipeline's first pass: an LLM reads the native-language transcript and
extracts every term that must translate consistently — character names,
places, organizations, and genre/topic-area terminology (e.g. "warp core"
for sci-fi, "pericardium" for medical drama). Each term gets a canonical
translation per configured target language. The result is persisted as a
per-media YAML file and reused by every translation pass (and every retry),
so names stay consistent across languages and episodes.

Storage model:
- per-media:  <movie>.glossary.yml      (generated once, idempotent)
- global dir: $GLOSSARY_DIR/*.yml       (show-level / franchise terms,
                                         merged UNDER the per-media file)
"""

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import yaml

from translation.provider import OpenAICompatibleProvider, ProviderError

logger = logging.getLogger(__name__)

GLOSSARY_SYSTEM_PROMPT = (
    "You are a subtitle localization specialist. You build translation "
    "glossaries that guarantee names, places, organizations and domain "
    "terminology are translated consistently across an entire video.\n"
    "Given a transcript excerpt, extract EVERY term that needs a fixed "
    "translation: person names (including partial names and nicknames), "
    "place names, organizations, product/vehicle names, and terminology "
    "specific to the genre or topic area of the content (technical jargon, "
    "field-specific vocabulary). Do NOT include common everyday words.\n"
    "For each term provide the canonical translation for each requested "
    "target language. Respond with ONLY a JSON object of the form:\n"
    '{"terms": [{"source": "<original term>", "translations": '
    '{"<lang>": "<translation>", ...}}, ...]}'
)


@dataclass
class Glossary:
    """term -> {lang: translation}"""

    terms: Dict[str, Dict[str, str]] = field(default_factory=dict)

    def relevant_for(self, text: str) -> Dict[str, str]:
        """Entries whose source term appears in the given text."""
        hits = {}
        lowered = text.lower()
        for term, translations in self.terms.items():
            if term.lower() in lowered:
                hits[term] = translations
        return hits

    def violations(self, source_text: str, translated: str, target_lang: str) -> List[str]:
        """Terms that appear in the source segment but whose expected
        translation is absent from the translated output."""
        bad = []
        for term, translations in self.relevant_for(source_text).items():
            expected = translations.get(target_lang, "")
            if expected and expected not in translated:
                bad.append(term)
        return bad

    def to_yaml_dict(self) -> Dict[str, Dict[str, str]]:
        return {t: dict(m) for t, m in sorted(self.terms.items())}

    @classmethod
    def from_yaml_dict(cls, data: Dict[str, Dict[str, str]]) -> "Glossary":
        return cls(terms={str(k): {str(l): str(v) for l, v in (m or {}).items()} for k, m in (data or {}).items()})


class GlossaryStore:
    """Loads and persists glossaries: per-media file + global dir merge."""

    def __init__(self, global_dir: str = ""):
        self.global_dir = global_dir

    def load(self, media_path: str) -> Glossary:
        """Merged glossary for a media file: global dir files first, then
        the per-media file (per-media entries win)."""
        merged: Dict[str, Dict[str, str]] = {}
        if self.global_dir and os.path.isdir(self.global_dir):
            for name in sorted(os.listdir(self.global_dir)):
                if name.endswith((".yml", ".yaml")):
                    merged.update(self._read_file(os.path.join(self.global_dir, name)))
        media_glossary_path = self.media_glossary_path(media_path)
        if media_glossary_path and os.path.exists(media_glossary_path):
            merged.update(self._read_file(media_glossary_path))
        return Glossary.from_yaml_dict(merged)

    @staticmethod
    def media_glossary_path(media_path: str) -> str:
        base = os.path.splitext(media_path)[0]
        return f"{base}.glossary.yml"

    @staticmethod
    def _read_file(path: str) -> Dict[str, Dict[str, str]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            return Glossary.from_yaml_dict(data).terms
        except Exception as e:
            logger.warning("Glossary file %s unreadable, skipping: %s", path, e)
            return {}

    def save_media_glossary(self, media_path: str, glossary: Glossary) -> str:
        path = self.media_glossary_path(media_path)
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(glossary.to_yaml_dict(), f, allow_unicode=True, sort_keys=True)
        return path


class GlossaryGenerator:
    """First pass: LLM extraction of terms + canonical translations."""

    def __init__(self, provider: OpenAICompatibleProvider, max_source_chars: int = 12000):
        self.provider = provider
        # Cap the extraction input: the first ~12k chars of transcript
        # capture the entities; feeding 2h of text would be slow and
        # dilute the extraction.
        self.max_source_chars = max_source_chars

    def generate(
        self,
        transcript_text: str,
        target_languages: List[str],
        existing: Optional[Glossary] = None,
    ) -> Glossary:
        """Generate (or extend) a glossary from the transcript.

        existing: global/show-level entries are passed as already-known
        mappings so the model doesn't contradict them.
        """
        excerpt = transcript_text[: self.max_source_chars]
        if not excerpt.strip():
            raise ProviderError("transcript is empty; cannot generate glossary")

        user = (
            f"Target languages: {', '.join(target_languages)}\n\n"
            f"Transcript excerpt:\n\n{excerpt}"
        )
        if existing and existing.terms:
            import json

            user += (
                "\n\nKnown terms (keep these translations exactly, add "
                f"missing languages if absent):\n{json.dumps(existing.to_yaml_dict(), ensure_ascii=False)}"
            )

        parsed = self.provider.chat_json(GLOSSARY_SYSTEM_PROMPT, user)
        raw_terms = parsed.get("terms", [])
        if not isinstance(raw_terms, list):
            raise ProviderError("glossary response missing 'terms' list")

        glossary = Glossary()
        for item in raw_terms:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source", "")).strip()
            translations = item.get("translations", {})
            if not source or not isinstance(translations, dict):
                continue
            clean = {
                str(lang).lower(): str(val).strip()
                for lang, val in translations.items()
                if str(val).strip()
            }
            if clean:
                glossary.terms[source] = clean

        if not glossary.terms:
            logger.warning("Glossary extraction produced no usable terms")
        return glossary
