#!/usr/bin/env python3
"""
Windows GUI (Tkinter) for tagging songs and for the batch cover re-sync, with saved settings.
All lookup and iTunes work runs on a worker thread; the window only receives messages from it.
"""
from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

import cloud_art_sync as cloud
import gui_tag
import itunes_auto_music_tagger_importer_phase3A_fixed as tagger

try:
    import pythoncom
except ImportError:
    pythoncom = None

DEFAULT_SETTINGS = {"batch_size": 10, "wait_after_remove": 120, "wait_after_add": 120}
SETTING_LIMITS = {"batch_size": (1, 500), "wait_after_remove": (0, 3600), "wait_after_add": (0, 3600)}
SETTING_LABELS = {
    "batch_size": "每批歌曲數目",
    "wait_after_remove": "刪封面後等候（秒）",
    "wait_after_add": "加返封面後等候（秒）",
}
STATUS_LABELS = {
    "saved": "待處理",
    "removed": "封面未加返",
    "done": "已加返",
    "failed": "失敗",
    "skipped": "略過",
}


# Console prompts of the tagger script that become dialogs: (text in prompt, buttons, answer if closed)
QUESTIONS = (
    ("[x] use XML anyway", (("用 XML", "x"), ("用 COM 掃描（較慢但最新）", "c")), "c"),
    ("Switch to COM scan", (("改用 COM 掃描", "y"), ("繼續用 XML", "n")), "y"),
    ("[u] update existing track", (("更新現有歌曲", "u"), ("當新歌匯入", "i"), ("跳過", "s")), "s"),
    ("Could not save backup", (("冇 backup 都繼續", "y"), ("取消", "n")), "n"),
)


def find_question(prompt: str):
    """Returns (buttons, default) for a known console prompt, else (None, '')."""
    for marker, buttons, default in QUESTIONS:
        if marker in prompt:
            return buttons, default
    return None, ""


class StopRequested(Exception):
    """Raised on the worker thread when the user presses Stop."""


def settings_path() -> Path:
    return Path(__file__).resolve().parent / "gui_settings.json"


def clean_settings(raw) -> dict:
    """Returns settings with defaults for missing or invalid values, clamped to their limits."""
    result = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        for key, (low, high) in SETTING_LIMITS.items():
            try:
                result[key] = max(low, min(high, int(raw[key])))
            except (KeyError, TypeError, ValueError):
                pass
    return result


def load_settings() -> dict:
    try:
        return clean_settings(json.loads(settings_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)


def save_settings(settings: dict) -> None:
    tagger._write_json_atomic(settings_path(), clean_settings(settings))


def run_cover_batches(itunes, folder: Path, songs: list[dict], settings: dict, wait, progress) -> dict:
    """
    Re-syncs the covers of all pending, not-downloaded songs in batches.
    wait(seconds, label) sleeps and may raise StopRequested; progress(done, total) reports counts.
    Returns counts of songs that were processed, still downloaded, and not found.
    """
    tracks = cloud.resolve_tracks(itunes, songs)
    ready = [
        idx for idx, track in tracks.items()
        if songs[idx]["status"] == "removed" or not (getattr(track, "Location", "") or "")
    ]
    pending = sum(1 for song in songs if song["status"] in cloud.PENDING)
    result = {"processed": 0, "downloaded": len(tracks) - len(ready), "missing": pending - len(tracks)}
    size = settings["batch_size"]
    batches = [ready[i:i + size] for i in range(0, len(ready), size)]

    for number, batch in enumerate(batches, start=1):
        label = f"第 {number}/{len(batches)} 批"
        # Look the tracks up again: a long run can outlive earlier COM references
        current = cloud.resolve_tracks(itunes, songs)
        batch_ready = {idx: current[idx] for idx in batch if idx in current}
        try:
            cloud.replace_covers(
                folder,
                songs,
                batch_ready,
                pause=lambda _msg: wait(settings["wait_after_remove"], f"{label}：刪封面後同步中"),
            )
        except StopRequested:
            # Covers were added back straight away, so they probably did not sync
            for idx in batch_ready:
                if songs[idx]["status"] == "done":
                    songs[idx]["status"] = "saved"
                    songs[idx]["note"] = "stopped before sync; run again"
            cloud.save_job(folder, songs)
            raise
        result["processed"] += len(batch_ready)
        progress(result["processed"], len(ready))
        if number < len(batches):
            wait(settings["wait_after_add"], f"{label}：加返封面後同步中")
    return result


def reset_songs(folder: Path, songs: list[dict], indices: list[int]) -> int:
    """Marks finished or failed songs with saved covers as pending again so they can be redone."""
    count = 0
    for idx in indices:
        song = songs[idx]
        if song["status"] in ("done", "failed") and song["covers"]:
            song["status"], song["note"] = "saved", ""
            count += 1
    if count:
        cloud.save_job(folder, songs)
    return count


def load_job(job_file: Path) -> tuple[Path, list[dict]]:
    return job_file.parent, json.loads(job_file.read_text(encoding="utf-8"))["songs"]


def enable_dpi_awareness() -> None:
    """Stops Windows from bitmap-stretching the window on scaled displays (blurry text)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def apply_fonts(root: tk.Tk) -> None:
    """Uses a clear Traditional Chinese UI font and sizes table rows to fit it."""
    family = "Microsoft JhengHei UI"
    if family in tkfont.families(root):
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name, root=root).configure(family=family, size=10)
    line = tkfont.nametofont("TkDefaultFont", root=root).metrics("linespace")
    ttk.Style(root).configure("Treeview", rowheight=int(line * 1.4))


class QueueWriter:
    """File-like object that forwards printed text to the window."""

    def __init__(self, messages: queue.Queue):
        self.messages = messages

    def write(self, text: str) -> int:
        if text:
            self.messages.put(("log", text))
        return len(text)

    def flush(self) -> None:
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.messages: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.skip_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.folder: Path | None = None
        self.songs: list[dict] = []
        self.closing = False
        self.tag_running = False
        self.recent_output: list[str] = []

        # Pixel sizes below are for 100% display scaling
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        apply_fonts(root)

        root.title("iTunes 歌曲工具")
        width = min(self._px(1060), root.winfo_screenwidth() - 40)
        height = min(self._px(800), root.winfo_screenheight() - 80)
        root.geometry(f"{width}x{height}")
        root.minsize(min(self._px(640), width), min(self._px(460), height))
        root.protocol("WM_DELETE_WINDOW", self.close)

        # The log is shared by all pages and packed first so it is never squeezed out
        self.log = tk.Text(root, height=5, state="disabled", wrap="word", font="TkDefaultFont")
        self.log.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        tabs = ttk.Notebook(root)
        tabs.pack(fill="both", expand=True, padx=8, pady=8)
        tag_tab = ttk.Frame(tabs, padding=8)
        tabs.add(tag_tab, text="Tag 歌曲")
        sync_tab = ttk.Frame(tabs, padding=8)
        settings_tab = ttk.Frame(tabs, padding=12)
        tabs.add(sync_tab, text="封面同步")
        tabs.add(settings_tab, text="封面同步設定")
        self.tag = gui_tag.TagPage(self, tag_tab)
        self._build_sync_tab(sync_tab)
        self._build_settings_tab(settings_tab)

        try:
            unfinished = cloud.find_unfinished_job()
        except OSError:
            unfinished = None
        if unfinished:
            self.show_job(*unfinished)
            self.status.set(f"已載入未完成工作：{unfinished[0].name}")
        self._set_busy(False)
        self.root.after(100, self._poll)

    def px(self, pixels: int) -> int:
        return int(pixels * self.scale)

    _px = px

    # ----- layout -------------------------------------------------------------
    def _build_sync_tab(self, tab) -> None:
        ttk.Label(
            tab,
            justify="left",
            text=(
                "1. 喺 iTunes 揀歌，撳「儲存所選歌曲封面」。\n"
                "2. 喺 iTunes 揀返同一批歌，右 click →「Remove Download」（只限 Matched / Uploaded）。\n"
                "3. 撳「開始同步」。完成後喺 iTunes 撳 File → Library → Update Cloud Library。"
            ),
        ).pack(anchor="w")

        buttons = ttk.Frame(tab)
        buttons.pack(fill="x", pady=8)
        self.save_button = ttk.Button(buttons, text="儲存所選歌曲封面", command=self.save_covers)
        self.start_button = ttk.Button(buttons, text="開始同步", command=self.start_sync)
        self.skip_button = ttk.Button(buttons, text="跳過等候", command=self.skip_event.set)
        self.stop_button = ttk.Button(buttons, text="停止", command=self.stop_event.set)
        self.open_button = ttk.Button(buttons, text="開啟舊工作…", command=self.open_job)
        self.redo_button = ttk.Button(buttons, text="重做所選歌曲", command=self.redo_selected)
        for button in (self.save_button, self.start_button, self.skip_button, self.stop_button):
            button.pack(side="left", padx=(0, 6))
        for button in (self.redo_button, self.open_button):
            button.pack(side="right", padx=(6, 0))

        # Bottom widgets are packed first so a small window shrinks the table
        self.status = tk.StringVar(value="準備好")
        ttk.Label(tab, textvariable=self.status).pack(side="bottom", anchor="w")
        self.progress = ttk.Progressbar(tab, mode="determinate")
        self.progress.pack(side="bottom", fill="x", pady=(8, 4))

        table = ttk.Frame(tab)
        table.pack(fill="both", expand=True)
        columns = (("artist", "歌手", 180), ("name", "歌名", 280), ("status", "狀態", 90), ("note", "備註", 220))
        self.tree = ttk.Treeview(table, columns=[c[0] for c in columns], show="headings", selectmode="extended")
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=self._px(width), anchor="w")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_settings_tab(self, tab) -> None:
        settings = load_settings()
        self.setting_vars: dict[str, tk.StringVar] = {}
        for row, key in enumerate(DEFAULT_SETTINGS):
            ttk.Label(tab, text=SETTING_LABELS[key]).grid(row=row, column=0, sticky="w", pady=4)
            var = tk.StringVar(value=str(settings[key]))
            low, high = SETTING_LIMITS[key]
            ttk.Spinbox(tab, from_=low, to=high, textvariable=var, width=8).grid(row=row, column=1, padx=12)
            var.trace_add("write", lambda *_: self._store_settings())
            self.setting_vars[key] = var
        ttk.Label(
            tab,
            text="改動會自動儲存，下次開啟沿用。iPhone 仍然冇封面嘅話，試下加長等候時間。",
        ).grid(row=len(DEFAULT_SETTINGS), column=0, columnspan=2, sticky="w", pady=(12, 0))

    # ----- settings -----------------------------------------------------------
    def current_settings(self) -> dict:
        return clean_settings({key: var.get() for key, var in self.setting_vars.items()})

    def _store_settings(self) -> None:
        # Skip while a box is empty or half typed so a saved value is not replaced by a default
        if not all(var.get().strip().isdigit() for var in self.setting_vars.values()):
            return
        try:
            save_settings(self.current_settings())
        except OSError as e:
            self.status.set(f"設定未能儲存：{e}")

    # ----- actions ------------------------------------------------------------
    def save_covers(self) -> None:
        def task(itunes):
            tracks = cloud.selected_tracks(itunes)
            if not tracks:
                self.messages.put(("info", "請先喺 iTunes 揀歌。"))
                return
            self.messages.put(("status", f"儲存緊 {len(tracks)} 首歌嘅封面…"))
            job = cloud.save_selected_covers(itunes, tracks)
            if job is None:
                self.messages.put(("info", "所選歌曲都搵唔到封面，冇任何改動。"))
                return
            self.messages.put(("job", job))
            self.messages.put(("status", "封面已儲存。而家喺 iTunes 做「Remove Download」，再撳「開始同步」。"))

        self.run(task)

    def start_sync(self) -> None:
        if not any(song["status"] in cloud.PENDING for song in self.songs):
            messagebox.showinfo("封面同步", "冇待處理嘅歌。請先儲存封面，或者揀歌撳「重做所選歌曲」。")
            return
        settings = self.current_settings()
        folder, songs = self.folder, self.songs

        def task(itunes):
            def progress(done, total):
                self.messages.put(("progress", (done, total)))
                self.messages.put(("job", (folder, [dict(song) for song in songs])))

            progress(0, 1)
            try:
                result = run_cover_batches(itunes, folder, songs, settings, self._wait, progress)
            finally:
                self.messages.put(("job", (folder, [dict(song) for song in songs])))
            text = f"完成：處理咗 {result['processed']} 首。"
            if result["downloaded"]:
                text += f"\n{result['downloaded']} 首仍然係已下載，未處理（請先 Remove Download）。"
            if result["missing"]:
                text += f"\n{result['missing']} 首喺 iTunes 搵唔到（喺 iTunes 揀返佢哋再撳開始）。"
            failed = sum(1 for song in songs if song["status"] == "failed")
            if failed:
                text += f"\n{failed} 首失敗，詳情睇備註。"
            self.messages.put(("status", text.replace("\n", " ")))
            self.messages.put(("info", text))

        self.run(task)

    def open_job(self) -> None:
        chosen = filedialog.askopenfilename(
            title="揀工作檔", initialdir=str(cloud.backup_root()), filetypes=[("job.json", "job.json")]
        )
        if not chosen:
            return
        try:
            self.show_job(*load_job(Path(chosen)))
            self.status.set(f"已載入：{self.folder.name}")
        except (OSError, ValueError, KeyError, TypeError) as e:
            messagebox.showerror("開啟失敗", str(e))

    def redo_selected(self) -> None:
        indices = [int(item) for item in self.tree.selection()]
        if not indices or self.folder is None:
            messagebox.showinfo("重做", "請先喺列表揀歌。")
            return
        count = reset_songs(self.folder, self.songs, indices)
        self.show_job(self.folder, self.songs)
        self.status.set(f"{count} 首已設為待處理。")

    def close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("結束", "仲做緊嘢。停止並完成目前動作（例如加返已刪嘅封面）之後先關閉？"):
                return
            self.closing = True
            self.stop_event.set()
            return
        self.root.destroy()

    # ----- worker -------------------------------------------------------------
    def _wait(self, seconds: int, label: str) -> None:
        """Runs on the worker thread: counts down, honouring Skip and Stop."""
        self.skip_event.clear()
        deadline = time.monotonic() + seconds
        while True:
            if self.stop_event.is_set():
                raise StopRequested()
            left = deadline - time.monotonic()
            if left <= 0 or self.skip_event.is_set():
                return
            self.messages.put(("status", f"{label}，仲有 {int(left) + 1} 秒"))
            self.stop_event.wait(min(0.5, left))

    def is_busy(self) -> bool:
        return bool(self.worker and self.worker.is_alive())

    def call(self, function, *args) -> None:
        """Runs function on the window thread."""
        self.messages.put(("call", (function, args)))

    def ask(self, prompt: str = "") -> str:
        """Runs on the worker thread: shows a console prompt as a dialog and waits for the answer."""
        answer: dict = {}
        answered = threading.Event()
        self.messages.put(("ask", (prompt, answer, answered)))
        answered.wait()
        return answer.get("value", "")

    def prompt_text(self, title: str, text: str) -> str | None:
        return simpledialog.askstring(title, text, parent=self.root)

    def show_question(self, prompt: str) -> str:
        """Modal dialog on the window thread, showing the recent output as context."""
        buttons, default = find_question(prompt)
        context = "".join(self.recent_output[-12:]).strip()
        if buttons is None:
            return self.prompt_text("問題", f"{context}\n\n{prompt}") or default
        window = tk.Toplevel(self.root)
        window.title("需要你決定")
        window.transient(self.root)
        chosen = {"value": default}
        ttk.Label(window, text=f"{context}\n\n{prompt.strip()}", wraplength=self.px(640), justify="left",
                  padding=12).pack(anchor="w")
        row = ttk.Frame(window, padding=12)
        row.pack(fill="x")

        def choose(value):
            chosen["value"] = value
            window.destroy()

        for label, value in buttons:
            ttk.Button(row, text=label, command=lambda v=value: choose(v)).pack(side="left", padx=(0, 8))
        window.grab_set()
        self.root.wait_window(window)
        return chosen["value"]

    def run(self, task, needs_itunes: bool = True) -> None:
        """Runs task(itunes) on a worker thread. Tag tasks pass needs_itunes=False."""
        if self.is_busy():
            return
        self.stop_event.clear()
        self.tag_running = not needs_itunes

        def target():
            if pythoncom:
                pythoncom.CoInitialize()
            # Route the tagger script's console prompts to dialogs while this task runs
            tagger.input = self.ask
            try:
                if not needs_itunes:
                    task(None)
                elif not tagger.HAS_WIN32:
                    raise RuntimeError("pywin32 is not installed.")
                else:
                    task(tagger.win32com.client.Dispatch("iTunes.Application"))
            except StopRequested:
                self.messages.put(("status", "已停止。再撳「開始同步」可以繼續。"))
            except Exception as e:
                self.messages.put(("error", f"{type(e).__name__}: {e}"))
            finally:
                del tagger.input
                if pythoncom:
                    pythoncom.CoUninitialize()
                self.messages.put(("finished", None))

        self._set_busy(True)
        # Not a daemon thread: removed covers must be added back before the program exits
        self.worker = threading.Thread(target=target)
        self.worker.start()

    def _set_busy(self, busy: bool) -> None:
        for button in (self.save_button, self.start_button, self.open_button, self.redo_button):
            button.configure(state="disabled" if busy else "normal")
        for button in (self.skip_button, self.stop_button):
            button.configure(state="normal" if busy else "disabled")
        self.tag.set_busy(busy)

    # ----- display ------------------------------------------------------------
    def show_job(self, folder: Path, songs: list[dict]) -> None:
        self.folder, self.songs = folder, songs
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for idx, song in enumerate(songs):
            self.tree.insert(
                "", "end", iid=str(idx),
                values=(song["artist"], song["name"], STATUS_LABELS.get(song["status"], song["status"]), song["note"]),
            )
        self.tree.selection_set([item for item in selected if self.tree.exists(item)])

    def _append_log(self, text: str) -> None:
        self.recent_output = (self.recent_output + [text])[-30:]
        if self.tag_running:
            found = re.search(r"\((\d+)/(\d+)\) ", text)
            if found:
                self.tag.show_progress(int(found.group(1)), int(found.group(2)))
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _poll(self) -> None:
        finished = False
        while True:
            try:
                kind, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(value)
            elif kind == "status":
                self.status.set(value)
            elif kind == "job":
                self.show_job(*value)
            elif kind == "progress":
                done, total = value
                self.progress.configure(maximum=max(1, total), value=done)
            elif kind == "info" and not self.closing:
                messagebox.showinfo("封面同步", value)
            elif kind == "error":
                self._append_log(f"[Error] {value}\n")
                if not self.closing:
                    messagebox.showerror("出錯", value)
            elif kind == "call":
                function, args = value
                try:
                    function(*args)
                except Exception as e:
                    self._append_log(f"[Error] {type(e).__name__}: {e}\n")
            elif kind == "ask":
                prompt, answer, answered = value
                try:
                    answer["value"] = find_question(prompt)[1] if self.closing else self.show_question(prompt)
                finally:
                    answered.set()
            elif kind == "finished":
                finished = True
        if finished:
            if self.worker:
                self.worker.join()
            self._set_busy(False)
            if self.closing:
                self.root.destroy()
                return
        self.root.after(100, self._poll)


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    app = App(root)
    # pythonw.exe has no console, so everything printed goes to the log box
    sys.stdout = sys.stderr = QueueWriter(app.messages)
    tagger.setup_logging()
    root.mainloop()


if __name__ == "__main__":
    main()
