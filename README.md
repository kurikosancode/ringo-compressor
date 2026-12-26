# Ringo Compressor

Standalone video compressor GUI — the same compression engine Drive Manager's
upload bridge uses (extracted from `drive-manager/src/ringo_bridge.py`), as its
own little project next to `ringo-organize` and `drive-manager`.

- Pick files or a whole folder (recursive), choose a preset
  (Smallest CRF 28/≤720p · Balanced CRF 23/≤1080p · High CRF 18/original size)
  and encoder (Auto = NVENC → VAAPI → libx264, GPU, or CPU).
- Audio is always copied untouched; output is MP4 (H.264, faststart).
- Encodes are cached in `compressed_cache/` keyed by source + settings, so
  re-runs and (with identical settings) Drive Manager uploads reuse them.
  Any encode failure falls back to copying the original file (keeping its
  original extension, since the bytes are unchanged).
- Originals are never modified. With no output folder set, results land next
  to each source as `<name>__compressed.mp4`. Already-compressed
  (`__compressed`) outputs are skipped when adding files/folders.

## Run

Requires `ffmpeg`/`ffprobe` on PATH and Python 3.10+ with Tkinter
(`sudo apt install python3-tk ffmpeg` on Mint/Debian) plus Pillow for the icon:

```bash
python3 compressor_gui.py
# or via the "Video Compressor" desktop shortcut
```

## Files

| File | Purpose |
|---|---|
| `compressor_gui.py` | Tkinter GUI (queue, presets, progress, log) |
| `compressor.py` | Transcode engine (probe/encode/cache) extracted from the DM bridge |
| `theme.py` | Shared light/dark UI theme (same design system as Ringo Organizer) |
| `assets/icon.png` | App icon (transparent) |

## Notes

Drive Manager's upload bridge keeps its own copy of this engine for upload-time
Drive-only compression; this project is the manual/offline counterpart and
shares the same settings vocabulary (presets/encoder names).
