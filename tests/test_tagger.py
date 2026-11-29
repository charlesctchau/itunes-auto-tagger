"""Core behaviour tests: parsing, normalization, scoring, selection, lyrics and planning."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest


# --- strip_filename_track_prefix ----------------------------------------------
@pytest.mark.parametrize(
    "stem, expected",
    [
        ("01 - Song", "Song"),
        ("01 Song", "Song"),
        ("1-42 Song", "Song"),
        ("112 - Peaches", "112 - Peaches"),
        ("7 Years", "7 Years"),
        ("21 Guns", "21 Guns"),
    ],
)
def test_strip_filename_track_prefix(tagger, stem, expected):
    assert tagger.strip_filename_track_prefix(stem) == expected


# --- parse_filename -----------------------------------------------------------
def test_parse_filename_ignores_junk_tags(tagger):
    tags = {"artist": "Unknown Artist", "title": "Track 01"}
    assert tagger.parse_filename(Path("陳奕迅 - 富士山下.mp3"), tags) == ("陳奕迅", "富士山下")


def test_parse_filename_splits_artist_title_from_filename(tagger):
    tags = {"artist": "", "title": ""}
    assert tagger.parse_filename(Path("01 - Beyond - 海闊天空.mp3"), tags) == ("Beyond", "海闊天空")


def test_parse_filename_splits_title_tag(tagger):
    tags = {"artist": "", "title": "Beyond - 海闊天空"}
    assert tagger.parse_filename(Path("download123.mp3"), tags) == ("Beyond", "海闊天空")


# --- normalize_text -----------------------------------------------------------
def test_normalize_traditional_equals_simplified(tagger):
    assert tagger.normalize_text("愛無聲") == tagger.normalize_text("爱无声")


def test_normalize_traditional_equals_simplified_without_opencc(tagger, monkeypatch):
    monkeypatch.setattr(tagger, "_CC_T2S", None)
    assert tagger.normalize_text("陳風雲") == tagger.normalize_text("陈风云")


def test_normalize_strips_latin_accents_only(tagger):
    assert tagger.normalize_text("Beyoncé") == "beyonce"
    assert tagger.normalize_text("が") != tagger.normalize_text("か")


@pytest.mark.parametrize("raw", ["Song (feat. Someone)", "Song [ft. Someone]", "Song feat. Someone", "Song ft. Someone"])
def test_normalize_strips_featured_artists(tagger, raw):
    assert tagger.normalize_text(raw) == "song"


def test_normalize_keeps_language_editions(tagger):
    assert tagger.normalize_text("十年(國語版)") != tagger.normalize_text("十年(粵語版)")
    assert tagger.normalize_text("十年(高清版)") == tagger.normalize_text("十年")


def test_symbol_only_titles(tagger):
    assert tagger.normalize_text("∞") == "∞"
    assert tagger.score_candidate_match("A-ha", "∞", 200, "A-ha", "∞", 200) == 100
    assert tagger.score_candidate_match("Band", "!!!", 200, "Band", "!!!", 200) == 100
    assert tagger.score_candidate_match("Band", "!!!", 200, "Band", "???", 200) == 0


# --- score_candidate_match ----------------------------------------------------
def test_score_exact_match_is_100(tagger):
    assert tagger.score_candidate_match("Beyond", "海闊天空", 300, "Beyond", "海闊天空", 300) == 100


def test_score_empty_query_artist_capped_at_69(tagger):
    assert tagger.score_candidate_match("", "海闊天空", 300, "Beyond", "海闊天空", 300) == 69


def test_score_short_artist_does_not_substring_match(tagger):
    short = tagger.score_candidate_match("G", "Parisienne Walkways", 200, "Gary Moore", "Parisienne Walkways", 200)
    assert short == 48


@pytest.mark.parametrize(
    "query, cand, expected",
    [
        ("十年", "十年", 100),
        ("十年(國語版)", "十年(國語版)", 100),
        ("十年", "十年(國語版)", 0),
        ("十年(國語版)", "十年(粵語版)", 0),
    ],
)
def test_score_language_versions(tagger, query, cand, expected):
    assert tagger.score_candidate_match("陳奕迅", query, 200, "陳奕迅", cand, 200) == expected


@pytest.mark.parametrize("edition", ["Demo", "Live", "Karaoke"])
def test_score_unwanted_edition_stays_below_ok(tagger, edition):
    suffixed = tagger.score_candidate_match(
        "Coldplay", "Somewhere Only We Know", 200, "Coldplay", f"Somewhere Only We Know ({edition})", 200
    )
    assert suffixed < 70
    # The noise tag is stripped for title comparison, so only the edition cap keeps this under 70.
    capped = tagger.score_candidate_match(
        "Coldplay", "Yellow", 200, "Coldplay", f"Yellow (Official {edition} Video)", 200
    )
    assert capped == 69


def test_score_cjk_latin_alias_capped_at_68(tagger):
    assert tagger.score_candidate_match("陳奕迅", "富士山下", 200, "Eason Chan", "富士山下", 200) == 68


# --- parse_selection_indices --------------------------------------------------
def test_selection_ranges_and_exclusion(tagger):
    assert tagger.parse_selection_indices("1,3-5", 6) == [0, 2, 3, 4]
    assert tagger.parse_selection_indices("all-2,4", 5) == [0, 2, 4]


@pytest.mark.parametrize("bad", ["", "  ", "abc", "1,,2", "3-1", "0", "7", "2-9", "all-", "all-9", "1-2-3"])
def test_selection_invalid_returns_none(tagger, bad):
    assert tagger.parse_selection_indices(bad, 6) is None


# --- clean_lyrics_text --------------------------------------------------------
def test_lyrics_strip_timestamps_and_headers(tagger):
    raw = "[ti:Song]\n[ar:Someone]\n[00:01.00]line one\n[00:05.50]<00:05.600>line two"
    assert tagger.clean_lyrics_text(raw) == "line one\nline two"


@pytest.mark.parametrize("raw", ["", "纯音乐，请欣赏", "[00:00.00]暫無歌詞"])
def test_lyrics_instrumental_placeholder_rejected(tagger, raw):
    assert tagger.clean_lyrics_text(raw) == ""


def test_lyrics_simplified_converted_to_traditional(tagger):
    assert tagger.clean_lyrics_text("爱无声\n梦会飞", convert_to_trad=True) == "愛無聲\n夢會飛"


def test_lyrics_already_traditional_not_converted(tagger, monkeypatch):
    class Mangler:
        def convert(self, text):
            # Stands in for s2hk rewriting a regional variant in Traditional text.
            return text.replace("裡", "裏")

    monkeypatch.setattr(tagger, "_CC_S2T", Mangler())
    sample = "夢裡聽風聲\n誰會記得愛"
    assert tagger.clean_lyrics_text(sample, convert_to_trad=True) == sample


def test_lyrics_japanese_never_converted(tagger):
    sample = "梦の中で"
    assert tagger.clean_lyrics_text(sample, convert_to_trad=True) == sample


# --- extract_composer_and_clean_credits ---------------------------------------
def test_composer_header_extracted_and_stripped(tagger):
    composer, body = tagger.extract_composer_and_clean_credits("作詞：林夕\n作曲：陳輝陽\n\n第一句歌詞")
    assert composer == "陳輝陽"
    assert body == "第一句歌詞"


def test_composer_title_line_before_credits(tagger):
    raw = "富士山下 - 陳奕迅\n作詞：林夕\n監唱：梁榮駿\n作曲：澤日生\n第一句"
    composer, body = tagger.extract_composer_and_clean_credits(raw)
    assert composer == "澤日生"
    assert "作詞" not in body and "作曲" not in body


def test_composer_late_body_line_not_deleted(tagger):
    lines = [f"歌詞第{i}句" for i in range(30)] + ["曲：終人散了"]
    composer, body = tagger.extract_composer_and_clean_credits("\n".join(lines))
    assert composer == ""
    assert "曲：終人散了" in body


def test_composer_early_body_line_after_credit_block_not_deleted(tagger):
    raw = "作詞：林夕\n第一句歌詞\n曲：終人散了\n最後一句"
    composer, body = tagger.extract_composer_and_clean_credits(raw)
    assert composer == ""
    assert body == "第一句歌詞\n曲：終人散了\n最後一句"


@pytest.mark.parametrize("placeholder", ["未知", "佚名", "N/A", "-"])
def test_composer_placeholders_rejected(tagger, placeholder):
    composer, _ = tagger.extract_composer_and_clean_credits(f"作曲：{placeholder}\n\n歌詞")
    assert composer == ""


# --- _merge_fill_empty_only / _is_noop_update ---------------------------------
def test_merge_keeps_track_pair_together(tagger):
    current = {"title": "Local", "artist": "", "track_number": 3, "track_count": 0}
    fetched = {"title": "Online", "artist": "Online Artist", "track_number": 7, "track_count": 12}
    merged = tagger._merge_fill_empty_only(current, fetched)
    assert merged["title"] == "Local"
    assert merged["artist"] == "Online Artist"
    assert (merged["track_number"], merged["track_count"]) == (3, 0)


def test_merge_replaces_junk_values(tagger):
    merged = tagger._merge_fill_empty_only({"artist": "Unknown Artist"}, {"artist": "Beyond"})
    assert merged["artist"] == "Beyond"


def test_noop_update(tagger):
    current = {"title": "A", "artist": "B", "has_lyrics": True, "lyrics": "la", "track_number": 1, "track_count": 2}
    meta = {"title": "A", "artist": "B", "track_number": 1, "track_count": 2}
    assert tagger._is_noop_update(current, meta, None, "la") is True
    assert tagger._is_noop_update(current, meta, b"art", "") is False
    assert tagger._is_noop_update(current, meta, None, "different") is False
    assert tagger._is_noop_update(current, {**meta, "title": "C"}, None, "") is False
    assert tagger._is_noop_update(current, {**meta, "track_count": 3}, None, "") is False
    assert tagger._is_noop_update({**current, "has_lyrics": False}, meta, None, "la") is False


# --- apply_genre_policy / CLI parsing -----------------------------------------
def test_genre_policy(tagger):
    assert tagger.apply_genre_policy("Local", "粵語流行樂", "keep_existing") == "Local"
    assert tagger.apply_genre_policy("", "Pop", "keep_existing") == "Pop"
    assert tagger.apply_genre_policy("Local", "粵語流行樂", "store") == "粵語流行樂"
    assert tagger.apply_genre_policy("Local", "粵語流行樂", "normalize_en") == "Cantopop"
    assert tagger.apply_genre_policy("Local", "Rock", "normalize_en") == "Rock"
    assert tagger.apply_genre_policy("", "廣東歌/香港流行樂", "normalize_en") == "Cantopop"


def test_parse_since_arg(tagger):
    now = datetime.now()
    assert tagger.parse_since_arg("today") == datetime(now.year, now.month, now.day)
    assert tagger.parse_since_arg("2026-01-02") == datetime(2026, 1, 2)
    delta = datetime.now() - tagger.parse_since_arg("7d")
    assert timedelta(days=7) <= delta < timedelta(days=7, seconds=5)
    with pytest.raises(ValueError):
        tagger.parse_since_arg("last week")


def test_arg_parser(tagger):
    args = tagger.build_arg_parser().parse_args(
        ["--source", "folder", "--folder", "x", "--since", "7d", "--limit", "2",
         "--fill-empty", "--no-musicbrainz", "--dry-run-only", "--verbose"]
    )
    assert (args.source, args.folder, args.since, args.limit) == ("folder", "x", "7d", 2)
    assert args.fill_empty and args.no_musicbrainz and args.dry_run_only and args.verbose
    defaults = tagger.build_arg_parser().parse_args([])
    assert defaults.source is None and defaults.dry_run_only is False and defaults.restore is None
    with pytest.raises(SystemExit):
        tagger.build_arg_parser().parse_args(["--source", "spotify"])
