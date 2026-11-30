"""Tag page workflow and window wiring, with all lookups stubbed."""
import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "__file__", str(tmp_path / f"{name}.py"))
    return module


@pytest.fixture
def modules(tagger, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "itunes_auto_music_tagger_importer_phase3A_fixed", tagger)
    _load("cloud_art_sync", monkeypatch, tmp_path)
    tag = _load("gui_tag", monkeypatch, tmp_path)
    gui = _load("tagger_gui", monkeypatch, tmp_path)

    music = tmp_path / "music"
    music.mkdir()
    for name in ("Artist - high.mp3", "Artist - low.mp3", "Artist - none.mp3"):
        (music / name).write_bytes(b"audio")

    def metadata(artist, title, *args, **kwargs):
        if title in ("none", "Artist"):  # "Artist" is the swapped 'Title - Artist' retry
            return None
        return {
            "title": title.upper(), "artist": artist, "album_artist": artist, "album": "Album", "composer": "",
            "genre": "Pop", "year": "2020", "confidence": 60 if title == "low" else 95, "source": "stub",
            "artwork_url": "", "alternatives": [],
        }

    monkeypatch.setattr(tagger, "fetch_itunes_metadata", metadata)
    monkeypatch.setattr(tagger, "fetch_lyrics", lambda *a, **k: ("歌詞", "LRCLIB"))
    monkeypatch.setattr(tagger, "fetch_artwork_bytes", lambda *a, **k: None)
    options = {**tag.DEFAULT_OPTIONS, "source": "folder", "folder": str(music), "limit": 0, "musicbrainz": False}
    return tag, gui, options


def never():
    return False


def test_options_round_trip_and_invalid_values(modules):
    tag, _, _ = modules
    assert tag.load_options() == tag.DEFAULT_OPTIONS
    tag.save_options({**tag.DEFAULT_OPTIONS, "limit": 7, "trad_lyrics": False})
    assert tag.load_options()["limit"] == 7 and tag.load_options()["trad_lyrics"] is False
    bad = tag.clean_options({"source": "x", "limit": -3, "fill_empty": "yes", "date_choice": "never"})
    assert bad == {**tag.DEFAULT_OPTIONS, "limit": 0}
    assert tag.cutoff_from_options({"date_choice": "custom", "custom_date": "2026-10-30"}) == datetime(2026, 10, 30)
    with pytest.raises(ValueError):
        tag.cutoff_from_options({"date_choice": "custom", "custom_date": "30/10"})


def test_scan_applies_filters_and_limit(modules, tagger, monkeypatch):
    tag, _, options = modules
    assert len(tag.scan_songs(options)) == 3
    assert len(tag.scan_songs({**options, "limit": 2})) == 2
    real = tagger.read_current_tags
    monkeypatch.setattr(tagger, "read_current_tags", lambda p: {**real(p), "tagger_marker": "v4"})
    assert tag.scan_songs(options) == []
    assert len(tag.scan_songs({**options, "skip_marker": False})) == 3
    with pytest.raises(ValueError):
        tag.scan_songs({**options, "folder": ""})


def test_scan_xml_setting_is_restored(modules, tagger, monkeypatch):
    tag, _, options = modules
    seen = []
    monkeypatch.setattr(tagger, "USE_ITUNES_XML", True)
    monkeypatch.setattr(
        tagger, "get_itunes_tracks_by_date_added", lambda c: seen.append(tagger.USE_ITUNES_XML) or []
    )
    tag.scan_songs({**options, "source": "itunes", "use_xml": False})
    assert seen == [False] and tagger.USE_ITUNES_XML is True


def test_search_then_retry_then_apply(modules, tagger, monkeypatch):
    tag, _, options = modules
    result = tag.search_songs(tag.scan_songs(options), options, never)
    assert sorted(i["meta"]["title"] for i in result["plan"]) == ["HIGH", "LOW"]
    assert len(result["failed"]) == 1 and not result["stopped"]

    retried = tag.retry_song(result["failed"][0], "Artist - found", options)
    assert retried["plan"][0]["meta"]["title"] == "FOUND"

    written = []
    monkeypatch.setattr(tagger, "write_tags_to_file", lambda path, *a, **k: written.append(path) or True)
    monkeypatch.setattr(tagger, "verify_written_tags", lambda *a: [])
    chosen = result["plan"][:1]
    outcome = tag.apply_songs(chosen, result["plan"], result["failed"], [], never, lambda p: "n")
    assert written == [chosen[0]["path"]] and outcome["applied"] == chosen and outcome["backup"].exists()


def test_search_stop_keeps_partial_results(modules):
    tag, _, options = modules
    checks = iter([False, True])
    result = tag.search_songs(tag.scan_songs(options), options, lambda: next(checks))
    assert result["stopped"] and len(result["plan"]) + len(result["failed"]) == 1


def test_apply_without_backup_needs_confirmation(modules, tagger, monkeypatch):
    tag, _, _ = modules
    monkeypatch.setattr(tagger, "save_metadata_backup", lambda items: None)
    monkeypatch.setattr(tagger, "write_tags_to_file", lambda *a, **k: pytest.fail("must not write"))
    outcome = tag.apply_songs([{"path": Path("a")}], [], [], [], never, lambda prompt: "n")
    assert outcome["aborted"] and outcome["applied"] == []


def test_edit_item_validates_before_changing(modules):
    tag, _, _ = modules
    item = {"meta": {"title": "A", "track_number": 1}}
    for bad in ({"title": " "}, {"title": "B", "track_number": "x"}):
        with pytest.raises(ValueError):
            tag.edit_item(item, bad)
        assert item["meta"] == {"title": "A", "track_number": 1}
    tag.edit_item(item, {"title": "B", "track_number": "", "album": "C"})
    assert item["meta"] == {"title": "B", "track_number": 0, "album": "C"}


def test_known_console_prompts_have_buttons(modules):
    _, gui, _ = modules
    for prompt, default in (
        ("Choose: [x] use XML anyway / [c] use COM scan (slower) [default: c]: ", "c"),
        ("Switch to COM scan (slower, always current)? (y/n) [default: y]: ", "y"),
        ("      Action: [u] update existing track / [i] import as new / [s] skip: ", "s"),
        ("Could not save backup. Continue without backup? (y/n)", "n"),
    ):
        buttons, fallback = gui.find_question(prompt)
        assert buttons and fallback == default
    assert gui.find_question("Something else?") == (None, "")


def test_window_search_check_apply_and_prompt(modules, tagger, monkeypatch):
    tag, gui, options = modules
    tag.save_options(options)
    try:
        root = gui.tk.Tk()
    except gui.tk.TclError as e:
        pytest.skip(f"No display: {e}")
    root.withdraw()
    monkeypatch.setattr(gui, "pythoncom", None)
    monkeypatch.setattr(tag.messagebox, "askyesno", lambda *a: True)
    monkeypatch.setattr(tag.messagebox, "showerror", lambda *a: pytest.fail(str(a)))
    written, answers = [], []
    monkeypatch.setattr(tagger, "write_tags_to_file", lambda path, *a, **k: written.append(path.name) or True)
    monkeypatch.setattr(tagger, "verify_written_tags", lambda *a: [])
    monkeypatch.setattr(
        tagger, "sync_with_windows_itunes",
        lambda *a, **k: answers.append(tagger.input("Action: [u] update existing track / [i] / [s]: ")),
    )
    try:
        app = gui.App(root)
        monkeypatch.setattr(app, "show_question", lambda prompt: "u")

        def finish():
            for _ in range(500):
                app._poll()
                if not app.is_busy() and app.messages.empty():
                    return
                app.worker.join(timeout=0.02)
            pytest.fail("worker did not finish")

        page = app.tag
        page.search()
        assert str(app.start_button["state"]) == "disabled"
        finish()
        assert len(page.plan) == 2 and len(page.failed) == 1
        assert len(page.checked) == 1  # only the confident match is ticked by default
        assert len(page.tree.get_children()) == 3

        page.tree.selection_set("p0")
        page._show_detail()
        assert "檔案" in page.detail.get("1.0", "end")

        page.check_where(lambda item: True)
        page.apply()
        finish()
        assert sorted(written) == ["Artist - high.mp3", "Artist - low.mp3"]
        assert answers == ["u"] and page.plan == []
        assert "input" not in vars(tagger)
        assert str(app.tag.busy_widgets[0]["state"]) == "normal"

        page.vars["limit"].set("9")
        assert tag.load_options()["limit"] == 9
    finally:
        root.destroy()
