#!/usr/bin/env python3
"""Standalone Video Compressor GUI.

Compress videos with the same engine the Drive upload bridge uses
(compressor.compress_video — NVENC/VAAPI/libx264 with cache).
Pick files or a folder (or drop them on the window), choose a preset/
encoder, compress to an output folder (blank = `<name>__compressed.mp4`
next to each source). Originals are never modified; failed encodes
fall back to copying the original. Settings persist in settings.json.

Run:  python3 compressor_gui.py
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from compressor import (  # noqa: E402
    VIDEO_EXTENSIONS,
    cache_stats,
    clear_cache,
    compress_video,
    iter_video_files,
    output_destination,
)

try:
    from theme import (
        CONSOLE_BG,
        CONSOLE_FG,
        FONT_BOLD,
        FONT_MONO,
        FONT_TITLE,
        apply_theme,
        human_bytes,
    )
except Exception:  # theme is vendored alongside; fall back gracefully
    apply_theme = None
    CONSOLE_BG, CONSOLE_FG = "#111418", "#d8dee9"
    FONT_MONO, FONT_BOLD = ("monospace", 9), ("DejaVu Sans", 10, "bold")
    FONT_TITLE = ("DejaVu Sans", 15, "bold")

    def human_bytes(n):
        return f"{int(n or 0):,} B"


PRESETS = {
    "Smallest (recommended)": (28, 720),
    "Balanced": (23, 1080),
    "High quality": (18, 0),
}

SETTINGS_PATH = Path(ROOT) / "settings.json"


def load_settings(path=SETTINGS_PATH):
    """Read persisted GUI settings ({} when missing/corrupt)."""
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data, path=SETTINGS_PATH):
    """Persist GUI settings atomically next to the app."""
    path = Path(path)
    tmp = path.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


def _fmt_eta(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class CompressorApp:
    def __init__(self, root):
        self.root = root
        root.title("Ringo Compressor")
        root.geometry("1040x780")
        root.minsize(780, 580)

        cfg = load_settings()
        self._dark = bool(cfg.get("dark"))
        self._running = False
        self._active_frac = {}
        self._done_count = 0
        self._iid_by_path = {}
        if apply_theme is not None:
            apply_theme(root, dark=self._dark)
        self._icon = None
        try:
            from PIL import Image, ImageTk
            logo = Image.open(os.path.join(ROOT, "assets", "icon.png"))
            logo.thumbnail((96, 96))
            self._icon = ImageTk.PhotoImage(logo)
        except Exception:
            try:  # system Pillow often lacks ImageTk; Tk natively reads PNG
                photo = tk.PhotoImage(file=os.path.join(ROOT, "assets", "icon.png"))
                factor = max(1, photo.width() // 48)
                self._icon = photo.subsample(factor, factor)
            except Exception:
                self._icon = None
        if self._icon is not None:
            try:
                root.iconphoto(True, self._icon)
            except Exception:
                pass

        self._queue_items: list[tuple[Path, Path]] = []  # (file, base_root)
        self._messages: queue.Queue = queue.Queue()
        self._cancel = threading.Event()

        preset = cfg.get("preset")
        if preset not in PRESETS:
            preset = "Smallest (recommended)"
        encoder = cfg.get("encoder")
        if encoder not in ("Auto", "GPU", "CPU"):
            encoder = "Auto"
        self.preset_var = tk.StringVar(value=preset)
        self.encoder_var = tk.StringVar(value=encoder)
        self.min_mb_var = tk.StringVar(value=str(cfg.get("min_mb", "0")))
        self.output_var = tk.StringVar(value=str(cfg.get("output", "")))
        self.status_var = tk.StringVar(
            value="Add videos or a folder, pick a preset, then Compress.")
        self.queue_summary_var = tk.StringVar(value="Queue empty")
        self.cache_var = tk.StringVar(value="Cache …")
        self._build_ui()
        self._setup_drag_drop()
        self._refresh_cache_label()
        self._refresh_queue_summary()
        for var in (self.preset_var, self.encoder_var,
                    self.min_mb_var, self.output_var):
            var.trace_add("write", lambda *_: self._save_settings())
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll)

    # ------------------------------------------------------------- UI
    def _build_ui(self):
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        # Header: icon + title on the left, cache + theme on the right.
        header = ttk.Frame(frame, style="Surface.TFrame", padding=(14, 10))
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        if self._icon is not None:
            ttk.Label(header, image=self._icon,
                      style="Surface.TLabel").pack(side="left", padx=(0, 10))
        title_box = ttk.Frame(header, style="Surface.TFrame")
        title_box.pack(side="left", fill="y")
        ttk.Label(title_box, text="Ringo Compressor", style="Surface.TLabel",
                  font=FONT_TITLE).pack(anchor="w")
        ttk.Label(title_box,
                  text="Shrink videos with ffmpeg (GPU/CPU) — originals untouched",
                  style="MutedSurface.TLabel").pack(anchor="w")
        right = ttk.Frame(header, style="Surface.TFrame")
        right.pack(side="right", fill="y")
        self.dark_btn = ttk.Button(right, text="☀ Light" if self._dark else "🌙 Dark",
                                   command=self._toggle_dark)
        self.dark_btn.pack(side="top", anchor="e", pady=(0, 6))
        cache_row = ttk.Frame(right, style="Surface.TFrame")
        cache_row.pack(side="top", anchor="e")
        ttk.Label(cache_row, textvariable=self.cache_var,
                  style="MutedSurface.TLabel").pack(side="left", padx=(0, 8))
        self.clear_cache_btn = ttk.Button(cache_row, text="Clear cache",
                                          command=self._clear_cache)
        self.clear_cache_btn.pack(side="left")

        # Queue header + tree.
        ttk.Label(frame, text="Queue", font=FONT_BOLD).grid(
            row=1, column=0, sticky="w")
        ttk.Label(frame, textvariable=self.queue_summary_var,
                  style="Muted.TLabel").grid(row=1, column=0, sticky="e")
        list_frame = ttk.Frame(frame)
        list_frame.grid(row=2, column=0, sticky="nsew", pady=(4, 8))
        self.tree = ttk.Treeview(
            list_frame, columns=("name", "size", "status"), show="headings",
            selectmode="extended")
        self.tree.heading("name", text="Name")
        self.tree.heading("size", text="Size")
        self.tree.heading("status", text="Status")
        self.tree.column("#0", width=0, stretch=False)
        self.tree.column("name", width=560, stretch=True)
        self.tree.column("size", width=110, anchor="e", stretch=False)
        self.tree.column("status", width=230, stretch=False)
        self.tree.grid(row=0, column=0, sticky="nsew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        scroll = ttk.Scrollbar(list_frame, orient="vertical",
                               command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", lambda _e: self._remove_selected())
        self.tree.bind("<Delete>", lambda _e: self._remove_selected())

        # Queue buttons.
        btn_row = ttk.Frame(frame)
        btn_row.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        self._queue_btns = []
        for text, cmd in (("＋  Add videos…", self._add_files),
                          ("＋  Add folder…", self._add_folder),
                          ("Remove selected", self._remove_selected),
                          ("Clear", self._clear)):
            btn = ttk.Button(btn_row, text=text, command=cmd)
            btn.pack(side="left", padx=(0, 6))
            self._queue_btns.append(btn)
        self.drop_hint_var = tk.StringVar(value="")
        ttk.Label(btn_row, textvariable=self.drop_hint_var,
                  style="Muted.TLabel").pack(side="right")

        # Options.
        opts = ttk.LabelFrame(frame, text="Compression", padding=12)
        opts.grid(row=4, column=0, sticky="ew", pady=(0, 10))
        opts.columnconfigure(3, weight=1)
        fields = [
            ("Preset", self.preset_var, list(PRESETS), 24, "readonly"),
            ("Encoder", self.encoder_var, ["Auto", "GPU", "CPU"], 10, "readonly"),
            ("Min size (MB)", self.min_mb_var, None, 8, "normal"),
        ]
        for col, (label, var, values, width, state) in enumerate(fields):
            ttk.Label(opts, text=label, style="Muted.TLabel").grid(
                row=0, column=col, sticky="w", padx=(0, 16), pady=(0, 2))
            if values is None:
                widget = ttk.Entry(opts, textvariable=var, width=width)
            else:
                widget = ttk.Combobox(opts, textvariable=var, width=width,
                                      state=state, values=values)
            widget.grid(row=1, column=col, sticky="w", padx=(0, 16))
        ttk.Label(opts, text="0 = compress all selected",
                  style="Muted.TLabel").grid(row=1, column=3, sticky="w")
        ttk.Label(opts, text="Output folder", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(10, 2))
        out_row = ttk.Frame(opts)
        out_row.grid(row=3, column=0, columnspan=4, sticky="ew")
        out_row.columnconfigure(0, weight=1)
        ttk.Entry(out_row, textvariable=self.output_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(out_row, text="Browse…",
                   command=self._browse_output).grid(row=0, column=1, padx=(8, 0))
        ttk.Label(opts, text="blank = next to each source as <name>__compressed.mp4",
                  style="Muted.TLabel").grid(row=4, column=0, columnspan=4,
                                             sticky="w", pady=(4, 0))

        # Actions.
        actions = ttk.Frame(frame, style="Surface.TFrame", padding=10)
        actions.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        self.compress_btn = ttk.Button(
            actions, text="▶   Compress", command=self._start,
            style="Big.TButton")
        self.compress_btn.pack(side="left", padx=(0, 8))
        self.cancel_btn = ttk.Button(actions, text="■   Cancel",
                                     command=self._cancel_run,
                                     style="Danger.TButton", state="disabled")
        self.cancel_btn.pack(side="left")

        # Overall progress + status.
        self.progress = ttk.Progressbar(frame, mode="determinate", maximum=1000)
        self.progress.grid(row=6, column=0, sticky="ew", pady=(0, 2))
        ttk.Label(frame, textvariable=self.status_var,
                  style="Muted.TLabel").grid(row=7, column=0, sticky="w",
                                             pady=(0, 8))

        # Log.
        log_frame = ttk.LabelFrame(frame, text="Log", padding=4)
        log_frame.grid(row=8, column=0, sticky="ew")
        self.log_text = tk.Text(log_frame, height=8, wrap="word",
                                state="disabled", bg=CONSOLE_BG, fg=CONSOLE_FG,
                                insertbackground=CONSOLE_FG, font=FONT_MONO,
                                highlightthickness=1,
                                highlightcolor="#313844")
        self.log_text.pack(side="left", fill="both", expand=True)
        lscroll = ttk.Scrollbar(log_frame, orient="vertical",
                                command=self.log_text.yview)
        lscroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=lscroll.set)

    def _setup_drag_drop(self):
        self._dnd = False
        try:
            from tkinterdnd2 import DND_FILES
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind("<<Drop>>", self._on_drop)
            self._dnd = True
        except Exception:
            pass
        self.drop_hint_var.set(
            "Drop videos or folders anywhere" if self._dnd
            else "Tip: install tkinterdnd2 for drag & drop")

    def _on_drop(self, event):
        if self._running:
            self._log("Queue is locked while compressing.")
            return
        try:
            raw_paths = self.root.tk.splitlist(event.data)
        except Exception:
            raw_paths = [event.data]
        for raw in raw_paths:
            path = Path(str(raw).strip())
            if path.is_dir():
                self._add_paths(iter_video_files(path), path)
            elif path.is_file():
                self._add_paths([path], path.parent)

    # ---------------------------------------------------------- settings
    def _save_settings(self):
        try:
            save_settings({
                "preset": self.preset_var.get(),
                "encoder": self.encoder_var.get(),
                "min_mb": self.min_mb_var.get(),
                "output": self.output_var.get(),
                "dark": self._dark,
            })
        except Exception:
            pass

    def _on_close(self):
        self._save_settings()
        self.root.destroy()

    def _toggle_dark(self):
        self._dark = not self._dark
        if apply_theme is not None:
            apply_theme(self.root, dark=self._dark)
        self.dark_btn.configure(text="☀ Light" if self._dark else "🌙 Dark")
        self._save_settings()

    # -------------------------------------------------------------- cache
    def _refresh_cache_label(self):
        try:
            count, size = cache_stats()
            self.cache_var.set(f"Cache: {human_bytes(size)} · {count} file(s)")
        except Exception:
            self.cache_var.set("Cache: ?")

    def _clear_cache(self):
        if self._running:
            return
        count, size = cache_stats()
        if not count:
            messagebox.showinfo("Ringo Compressor", "The cache is already empty.")
            return
        if not messagebox.askyesno(
                "Ringo Compressor",
                f"Delete {count} cached encode(s) ({human_bytes(size)})?\n"
                "Re-running a compression will re-encode from scratch."):
            return
        removed, freed = clear_cache()
        self._refresh_cache_label()
        self._log(f"Cache cleared: {removed} file(s), {human_bytes(freed)} freed.")

    # -------------------------------------------------------------- queue
    def _add_paths(self, paths, base_root: Path):
        for path in paths:
            path = Path(path)
            if path.suffix.lower() in VIDEO_EXTENSIONS \
                    and not path.stem.endswith("__compressed") \
                    and str(path) not in self._iid_by_path:
                try:
                    size = human_bytes(path.stat().st_size)
                except OSError:
                    size = "?"
                iid = self.tree.insert("", "end", values=(path.name, size, "Queued"))
                self._queue_items.append((path, base_root))
                self._iid_by_path[str(path)] = iid
        self._refresh_queue_summary()
        self.status_var.set(f"{len(self._queue_items)} video(s) queued.")

    def _refresh_queue_summary(self):
        if not self._queue_items:
            self.queue_summary_var.set("Queue empty")
            return
        total = 0
        for path, _ in self._queue_items:
            try:
                total += path.stat().st_size
            except OSError:
                pass
        self.queue_summary_var.set(
            f"{len(self._queue_items)} video(s) · {human_bytes(total)}")

    def _add_files(self):
        chosen = filedialog.askopenfilenames(
            title="Select videos",
            filetypes=[("Videos", " ".join(f"*{e}" for e in sorted(VIDEO_EXTENSIONS))),
                       ("All files", "*.*")])
        for path in chosen:
            self._add_paths([path], Path(path).parent)

    def _add_folder(self):
        folder = filedialog.askdirectory(title="Select folder with videos")
        if not folder:
            return
        root = Path(folder)
        self._add_paths(iter_video_files(root), root)

    def _remove_selected(self):
        if self._running:
            return
        selected = list(self.tree.selection())
        if not selected:
            return
        by_iid = {iid: path_str for path_str, iid in self._iid_by_path.items()}
        doomed = {by_iid[i] for i in selected if i in by_iid}
        self._queue_items = [(p, b) for p, b in self._queue_items
                             if str(p) not in doomed]
        for path_str, iid in list(self._iid_by_path.items()):
            if path_str in doomed or iid in selected:
                self.tree.delete(iid)
                del self._iid_by_path[path_str]
        self._refresh_queue_summary()
        self.status_var.set(f"{len(self._queue_items)} video(s) queued.")

    def _clear(self):
        if self._running:
            return
        self._queue_items = []
        self._iid_by_path = {}
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._refresh_queue_summary()
        self.status_var.set("Queue cleared.")

    def _browse_output(self):
        chosen = filedialog.askdirectory(title="Output folder")
        if chosen:
            self.output_var.set(chosen)

    def _log(self, message):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _cancel_run(self):
        if not self._running or self._cancel.is_set():
            return
        self._cancel.set()
        self.cancel_btn.configure(state="disabled")
        self._log("Cancelling — running encodes will stop now.")

    def _set_running(self, running):
        self._running = running
        state = "disabled" if running else "normal"
        self.compress_btn.configure(state=state)
        for btn in self._queue_btns:
            btn.configure(state=state)
        self.clear_cache_btn.configure(state=state)
        if not running:
            self.cancel_btn.configure(state="disabled")

    # ------------------------------------------------------------ worker
    def _start(self):
        if self._running:
            return
        if not self._queue_items:
            messagebox.showwarning("Video Compressor",
                                   "Add at least one video first.")
            return
        crf, max_height = PRESETS.get(
            self.preset_var.get(), PRESETS["Smallest (recommended)"])
        enc = str(self.encoder_var.get() or "Auto").split()[0].lower()
        if enc not in ("auto", "gpu", "cpu"):
            enc = "auto"
        try:
            min_bytes = int(float(self.min_mb_var.get().strip() or 0) * 1024 * 1024)
        except ValueError:
            messagebox.showwarning("Video Compressor", "Min size must be a number.")
            return
        output_root = Path(self.output_var.get().strip()) \
            if self.output_var.get().strip() else None
        items = list(self._queue_items)

        # Preflight: warn once about outputs that already exist.
        taken = set()
        existing = []
        for src, base in items:
            planned = output_destination(src, base, output_root, True)
            origin, n = planned, 2
            while planned in taken:  # same collision-deduping as the worker
                planned = origin.with_name(f"{origin.stem}__{n}{origin.suffix}")
                n += 1
            taken.add(planned)
            if planned.exists() and planned.resolve() != src.resolve():
                existing.append(planned)
        overwrite = False
        if existing:
            names = "\n".join(str(p) for p in existing[:5])
            more = f"\n…and {len(existing) - 5} more" if len(existing) > 5 else ""
            if not messagebox.askyesno(
                    "Outputs already exist",
                    f"{len(existing)} output file(s) already exist:\n{names}{more}\n\n"
                    "Overwrite them? (No = keep them and use __2 names instead)"):
                overwrite = False
            else:
                overwrite = True

        self._save_settings()
        self._cancel.clear()
        self._active_frac = {}
        self._done_count = 0
        self._set_running(True)
        self.cancel_btn.configure(state="normal")
        self.progress.configure(maximum=len(items) * 1000, value=0)
        self.status_var.set(f"Compressing {len(items)} video(s)…")
        threading.Thread(
            target=self._worker,
            args=(items, crf, max_height, enc, min_bytes, output_root, overwrite),
            daemon=True).start()

    def _worker(self, items, crf, max_height, encoder, min_bytes,
                output_root, overwrite):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        taken, dest_lock = set(), threading.Lock()

        def send_file(src, status):
            self._messages.put(("file", (str(src), status)))

        def job(item):
            src, base = item
            if self._cancel.is_set():
                return ("cancelled", src, None, 0, 0)
            try:
                src_size = src.stat().st_size
            except OSError:
                return ("error", src, None, 0, 0)
            if src_size <= min_bytes:
                return ("skipped", src, None, src_size, 0)
            send_file(src, "Encoding…")
            started = time.monotonic()
            last_pct = [-1]

            def progress(frac):
                if frac is None:
                    self._messages.put(("active", (str(src), None, "")))
                    return
                pct = int(min(frac, 1.0) * 100)
                if pct == last_pct[0]:
                    return
                last_pct[0] = pct
                elapsed = time.monotonic() - started
                eta = _fmt_eta(elapsed * (100 - pct) / pct) if pct else "…"
                self._messages.put(("active", (str(src), frac, eta)))

            cached = compress_video(
                src, encoder=encoder, crf=crf, max_height=max_height,
                preset="medium", progress_cb=progress,
                cancel_event=self._cancel,
                log_cb=lambda m: self._messages.put(("log", m)))
            if self._cancel.is_set():
                return ("cancelled", src, None, src_size, 0)
            with dest_lock:
                dest = output_destination(src, base, output_root,
                                          cached is not None, taken=taken,
                                          overwrite=overwrite)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cached if cached is not None else src, dest)
            kind = "compressed" if cached is not None else "fallback"
            return (kind, src, dest, src_size, dest.stat().st_size)

        counts = {"compressed": 0, "fallback": 0, "skipped": 0,
                  "error": 0, "cancelled": 0}
        bytes_in = bytes_out = 0
        done = 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(job, item): item for item in items}
            for fut in as_completed(futures):
                done += 1
                try:
                    kind, src, dest, src_size, dest_size = fut.result()
                except Exception as exc:
                    kind, src, dest = "error", futures[fut][0], None
                    src_size = dest_size = 0
                    self._messages.put(("log", f"FAILED {src.name}: {exc}"))
                counts[kind] = counts.get(kind, 0) + 1
                if kind == "compressed":
                    bytes_in += src_size
                    bytes_out += dest_size
                    saved_pct = 100 * (1 - dest_size / src_size) if src_size else 0
                    send_file(src, f"Done · −{saved_pct:.0f}%")
                    self._messages.put((
                        "log", f"compressed {src.name}: "
                               f"{human_bytes(src_size)} -> "
                               f"{human_bytes(dest_size)} ({dest})"))
                elif kind == "fallback":
                    send_file(src, "Fallback (copied)")
                    self._messages.put((
                        "log", f"fallback (original copied): {src.name} -> {dest}"))
                elif kind == "skipped":
                    send_file(src, "Skipped (below min size)")
                    self._messages.put(("log", f"skipped (below min size): {src.name}"))
                elif kind == "cancelled":
                    send_file(src, "Cancelled")
                    self._messages.put(("log", f"cancelled: {src.name}"))
                elif kind == "error":
                    send_file(src, "Failed")
                self._messages.put(("done_file", (str(src), done, len(items))))
        self._messages.put(("done", {**counts, "bytes_in": bytes_in,
                                     "bytes_out": bytes_out}))

    def _refresh_overall(self, total):
        frac_sum = sum(self._active_frac.values())
        value = int((self._done_count + frac_sum) * 1000)
        self.progress.configure(value=min(value, total * 1000))
        encoding = len(self._active_frac)
        self.status_var.set(
            f"{self._done_count}/{total} done"
            + (f" · {encoding} encoding…" if encoding else ""))

    def _set_tree_status(self, path_str, status):
        iid = self._iid_by_path.get(path_str)
        if iid and self.tree.exists(iid):
            values = list(self.tree.item(iid, "values"))
            while len(values) < 3:
                values.append("")
            values[2] = status
            self.tree.item(iid, values=values)

    def _poll(self):
        try:
            while True:
                kind, payload = self._messages.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "file":
                    path_str, status = payload
                    self._set_tree_status(path_str, status)
                elif kind == "active":
                    path_str, frac, eta = payload
                    if frac is None:
                        self._set_tree_status(path_str, "Encoding…")
                        self._active_frac.pop(path_str, None)
                    else:
                        self._active_frac[path_str] = frac
                        pct = int(frac * 100)
                        eta_text = f" · ETA {eta}" if eta else ""
                        self._set_tree_status(
                            path_str, f"Encoding · {pct}%{eta_text}")
                    total = self.progress["maximum"] // 1000 or 1
                    self._refresh_overall(total)
                elif kind == "done_file":
                    _path_str, done, total = payload
                    self._active_frac.pop(_path_str, None)
                    self._done_count = done
                    self._refresh_overall(total)
                elif kind == "done":
                    self._set_running(False)
                    self._active_frac = {}
                    c = payload
                    saved = c.get("bytes_in", 0) - c.get("bytes_out", 0)
                    pct = (100 * saved / c["bytes_in"]) if c.get("bytes_in") else 0
                    savings = (f" · saved {human_bytes(saved)} ({pct:.0f}%)"
                               if saved > 0 else "")
                    self.status_var.set(
                        f"Done: {c.get('compressed', 0)} compressed, "
                        f"{c.get('fallback', 0)} fallback, "
                        f"{c.get('skipped', 0)} skipped, "
                        f"{c.get('error', 0)} errors, "
                        f"{c.get('cancelled', 0)} cancelled{savings}.")
                    self._log(f"Finished: {c}")
                    self.progress.configure(value=self.progress["maximum"])
                    self._refresh_cache_label()
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


def main() -> None:
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except Exception:
        root = tk.Tk()
    CompressorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
