"""GUI logic and window wiring, with stand-ins for iTunes."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
ROOT = Path(__file__).resolve().parent.parent


def _load(name, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gui(tagger, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "itunes_auto_music_tagger_importer_phase3A_fixed", tagger)
    cloud = _load("cloud_art_sync", monkeypatch)
    monkeypatch.setattr(cloud, "__file__", str(tmp_path / "cloud_art_sync.py"))
    module = _load("tagger_gui", monkeypatch)
    monkeypatch.setattr(module, "__file__", str(tmp_path / "tagger_gui.py"))
    return module


class Track:
    def __init__(self, log, number):
        self.log, self.number = log, number
        self.Name, self.Artist, self.Location = f"song{number}", "artist", ""
        self.count = 1

    @property
    def Artwork(self):
        track = self

        class Picture:
            def Delete(self):
                track.count -= 1
                track.log.append(("delete", track.number))

        class Collection:
            Count = track.count

            def Item(self, index):
                return Picture()

        return Collection()

    def AddArtworkFromFile(self, path):
        self.count += 1
        self.log.append(("add", self.number))


@pytest.fixture
def job(gui, tagger, monkeypatch, tmp_path):
    log = []
    tracks = [Track(log, n) for n in range(5)]
    folder = tmp_path / "tag_backups" / "cloud_art_test"
    folder.mkdir(parents=True)
    songs = []
    for n in range(5):
        (folder / f"{n}.png").write_bytes(PNG)
        songs.append({"pid": [1, n], "name": f"song{n}", "artist": "artist",
                      "covers": [f"{n}.png"], "status": "saved", "note": ""})
    gui.cloud.save_job(folder, songs)
    monkeypatch.setattr(tagger, "_resolve_itunes_track_by_pid", lambda playlist, pid: tracks[pid[1]])

    class App:
        LibraryPlaylist = object()

    return App(), folder, songs, tracks, log


SETTINGS = {"batch_size": 2, "wait_after_remove": 30, "wait_after_add": 40}


def test_settings_round_trip_and_bad_values(gui):
    assert gui.load_settings() == gui.DEFAULT_SETTINGS
    gui.save_settings({"batch_size": 25, "wait_after_remove": 200, "wait_after_add": 0})
    assert gui.load_settings() == {"batch_size": 25, "wait_after_remove": 200, "wait_after_add": 0}
    gui.settings_path().write_text('{"batch_size": 0, "wait_after_remove": "x", "wait_after_add": 99999}', "utf-8")
    assert gui.load_settings() == {"batch_size": 1, "wait_after_remove": 120, "wait_after_add": 3600}
    gui.settings_path().write_text("broken", "utf-8")
    assert gui.load_settings() == gui.DEFAULT_SETTINGS


def test_batches_wait_between_remove_and_add(gui, job):
    itunes, folder, songs, tracks, log = job
    tracks[4].Location = "downloaded"
    result = gui.run_cover_batches(
        itunes, folder, songs, SETTINGS, lambda s, label: log.append(("wait", s)), lambda *a: None
    )
    assert log == [
        ("delete", 0), ("delete", 1), ("wait", 30), ("add", 0), ("add", 1), ("wait", 40),
        ("delete", 2), ("delete", 3), ("wait", 30), ("add", 2), ("add", 3),
    ]
    assert result == {"processed": 4, "downloaded": 1, "missing": 0}
    assert [s["status"] for s in songs] == ["done"] * 4 + ["saved"]


@pytest.mark.parametrize(
    "stop_on_wait, expected",
    [
        (1, ["saved"] * 5),                          # during the first removal wait
        (2, ["done", "done", "saved", "saved", "saved"]),  # between batches
    ],
)
def test_stop_restores_covers_and_keeps_unsynced_songs_pending(gui, job, stop_on_wait, expected):
    itunes, folder, songs, tracks, _ = job
    calls = []

    def wait(seconds, label):
        calls.append(seconds)
        if len(calls) == stop_on_wait:
            raise gui.StopRequested()

    with pytest.raises(gui.StopRequested):
        gui.run_cover_batches(itunes, folder, songs, SETTINGS, wait, lambda *a: None)
    assert all(track.count == 1 for track in tracks)
    saved = json.loads((folder / "job.json").read_text("utf-8"))["songs"]
    assert [s["status"] for s in saved] == expected


def test_reset_songs_for_redo(gui, job):
    _, folder, songs, _, _ = job
    songs[0]["status"], songs[1]["status"], songs[2]["status"] = "done", "failed", "skipped"
    songs[2]["covers"] = []
    assert gui.reset_songs(folder, songs, [0, 1, 2, 3]) == 2
    assert [s["status"] for s in songs[:3]] == ["saved", "saved", "skipped"]


def test_window_loads_job_saves_settings_and_runs_worker(gui, job, tagger, monkeypatch):
    itunes, folder, songs, _, _ = job
    try:
        root = gui.tk.Tk()
    except gui.tk.TclError as e:
        pytest.skip(f"No display: {e}")
    root.withdraw()
    shown = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a: shown.append(a))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a: pytest.fail(str(a)))
    monkeypatch.setattr(tagger, "HAS_WIN32", True)
    monkeypatch.setattr(tagger.win32com.client, "Dispatch", lambda name: itunes)
    monkeypatch.setattr(gui, "pythoncom", None)
    try:
        app = gui.App(root)
        assert len(app.tree.get_children()) == 5

        app.setting_vars["batch_size"].set("5")
        app.setting_vars["wait_after_remove"].set("0")
        app.setting_vars["wait_after_add"].set("")  # half typed: keep the last saved value
        app.setting_vars["wait_after_add"].set("0")
        assert gui.load_settings() == {"batch_size": 5, "wait_after_remove": 0, "wait_after_add": 0}

        app.start_sync()
        assert str(app.start_button["state"]) == "disabled"
        app.worker.join(timeout=10)
        app._poll()
        assert str(app.start_button["state"]) == "normal"
        assert app.tree.set("0", "status") == gui.STATUS_LABELS["done"]
        assert shown

        app.tree.selection_set("0", "1")
        app.redo_selected()
        assert app.tree.set("1", "status") == gui.STATUS_LABELS["saved"]
    finally:
        root.destroy()
