"""Video compression engine (extracted from Drive Manager's ringo_bridge).

Transcodes videos to smaller MP4s (H.264 + copied audio, AAC retry when
the source audio cannot be copied into MP4) via ffmpeg, with encoder
auto-selection (NVENC -> VAAPI -> libx264), real encode progress and
cancellation, a validated on-disk cache keyed by source stats +
settings, and fallback-to-original semantics in callers when this
returns None. Cache lives in ./compressed_cache/ next to this file.

Run headless:  python3 compressor.py video.mkv [--preset balanced]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path


# ---------------------------------------------------------- compression
# Videos are transcoded just before upload (Drive-only): local originals
# stay untouched, Drive receives a smaller MP4. Results are cached under
# compressed_cache/ keyed by source stats + encode settings, so retries
# and re-runs reuse them. Any failure falls back to the original file.
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".wmv",
                    ".flv", ".m4v"}
_ENCODERS_CACHE = None

# Headless CLI presets (mirrors the GUI preset names/values).
CLI_PRESETS = {
    "smallest": (28, 720),
    "balanced": (23, 1080),
    "high": (18, 0),
}


def _available_encoders():
    global _ENCODERS_CACHE
    if _ENCODERS_CACHE is not None:
        return _ENCODERS_CACHE
    found = set()
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=30).stdout
        for name in ("libx264", "h264_nvenc", "h264_vaapi"):
            if name in out:
                found.add(name)
    except Exception:
        pass
    _ENCODERS_CACHE = found
    return found


def _choose_encoder(requested, available=None):
    """auto/gpu -> NVENC, then VAAPI, then libx264; cpu -> libx264."""
    available = _available_encoders() if available is None else available
    if requested in ("auto", "gpu"):
        if "h264_nvenc" in available and shutil.which("nvidia-smi"):
            return "h264_nvenc"
        if "h264_vaapi" in available and os.path.exists("/dev/dri/renderD128"):
            return "h264_vaapi"
    return "libx264"


def build_encode_command(src, dst, encoder, crf, max_height, preset="medium",
                         audio="copy"):
    """ffmpeg argv for one transcode.

    ``audio="copy"`` copies the source audio untouched; ``audio="aac"``
    re-encodes it (retry path for audio the MP4 muxer cannot copy).
    Progress blocks are emitted on stderr (``-progress pipe:2``).
    """
    filters = []
    if max_height:
        filters.append(f"scale=-2:min({max_height}\\,ih)")
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-progress", "pipe:2", "-y"]
    if encoder == "h264_vaapi":
        cmd += ["-vaapi_device", "/dev/dri/renderD128"]
    cmd += ["-i", str(src)]
    if encoder == "h264_nvenc":
        filters.append("format=nv12")
        cmd += ["-vf", ",".join(filters), "-c:v", "h264_nvenc",
                "-preset", "p4", "-cq", str(crf)]
    elif encoder == "h264_vaapi":
        filters += ["format=nv12", "hwupload"]
        cmd += ["-vf", ",".join(filters), "-c:v", "h264_vaapi",
                "-qp", str(crf)]
    else:
        filters.append("format=yuv420p")
        cmd += ["-vf", ",".join(filters), "-c:v", "libx264",
                "-preset", preset, "-crf", str(crf)]
    if audio == "aac":
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-movflags", "+faststart", str(dst)]
    return cmd


def _probe_duration(path):
    """Source duration in seconds via ffprobe, or None if unknown."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
        value = (json.loads(out.stdout or "{}").get("format") or {}) \
            .get("duration")
        seconds = float(value)
        return seconds if seconds > 0 else None
    except Exception:
        return None


def _run_ffmpeg(cmd, duration=None, progress_cb=None, cancel_event=None):
    """Run one encode; return (returncode, cancelled, last_error_line).

    Progress callbacks receive a 0.0-1.0 fraction (deduped to whole
    percents), or None when the duration is unknown. Setting
    ``cancel_event`` terminates ffmpeg promptly.
    """
    if cancel_event is not None and cancel_event.is_set():
        return -1, True, "cancelled"
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    errors = deque(maxlen=6)
    cancelled = False
    last_pct = -1
    try:
        for raw in proc.stderr:
            line = raw.strip()
            if not line:
                continue
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.terminate()
                break
            if line.startswith("out_time_us="):
                if progress_cb is not None:
                    try:
                        frac = int(line.split("=", 1)[1]) / 1_000_000 / duration \
                            if duration else None
                    except (ValueError, ZeroDivisionError):
                        frac = None
                    if frac is None:
                        if last_pct != -2:  # report "unknown" once, not per block
                            last_pct = -2
                            progress_cb(None)
                    else:
                        pct = int(min(frac, 1.0) * 100)
                        if pct != last_pct:
                            last_pct = pct
                            progress_cb(pct / 100)
                continue
            if "=" in line and line.split("=", 1)[0] in (
                    "frame", "fps", "stream_0_0_q", "bitrate", "total_size",
                    "out_time_ms", "dup_frames", "drop_frames", "speed",
                    "progress"):
                continue
            errors.append(line)
    except KeyboardInterrupt:
        proc.terminate()
        raise
    try:
        returncode = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        returncode = proc.wait()
    finally:
        if proc.stderr is not None:
            proc.stderr.close()
    if cancelled:
        returncode = -1
    elif returncode == 0 and progress_cb is not None and duration:
        progress_cb(1.0)
    tail = errors[-1][:200] if errors else ""
    return returncode, cancelled, tail


# ------------------------------------------------------------- cache

def _compress_cache_dir():
    path = Path(__file__).resolve().parent / "compressed_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_files(cache_dir):
    return [p for p in sorted(cache_dir.glob("*.mp4"))
            if ".tmp." not in p.name]


def cache_stats(cache_dir=None):
    """(file_count, total_bytes) of cached encodes."""
    cache_dir = Path(cache_dir) if cache_dir else _compress_cache_dir()
    files = _cache_files(cache_dir) if cache_dir.exists() else []
    return len(files), sum(p.stat().st_size for p in files)


def clear_cache(cache_dir=None):
    """Delete all cached encodes; return (file_count, bytes_freed)."""
    cache_dir = Path(cache_dir) if cache_dir else _compress_cache_dir()
    count, freed = 0, 0
    for p in _cache_files(cache_dir) if cache_dir.exists() else []:
        try:
            freed += p.stat().st_size
            p.unlink()
            count += 1
        except OSError:
            pass
    return count, freed


def prune_cache(max_bytes, cache_dir=None):
    """Delete oldest cached encodes until the cache fits ``max_bytes``."""
    cache_dir = Path(cache_dir) if cache_dir else _compress_cache_dir()
    if not cache_dir.exists():
        return 0, 0
    files = sorted(_cache_files(cache_dir), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    removed = freed = 0
    for p in files:
        if total <= max_bytes:
            break
        try:
            size = p.stat().st_size
            p.unlink()
            total -= size
            freed += size
            removed += 1
        except OSError:
            pass
    return removed, freed


def _compressed_cache_path(src, encoder, crf, max_height, preset):
    """Deterministic cache destination for a transcode (no encoding)."""
    src = Path(src)
    st = src.stat()
    key_src = (f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{encoder}"
               f"|{crf}|{max_height}|{preset}")
    key = hashlib.sha1(key_src.encode()).hexdigest()[:16]
    safe_stem = "".join(c if c.isalnum() or c in "-_" else "_"
                        for c in src.stem)[:60] or "video"
    return _compress_cache_dir() / f"{safe_stem}-{key}.mp4"


def _is_valid_mp4(path):
    """ffprobe sanity check for a cached encode (False if unreadable)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
        streams = json.loads(out.stdout or "{}").get("streams") or []
        return any(s.get("codec_type") == "video" for s in streams)
    except Exception:
        return not shutil.which("ffprobe")  # cannot verify: trust cache


def compress_video(src, encoder="auto", crf=28, max_height=720,
                   preset="medium", progress_cb=None, cancel_event=None,
                   log_cb=None):
    """Transcode src into the cache; return cached MP4 path or None.

    None means "upload the original" (ffmpeg missing, encode failed, or
    the result was not smaller — including when ``cancel_event`` was set;
    callers distinguish cancellation via the event). Successful encodes
    are cached by (path, size, mtime, settings) so repeat runs are free.
    ``progress_cb(fraction_or_None)`` reports encode progress;
    ``log_cb(message)`` receives human-readable log lines (print by
    default, so the CLI stays chatty).
    """
    def log(message):
        if log_cb is not None:
            log_cb(message)
        else:
            print(message, flush=True)

    src = Path(src)
    st = src.stat()
    dst = _compressed_cache_path(src, encoder, crf, max_height, preset)
    if dst.exists() and dst.stat().st_size > 0:
        if _is_valid_mp4(dst):
            if progress_cb is not None:
                progress_cb(1.0)
            return dst
        log(f"  cached encode invalid, re-encoding: {dst.name}")
        try:
            dst.unlink()
        except OSError:
            pass
    if cancel_event is not None and cancel_event.is_set():
        return None
    duration = _probe_duration(src) if progress_cb is not None else None
    chosen = _choose_encoder(encoder)
    encoders = [chosen] + (["libx264"] if chosen != "libx264" else [])
    for enc in encoders:
        # Audio copy first; on failure retry this encoder with AAC audio
        # (e.g. PCM sources the MP4 muxer rejects) before giving up.
        for audio in ("copy", "aac"):
            tmp = dst.parent / f"{dst.stem}.{os.getpid()}" \
                f".{threading.get_ident()}.tmp.mp4"
            log(f"  compressing ({enc}, crf {crf}, "
                f"max-height {max_height or 'orig'}, audio {audio}): {src.name}")
            try:
                returncode, cancelled, tail = _run_ffmpeg(
                    build_encode_command(src, tmp, enc, crf, max_height,
                                         preset, audio=audio),
                    duration=duration, progress_cb=progress_cb,
                    cancel_event=cancel_event)
                if cancelled:
                    log(f"  compression cancelled: {src.name}")
                    return None
                if returncode == 0 and tmp.exists() \
                        and 0 < tmp.stat().st_size < st.st_size:
                    os.replace(tmp, dst)
                    return dst
                log(f"  compression via {enc} (audio {audio}) "
                    f"failed/no-gain ({tail}), trying next/fallback")
                if returncode == 0:
                    break  # encode fine but not smaller: AAC won't help
            except Exception as exc:
                log(f"  compression via {enc} error: {exc}")
                break
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


# ------------------------------------------------------- path helpers

def iter_video_files(root):
    """Video files under a file/dir, sorted; skips __compressed outputs
    and anything inside a compressed_cache/ directory."""
    root = Path(root)
    if root.is_file():
        candidates = [root]
    elif root.is_dir():
        candidates = sorted(p for p in root.rglob("*") if p.is_file())
    else:
        return []
    return [p for p in candidates
            if p.suffix.lower() in VIDEO_EXTENSIONS
            and "compressed_cache" not in p.parts
            and not p.stem.endswith("__compressed")]


def output_destination(src, base, output_root, compressed, taken=None,
                       overwrite=False):
    """Destination for one result.

    Encodes are MP4; fallbacks copy the original bytes, so they keep the
    source extension instead of getting a misleading ``.mp4`` name.
    Never resolves to the source itself. Unless ``overwrite``, existing
    files and names already claimed this run (``taken``) get a ``__2``,
    ``__3`` … suffix instead of being clobbered.
    """
    src, base = Path(src), Path(base)
    suffix = ".mp4" if compressed else (src.suffix.lower() or ".mp4")
    if output_root is not None:
        try:
            rel = src.relative_to(base)
        except ValueError:
            rel = Path(src.name)
        dest = Path(output_root) / rel.with_suffix(suffix)
    else:
        dest = src.with_name(f"{src.stem}__compressed{suffix}")
    if dest.resolve() == src.resolve():
        dest = src.with_name(f"{src.stem}__compressed{suffix}")
    candidate, n = dest, 2
    while (taken is not None and candidate in taken) or (
            not overwrite and candidate.exists()
            and candidate.resolve() != src.resolve()):
        candidate = dest.with_name(f"{dest.stem}__{n}{dest.suffix}")
        n += 1
    if taken is not None:
        taken.add(candidate)
    return candidate


# ---------------------------------------------------------------- CLI

def _human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="ringo-compressor",
        description="Compress videos to smaller MP4s (originals untouched).")
    parser.add_argument("files", nargs="*", help="videos or folders (recursive)")
    parser.add_argument("--preset", choices=sorted(CLI_PRESETS),
                        default="smallest", help="default: smallest (CRF 28, ≤720p)")
    parser.add_argument("--encoder", choices=("auto", "gpu", "cpu"),
                        default="auto")
    parser.add_argument("--output-dir", help="default: next to each source")
    parser.add_argument("--overwrite", action="store_true",
                        help="overwrite existing outputs instead of __2 suffixes")
    parser.add_argument("--min-size-mb", type=float, default=0,
                        help="skip files at/below this size")
    parser.add_argument("--cache-info", action="store_true",
                        help="print cache stats and exit")
    parser.add_argument("--clear-cache", action="store_true",
                        help="delete all cached encodes and exit")
    parser.add_argument("--prune-cache", type=float, metavar="MB",
                        help="delete oldest cache entries over this total size")
    args = parser.parse_args(argv)

    if args.cache_info:
        count, size = cache_stats()
        print(f"cache: {count} file(s), {_human_bytes(size)}")
        return 0
    if args.clear_cache:
        count, freed = clear_cache()
        print(f"cache cleared: {count} file(s), {_human_bytes(freed)} freed")
        return 0
    if args.prune_cache is not None:
        removed, freed = prune_cache(int(args.prune_cache * 1024 * 1024))
        print(f"cache pruned: {removed} file(s), {_human_bytes(freed)} freed")
        return 0
    if not args.files:
        parser.error("no input files (or use --cache-info/--clear-cache/--prune-cache)")

    crf, max_height = CLI_PRESETS[args.preset]
    min_bytes = int(args.min_size_mb * 1024 * 1024)
    cancel = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: cancel.set())

    items = []
    errors = 0
    for raw in args.files:
        path = Path(raw)
        if not path.exists():
            print(f"missing: {path}", file=sys.stderr)
            errors += 1
            continue
        base = path if path.is_dir() else path.parent
        items += [(p, base) for p in iter_video_files(path)]

    output_root = Path(args.output_dir) if args.output_dir else None
    taken, totals = set(), {"compressed": 0, "fallback": 0, "skipped": 0,
                            "in": 0, "out": 0}
    for src, base in items:
        if cancel.is_set():
            print("\ncancelled")
            break
        try:
            src_size = src.stat().st_size
        except OSError as exc:
            print(f"error: {src}: {exc}", file=sys.stderr)
            errors += 1
            continue
        if src_size <= min_bytes:
            totals["skipped"] += 1
            print(f"skipped (below min size): {src.name}")
            continue

        def progress(frac, name=src.name):
            text = f"  {name}: encoding…" if frac is None \
                else f"  {name}: {int(frac * 100)}%"
            print(f"\r{text:<60}", end="", flush=True)

        cached = compress_video(src, encoder=args.encoder, crf=crf,
                                max_height=max_height, progress_cb=progress,
                                cancel_event=cancel)
        print(" " * 62, "\r", end="", flush=True)
        if cancel.is_set():
            print("cancelled")
            break
        dest = output_destination(src, base, output_root, cached is not None,
                                  taken=taken, overwrite=args.overwrite)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached if cached is not None else src, dest)
        if cached is not None:
            totals["compressed"] += 1
            totals["in"] += src_size
            totals["out"] += dest.stat().st_size
            print(f"compressed {src.name}: {_human_bytes(src_size)} -> "
                  f"{_human_bytes(dest.stat().st_size)} ({dest})")
        else:
            totals["fallback"] += 1
            print(f"fallback (original copied): {src.name} -> {dest}")

    saved = totals["in"] - totals["out"]
    pct = (100 * saved / totals["in"]) if totals["in"] else 0
    print(f"done: {totals['compressed']} compressed, {totals['fallback']} "
          f"fallback, {totals['skipped']} skipped"
          + (f" · saved {_human_bytes(saved)} ({pct:.0f}%)" if saved else ""))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
