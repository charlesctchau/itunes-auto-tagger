#!/usr/bin/env python3
"""
Batch cover re-sync for iTunes Match / Cloud Library.

Artwork changed on a downloaded song may never reach other devices. Removing the
cover and adding it again while the song is NOT downloaded does sync. This script:
  1. Saves the covers of the songs selected in iTunes.
  2. Waits while you choose 'Remove Download' for them in iTunes.
  3. Removes the covers, pauses for the sync, then adds them again.

Progress is stored in tag_backups/cloud_art_*/job.json, so an interrupted run can
be resumed. A song is never changed unless its cover was saved first.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

import itunes_auto_music_tagger_importer_phase3A_fixed as tagger

# saved   : cover stored on disk, song not changed yet
# removed : cover may have been removed and must be added back
# failed  : adding the cover failed
# done    : cover added again
# skipped : no cover could be saved
PENDING = ("saved", "removed", "failed")


def backup_root() -> Path:
    return Path(__file__).resolve().parent / "tag_backups"


def save_job(folder: Path, songs: list[dict]) -> None:
    tagger._write_json_atomic(folder / "job.json", {"songs": songs})


def find_unfinished_job() -> tuple[Path, list[dict]] | None:
    """Returns the newest job that still has pending songs."""
    for job_file in sorted(backup_root().glob("cloud_art_*/job.json"), reverse=True):
        try:
            songs = json.loads(job_file.read_text(encoding="utf-8"))["songs"]
            if any(song["status"] in PENDING for song in songs):
                return job_file.parent, songs
        except Exception as e:
            print(f"[!] Ignoring unreadable job file {job_file}: {e}")
    return None


def selected_tracks(itunes) -> list:
    selection = itunes.SelectedTracks
    if selection is None:
        return []
    return [selection.Item(i) for i in range(1, selection.Count + 1)]


def save_covers(track, folder: Path, prefix: str) -> list[str]:
    """Saves a song's cover images into folder, preferring those embedded in its file."""
    location = getattr(track, "Location", "") or ""
    images: list[bytes] = []
    if location and Path(location).exists():
        images = [art["data"] for art in tagger._read_all_existing_artworks(Path(location))]
    if not any(tagger.detect_image_format(data) for data in images):
        images = []
        for index in range(1, int(track.Artwork.Count) + 1):
            raw = folder / f"{prefix}_{index}.bin"
            track.Artwork.Item(index).SaveArtworkToFile(str(raw))
            images.append(raw.read_bytes())
            raw.unlink()

    names: list[str] = []
    for data in images:
        info = tagger.detect_image_format(data)
        if not info:
            continue
        name = f"{prefix}_{len(names) + 1}{'.png' if info[0] == 'image/png' else '.jpg'}"
        (folder / name).write_bytes(data)
        names.append(name)
    return names


def create_job(itunes) -> tuple[Path, list[dict]] | None:
    """Asks for confirmation, then saves the covers of the currently selected songs as a new job."""
    tracks = selected_tracks(itunes)
    if not tracks:
        print("[Error] Select the songs in iTunes first, then run this again.")
        return None
    print(f"{len(tracks)} song(s) selected in iTunes.")
    if input("Save their covers and start? (y/n): ").strip().lower() not in {"y", "yes"}:
        return None
    return save_selected_covers(itunes, tracks)


def save_selected_covers(itunes, tracks: list) -> tuple[Path, list[dict]] | None:
    """Saves the covers of the given tracks and writes a new job. Changes nothing in iTunes."""
    folder = backup_root() / f"cloud_art_{datetime.now():%Y%m%d_%H%M%S}"
    folder.mkdir(parents=True, exist_ok=True)
    songs: list[dict] = []
    for number, track in enumerate(tracks, start=1):
        song = {"pid": None, "name": "", "artist": "", "covers": [], "status": "skipped", "note": ""}
        try:
            song["name"], song["artist"] = track.Name, track.Artist
            pid = tagger._get_itunes_persistent_id(itunes, track)
            if not pid:
                raise RuntimeError("no iTunes ID")
            song["pid"] = list(pid)
            song["covers"] = save_covers(track, folder, f"{number:04d}")
            if song["covers"]:
                song["status"] = "saved"
            else:
                song["note"] = "no cover found"
        except Exception as e:
            song["note"] = f"{type(e).__name__}: {e}"
        songs.append(song)
        if number % 25 == 0 or number == len(tracks):
            print(f"  ... saved {number}/{len(tracks)}")
    save_job(folder, songs)

    skipped = [song for song in songs if song["status"] == "skipped"]
    if skipped:
        print(f"\n[!] {len(skipped)} song(s) will NOT be touched:")
        for song in skipped:
            print(f"    - {song['artist']} - {song['name']}: {song['note']}")
    if len(skipped) == len(songs):
        return None
    print(f"\n[Saved] Covers and progress: {folder}")
    return folder, songs


def resolve_tracks(itunes, songs: list[dict]) -> dict[int, object]:
    """Maps song index -> iTunes track, by ID and then by a unique selected name and artist."""
    found: dict[int, object] = {}
    selection: dict[tuple[str, str], list] | None = None
    for idx, song in enumerate(songs):
        if song["status"] not in PENDING:
            continue
        track = tagger._resolve_itunes_track_by_pid(itunes.LibraryPlaylist, song["pid"])
        if track is None:
            if selection is None:
                selection = {}
                for candidate in selected_tracks(itunes):
                    selection.setdefault((candidate.Name, candidate.Artist), []).append(candidate)
            matches = selection.get((song["name"], song["artist"]), [])
            track = matches[0] if len(matches) == 1 else None
        if track is not None:
            found[idx] = track
    return found


def wait_for_removed_downloads(itunes, songs: list[dict]) -> dict[int, object] | None:
    """
    Waits until songs are no longer downloaded. Returns the tracks that are ready,
    or None if the user quits. Songs already marked 'removed' are always ready.
    """
    print("\nIn iTunes, select the songs, right-click and choose 'Remove Download'.")
    print("Only do this for songs whose iCloud Status is Matched or Uploaded.")
    while True:
        answer = input("Press Enter to check (or 'q' to quit and resume later): ").strip().lower()
        if answer == "q":
            return None
        while True:
            tracks = resolve_tracks(itunes, songs)
            ready: dict[int, object] = {}
            downloaded = 0
            for idx, track in tracks.items():
                if songs[idx]["status"] != "removed" and (getattr(track, "Location", "") or ""):
                    downloaded += 1
                else:
                    ready[idx] = track
            pending = sum(1 for song in songs if song["status"] in PENDING)
            missing = pending - len(tracks)
            print(f"  Ready: {len(ready)} | Still downloaded: {downloaded} | Not found: {missing}")
            if ready and not downloaded and not missing:
                return ready
            if missing:
                print("  (For songs not found, select them in iTunes before checking again.)")
            action = input("  [Enter] check again / [c] continue with ready songs / [q] quit: ").strip().lower()
            if action == "q":
                return None
            if action == "c" and ready:
                return ready


def remove_covers(track) -> None:
    for index in range(int(track.Artwork.Count), 0, -1):
        track.Artwork.Item(index).Delete()


def add_covers(track, folder: Path, names: list[str]) -> None:
    remove_covers(track)  # avoid duplicates if an old cover came back
    for name in names:
        track.AddArtworkFromFile(str((folder / name).resolve()))
    if int(track.Artwork.Count) < 1:
        raise RuntimeError("iTunes shows no cover after adding it")


def replace_covers(folder: Path, songs: list[dict], ready: dict[int, object], pause=None) -> None:
    """
    Removes covers for all ready songs, pauses once, then adds them all back.
    pause(message) replaces the console prompt; covers are added back even if it raises.
    """
    print(f"\nRemoving covers from {len(ready)} song(s)...")
    touched: list[int] = []
    try:
        for idx, track in ready.items():
            song = songs[idx]
            if song["status"] == "removed":
                touched.append(idx)
                continue
            if not all((folder / name).is_file() for name in song["covers"]):
                song["note"] = "saved cover file is missing"
                continue
            song["status"] = "removed"  # recorded before deleting so a crash can be resumed
            save_job(folder, songs)
            touched.append(idx)
            try:
                remove_covers(track)
            except Exception as e:
                print(f"  [!] {song['name']}: could not remove cover: {e}")
        if touched:
            (pause or input)("\nWait until iTunes finishes syncing, then press Enter to add the covers back: ")
    finally:
        if touched:
            print(f"Adding covers back to {len(touched)} song(s)...")
        for idx in touched:
            song = songs[idx]
            try:
                add_covers(ready[idx], folder, song["covers"])
                if getattr(ready[idx], "Location", "") or "":
                    # Restored, but a cover set on a downloaded song may not sync
                    song["status"], song["note"] = "saved", "cover restored; Remove Download to sync"
                    print(f"  [!] {song['name']}: {song['note']}")
                else:
                    song["status"], song["note"] = "done", ""
            except Exception as e:
                song["status"], song["note"] = "failed", f"{type(e).__name__}: {e}"
                print(f"  [!] {song['name']}: {song['note']}")
            save_job(folder, songs)


def print_report(folder: Path, songs: list[dict]) -> None:
    counts = {status: sum(1 for s in songs if s["status"] == status) for status in (*PENDING, "done", "skipped")}
    print("\n============================================================")
    print(f"  Cover added again : {counts['done']}")
    print(f"  Failed            : {counts['failed']}")
    print(f"  Not processed yet : {counts['saved'] + counts['removed']}")
    print(f"  Skipped           : {counts['skipped']}")
    print("============================================================")
    for song in songs:
        if song["status"] in ("failed", "removed"):
            files = ", ".join(song["covers"])
            print(f"  [!] {song['artist']} - {song['name']}: cover not restored yet (saved as {files})")
    if any(counts[status] for status in PENDING):
        print(f"Run this again to resume. Saved covers: {folder}")
    if counts["done"]:
        print("Next: File > Library > Update Cloud Library, wait, then check your iPhone.")


def run() -> int:
    if not tagger.HAS_WIN32:
        print("[Error] pywin32 is not installed.")
        return 1
    try:
        itunes = tagger.win32com.client.Dispatch("iTunes.Application")
    except Exception as e:
        print(f"[Error] Could not talk to iTunes: {e}")
        return 1

    job = None
    unfinished = find_unfinished_job()
    if unfinished:
        folder, songs = unfinished
        left = sum(1 for song in songs if song["status"] in PENDING)
        stripped = sum(1 for song in songs if song["status"] in ("removed", "failed"))
        print(f"Unfinished job: {folder.name} ({left} song(s) left, {stripped} possibly without a cover).")
        if input("Resume it? (y/n): ").strip().lower() in {"y", "yes"}:
            job = unfinished
    if job is None:
        job = create_job(itunes)
    if job is None:
        print("Nothing was changed.")
        return 0

    folder, songs = job
    try:
        ready = wait_for_removed_downloads(itunes, songs)
        if ready:
            replace_covers(folder, songs, ready)
    finally:
        print_report(folder, songs)
    return 1 if any(song["status"] in ("failed", "removed") for song in songs) else 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        print("\n[!] Interrupted. Run this again to resume.")
        sys.exit(1)
