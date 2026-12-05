"""Unit tests for subtitles.srt_reader — filename-based subtitle discovery.

The writer names subtitles with ISO-639-2B codes (movie.subgen.medium.chi.srt
for Chinese); discovery must accept both 2-letter queries and the 2B/2T
codes those files actually carry.
"""

import pytest

from subtitles.srt_reader import find_subtitle_for_language


def _write(tmp_path, name):
    p = tmp_path / name
    p.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    return str(p)


class TestIso639Matching:
    def test_finds_2b_named_chinese_by_zh(self, tmp_path):
        path = _write(tmp_path, "movie.subgen.medium.chi.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "zh") == path

    def test_finds_2b_named_english_by_en(self, tmp_path):
        path = _write(tmp_path, "movie.subgen.medium.eng.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "en") == path

    def test_finds_zho_variant(self, tmp_path):
        path = _write(tmp_path, "movie.subgen.medium.zho.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "zh") == path

    def test_direct_2letter_name_still_matches(self, tmp_path):
        path = _write(tmp_path, "movie.zh.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "zh") == path

    def test_common_languages_mapped(self, tmp_path):
        cases = {"ja": "jpn", "ko": "kor", "de": "deu", "fr": "fra", "es": "spa"}
        for two, code in cases.items():
            path = _write(tmp_path, f"movie.{code}.srt")
            assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), two) == path, two

    def test_no_false_match_across_languages(self, tmp_path):
        _write(tmp_path, "movie.chi.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "en") == ""

    def test_no_subtitle_returns_empty(self, tmp_path):
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "zh") == ""

    def test_3letter_query_finds_2letter_named_file(self, tmp_path):
        """The servicer normalizes output languages to 2-letter codes
        (movie.subgen.tiny.en.srt); an 'eng' query must find it."""
        path = _write(tmp_path, "movie.subgen.tiny.en.srt")
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "eng") == path
        assert find_subtitle_for_language(str(tmp_path / "movie.mkv"), "en") == path
