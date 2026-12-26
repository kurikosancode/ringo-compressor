#!/usr/bin/env python3
"""Standalone Video Compressor GUI.

Compress videos with the same engine the Drive upload bridge uses
(compressor.compress_video — NVENC/VAAPI/libx264 with cache).
Pick files or a folder, choose a preset/encoder, compress to an output
folder (blank = `<name>__compressed.mp4` next to each source). Originals
are never modified; failed encodes fall back to copying the original.

Run:  python3 compressor_gui.py
"""

from __future__ import annotations

import os
import queue
import shutil
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from compressor import VIDEO_EXTENSIONS, compress_video  # noqa: E402

try:
    from theme import CONSOLE_BG, CONSOLE_FG, FONT_MONO, apply_theme, human_bytes
except Exception:  # theme is vendored alongside; fall back gracefully
    apply_theme = None
    CONSOLE_BG, CONSOLE_FG, FONT_MONO = "#111418", "#d8dee9", ("monospace", 9)

    def human_bytes(n):
        return f"{int(n or 0):,} B"

PRESETS = {
    "Smallest (recommended)": (28, 720),
    "Balanced": (23, 1080),
    "High quality": (18, 0),
}


def _output_dest(src, base, output_root, compressed):
    """Destination for one result.

    Encodes are MP4; fallbacks copy the original bytes, so they keep the
    source extension instead of getting a misleading ``.mp4`` name.
    Never resolves to the source itself (output folder == source folder).
    """
    suffix = ".mp4" if compressed else (src.suffix.lower() or ".mp4")
    if output_root is not None:
        try:
            rel = src.relative_to(base)
        except ValueError:
            rel = Path(src.name)
        dest = output_root / rel.with_suffix(suffix)
    else:
        dest = src.with_name(f"{src.stem}__compressed{suffix}")
    if dest.resolve() == src.resolve():
        dest = src.with_name(f"{src.stem}__compressed{suffix}")
    return dest


class CompressorApp:
    def __init__(self, root):
        self.root = root
        root.title("Ringo Compressor")
        root.geometry("1000x750")
        root.minsize(760, 560)
        self._dark = False
        if apply_theme is not None:
            apply_theme(root, dark=False)
        try:
            from PIL import Image, ImageTk
            logo = Image.open(os.path.join(ROOT, "assets", "icon.png"))
            logo.thumbnail((48, 48))
            self._icon = ImageTk.PhotoImage(logo)
            root.iconphoto(True, self._icon)
        except Exception:
            pass
        self._queue_items: list[tuple[Path, Path]] = []  # (file, base_root)
        self._messages: queue.Queue = queue.Queue()
        self._cancel = threading.Event()

        self.preset_var = tk.StringVar(value="Smallest (recommended)")
        self.encoder_var = tk.StringVar(value="Auto")
        self.min_mb_var = tk.StringVar(value="0")
        self.output_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(
            value="Add videos or a folder, pick a preset, then Compress.")
        self._build_ui()
        root.after(100, self._poll)

    def _build_ui(self):
        frame = ttk.Frame(self.root, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        ttk.Label(frame, text="Ringo Compressor",
                  font=("DejaVu Sans", 16, "bold")).grid(
                      row=0, column=0, sticky="w", pady=(0, 8))

        btn_row = ttk.Frame(frame)
        btn_row.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        ttk.Button(btn_row, text="Add videos…",
                   command=self._add_files).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Add folder…",
                   command=self._add_folder).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Remove selected",
                   command=self._remove_selected).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Clear",
                   command=self._clear).pack(side="left", padx=4)

        list_frame = ttk.Frame(frame)
        list_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        self.listbox = tk.Listbox(list_frame, height=10)
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(list_frame, orient="vertical",
                               command=self.listbox.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scroll.set)

        opts = ttk.LabelFrame(frame, text="Compression", padding=8)
        opts.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        orow = ttk.Frame(opts)
        orow.pack(fill="x", pady=2)
        ttk.Label(orow, text="Preset:").pack(side="left", padx=4)
        ttk.Combobox(orow, textvariable=self.preset_var, width=24,
                     state="readonly", values=list(PRESETS)).pack(
                         side="left", padx=4)
        ttk.Label(orow, text="Encoder:").pack(side="left", padx=(10, 4))
        ttk.Combobox(orow, textvariable=self.encoder_var, width=9,
                     state="readonly",
                     values=["Auto", "GPU", "CPU"]).pack(side="left", padx=4)
        ttk.Label(orow, text="Min size MB:").pack(side="left", padx=(10, 4))
        ttk.Entry(orow, textvariable=self.min_mb_var, width=7).pack(
            side="left", padx=4)
        ttk.Label(orow, text="0 = compress all selected",
                  style="Muted.TLabel").pack(side="left", padx=6)
        orow2 = ttk.Frame(opts)
        orow2.pack(fill="x", pady=2)
        ttk.Label(orow2, text="Output folder:").pack(side="left", padx=4)
        ttk.Entry(orow2, textvariable=self.output_var, width=52).pack(
            side="left", fill="x", expand=True, padx=4)
        ttk.Button(orow2, text="Browse…",
                   command=self._browse_output).pack(side="left", padx=4)
        ttk.Label(orow2, text="blank = next to each source",
                  style="Muted.TLabel").pack(side="left", padx=6)

        actions = ttk.Frame(frame, style="Surface.TFrame", padding=6)
        actions.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        self.compress_btn = ttk.Button(
            actions, text="▶  Compress", command=self._start,
            style="Accent.TButton")
        self.compress_btn.pack(side="left", padx=4)
        self.cancel_btn = ttk.Button(actions, text="■  Cancel",
                                     command=self._cancel_run,
                                     state="disabled")
        self.cancel_btn.pack(side="left", padx=4)

        self.progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
        self.progress.grid(row=5, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(frame, textvariable=self.status_var,
                  style="Muted.TLabel").grid(
                      row=6, column=0, sticky="w", pady=(0, 6))
        log_frame = ttk.LabelFrame(frame, text="Log", padding=4)
        log_frame.grid(row=7, column=0, sticky="nsew")
        frame.rowconfigure(7, weight=1)
        self.log_text = tk.Text(log_frame, height=9, wrap="word",
                                state="disabled", bg=CONSOLE_BG, fg=CONSOLE_FG,
                                insertbackground=CONSOLE_FG, font=FONT_MONO,
                                highlightthickness=1,
                                highlightcolor="#313844")
        self.log_text.pack(side="left", fill="both", expand=True)
        lscroll = ttk.Scrollbar(log_frame, orient="vertical",
                                command=self.log_text.yview)
        lscroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=lscroll.set)

    # -------------------------------------------------------------- queue
    def _add_paths(self, paths, base_root: Path):
        for path in paths:
            path = Path(path)
            if path.suffix.lower() in VIDEO_EXTENSIONS \
                    and not path.stem.endswith("__compressed") \
                    and all(p != path for p, _ in self._queue_items):
                self._queue_items.append((path, base_root))
                self.listbox.insert("end", str(path))
        self.status_var.set(f"{len(self._queue_items)} video(s) queued.")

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
        videos = sorted(p for p in root.rglob("*")
                        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS)
        self._add_paths(videos, root)

    def _remove_selected(self):
        for idx in reversed(self.listbox.curselection()):
            del self._queue_items[idx]
            self.listbox.delete(idx)
        self.status_var.set(f"{len(self._queue_items)} video(s) queued.")

    def _clear(self):
        self._queue_items = []
        self.listbox.delete(0, "end")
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
        self._cancel.set()
        self._log("Cancelling after current encodes finish…")

    # ------------------------------------------------------------ worker
    def _start(self):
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
        self._cancel.clear()
        self.compress_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.configure(maximum=len(items), value=0)
        self.status_var.set(f"Compressing {len(items)} video(s)…")
        threading.Thread(
            target=self._worker,
            args=(items, crf, max_height, enc, min_bytes, output_root),
            daemon=True).start()

    def _worker(self, items, crf, max_height, encoder, min_bytes, output_root):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def job(item):
            src, base = item
            if self._cancel.is_set():
                return ("cancelled", src, None, None)
            try:
                if src.stat().st_size <= min_bytes:
                    return ("skipped", src, None, None)
            except OSError:
                return ("error", src, None, None)
            cached = compress_video(src, encoder=encoder, crf=crf,
                                    max_height=max_height, preset="medium")
            dest = _output_dest(src, base, output_root, cached is not None)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cached if cached is not None else src, dest)
            kind = "compressed" if cached is not None else "fallback"
            return (kind, src, dest, cached)

        counts = {"compressed": 0, "fallback": 0, "skipped": 0,
                  "error": 0, "cancelled": 0}
        done = 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(job, item): item for item in items}
            for fut in as_completed(futures):
                done += 1
                try:
                    kind, src, dest, cached = fut.result()
                except Exception as exc:
                    kind, src, dest = "error", futures[fut][0], None
                    self._messages.put(("log", f"FAILED {src.name}: {exc}"))
                counts[kind] = counts.get(kind, 0) + 1
                if kind == "compressed":
                    self._messages.put((
                        "log", f"compressed {src.name}: "
                               f"{human_bytes(src.stat().st_size)} -> "
                               f"{human_bytes(Path(dest).stat().st_size)} "
                               f"({dest})"))
                elif kind == "fallback":
                    self._messages.put((
                        "log", f"fallback (original copied): {src.name} -> {dest}"))
                elif kind == "skipped":
                    self._messages.put(("log", f"skipped (below min size): {src.name}"))
                self._messages.put(("progress", (done, len(items))))
        self._messages.put(("done", counts))

    def _poll(self):
        try:
            while True:
                kind, payload = self._messages.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "progress":
                    done, total = payload
                    if total:
                        self.progress.configure(maximum=total, value=done)
                    self.status_var.set(f"Compressing… {done}/{total}")
                elif kind == "done":
                    self.compress_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    c = payload
                    self.status_var.set(
                        f"Done: {c.get('compressed', 0)} compressed, "
                        f"{c.get('fallback', 0)} fallback, "
                        f"{c.get('skipped', 0)} skipped, "
                        f"{c.get('error', 0)} errors, "
                        f"{c.get('cancelled', 0)} cancelled.")
                    self._log(f"Finished: {payload}")
                    self.progress.configure(value=self.progress["maximum"])
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


def main() -> None:
    root = tk.Tk()
    CompressorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
