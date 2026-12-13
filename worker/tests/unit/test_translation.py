"""Unit tests for the translation pipeline pieces (provider, glossary, translator)."""

import json
from unittest.mock import MagicMock, Mock

import pytest

from translation.glossary import Glossary, GlossaryGenerator, GlossaryStore
from translation.provider import OpenAICompatibleProvider, ProviderError
from translation.translate import SegmentTranslator, to_traditional


def make_provider(responses=None, status=200):
    """Provider with a mocked HTTP session returning queued responses."""
    p = OpenAICompatibleProvider(
        base_url="http://llm:11434/v1", model="test-model", timeout=5
    )
    p._session = MagicMock()
    queue = list(responses or [])

    def post(url, headers=None, data=None, timeout=None):
        resp = MagicMock()
        # exhausted queue -> benign default CONTENT string (not a body dict)
        body = queue.pop(0) if queue else "{}"
        resp.status_code = status
        resp.json.return_value = {"choices": [{"message": {"content": body}}]}
        resp.text = "err"
        return resp

    p._session.post = post
    return p, queue


class TestProvider:
    def test_chat_success(self):
        p, _ = make_provider(responses=['{"ok": true}'])
        out = p.chat("sys", "user", expect_json=True)
        assert json.loads(p._strip_code_fence(out)) == {"ok": True}

    def test_chat_strips_code_fence(self):
        p, _ = make_provider(responses=['```json\n{"a": 1}\n```'])
        assert p.chat_json("s", "u") == {"a": 1}

    def test_http_error_raises_after_retries(self):
        p, _ = make_provider(status=500)
        with pytest.raises(ProviderError):
            p.chat("s", "u")

    def test_invalid_json_retries_then_raises(self):
        p, _ = make_provider(responses=["not json", "still not"])
        with pytest.raises(ProviderError):
            p.chat("s", "u", expect_json=True)

    def test_chat_json_rejects_non_dict(self):
        p, _ = make_provider(responses=['["list"]'])
        with pytest.raises(ProviderError):
            p.chat_json("s", "u")


class TestGlossary:
    def test_relevant_for_case_insensitive(self):
        g = Glossary(terms={"Xavier": {"zh-tw": "薩維爾"}})
        assert g.relevant_for("xavier said hello") == {"Xavier": {"zh-tw": "薩維爾"}}
        assert g.relevant_for("nothing here") == {}

    def test_violations_detect_missing_translation(self):
        g = Glossary(terms={"Xavier": {"zh-tw": "薩維爾"}})
        assert g.violations("Xavier speaks", "澤維爾說話", "zh-tw") == ["Xavier"]
        assert g.violations("Xavier speaks", "薩維爾說話", "zh-tw") == []

    def test_store_merge_global_under_media(self, tmp_path):
        global_dir = tmp_path / "g"
        global_dir.mkdir()
        (global_dir / "show.yml").write_text("SeriesName:\n  zh-tw: 影集名\n")
        media = tmp_path / "e1.mkv"
        media.write_bytes(b"x")
        store = GlossaryStore(global_dir=str(global_dir))
        store.save_media_glossary(str(media), Glossary(terms={"SeriesName": {"zh-tw": "自訂名"}}))
        merged = store.load(str(media))
        # per-media entry wins over global
        assert merged.terms["SeriesName"]["zh-tw"] == "自訂名"

    def test_corrupt_global_file_tolerated(self, tmp_path):
        global_dir = tmp_path / "g"
        global_dir.mkdir()
        (global_dir / "bad.yml").write_text("{not yaml:")
        (global_dir / "good.yml").write_text("Term:\n  eng: Term\n")
        store = GlossaryStore(global_dir=str(global_dir))
        g = store.load(str(tmp_path / "none.mkv"))
        assert "Term" in g.terms

    def test_media_glossary_path(self):
        assert (
            GlossaryStore.media_glossary_path("/media/show/e1.mkv")
            == "/media/show/e1.glossary.yml"
        )


class TestGlossaryGenerator:
    def test_generate_from_llm_response(self):
        p, _ = make_provider(
            responses=[
                json.dumps(
                    {
                        "terms": [
                            {"source": "Xavier", "translations": {"zh-tw": "薩維爾", "eng": "Xavier"}},
                            {"source": "", "translations": {}},  # skipped
                        ]
                    }
                )
            ]
        )
        gen = GlossaryGenerator(p)
        g = gen.generate("Xavier entered Nexus Station.", ["zh-tw"])
        assert g.terms["Xavier"]["zh-tw"] == "薩維爾"
        assert "" not in g.terms

    def test_generate_empty_transcript_raises(self):
        gen = GlossaryGenerator(MagicMock())
        with pytest.raises(ProviderError):
            gen.generate("  ", ["zh-tw"])


class TestSegmentTranslator:
    SEGS = [
        {"start": 0.0, "end": 2.0, "text": "Xavier entered the room."},
        {"start": 2.5, "end": 4.0, "text": "He sat down."},
    ]

    def test_translation_preserves_timing(self):
        p, _ = make_provider(responses=[json.dumps(["澤維爾進入房間", "他坐下"], ensure_ascii=False)])
        t = SegmentTranslator(p, use_opencc=False)
        out = t.translate_segments(self.SEGS, "zh-tw", Glossary())
        assert [s["start"] for s in out] == [0.0, 2.5]
        assert [s["end"] for s in out] == [2.0, 4.0]
        assert out[0]["text"] == "澤維爾進入房間"

    def test_batching_by_seconds(self):
        segs = [
            {"start": float(i * 10), "end": float(i * 10 + 5), "text": f"s{i}"}
            for i in range(5)
        ]
        t = SegmentTranslator(MagicMock(), batch_seconds=20, use_opencc=False)
        batches = t._batch(segs)
        assert len(batches) == 3
        assert [len(b) for b in batches] == [2, 2, 1]

    def test_wrong_segment_count_retries_then_fails(self):
        p, _ = make_provider(responses=[json.dumps(["only one"])])
        t = SegmentTranslator(p, use_opencc=False)
        with pytest.raises(ProviderError):
            t.translate_segments(self.SEGS, "eng", Glossary())

    def test_glossary_violation_triggers_retranslate(self):
        # first response violates the glossary ("澤維爾" instead of "薩維爾"),
        # corrected response complies
        p, _ = make_provider(
            responses=[
                json.dumps(["澤維爾進入房間", "他坐下"], ensure_ascii=False),
                json.dumps(["薩維爾進入房間", "他坐下"], ensure_ascii=False),
            ]
        )
        calls = []
        original_post = p._session.post

        def counting_post(*args, **kwargs):
            calls.append(1)
            return original_post(*args, **kwargs)

        p._session.post = counting_post
        glossary = Glossary(terms={"Xavier": {"zh-tw": "薩維爾"}})
        t = SegmentTranslator(p, max_retranslate=2, use_opencc=False)
        out = t.translate_segments(self.SEGS, "zh-tw", glossary)
        assert out[0]["text"] == "薩維爾進入房間"
        assert len(calls) == 2  # original + fix pass

    def test_opencc_converts_hans_to_traditional(self):
        segs = [{"start": 0.0, "end": 1.0, "text": "门开了"}]
        p, _ = make_provider(responses=[json.dumps(["门开了"], ensure_ascii=False)])
        t = SegmentTranslator(p, use_opencc=True)
        out = t.translate_segments(segs, "zh-tw", Glossary())
        assert out[0]["text"] == "門開了"

    def test_opencc_skipped_for_non_zh(self):
        segs = [{"start": 0.0, "end": 1.0, "text": "门开了"}]
        p, _ = make_provider(responses=[json.dumps(["door opens"], ensure_ascii=False)])
        t = SegmentTranslator(p, use_opencc=True)
        out = t.translate_segments(segs, "eng", Glossary())
        assert out[0]["text"] == "door opens"  # untouched


def test_to_traditional_fallback_without_opencc(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_opencc(name, *args, **kwargs):
        if name == "opencc":
            raise ImportError("simulated missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_opencc)
    assert to_traditional("门") == "门"  # unchanged when OpenCC missing


class TestTraditionalTargeting:
    """M3: only Traditional-Chinese targets get the OpenCC s2t pass.
    zh-cn / plain zh / zh-hans must stay Simplified; zh-tw, zh-hk, zh-mo,
    zh-hant and the zho-* forms convert."""

    def test_wants_traditional_matrix(self):
        from translation.translate import _wants_traditional

        assert _wants_traditional("zh-tw") is True
        assert _wants_traditional("zho-tw") is True
        assert _wants_traditional("zh-hk") is True
        assert _wants_traditional("zh-mo") is True
        assert _wants_traditional("zh-hant") is True
        assert _wants_traditional("zh-cn") is False
        assert _wants_traditional("zh-hans") is False
        assert _wants_traditional("zh") is False
        assert _wants_traditional("en") is False

    def test_zhcn_target_stays_simplified(self):
        translator = SegmentTranslator(
            provider=MagicMock(), use_opencc=True
        )
        translator._translate_batch = MagicMock(
            return_value=[{"start": 0.0, "end": 1.0, "text": "进入房间"}]
        )
        out = translator.translate_segments(
            [{"start": 0.0, "end": 1.0, "text": "entering the room"}], "zh-cn", Glossary()
        )
        assert out[0]["text"] == "进入房间"  # unchanged — no s2t pass

    def test_zhtw_target_converted(self):
        translator = SegmentTranslator(
            provider=MagicMock(), use_opencc=True
        )
        translator._translate_batch = MagicMock(
            return_value=[{"start": 0.0, "end": 1.0, "text": "进入房间"}]
        )
        out = translator.translate_segments(
            [{"start": 0.0, "end": 1.0, "text": "entering the room"}], "zh-tw", Glossary()
        )
        assert out[0]["text"] == "進入房間"


class TestChunkedTranslation:
    """Overlapping chunks, clear prompt sectioning, token-budget sizing."""

    def _recording_provider(self, replies):
        """chat() captures (system, user) per call and returns queued JSON."""
        import json as _json

        class Rec:
            _strip_code_fence = staticmethod(OpenAICompatibleProvider._strip_code_fence)

            def __init__(self):
                self.calls = []
                self.replies = list(replies)
                self.n = 0
                self.successes = []

            def chat(self, system, user, expect_json=False, max_retries=2):
                self.calls.append({"system": system, "user": user})
                if self.replies:
                    return self.replies.pop(0)
                # default: correct count for the targets in the prompt,
                # uniquely numbered across the whole pass
                import re as _re

                m = _re.search(r"exactly (\d+) strings", user)
                n = int(m.group(1)) if m else 1
                out = [f"t{self.n + i}" for i in range(n)]
                self.n += n
                return _json.dumps(out, ensure_ascii=False)

        return Rec()

    def _segments(self, texts):
        return [
            {"start": float(i * 10), "end": float(i * 10 + 5), "text": t}
            for i, t in enumerate(texts)
        ]

    def test_estimate_tokens_cjk_vs_latin(self):
        from translation.translate import estimate_tokens

        latin = estimate_tokens("abcdefgh" * 10)  # 80 latin chars ≈ 20 tokens
        cjk = estimate_tokens("漢字測試" * 10)  # 40 CJK chars ≈ 53 tokens
        assert 15 <= latin <= 30
        assert cjk > latin * 1.5  # CJK is far denser per character

    def test_overlap_context_marked_and_not_counted(self):
        texts = [f"line {i}" for i in range(6)]
        rec = self._recording_provider([])
        t = SegmentTranslator(rec, batch_seconds=30, use_opencc=False, overlap_segments=2)
        out = t.translate_segments(self._segments(texts), "de", Glossary())
        assert len(out) == len(texts) and all(seg["text"] for seg in out)
        assert [seg["start"] for seg in out] == [s["start"] for s in self._segments(texts)]
        assert len(rec.calls) >= 2  # time-windowed into multiple chunks
        counts = self._target_counts(rec)
        assert sum(counts) == len(texts)  # every segment translated exactly once
        for call in rec.calls:
            u = call["user"]
            assert "### SEGMENTS TO TRANSLATE" in u
            assert "Do NOT translate" in u or "Do not translate" in u
        # chunk 2 carries chunk 1's tail as BEFORE-context
        second = rec.calls[1]["user"]
        assert "### CONTEXT BEFORE" in second
        assert "line 1" in second  # the previous chunk's tail segment

    @staticmethod
    def _target_counts(rec):
        import re as _re

        return [
            int(_re.search(r"exactly (\d+) strings", c["user"]).group(1))
            for c in rec.calls
        ]

    def test_token_budget_splits_window(self):
        from translation.translate import estimate_tokens

        texts = [f"word {i} " + "x" * 200 for i in range(6)]
        rec = self._recording_provider([])
        t = SegmentTranslator(
            rec, batch_seconds=300, use_opencc=False,
            max_context_tokens=400, overlap_segments=1,
        )
        out = t.translate_segments(self._segments(texts), "de", Glossary())
        assert len(out) == len(texts) and all(seg["text"] for seg in out)
        # each prompt must fit the budget (incl. the output allowance)
        for call in rec.calls:
            assert estimate_tokens(call["system"]) + estimate_tokens(call["user"]) <= 400
        # the budget forced more, smaller windows than one big batch
        assert len(rec.calls) >= 3
        assert sum(self._target_counts(rec)) == len(texts)

    def test_context_overflow_shrinks_and_recovers(self):
        from translation.translate import ProviderError as _PE

        texts = [f"line {i} " + "y" * 300 for i in range(4)]
        rec = self._recording_provider([])

        def chat(system, user, expect_json=False, max_retries=2):
            rec.calls.append({"system": system, "user": user})
            if len(user) > 900:  # simulate the engine rejecting big prompts
                raise _PE(
                    "This model's maximum context length is 4096 tokens, "
                    "however the prompt is 5200 tokens"
                )
            import re as _re

            m = _re.search(r"exactly (\d+) strings", user)
            n = int(m.group(1)) if m else 1
            import json as _json

            rec.successes.append(n)
            out = [f"ok{rec.n + i}" for i in range(n)]
            rec.n += n
            return _json.dumps(out, ensure_ascii=False)

        rec.chat = chat
        t = SegmentTranslator(rec, batch_seconds=300, use_opencc=False, overlap_segments=1)
        out = t.translate_segments(self._segments(texts), "de", Glossary())
        assert len(out) == len(texts) and all(seg["text"] for seg in out)
        # the oversized window was split, not dropped
        assert any(len(c["user"]) <= 900 for c in rec.calls)
        # every segment translated exactly once across the shrunken retries
        assert sum(rec.successes) == len(texts)
        assert len(rec.calls) > len(rec.successes)  # retries happened

    def test_glossary_covers_context_boundary(self):
        texts = [f"line {i}" for i in range(4)]
        g = Glossary(terms={"Xavier": {"de": "Xaver"}})
        rec = self._recording_provider([])
        t = SegmentTranslator(rec, batch_seconds=30, use_opencc=False, overlap_segments=2)
        # "Xavier" only appears in segment 1 — the BEFORE-context of chunk 2
        t.translate_segments(self._segments(texts[:1] + ["Xavier speaks."] + texts[2:4]), "de", g)
        assert any('"Xavier" => "Xaver"' in c["user"] for c in rec.calls)


class TestProviderRobustness:
    """Fence stripping without a newline after the language tag, and
    segment-count validation with one retranslate on mismatch."""

    def _provider_with(self, responses):
        provider = MagicMock()
        provider.chat.side_effect = responses
        return provider

    def test_code_fence_without_newline_parses(self):
        from translation.provider import OpenAICompatibleProvider

        p = OpenAICompatibleProvider.__new__(OpenAICompatibleProvider)
        assert p._strip_code_fence('```json{"a": 1}```') == '{"a": 1}'
        assert p._strip_code_fence('```\n{"a": 1}\n```') == '{"a": 1}'
        assert p._strip_code_fence('{"a": 1}') == '{"a": 1}'

    def test_wrong_segment_count_retries_once_then_succeeds(self):
        provider, _ = make_provider(responses=['["only one"]', '["eins", "zwei"]'])
        calls = []
        original_post = provider._session.post

        def counting_post(*args, **kwargs):
            calls.append(1)
            return original_post(*args, **kwargs)

        provider._session.post = counting_post
        translator = SegmentTranslator(provider=provider, use_opencc=False)
        out = translator._translate_batch(
            [
                {"start": 0.0, "end": 1.0, "text": "one"},
                {"start": 1.0, "end": 2.0, "text": "two"},
            ],
            "de",
            Glossary(),
        )
        assert [seg["text"] for seg in out] == ["eins", "zwei"]
        assert len(calls) == 2  # bad batch, then the retranslate

    def test_wrong_segment_count_twice_raises(self):
        provider, _ = make_provider(responses=['["a", "b"]', '["c", "d"]'])  # 2 ≠ 1, twice
        calls = []
        original_post = provider._session.post

        def counting_post(*args, **kwargs):
            calls.append(1)
            return original_post(*args, **kwargs)

        provider._session.post = counting_post
        translator = SegmentTranslator(provider=provider, use_opencc=False)
        with pytest.raises(ProviderError):
            translator._translate_batch(
                [{"start": 0.0, "end": 1.0, "text": "one"}], "de", Glossary()
            )
        assert len(calls) == 2  # bounded: exactly one retranslate
