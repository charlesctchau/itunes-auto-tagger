# iTunes Auto Music Tagger & Importer

Finds recently added `.mp3` / `.m4a` songs (Windows iTunes library or a local folder), looks up
metadata, artwork, lyrics and composer online, shows a preview, then writes tags only after you approve.

## Start

Double-click **`start_tagger.bat`**.

The first run creates a private `.venv` folder and downloads the required packages (internet needed).
Later runs start straight away. Requires Python 3.10+ and, for library sync, iTunes for Windows.

For your first try, use preview-only mode, which never modifies audio files:

```powershell
.\start_tagger.bat --dry-run-only
```

Manual install instead of the BAT file:

```powershell
pip install -r requirements.txt
```

```powershell
pip install opencc-python-reimplemented
```

```powershell
python itunes_auto_music_tagger_importer_phase3A_fixed.py
```

## Example session

```text
--- STEP 1: SELECT SOURCE ---
Choose source (1 or 2): 2
--- STEP 2: SCOPE BY DATE ADDED ---
Choose date filter (1-4): 1
Enter folder path: D:\Music\New
Include album subfolders recursively? (y/n): y
Filter by file creation time ONLY (ignore modification time)? (y/n): n
Skip songs already processed by tagger v4? (y/n): y
Skip songs that already have BOTH artwork and lyrics? (y/n): n
Fill EMPTY fields only (protect existing Title/Artist/Album/Artwork)? (y/n): n
Enable MusicBrainz fallback for missing Composer/Year/Cover? (~2s extra per song) (y/n): y
Convert Simplified Chinese lyrics to Traditional Chinese (HK/TW)? (y/n): y
--- STEP 3: SMOKE TEST OR BATCH LIMIT ---
Choose limit option (1-3): 1
  ... preview ...
Your choice: ok
Proceed with writing tags to these 2 item(s)? (y/n): y
```

## Approval commands

| Input | Effect |
| --- | --- |
| `all` | Apply every item, including low confidence (asks again) |
| `ok` | Apply only items with confidence >= 70% |
| `1,3-5` / `all-2,4` | Apply selected items |
| `3a` / `3b` / `3c` | Switch item 3 to an alternative match |
| `e3` | Edit a field of item 3 |
| `c` | Toggle compact preview |
| `csv` / `html` | Export the preview to `reports/` |
| `no` | Cancel without modifying files |

## Covers not showing on iPhone (iTunes Match / Cloud Library)

A cover changed while a song is downloaded may never reach other devices. Removing and adding it again
while the song is **not downloaded** does sync. To do this for many songs:

1. In iTunes, select the songs (start with 3 to 5).
2. Double-click **`cloud_art_sync.bat`** and confirm. Covers are saved first.
3. In iTunes, select the same songs, right-click, **Remove Download**. Only for songs whose iCloud Status
   is Matched or Uploaded.
4. Press Enter. The covers are removed; wait for iTunes to finish syncing, then press Enter again.
5. **File > Library > Update Cloud Library**, then check your iPhone.

- Run it again to resume an interrupted job. Songs without a saved cover are never changed.
- Do not delete `tag_backups/cloud_art_*` until you have checked the results.
- Removing a download deletes the local file. A later download of a Matched song is Apple's copy, so
  custom tags or lyrics in your file may be lost.
- Covers only; lyrics are not handled.

## Window

Double-click **`tagger_gui.bat`**. Options are saved automatically.

### Tag songs

1. Choose the source, date range, limit and options, then press the search button. No file is changed
   (unless you tick the option that stamps up-to-date songs).
2. Check the table. Matches of 70% or higher are ticked; click the first column to tick or untick.
   Select a row to see before and after values, edit it, or switch to another match. For songs not found,
   use manual search.
3. Press the write button and confirm. Tags are backed up first, then written, then synced to iTunes if
   that option is on.

Backups are restored with `start_tagger.bat --restore`. Options are kept in `gui_tag_settings.json`.

### Cover re-sync

The same cover re-sync as above:

1. Select songs in iTunes and press the first button to save their covers.
2. In iTunes, **Remove Download** for those songs.
3. Press the start button. Songs are processed in batches, waiting after covers are removed and again
   after they are added back (defaults: 10 songs, 120 seconds). The wait can be skipped or stopped.
4. **File > Library > Update Cloud Library**, then check your iPhone.

To redo songs that still have no cover on the phone, select them in the list, press the redo button and
start again. Settings are kept in `gui_settings.json`.

## Command-line flags

| Flag | Meaning |
| --- | --- |
| `--source {itunes,folder}` | Track source |
| `--folder PATH` | Folder to scan, including subfolders |
| `--since VALUE` | `today`, `7d`, `30d` or `YYYY-MM-DD` |
| `--limit N` | Maximum number of songs |
| `--fill-empty` | Only fill empty fields |
| `--no-musicbrainz` | Skip MusicBrainz |
| `--dry-run-only` | Preview only, modify no audio files |
| `--list-backups` | List tag backups |
| `--restore BACKUP_JSON` | Restore tags, lyrics and artwork |
| `--verbose` | Debug output on screen |

## Environment variables

| Name | Meaning |
| --- | --- |
| `ITUNES_LIBRARY_XML` | Custom path to `iTunes Music Library.xml` |
| `USE_ITUNES_XML=0` | Always scan through iTunes COM |
| `ITUNES_DISK_CACHE=0` | Disable the 7-day on-disk iTunes search cache |
| `MUSICBRAINZ_CONTACT` | Contact string sent to MusicBrainz |

To force fresh iTunes results once, delete `itunes_search_cache.json`.

## Files the tool creates

`tag_backups/` (original tags, keep these), `reports/`, `logs/`, `resume_cache.json`,
`itunes_search_cache.json`.

## Tests

The tests stub all third-party libraries and need no network, iTunes or audio files.

```powershell
python -m venv .venv-test
```

```powershell
.\.venv-test\Scripts\python.exe -m pip install pytest
```

```powershell
.\.venv-test\Scripts\python.exe -m pytest tests
```

## License

MIT. See [LICENSE](LICENSE).
