"""Video compression engine (extracted from Drive Manager's ringo_bridge).

Transcodes videos to smaller MP4s (H.264 + copied audio) via ffmpeg,
with encoder auto-selection (NVENC -> VAAPI -> libx264 x264), a
validated on-disk cache keyed by source stats + settings, and
fallback-to-original semantics in callers when this returns None.
Cache lives in ./compressed_cache/ next to this file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from datetime import date, datetime
from pathlib import Path


# ---------------------------------------------------------- compression
# Videos are transcoded just before upload (Drive-only): local originals
# stay untouched, Drive receives a smaller MP4. Results are cached under
# compressed_cache/ keyed by source stats + encode settings, so retries
# and re-runs reuse them. Any failure falls back to the original file.
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".wmv",
                    ".flv", ".m4v"}
_ENCODERS_CACHE = None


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


def build_encode_command(src, dst, encoder, crf, max_height, preset="medium"):
    """ffmpeg argv for one transcode (audio always copied untouched)."""
    filters = []
    if max_height:
        filters.append(f"scale=-2:min({max_height}\\,ih)")
    cmd = ["ffmpeg", "-y"]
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
    cmd += ["-c:a", "copy", "-movflags", "+faststart", str(dst)]
    return cmd


def _compress_cache_dir():
    path = Path(__file__).resolve().parent / "compressed_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _should_compress(path, threshold_bytes):
    path = Path(path)
    return path.suffix.lower() in VIDEO_EXTENSIONS \
        and path.stat().st_size > threshold_bytes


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
                   preset="medium"):
    """Transcode src into the cache; return cached MP4 path or None.

    None means "upload the original" (ffmpeg missing, encode failed, or
    the result was not smaller). Successful encodes are cached by
    (path, size, mtime, settings) so repeat runs are free.
    """
    src = Path(src)
    st = src.stat()
    dst = _compressed_cache_path(src, encoder, crf, max_height, preset)
    if dst.exists() and dst.stat().st_size > 0:
        if _is_valid_mp4(dst):
            return dst
        print(f"  cached encode invalid, re-encoding: {dst.name}", flush=True)
        try:
            dst.unlink()
        except OSError:
            pass
    chosen = _choose_encoder(encoder)
    attempts = [chosen] + (["libx264"] if chosen != "libx264" else [])
    for enc in attempts:
        tmp = dst.parent / f"{dst.stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
        print(f"  compressing ({enc}, crf {crf}, "
              f"max-height {max_height or 'orig'}): {src.name}", flush=True)
        try:
            proc = subprocess.run(
                build_encode_command(src, tmp, enc, crf, max_height, preset),
                capture_output=True, text=True)
            if proc.returncode == 0 and tmp.exists() \
                    and 0 < tmp.stat().st_size < st.st_size:
                os.replace(tmp, dst)
                return dst
            tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            print(f"  compression via {enc} failed/no-gain "
                  f"({tail[0][:200]}), trying next/fallback",
                  flush=True)
        except Exception as exc:
            print(f"  compression via {enc} error: {exc}", flush=True)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return None


NAME_PATTERNS = ("original", "date", "category-date", "sequential")

_FILENAME_DATE_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_FILENAME_DASH_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


def _valid_date(y, m, d):
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def _file_date(src):
    """Best civil date for a file: filename pattern, then EXIF/video
    creation metadata, then filesystem mtime (today if all fails).
    Copied files (plain `cp` without -p) lose mtime but keep filenames
    and EXIF, so both outrank mtime."""
    src = Path(src)
    name = src.name
    m = _FILENAME_DATE_RE.search(name)
    if m:
        found = _valid_date(m.group(1), m.group(2), m.group(3))
        if found:
            return found
    m = _FILENAME_DASH_DATE_RE.search(name)
    if m:
        found = _valid_date(m.group(1), m.group(2), m.group(3))
        if found:
            return found
    stem = src.stem
    if re.fullmatch(r"\d{13}", stem):  # epoch milliseconds filename
        try:
            return datetime.fromtimestamp(int(stem) / 1000).date()
        except (OSError, OverflowError, ValueError):
            pass
    elif re.fullmatch(r"\d{10}", stem):  # epoch seconds filename
        try:
            return datetime.fromtimestamp(int(stem)).date()
        except (OSError, OverflowError, ValueError):
            pass
    # EXIF DateTimeOriginal (36867), then DateTime (306)
    try:
        from PIL import Image
        with Image.open(src) as im:
            exif = im.getexif()
            for tag in (36867, 306):
                raw = exif.get(tag) if exif else None
                if raw:
                    parsed = datetime.strptime(str(raw)[:19], "%Y:%m:%d %H:%M:%S")
                    return parsed.date()
    except Exception:
        pass
    # Video container creation_time via ffprobe
    if src.suffix.lower() in VIDEO_EXTENSIONS:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "format_tags=creation_time", "-of", "json", str(src)],
                capture_output=True, text=True, timeout=30)
            created = (json.loads(out.stdout or "{}").get("format", {})
                       .get("tags", {}).get("creation_time") or "")
            if created:
                return datetime.fromisoformat(created.replace("Z", "+00:00")).date()
        except Exception:
            pass
    try:
        return datetime.fromtimestamp(src.stat().st_mtime).date()
    except OSError:
        return date.today()


def _apply_upload_names(rows, pattern):
    """Assign row['upload_name'] per naming pattern (original = unchanged).

    Patterns: date -> YYYY-MM-DD_<name>; category-date ->
    <Category>_YYYY-MM-DD_<name>; sequential -> <Category>_NNN_<name>
    (numbered per account+folder+category in plan order). Dates come
    from _file_date (filename -> EXIF/video metadata -> mtime).
    """
    if not pattern or pattern == "original":
        return rows
    counters = {}
    for r in rows:
        src = Path(r.get("source_local_path") or r["local_path"])
        day = _file_date(src).strftime("%Y-%m-%d")
        cat = str(r.get("ringo_category") or "File").replace("/", "_")
        key = (r.get("target_account"), r.get("target_folder"), cat)
        counters[key] = counters.get(key, 0) + 1
        fname = r["file_name"]
        if pattern == "date":
            name = f"{day}_{fname}"
        elif pattern == "category-date":
            name = f"{cat}_{day}_{fname}"
        elif pattern == "sequential":
            name = f"{cat}_{counters[key]:03d}_{fname}"
        else:
            name = fname
        r["upload_name"] = name
    return rows


