"""Verification of network fallbacks, threading, preview/approval paths, caches and the main flow."""
import csv
import json
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

    def close(self):
        pass


def _inputs(monkeypatch, answers):
    """Feeds input() from a list and records every prompt that was shown."""
    queue = list(answers)
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        assert queue, f"Unexpected extra prompt: {prompt!r}"
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


def _current(**overrides):
    base = {
        "title": "", "artist": "", "album_artist": "", "album": "", "composer": "", "genre": "",
        "year": "", "track_number": 0, "track_count": 0, "disc_number": 0, "disc_count": 0,
        "has_art": False, "has_lyrics": False, "tagger_marker": "", "duration_sec": 200.0,
    }
    base.update(overrides)
    return base


def _meta(**overrides):
    base = {
        "title": "富士山下", "artist": "陳奕迅", "album_artist": "陳奕迅", "album": "What's Going On",
        "collection_id": 0, "composer": "", "genre": "Cantopop", "year": "2006", "track_number": 1,
        "track_count": 10, "disc_number": 1, "disc_count": 1, "artwork_url": "",
        "artwork_url_fallback": "", "confidence": 100, "source": "iTunes (HK)",
    }
    base.update(overrides)
    return base


def _item(path, **meta):
    return {
        "path": path, "date_added": datetime(2026, 1, 1, 12, 0), "itunes_track": None,
        "itunes_persistent_id": None, "current": _current(), "meta": _meta(**meta),
        "artwork_bytes": None, "lyrics": "",
    }


# --- Task D1: LRCLIB exact result must be verified ----------------------------
def _lyrics_router(tagger, exact, search, calls):
    def fake_get(url, params=None, **kwargs):
        calls.append((url, dict(params or {})))
        if url.endswith("/api/get"):
            result = exact(params)
            if isinstance(result, Exception):
                raise result
            return FakeResponse(result)
        if url.endswith("/api/search"):
            return FakeResponse(search)
        return FakeResponse({"result": {"songs": []}})

    return fake_get


@pytest.mark.parametrize(
    "bad",
    [
        {"trackName": "Different", "artistName": "Nobody", "duration": 200},
        {"trackName": "富士山下", "artistName": "陳奕迅", "duration": 230},
    ],
)
def test_lrclib_exact_rejects_wrong_song_or_duration(tagger, monkeypatch, bad):
    calls = []
    exact = {**bad, "plainLyrics": "wrong lyrics"}
    monkeypatch.setattr(tagger, "get_with_retry", _lyrics_router(tagger, lambda p: exact, [], calls))
    assert tagger.fetch_lyrics("陳奕迅", "富士山下", 200) == ("", "")
    assert any(url.endswith("/api/search") for url, _ in calls)


def test_lrclib_exact_accepts_verified_result(tagger, monkeypatch):
    exact = {"trackName": "富士山下", "artistName": "陳奕迅", "duration": 201, "plainLyrics": "good"}
    monkeypatch.setattr(tagger, "get_with_retry", _lyrics_router(tagger, lambda p: exact, [], []))
    assert tagger.fetch_lyrics("陳奕迅", "富士山下", 200) == ("good", "LRCLIB")


def test_lrclib_retries_without_duration_on_404(tagger, monkeypatch):
    calls = []

    def exact(params):
        if "duration" in params:
            return tagger.requests.HTTPError("404", response=FakeResponse({}, status=404))
        return {"trackName": "富士山下", "artistName": "陳奕迅", "duration": 200, "plainLyrics": "good"}

    monkeypatch.setattr(tagger, "get_with_retry", _lyrics_router(tagger, exact, [], calls))
    assert tagger.fetch_lyrics("陳奕迅", "富士山下", 200) == ("good", "LRCLIB")
    assert [("duration" in p) for _, p in calls] == [True, False]


def test_netease_uses_the_plain_json_search_endpoint(tagger, monkeypatch):
    urls = []

    def fake_get(url, **kwargs):
        urls.append(url)
        if url.endswith("/song/lyric"):
            return FakeResponse({"lrc": {"lyric": "[00:01.00]歌詞"}})
        song = {"id": 1, "name": "富士山下", "artists": [{"name": "陳奕迅"}], "duration": 200000}
        return FakeResponse({"result": {"songs": [song]}})

    monkeypatch.setattr(tagger, "get_with_retry", fake_get)
    assert tagger._fetch_netease_lyrics("陳奕迅", "富士山下", 200) == "歌詞"
    assert urls[0] == f"{tagger.NETEASE_API_BASE}/search/get"


# --- Task D3: MusicBrainz -----------------------------------------------------
def _mb_recording():
    return {
        "id": "rec1", "title": "富士山下", "length": 200000,
        "artist-credit": [{"name": "陳奕迅"}],
        "releases": [
            {"id": "rel1", "status": "Official", "date": "2008-01-01"},
            {"id": "rel2", "status": "Official", "date": "2006-05-01"},
        ],
    }


def test_musicbrainz_negative_cache(tagger, monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResponse({"recordings": []})

    monkeypatch.setattr(tagger, "get_with_retry", fake_get)
    for _ in range(3):
        assert tagger.fetch_musicbrainz_credits("A", "Missing") == {"composer": "", "year": "", "artwork_url": ""}
    assert len(calls) == 1


def test_musicbrainz_errors_are_not_negative_cached(tagger, monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        raise tagger.requests.RequestException("offline")

    monkeypatch.setattr(tagger, "get_with_retry", fake_get)
    tagger.fetch_musicbrainz_credits("A", "B")
    tagger.fetch_musicbrainz_credits("A", "B")
    assert len(calls) == 2


@pytest.mark.parametrize("enabled, expected_heads", [(True, 1), (False, 0)])
def test_cover_art_archive_switch_and_pacing(tagger, monkeypatch, enabled, expected_heads):
    heads, paced = [], []

    class Session:
        def get(self, url, **kwargs):
            if url.endswith("/recording/"):
                return FakeResponse({"recordings": [_mb_recording()]})
            return FakeResponse({"relations": [{"type": "composer", "artist": {"name": "澤日生"}}]})

        def head(self, url, **kwargs):
            assert paced[-1] == url, "HEAD must be paced immediately before it is sent"
            heads.append(url)
            return FakeResponse({})

    monkeypatch.setattr(tagger, "SESSION", Session())
    monkeypatch.setattr(tagger, "_pace_host", paced.append)
    monkeypatch.setattr(tagger, "ENABLE_COVER_ART_ARCHIVE", enabled)
    result = tagger.fetch_musicbrainz_credits("陳奕迅", "富士山下", 200)
    assert result["composer"] == "澤日生" and result["year"] == "2006"
    assert len(heads) == expected_heads
    assert bool(result["artwork_url"]) is enabled
    assert len(paced) == 2 + expected_heads


def test_pace_host_spaces_requests_by_at_least_one_second(tagger, monkeypatch):
    clock = [100.0]
    slept = []
    monkeypatch.setattr(tagger.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(tagger.time, "sleep", slept.append)
    for host in ("musicbrainz.org", "coverartarchive.org"):
        slept.clear()
        for _ in range(3):
            tagger._pace_host(f"https://{host}/x")
        assert slept == pytest.approx([1.05, 2.10])


# --- Task D4: Deezer ----------------------------------------------------------
def _deezer_item(item_id, album):
    return {
        "id": item_id, "title": "Song", "duration": 200, "artist": {"name": "Artist"},
        "album": {"id": item_id, "title": album, "cover_xl": f"https://x/{item_id}.jpg"},
    }


def test_deezer_works_without_search_detail_fields_and_penalizes_compilations(tagger, monkeypatch):
    search = {"data": [_deezer_item(1, "Greatest Hits"), _deezer_item(2, "Studio Album")]}
    monkeypatch.setattr(tagger, "DEEZER_FETCH_DETAILS", False)
    monkeypatch.setattr(tagger, "get_with_retry", lambda url, **k: FakeResponse(search))
    meta = tagger.fetch_deezer_metadata("Artist", "Song", 200)
    assert meta["album"] == "Studio Album"
    assert (meta["track_number"], meta["disc_number"], meta["year"]) == (0, 0, "")
    assert [a["album"] for a in meta["alternatives"]] == ["Greatest Hits"]


def test_deezer_detail_calls_supply_track_and_year(tagger, monkeypatch):
    def fake_get(url, **kwargs):
        if url.endswith("/search"):
            return FakeResponse({"data": [_deezer_item(2, "Studio Album")]})
        if "/track/" in url:
            return FakeResponse({"track_position": 4, "disk_number": 1, "release_date": "2001-02-03"})
        return FakeResponse({"nb_tracks": 11, "genres": {"data": [{"name": "Pop"}]}})

    monkeypatch.setattr(tagger, "get_with_retry", fake_get)
    meta = tagger.fetch_deezer_metadata("Artist", "Song", 200)
    assert (meta["track_number"], meta["track_count"], meta["year"], meta["genre"]) == (4, 11, "2001", "Pop")


# --- iTunes waterfall and caches ----------------------------------------------
def _itunes_item(album, collection_id, date="2006-01-01"):
    return {
        "trackName": "富士山下", "artistName": "陳奕迅", "collectionName": album, "collectionId": collection_id,
        "trackTimeMillis": 200000, "releaseDate": date, "artworkUrl100": "https://x/100x100bb.jpg",
    }


def test_itunes_ranks_studio_album_and_stops_at_first_confident_storefront(tagger, monkeypatch):
    countries = []

    def search(term, country):
        countries.append(country)
        return [_itunes_item("陳奕迅 精選", 1), _itunes_item("What's Going On", 2)]

    monkeypatch.setattr(tagger, "_search_itunes_storefront", search)
    meta = tagger.fetch_itunes_metadata("陳奕迅", "富士山下", 200)
    assert meta["album"] == "What's Going On"
    assert meta["artwork_url"].endswith("1000x1000bb.jpg")
    assert [a["album"] for a in meta["alternatives"]] == ["陳奕迅 精選"]
    assert countries == ["hk"]


def test_itunes_title_only_retry_on_first_storefront(tagger, monkeypatch):
    terms = []

    def search(term, country):
        terms.append(term)
        return [_itunes_item("Album", 2)] if term == "富士山下" else []

    monkeypatch.setattr(tagger, "_search_itunes_storefront", search)
    assert tagger.fetch_itunes_metadata("陳奕迅", "富士山下", 200)["album"] == "Album"
    assert terms == ["陳奕迅 富士山下", "富士山下"]


def test_itunes_disk_cache_survives_a_restart_and_expires(tagger, monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResponse({"results": [{"trackName": "x"}]})

    def forget_memory():
        tagger._ITUNES_SEARCH_CACHE.clear()
        monkeypatch.setattr(tagger, "_ITUNES_DISK_CACHE_MEM", None)

    monkeypatch.setattr(tagger, "get_with_retry", fake_get)
    tagger._search_itunes_storefront("Term", "hk")
    tagger._flush_itunes_disk_cache()
    assert tagger.ITUNES_DISK_CACHE_PATH.exists()

    forget_memory()
    assert tagger._search_itunes_storefront("term ", "HK") == [{"trackName": "x"}]
    assert len(calls) == 1

    forget_memory()
    later = tagger.time.time() + tagger.ITUNES_DISK_CACHE_TTL_SEC + 1
    monkeypatch.setattr(tagger.time, "time", lambda: later)
    tagger._search_itunes_storefront("term", "hk")
    assert len(calls) == 2


def test_itunes_disk_cache_tolerates_corruption_and_skips_empty(tagger, monkeypatch):
    tagger.ITUNES_DISK_CACHE_PATH.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(tagger, "get_with_retry", lambda url, **k: FakeResponse({"results": []}))
    assert tagger._search_itunes_storefront("term", "hk") == []
    tagger._flush_itunes_disk_cache()
    assert tagger.ITUNES_DISK_CACHE_PATH.read_text(encoding="utf-8") == "{not json"


# --- Task D5: parallel enrichment ---------------------------------------------
def test_worker_exception_does_not_kill_batch_and_apple_stays_on_main_thread(tagger, monkeypatch, tmp_path):
    apple_threads = []

    def metadata(artist, title, duration, preferred_collection_id=None):
        apple_threads.append(threading.current_thread())
        return _meta(title=title, artist=artist, album_artist=artist)

    def lyrics(artist, title, *args, **kwargs):
        if title == "bad":
            raise RuntimeError("worker boom")
        return "line", "LRCLIB"

    monkeypatch.setattr(tagger, "ENABLE_PARALLEL_ENRICHMENT", True)
    monkeypatch.setattr(tagger, "fetch_itunes_metadata", metadata)
    monkeypatch.setattr(tagger, "fetch_lyrics", lyrics)
    monkeypatch.setattr(tagger, "fetch_artwork_bytes", lambda *a, **k: None)
    entries = [
        {"path": tmp_path / f"Artist - {name}.mp3", "date_added": datetime.now(), "current_tags": _current()}
        for name in ("first", "bad", "last")
    ]
    plan, failed, errors = tagger.process_candidate_batch(entries, use_musicbrainz=False)
    assert [p["meta"]["title"] for p in plan] == ["first", "last"]
    assert errors == [entries[1]] and failed == []
    assert set(apple_threads) == {threading.main_thread()}
    cached = json.loads(tagger.RESUME_CACHE_PATH.read_text(encoding="utf-8"))
    assert len(cached["entries"]) == 2


# --- Task D6: preview, approval helpers, exports ------------------------------
def test_select_alternative_candidate(tagger, monkeypatch, tmp_path):
    monkeypatch.setattr(tagger, "fetch_artwork_bytes", lambda *a, **k: None)
    monkeypatch.setattr(tagger, "fetch_lyrics", lambda *a, **k: ("作曲：澤日生\n\n歌詞", "LRCLIB"))
    alts = [_meta(album="Alt A", confidence=60), _meta(album="Alt B", confidence=55)]
    item = _item(tmp_path / "a.mp3", album="Primary", confidence=65, alternatives=alts)

    assert tagger._select_alternative_candidate(item, 1, False, False) is True
    assert item["meta"]["album"] == "Alt B"
    assert [a["album"] for a in item["meta"]["alternatives"]] == ["Primary", "Alt A"]
    assert item["meta"]["composer"] == "澤日生" and item["lyrics"] == "歌詞"
    assert tagger._select_alternative_candidate(item, 2, False, False) is False


def test_select_alternative_respects_fill_empty(tagger, monkeypatch, tmp_path):
    def forbidden(*a, **k):
        raise AssertionError("must not fetch over existing art or lyrics")

    monkeypatch.setattr(tagger, "fetch_artwork_bytes", forbidden)
    monkeypatch.setattr(tagger, "fetch_lyrics", forbidden)
    item = _item(tmp_path / "a.mp3", alternatives=[_meta(album="Alt")])
    item["current"] = _current(album="Mine", has_art=True, has_lyrics=True)
    assert tagger._select_alternative_candidate(item, 0, True, False) is True
    assert item["meta"]["album"] == "Mine"
    assert len(item["meta"]["alternatives"]) == 1


@pytest.mark.parametrize(
    "answers, field, expected",
    [
        (["1", "New Title"], "title", "New Title"),
        (["year", "1999"], "year", "1999"),
        (["track_number", "5"], "track_number", 5),
    ],
)
def test_edit_item(tagger, monkeypatch, tmp_path, answers, field, expected):
    _inputs(monkeypatch, answers)
    item = _item(tmp_path / "a.mp3")
    assert tagger._edit_plan_item_interactive(item) is True
    assert item["meta"][field] == expected


@pytest.mark.parametrize(
    "answers", [[""], ["99"], ["nope"], ["track_number", "x"], ["title", ""], ["artist", "  "]]
)
def test_edit_item_rejects_bad_input_without_changes(tagger, monkeypatch, tmp_path, answers):
    _inputs(monkeypatch, answers)
    item = _item(tmp_path / "a.mp3")
    before = dict(item["meta"])
    assert tagger._edit_plan_item_interactive(item) is False
    assert item["meta"] == before


def test_preview_full_and_compact(tagger, tmp_path, caplog):
    tagger.LOGGER.propagate = True
    item = _item(tmp_path / "a.mp3", confidence=60, alternatives=[_meta(album="Alt A")])
    item["current"] = _current(title="富士山下", artist="陳奕迅")
    with caplog.at_level("INFO", logger=tagger.LOGGER.name):
        tagger.display_dry_run_preview([item])
        full = caplog.text
        caplog.clear()
        tagger.display_dry_run_preview([item], compact=True)
        compact = caplog.text
    assert "[? LOW CONFIDENCE]" in full and "[1a]" in full
    assert "Title       :" in full
    assert "Title       :" not in compact and "Album       :" in compact


def test_export_csv(tagger, tmp_path):
    item = _item(tmp_path / "a.mp3", title='A, "quoted" title')
    out = tagger.export_preview_csv([item])
    assert out.parent == tmp_path / "reports"
    with out.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[1][5] == 'A, "quoted" title'
    assert len(rows[0]) == len(rows[1])


def test_export_html_escapes_untrusted_text(tagger, tmp_path):
    nasty = "<script>alert('x')</script> & \"q\""
    item = _item(tmp_path / "a&b.mp3", title=nasty, artist=nasty, album=nasty, source=nasty, genre=nasty)
    doc = tagger.export_preview_html([item], tmp_path / "out.html").read_text(encoding="utf-8")
    assert "<script>" not in doc
    assert "&lt;script&gt;" in doc and "a&amp;b.mp3" in doc and "&quot;q&quot;" in doc


def test_final_summary_report(tagger, tmp_path):
    assert tagger.write_final_summary_report([], [], 0, [], [], [], []) is None
    low = _item(tmp_path / "low.mp3", confidence=50)
    out = tagger.write_final_summary_report(
        [], [("w.mp3", "locked")], 1, [("v.mp3", ["x"])],
        [{"path": tmp_path / "u.mp3"}], [{"path": tmp_path / "e.mp3"}], [low],
    )
    with out.open(encoding="utf-8-sig", newline="") as fh:
        categories = [row[0] for row in csv.reader(fh)][1:]
    assert categories == ["unmatched", "lookup_error", "write_failed", "low_confidence"]


# --- XML staleness ------------------------------------------------------------
def _write_xml(tmp_path):
    import plistlib

    xml = tmp_path / "iTunes Music Library.xml"
    xml.write_bytes(plistlib.dumps({"Tracks": {}}))
    return xml


def test_today_only_does_not_flag_a_freshly_written_xml(tagger, monkeypatch, tmp_path):
    xml = _write_xml(tmp_path)
    monkeypatch.setattr(tagger, "HAS_WIN32", False)
    prompts = _inputs(monkeypatch, [])
    now = datetime.now()
    assert tagger.get_itunes_tracks_from_xml(datetime(now.year, now.month, now.day), xml) == []
    assert prompts == []


def test_xml_older_than_cutoff_window_still_prompts(tagger, monkeypatch, tmp_path):
    import os

    xml = _write_xml(tmp_path)
    old = (datetime.now() - timedelta(days=3)).timestamp()
    os.utime(xml, (old, old))
    monkeypatch.setattr(tagger, "HAS_WIN32", False)
    prompts = _inputs(monkeypatch, [""])
    now = datetime.now()
    assert tagger.get_itunes_tracks_from_xml(datetime(now.year, now.month, now.day), xml) is None
    assert "[default: c]" in prompts[0]


# --- main() end to end (folder source) ----------------------------------------
@pytest.fixture
def flow(tagger, monkeypatch, tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    song = music / "陳奕迅 - 富士山下.mp3"
    song.write_bytes(b"not real audio")
    written = []
    monkeypatch.setattr(tagger, "fetch_itunes_metadata", lambda *a, **k: _meta(confidence=60))
    monkeypatch.setattr(tagger, "fetch_lyrics", lambda *a, **k: ("歌詞", "LRCLIB"))
    monkeypatch.setattr(tagger, "fetch_artwork_bytes", lambda *a, **k: None)
    monkeypatch.setattr(tagger, "write_tags_to_file", lambda path, *a, **k: written.append(path) or True)
    monkeypatch.setattr(tagger, "verify_written_tags", lambda *a: [])
    monkeypatch.setattr(tagger, "setup_logging", lambda verbose=False: None)
    return tagger, music, song, written


def test_main_dry_run_modifies_nothing(flow, monkeypatch):
    tagger, music, song, written = flow
    monkeypatch.setattr(
        sys, "argv",
        ["x", "--folder", str(music), "--since", "7d", "--limit", "1", "--no-musicbrainz", "--dry-run-only"],
    )
    _inputs(monkeypatch, ["n", "n", "n", "n"])
    tagger.main()
    assert written == []
    assert song.read_bytes() == b"not real audio"


def test_main_interactive_steps_with_low_confidence_confirmation(flow, monkeypatch, caplog):
    tagger, music, song, written = flow
    monkeypatch.setattr(sys, "argv", ["x"])
    prompts = _inputs(
        monkeypatch,
        [
            "2",              # step 1: folder source
            "1",              # step 2: last 7 days
            str(music), "n", "n",
            "n", "n", "n", "n", "n",  # skip prompts and options
            "1",              # step 3: smoke test
            "ok",             # nothing is >= 70, so this is refused
            "9", "all", "y", "yes",
            "n",              # no iTunes sync
        ],
    )
    tagger.LOGGER.propagate = True
    with caplog.at_level("INFO", logger=tagger.LOGGER.name):
        tagger.main()
    assert written == [song]
    assert "No items met the >= 70% confidence threshold" in caplog.text
    assert any("LOW-CONFIDENCE" in p for p in prompts)
    assert list((music.parent / "tag_backups").glob("backup_tags_*.json"))
