# Ringo Compressor

Standalone video compressor GUI — the same compression engine Drive Manager's
upload bridge uses (extracted from `drive-manager/src/ringo_bridge.py`), as its
own little project next to `ringo-organize` and `drive-manager`.

- Pick files or a whole folder (recursive) — or drop them on the window
  (optional `tkinterdnd2`) — choose a preset
  (Smallest CRF 28/≤720p · Balanced CRF 23/≤1080p · High CRF 18/original size)
  and encoder (Auto = NVENC → VAAPI → libx264, GPU, or CPU). Per-file
  progress/ETA, true cancellation, light/dark toggle, and settings that
  persist between launches (`settings.json`).
- Audio is copied untouched (re-encoded to AAC only when the MP4 muxer
  rejects the copy); output is MP4 (H.264, faststart). Existing outputs
  are never silently overwritten — collisions get `__2` names unless you
  confirm an overwrite.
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

Headless CLI (same engine/cache):

```bash
python3 compressor.py video.mkv folder/ --preset balanced --encoder gpu
python3 compressor.py --cache-info        # also: --clear-cache, --prune-cache 500
python3 -m unittest discover -s tests     # test suite (stdlib only)
```

## Files

| File | Purpose |
|---|---|
| `compressor_gui.py` | Tkinter GUI (queue tree, presets, progress/ETA, log, settings) |
| `compressor.py` | Transcode engine (probe/encode/cache) + headless CLI |
| `theme.py` | Shared light/dark UI theme (same design system as Ringo Organizer) |
| `tests/test_compressor.py` | Unit + ffmpeg integration tests |
| `assets/icon.png` | App icon (transparent) |

## Notes

Drive Manager's upload bridge keeps its own copy of this engine for upload-time
Drive-only compression; this project is the manual/offline counterpart and
shares the same settings vocabulary (presets/encoder names).
