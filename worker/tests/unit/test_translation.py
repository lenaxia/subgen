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
