"""Batch cover re-sync, run against in-memory stand-ins for the iTunes COM objects."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
ROOT = Path(__file__).resolve().parent.parent


class Picture:
    def __init__(self, track, data):
        self.track, self.data = track, data

    def Delete(self):
        self.track.log.append("delete")
        self.track.pictures.remove(self)

    def SaveArtworkToFile(self, path):
        Path(path).write_bytes(self.data)


class Track:
    def __init__(self, name, location, covers=1):
        self.Name, self.Artist, self.Location = name, "歌手", location
        self.pictures = [Picture(self, PNG) for _ in range(covers)]
        self.log = []
        self.fail_add = False

    @property
    def Artwork(self):
        track = self

        class Collection:
            Count = len(track.pictures)

            def Item(self, index):
                return track.pictures[index - 1]

        return Collection()

    def AddArtworkFromFile(self, path):
        if self.fail_add:
            raise RuntimeError("not allowed")
        self.log.append("add")
        self.pictures.append(Picture(self, Path(path).read_bytes()))


@pytest.fixture
def env(tagger, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "itunes_auto_music_tagger_importer_phase3A_fixed", tagger)
    spec = importlib.util.spec_from_file_location("cloud_art_sync", ROOT / "cloud_art_sync.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "__file__", str(tmp_path / "cloud_art_sync.py"))

    audio = tmp_path / "a.m4a"
    audio.write_bytes(b"audio")
    tracks = [Track("一", str(audio)), Track("二", str(audio)), Track("無封面", str(audio), covers=0)]

    class Selection:
        Count = len(tracks)

        def Item(self, index):
            return tracks[index - 1]

    class App:
        SelectedTracks = Selection()
        LibraryPlaylist = object()

        def GetITObjectPersistentIDs(self, track):
            return (1, tracks.index(track))

    monkeypatch.setattr(tagger, "HAS_WIN32", True)
    monkeypatch.setattr(tagger.win32com.client, "Dispatch", lambda name: App())
    monkeypatch.setattr(tagger, "_resolve_itunes_track_by_pid", lambda playlist, pid: tracks[pid[1]])
    monkeypatch.setattr(tagger, "_read_all_existing_artworks", lambda path: [])

    def answers(*steps):
        queue = list(steps)

        def fake_input(prompt=""):
            assert queue, f"Unexpected extra prompt: {prompt!r}"
            step = queue.pop(0)
            return step() if callable(step) else step

        monkeypatch.setattr("builtins.input", fake_input)

    def job():
        job_file = next((tmp_path / "tag_backups").glob("cloud_art_*/job.json"))
        return [song["status"] for song in json.loads(job_file.read_text(encoding="utf-8"))["songs"]]

    return script, tracks, answers, job


def remove_download(*tracks):
    def step():
        for track in tracks:
            track.Location = ""
        return ""

    return step


def interrupt():
    raise KeyboardInterrupt


def test_batch_removes_all_pauses_once_then_adds_all(env):
    script, tracks, answers, job = env
    first, second, bare = tracks

    def pause():
        assert first.pictures == [] and second.pictures == []
        return ""

    answers("y", remove_download(first, second, bare), pause)
    assert script.run() == 0
    assert job() == ["done", "done", "skipped"]
    for track in (first, second):
        assert track.log == ["delete", "add"] and track.pictures[0].data == PNG
    assert bare.log == []


def test_downloaded_songs_are_not_touched_when_continuing(env):
    script, tracks, answers, job = env
    first, second, _ = tracks
    answers("y", remove_download(first), "c", "")
    assert script.run() == 0
    assert job() == ["done", "saved", "skipped"]
    assert second.log == []


def test_quit_then_resume(env):
    script, tracks, answers, job = env
    first, second, _ = tracks
    answers("y", "q")
    assert script.run() == 0
    assert job() == ["saved", "saved", "skipped"]
    assert first.log == [] and second.log == []

    answers("y", remove_download(first, second), "")
    assert script.run() == 0
    assert job() == ["done", "done", "skipped"]


def test_interrupt_during_pause_still_adds_covers_back(env):
    script, tracks, answers, job = env
    first, second, _ = tracks
    answers("y", remove_download(first, second), interrupt)
    with pytest.raises(KeyboardInterrupt):
        script.run()
    assert job() == ["done", "done", "skipped"]
    assert len(first.pictures) == len(second.pictures) == 1


def test_failed_add_is_recorded_and_can_be_resumed(env):
    script, tracks, answers, job = env
    first, second, _ = tracks
    second.fail_add = True
    answers("y", remove_download(first, second), "")
    assert script.run() == 1
    assert job() == ["done", "failed", "skipped"]

    # A failed song that was downloaded again is left alone until its download is removed.
    second.fail_add = False
    second.Location = "downloaded again"
    answers("y", "", "q")
    assert script.run() == 1
    answers("y", remove_download(second), "")
    assert script.run() == 0
    assert job() == ["done", "done", "skipped"]


def test_resumed_removed_song_that_is_downloaded_gets_cover_but_stays_pending(env, tmp_path):
    script, tracks, answers, job = env
    first, second, _ = tracks
    answers("y", "q")
    script.run()
    job_file = next((tmp_path / "tag_backups").glob("cloud_art_*/job.json"))
    data = json.loads(job_file.read_text(encoding="utf-8"))
    data["songs"][0]["status"] = "removed"  # as left by a closed window
    job_file.write_text(json.dumps(data), encoding="utf-8")
    first.pictures.clear()

    answers("y", "", "c", "")
    assert script.run() == 0
    assert len(first.pictures) == 1
    assert job() == ["saved", "saved", "skipped"]


def test_nothing_changes_without_confirmation(env):
    script, tracks, answers, _ = env
    answers("n")
    assert script.run() == 0
    assert all(track.log == [] for track in tracks)
