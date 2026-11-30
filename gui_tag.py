"""
"Tag songs" page of the GUI. The workflow functions mirror main() in the tagger script
but take saved options instead of console prompts; TagPage is the Tkinter view.
"""
from __future__ import annotations

import json
import re
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import itunes_auto_music_tagger_importer_phase3A_fixed as tagger

DEFAULT_OPTIONS = {
    "source": "itunes",
    "folder": "",
    "recursive": True,
    "ctime_only": False,
    "date_choice": "7d",
    "custom_date": "",
    "limit": 2,
    "use_xml": False,
    "skip_marker": True,
    "skip_complete": False,
    "fill_empty": False,
    "musicbrainz": True,
    "trad_lyrics": True,
    "resume": True,
    "stamp_marker": False,
    "sync_after": True,
}
DATE_CHOICES = (("today", "今日"), ("7d", "最近 7 日"), ("30d", "最近 30 日"), ("custom", "由指定日期起"))
EDIT_FIELDS = (
    ("title", "歌名"), ("artist", "歌手"), ("album_artist", "專輯歌手"), ("album", "專輯"),
    ("composer", "作曲"), ("genre", "類型"), ("year", "年份"), ("track_number", "曲目"),
    ("track_count", "曲目總數"), ("disc_number", "碟號"), ("disc_count", "碟總數"),
)
INT_FIELDS = {"track_number", "track_count", "disc_number", "disc_count"}


# ==============================================================================
# OPTIONS
# ==============================================================================
def options_path() -> Path:
    return Path(__file__).resolve().parent / "gui_tag_settings.json"


def clean_options(raw) -> dict:
    """Returns options with defaults for missing values or values of the wrong type."""
    result = dict(DEFAULT_OPTIONS)
    if isinstance(raw, dict):
        for key, default in DEFAULT_OPTIONS.items():
            if type(raw.get(key)) is type(default):
                result[key] = raw[key]
    if result["source"] not in {"itunes", "folder"}:
        result["source"] = DEFAULT_OPTIONS["source"]
    if result["date_choice"] not in dict(DATE_CHOICES):
        result["date_choice"] = DEFAULT_OPTIONS["date_choice"]
    result["limit"] = max(0, result["limit"])
    return result


def load_options() -> dict:
    try:
        return clean_options(json.loads(options_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return dict(DEFAULT_OPTIONS)


def save_options(options: dict) -> None:
    tagger._write_json_atomic(options_path(), clean_options(options))


def cutoff_from_options(options: dict) -> datetime:
    """Raises ValueError for an invalid custom date."""
    if options["date_choice"] == "custom":
        return datetime.strptime(options["custom_date"].strip(), "%Y-%m-%d")
    return tagger.parse_since_arg(options["date_choice"])


# ==============================================================================
# WORKFLOW (runs on the worker thread)
# ==============================================================================
class StoppableList(list):
    """A candidate list whose iteration ends with KeyboardInterrupt once stop is requested."""

    def __init__(self, items, should_stop):
        super().__init__(items)
        self.should_stop = should_stop

    def __iter__(self):
        for item in super().__iter__():
            if self.should_stop():
                raise KeyboardInterrupt
            yield item


def scan_songs(options: dict) -> list[dict]:
    """Steps 1-3: finds songs, applies the skip filters and the limit. Read-only."""
    cutoff = cutoff_from_options(options)
    if options["source"] == "itunes":
        previous = tagger.USE_ITUNES_XML
        tagger.USE_ITUNES_XML = options["use_xml"]
        try:
            found = tagger.get_itunes_tracks_by_date_added(cutoff)
        finally:
            tagger.USE_ITUNES_XML = previous
    else:
        folder = Path(options["folder"].strip().strip('"'))
        if not options["folder"].strip() or not folder.is_dir():
            raise ValueError(f"Directory not found: {options['folder']}")
        found = tagger.get_folder_files_by_date(
            folder, cutoff, recursive=options["recursive"], use_ctime_only=options["ctime_only"]
        )
    songs = []
    for entry in tagger.deduplicate_candidates(found):
        tags = tagger.read_current_tags(entry["path"])
        if options["skip_marker"] and tags["tagger_marker"] == tagger.TAGGER_MARKER_VERSION:
            continue
        if options["skip_complete"] and tags["has_art"] and tags["has_lyrics"]:
            continue
        songs.append({**entry, "current_tags": tags})
    return songs[: options["limit"]] if options["limit"] > 0 else songs


def search_songs(songs: list[dict], options: dict, should_stop) -> dict:
    """Step 4: looks up metadata. Partial results are kept if the user stops."""
    signature = {
        "fill_empty_only": options["fill_empty"],
        "convert_lyrics_to_trad": options["trad_lyrics"],
        "use_musicbrainz": options["musicbrainz"],
        "TAGGER_MARKER_VERSION": tagger.TAGGER_MARKER_VERSION,
    }
    resumed: dict = {}
    cache = tagger._load_resume_cache()
    if cache:
        entries = cache.get("entries") if isinstance(cache.get("entries"), dict) else {}
        if options["resume"] and cache.get("signature") == signature:
            resumed = entries
        else:
            tagger._clear_resume_cache()

    result = {"plan": [], "failed": [], "errors": [], "noop": [], "stopped": False}
    try:
        tagger.process_candidate_batch(
            StoppableList(songs, should_stop),
            use_musicbrainz=options["musicbrainz"],
            fill_empty_only=options["fill_empty"],
            convert_lyrics_to_trad=options["trad_lyrics"],
            resumed_cache=resumed,
            update_plan_out=result["plan"],
            failed_entries_out=result["failed"],
            error_entries_out=result["errors"],
            noop_marker_paths_out=result["noop"],
        )
    except KeyboardInterrupt:
        result["stopped"] = True
    if options["stamp_marker"] and result["noop"]:
        stamped = sum(1 for path in result["noop"] if tagger.stamp_tagger_marker(path))
        print(f"-> Stamped marker on {stamped}/{len(result['noop'])} file(s).")
    return result


def retry_song(entry: dict, query: str, options: dict) -> dict:
    """Searches one unmatched song again with a manual 'Artist - Title' query."""
    parts = re.split(r"\s+[-–—]\s+", query.strip(), maxsplit=1)
    override = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", query.strip())
    result = {"plan": [], "failed": [], "errors": [], "noop": []}
    tagger.process_candidate_batch(
        [{**entry, "manual_override": override}],
        use_musicbrainz=options["musicbrainz"],
        fill_empty_only=options["fill_empty"],
        convert_lyrics_to_trad=options["trad_lyrics"],
        update_plan_out=result["plan"],
        failed_entries_out=result["failed"],
        error_entries_out=result["errors"],
        noop_marker_paths_out=result["noop"],
    )
    return result


def apply_songs(chosen: list[dict], plan: list[dict], failed: list, errors: list, should_stop, confirm) -> dict:
    """
    Steps 5-6: backs up, writes and verifies the chosen items. confirm(prompt) is asked
    only if the backup cannot be saved. Stops between files, never inside one.
    """
    result = {"applied": [], "write_failures": [], "backup": None, "aborted": False}
    backup = tagger.save_metadata_backup(chosen)
    if not backup and confirm("Could not save backup. Continue without backup? (y/n)") != "y":
        result["aborted"] = True
        return result
    result["backup"] = backup
    if backup:
        print(f"[Backup] Original tags saved to: {backup}")

    warnings = []
    for number, item in enumerate(chosen, start=1):
        if should_stop():
            break
        path = item["path"]
        messages: list[str] = []
        if tagger.write_tags_to_file(path, item["meta"], item["artwork_bytes"], item["lyrics"], error_out=messages):
            mismatches = tagger.verify_written_tags(path, item["meta"], item["artwork_bytes"], item["lyrics"])
            if mismatches:
                warnings.append((path.name, mismatches))
                print(f"  ({number}/{len(chosen)}) Updated with warnings: {path.name} ({'; '.join(mismatches)})")
            else:
                print(f"  ({number}/{len(chosen)}) Updated & verified: {path.name}")
            result["applied"].append(item)
        else:
            reason = messages[0] if messages else "Unknown write error"
            result["write_failures"].append((path.name, reason))
    tagger.write_final_summary_report(
        applied_items=result["applied"],
        write_failures=result["write_failures"],
        skipped_count=len(plan) - len(chosen),
        verify_warnings=warnings,
        failed_entries=failed,
        error_entries=errors,
        update_plan=plan,
    )
    if result["applied"]:
        tagger._clear_resume_cache([item["path"] for item in result["applied"]])
    return result


def edit_item(item: dict, values: dict) -> None:
    """Applies edited text values to a preview item. Raises ValueError without changing anything."""
    updates = {}
    for key, label in EDIT_FIELDS:
        if key not in values:
            continue
        text = values[key].strip()
        if key in INT_FIELDS:
            if text and not text.isdigit():
                raise ValueError(f"「{label}」要係數字。")
            updates[key] = int(text or 0)
        else:
            if key in {"title", "artist"} and not text:
                raise ValueError(f"「{label}」唔可以留空。")
            updates[key] = text
    item["meta"].update(updates)


def describe_item(item: dict) -> str:
    """Before -> after text for the detail box."""
    current, new = item["current"], item["meta"]
    lines = [f"檔案：{item['path']}", f"配對：{new.get('confidence', 0)}%　來源：{new.get('source', '')}"]
    for key, label in EDIT_FIELDS:
        old_value, new_value = current.get(key) or "", new.get(key) or ""
        if new_value and str(new_value) != str(old_value):
            lines.append(f"{label}：{old_value or '(空)'}  →  {new_value}")
    if item["lyrics"]:
        lines.append("歌詞開頭：" + " / ".join(item["lyrics"].splitlines()[:3]))
    return "\n".join(lines)


# ==============================================================================
# VIEW
# ==============================================================================
class TagPage:
    """The page widgets. `app` provides run(), ask(), messages, stop_event and px()."""

    def __init__(self, app, tab):
        self.app = app
        self.plan: list[dict] = []
        self.failed: list[dict] = []
        self.errors: list[dict] = []
        self.checked: set[int] = set()  # id() of checked plan items
        self.search_options = dict(DEFAULT_OPTIONS)
        self.busy_widgets: list = []

        options = load_options()
        self.vars: dict[str, tk.Variable] = {}
        for key, default in DEFAULT_OPTIONS.items():
            if isinstance(default, bool):
                self.vars[key] = tk.BooleanVar(value=options[key])
            else:
                self.vars[key] = tk.StringVar(value=str(options[key]))

        self._build_options(tab)
        self._build_results(tab)
        for var in self.vars.values():
            var.trace_add("write", lambda *_: self._store_options())

    # ----- layout -------------------------------------------------------------
    def _button(self, parent, text, command, side="left"):
        button = ttk.Button(parent, text=text, command=command)
        button.pack(side=side, padx=(0, 6) if side == "left" else (6, 0))
        self.busy_widgets.append(button)
        return button

    def _row(self, parent):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        return row

    def _check(self, parent, key, text):
        ttk.Checkbutton(parent, text=text, variable=self.vars[key]).pack(side="left", padx=(0, 12))

    def _build_options(self, tab):
        box = ttk.LabelFrame(tab, text="選項（自動儲存）", padding=6)
        box.pack(fill="x")

        row = self._row(box)
        ttk.Label(row, text="來源：").pack(side="left")
        for value, text in (("itunes", "iTunes library"), ("folder", "資料夾")):
            ttk.Radiobutton(row, text=text, value=value, variable=self.vars["source"]).pack(side="left", padx=(0, 8))
        ttk.Entry(row, textvariable=self.vars["folder"], width=36).pack(side="left", padx=(0, 6))
        self._button(row, "瀏覽…", self.browse)
        self._check(row, "recursive", "包括子資料夾")
        self._check(row, "ctime_only", "只睇建立時間")

        row = self._row(box)
        ttk.Label(row, text="加入日期：").pack(side="left")
        for value, text in DATE_CHOICES:
            ttk.Radiobutton(row, text=text, value=value, variable=self.vars["date_choice"]).pack(side="left", padx=(0, 8))
        ttk.Entry(row, textvariable=self.vars["custom_date"], width=12).pack(side="left", padx=(0, 4))
        ttk.Label(row, text="(YYYY-MM-DD)　最多").pack(side="left")
        ttk.Spinbox(row, from_=0, to=100000, textvariable=self.vars["limit"], width=7).pack(side="left", padx=4)
        ttk.Label(row, text="首（0 = 全部）").pack(side="left")

        row = self._row(box)
        self._check(row, "skip_marker", "跳過已處理")
        self._check(row, "skip_complete", "跳過已有封面同歌詞")
        self._check(row, "fill_empty", "只填空白欄位")
        self._check(row, "musicbrainz", "用 MusicBrainz")
        self._check(row, "trad_lyrics", "歌詞轉繁體")

        row = self._row(box)
        self._check(row, "use_xml", "用 iTunes XML 快速掃描")
        self._check(row, "resume", "沿用上次搜尋結果")
        self._check(row, "stamp_marker", "無需更新嘅歌加標記（會改檔案）")
        self._check(row, "sync_after", "寫入後 sync iTunes")

    def _build_results(self, tab):
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=6)
        self._button(row, "搜尋歌曲資料", self.search)
        self.stop_button = ttk.Button(row, text="停止", command=self.app.stop_event.set, state="disabled")
        self.stop_button.pack(side="left", padx=(0, 6))
        self._button(row, "寫入已剔選", self.apply, side="right")

        bottom = ttk.Frame(tab)
        bottom.pack(side="bottom", fill="x")
        row = self._row(bottom)
        self._button(row, "全選", lambda: self.check_where(lambda item: True))
        self._button(row, f"只選 ≥{tagger.CONF_OK}%", lambda: self.check_where(self._confident))
        self._button(row, "全部唔選", lambda: self.check_where(lambda item: False))
        self._button(row, "編輯…", self.edit)
        self._button(row, "手動搜尋…", self.manual_search)
        self._button(row, "匯出 CSV", lambda: self.export(tagger.export_preview_csv), side="right")
        self._button(row, "匯出 HTML", lambda: self.export(tagger.export_preview_html), side="right")
        row = self._row(bottom)
        ttk.Label(row, text="其他配對：").pack(side="left")
        self.alternative = ttk.Combobox(row, state="readonly", width=60)
        self.alternative.pack(side="left", padx=(0, 6))
        self._button(row, "換配對", self.switch_alternative)
        self.detail = tk.Text(bottom, height=6, state="disabled", wrap="word", font="TkDefaultFont")
        self.detail.pack(fill="x", pady=(4, 4))
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(fill="x")
        self.status = tk.StringVar(value="準備好")
        ttk.Label(bottom, textvariable=self.status).pack(anchor="w")

        table = ttk.Frame(tab)
        table.pack(fill="both", expand=True)
        columns = (
            ("check", "寫入", 45), ("confidence", "信心", 55), ("artist", "歌手", 140), ("title", "歌名", 210),
            ("album", "專輯", 180), ("art", "封面", 50), ("lyrics", "歌詞", 50), ("file", "檔案", 200),
        )
        self.tree = ttk.Treeview(table, columns=[c[0] for c in columns], show="headings", selectmode="browse", height=6)
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=self.app.px(width), anchor="w", stretch=key in {"title", "album", "file"})
        self.tree.tag_configure("low", background="#fef3c7")
        self.tree.tag_configure("missing", background="#fee2e2")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<space>", lambda _e: self.toggle_selected())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())

    # ----- options and display -------------------------------------------------
    def options(self) -> dict:
        raw = {key: var.get() for key, var in self.vars.items()}
        limit = str(raw["limit"]).strip()
        raw["limit"] = int(limit) if limit.isdigit() else load_options()["limit"]
        return clean_options(raw)

    def _store_options(self):
        try:
            save_options(self.options())
        except OSError as e:
            self.status.set(f"設定未能儲存：{e}")

    def set_busy(self, busy: bool):
        for widget in self.busy_widgets:
            widget.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if busy else "disabled")

    def show_progress(self, done: int, total: int):
        self.progress.configure(maximum=max(1, total), value=done)
        self.status.set(f"處理緊 {done}/{total}…")

    def _confident(self, item) -> bool:
        return item["meta"].get("confidence", 0) >= tagger.CONF_OK

    def refresh(self):
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for idx, item in enumerate(self.plan):
            meta = item["meta"]
            self.tree.insert(
                "", "end", iid=f"p{idx}", tags=() if self._confident(item) else ("low",),
                values=(
                    "☑" if id(item) in self.checked else "☐",
                    f"{meta.get('confidence', 0)}%",
                    meta.get("artist", ""),
                    meta.get("title", ""),
                    meta.get("album", ""),
                    "新" if item["artwork_bytes"] else ("原有" if item["current"].get("has_art") else "無"),
                    "新" if item["lyrics"] else ("原有" if item["current"].get("has_lyrics") else "無"),
                    item["path"].name,
                ),
            )
        for prefix, entries, label in (("f", self.failed, "搵唔到"), ("e", self.errors, "出錯")):
            for idx, entry in enumerate(entries):
                self.tree.insert(
                    "", "end", iid=f"{prefix}{idx}", tags=("missing",),
                    values=("", label, "", "", "", "", "", entry["path"].name),
                )
        self.tree.selection_set([iid for iid in selected if self.tree.exists(iid)])
        self._show_detail()

    def _selected_item(self) -> dict | None:
        selected = self.tree.selection()
        if selected and selected[0].startswith("p"):
            return self.plan[int(selected[0][1:])]
        return None

    def _show_detail(self):
        item = self._selected_item()
        text = describe_item(item) if item else ""
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("end", text)
        self.detail.configure(state="disabled")
        alternatives = (item["meta"].get("alternatives") or []) if item else []
        self.alternative.configure(
            values=[
                f"{a.get('confidence', 0)}% {a.get('artist', '')} - {a.get('title', '')} [{a.get('album', '')}]"
                for a in alternatives[:3]
            ]
        )
        self.alternative.set("")

    # ----- checking ------------------------------------------------------------
    def _busy(self) -> bool:
        return self.app.is_busy()

    def _on_click(self, event):
        row = self.tree.identify_row(event.y)
        if row.startswith("p") and self.tree.identify_column(event.x) == "#1":
            self.toggle(self.plan[int(row[1:])])

    def toggle(self, item):
        if self._busy():
            return
        self.checked.symmetric_difference_update({id(item)})
        self.refresh()

    def toggle_selected(self):
        item = self._selected_item()
        if item:
            self.toggle(item)

    def check_where(self, predicate):
        self.checked = {id(item) for item in self.plan if predicate(item)}
        self.refresh()

    # ----- actions -------------------------------------------------------------
    def browse(self):
        chosen = filedialog.askdirectory(title="揀歌曲資料夾")
        if chosen:
            self.vars["folder"].set(chosen)
            self.vars["source"].set("folder")

    def _show_results(self, result: dict, message: str):
        """Runs on the window thread."""
        self.plan, self.failed, self.errors = result["plan"], result["failed"], result["errors"]
        self.checked = {id(item) for item in self.plan if self._confident(item)}
        self.refresh()
        self.status.set(message)

    def search(self):
        options = self.options()
        try:
            cutoff_from_options(options)
        except ValueError:
            messagebox.showerror("日期錯誤", "請用 YYYY-MM-DD 格式，例如 2026-10-30。")
            return
        self.search_options = options
        self.plan, self.failed, self.errors, self.checked = [], [], [], set()
        self.refresh()
        self.status.set("掃描緊歌曲…")

        def task(_itunes):
            songs = scan_songs(options)
            if not songs:
                self.app.call(self.status.set, "冇符合條件嘅歌。")
                return
            result = search_songs(songs, options, self.app.stop_event.is_set)
            message = (
                f"{'已停止。' if result['stopped'] else '搜尋完成。'}可更新 {len(result['plan'])} 首，"
                f"搵唔到 {len(result['failed'])} 首，出錯 {len(result['errors'])} 首，"
                f"無需更新 {len(result['noop'])} 首。仲未改任何歌。"
                if not options["stamp_marker"] or not result["noop"]
                else f"搜尋完成。可更新 {len(result['plan'])} 首；{len(result['noop'])} 首無需更新並已加標記。"
            )
            self.app.call(self._show_results, result, message)

        self.app.run(task, needs_itunes=False)

    def apply(self):
        chosen = [item for item in self.plan if id(item) in self.checked]
        if not chosen:
            messagebox.showinfo("寫入", "未剔選任何歌。")
            return
        low = sum(1 for item in chosen if not self._confident(item))
        question = f"寫入 {len(chosen)} 首歌嘅資料？原本資料會先 backup。"
        if low:
            question += f"\n\n⚠ 當中 {low} 首信心低於 {tagger.CONF_OK}%，請確認已核對。"
        if not messagebox.askyesno("確認寫入", question):
            return
        options = self.search_options
        sync = self.vars["sync_after"].get()
        plan, failed, errors = list(self.plan), list(self.failed), list(self.errors)

        def task(_itunes):
            stop = self.app.stop_event.is_set
            result = apply_songs(chosen, plan, failed, errors, stop, self.app.ask)
            if result["aborted"]:
                self.app.call(self.status.set, "已取消，冇改任何檔案。")
                return
            applied = result["applied"]
            if applied and sync and not stop():
                tagger.sync_with_windows_itunes(applied, options["source"] == "itunes", backup_file=result["backup"])
            done = {id(item) for item in applied}
            message = f"已寫入 {len(applied)} 首，失敗 {len(result['write_failures'])} 首。"
            if result["backup"]:
                message += f" Backup：{result['backup'].name}"
            remaining = {"plan": [i for i in plan if id(i) not in done], "failed": failed, "errors": errors}
            self.app.call(self._show_results, remaining, message)
            self.app.call(self.check_where, lambda item: False)

        self.app.run(task, needs_itunes=False)

    def switch_alternative(self):
        item = self._selected_item()
        index = self.alternative.current()
        if not item or index < 0:
            messagebox.showinfo("換配對", "先揀一首歌，再喺下拉清單揀另一個配對。")
            return
        options = self.search_options

        def task(_itunes):
            tagger._select_alternative_candidate(item, index, options["fill_empty"], options["trad_lyrics"])
            self.app.call(self.refresh)

        self.app.run(task, needs_itunes=False)

    def manual_search(self):
        selected = self.tree.selection()
        if not selected or selected[0][0] not in "fe":
            messagebox.showinfo("手動搜尋", "先揀一首「搵唔到」或「出錯」嘅歌。")
            return
        source = self.failed if selected[0][0] == "f" else self.errors
        entry = source[int(selected[0][1:])]
        query = self.app.prompt_text("手動搜尋", f"{entry['path'].name}\n輸入「歌手 - 歌名」：")
        if not query or not query.strip():
            return
        options = self.search_options

        def task(_itunes):
            result = retry_song(entry, query, options)

            def update():
                if result["plan"] or result["noop"]:
                    source.remove(entry)
                    for item in result["plan"]:
                        self.plan.append(item)
                        if self._confident(item):
                            self.checked.add(id(item))
                    self.status.set("搵到喇。" if result["plan"] else "呢首歌已經係最新。")
                else:
                    self.status.set("仍然搵唔到，試下其他字眼。")
                self.refresh()

            self.app.call(update)

        self.app.run(task, needs_itunes=False)

    def edit(self):
        item = self._selected_item()
        if not item:
            messagebox.showinfo("編輯", "先揀一首可更新嘅歌。")
            return
        window = tk.Toplevel(self.tree)
        window.title(f"編輯：{item['path'].name}")
        window.transient(self.tree.winfo_toplevel())
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        entries = {}
        for row, (key, label) in enumerate(EDIT_FIELDS):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
            var = tk.StringVar(value=str(item["meta"].get(key) or ""))
            ttk.Entry(frame, textvariable=var, width=48).grid(row=row, column=1, padx=(8, 0))
            entries[key] = var

        def save():
            try:
                edit_item(item, {key: var.get() for key, var in entries.items()})
            except ValueError as e:
                messagebox.showerror("編輯", str(e), parent=window)
                return
            window.destroy()
            self.refresh()

        ttk.Button(frame, text="儲存", command=save).grid(row=len(EDIT_FIELDS), column=1, sticky="e", pady=(8, 0))
        window.grab_set()

    def export(self, exporter):
        if not self.plan:
            messagebox.showinfo("匯出", "冇資料可以匯出。")
            return
        path = exporter(self.plan)
        self.status.set(f"已匯出：{path}" if path else "匯出失敗。")
