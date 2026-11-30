# Changelog

## Unreleased

### Added
- Tag songs page in the window (`gui_tag.py`): saved options, search, tick-to-apply table, edit, alternative
  and manual search, CSV/HTML export, backup, write and iTunes sync. iTunes questions appear as dialogs.
  Tested with stubbed lookups; not verified against real iTunes.
- `tagger_gui.py` / `tagger_gui.bat`: Tkinter window for the cover re-sync with saved batch size and wait
  times, progress, stop and redo. Tested with stand-in iTunes objects; not verified against real iTunes.
- `cloud_art_sync.py` / `cloud_art_sync.bat`: batch re-add covers while songs are not downloaded, with saved
  progress. The method was confirmed on one song and an iPhone; the batch flow is tested with stand-in iTunes
  objects only.

## 2026-11-30

### Added
- `start_tagger.bat`: one-click launcher that sets up `.venv` on first run and passes arguments through.
- `tests/` (pytest, all third-party libraries stubbed), `README.md`, `requirements.txt`.
- Named confidence constants `CONF_OK`, `CONF_STOP_SEARCH`, `CONF_MIN_ACCEPT`, `CONF_MIN_CANDIDATE`,
  `CONF_ALIAS_CAP`, `CONF_CAP_REVIEW`.
- 7-day on-disk iTunes search cache (`itunes_search_cache.json`; disable with `ITUNES_DISK_CACHE=0`).
  Empty results are not stored.

### Changed
- `_evaluate_results` and `_build_itunes_meta` moved from inside `fetch_itunes_metadata` to module level.
- UTF-8 is now also configured for `stdin` and `stderr`.
- iTunes in-memory caches are written under a lock.
- XML staleness check: a "Today only" cutoff no longer always warns. When the day has not ended, the XML
  is flagged only if it predates the cutoff (the `.itl`, 24h and track-count checks still apply).

### Fixed
- A lyric line starting with `曲：` shortly after the credit block could be taken as the composer and deleted.
- Editing an item (`e3`) and pressing Enter could blank the Title or Artist.
- Two approval messages printed `70%%` instead of `70%`.
- `normalize_text` returned an empty string for punctuation-only titles such as `!!!`.
- The Apple HK genre `廣東歌/香港流行樂` is now normalized to `Cantopop`.
- NetEase lyrics fallback always failed with `'str' object has no attribute 'get'`: the search now uses
  `/search/get`, because `/search/get/web` returns an encrypted result.

### Not done
- Dataclasses (`TrackTags`, `MatchResult`, `PlanItem`): skipped, because they would touch many functions
  and risk resume-cache and backup compatibility.
- Splitting the script into a package: skipped (optional, large restructure).

## Verification

- Scores from `score_candidate_match` are identical before and after across 46,464 input combinations.
- No function removed or renamed (the two nested helpers moved to module level).
- Real `mutagen` write / verify / backup / restore round trip on synthetic `.mp3` and `.m4a` files.
- One live `--dry-run-only` run on a synthetic silent file (iTunes HK, LRCLIB, MusicBrainz); file unchanged.
- Launcher tested with package downloads disabled: setup failure, successful start and error exit code.

Reviewed by reading only (thread safety also has a stubbed batch test):
`ENABLE_PARALLEL_ENRICHMENT` shared state: worker threads only fetch artwork and lyrics; the artwork cache
and host pacing are locked; Apple calls stay on the main thread. The shared `requests.Session` is used for
concurrent GETs.

## Not verified: please test on your machine

Start with `.\start_tagger.bat --dry-run-only`, then a 2-song smoke test.

- Anything using iTunes COM: library scan, persistent-ID lookup, sync / import, COM restore.
- Parsing your real `iTunes Music Library.xml`.
- The first-run package download performed by `start_tagger.bat`.
- Real OpenCC conversion (tests use a stand-in).
- NetEase and Deezer live endpoints, and Cover Art Archive downloads.
- Writing to your real audio files, including files locked by another program.
