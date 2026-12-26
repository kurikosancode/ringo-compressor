"""Stdlib unittest suite:  python3 -m unittest discover -s tests -v"""

import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import compressor
from compressor import (
    build_encode_command,
    cache_stats,
    clear_cache,
    iter_video_files,
    output_destination,
    prune_cache,
)
from compressor_gui import load_settings, save_settings


class BuildEncodeCommandTests(unittest.TestCase):
    def test_libx264_scales_and_copies_audio(self):
        cmd = build_encode_command("in.mkv", "out.mp4", "libx264", 28, 720)
        self.assertTrue(any("scale=-2:min(720\\,ih)" in c for c in cmd))
        self.assertIn("libx264", cmd)
        self.assertIn("-crf", cmd)
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertIn("-progress", cmd)  # live progress for GUI/CLI

    def test_no_max_height_means_no_scale(self):
        cmd = build_encode_command("in.mkv", "out.mp4", "libx264", 18, 0)
        self.assertFalse(any(c.startswith("scale=") for c in cmd))

    def test_aac_retry_reencodes_audio(self):
        cmd = build_encode_command("in.mkv", "out.mp4", "libx264", 28, 720,
                                   audio="aac")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")

    def test_nvenc_and_vaapi(self):
        nvenc = build_encode_command("in.mkv", "o.mp4", "h264_nvenc", 23, 1080)
        self.assertIn("h264_nvenc", nvenc)
        self.assertIn("-cq", nvenc)
        vaapi = build_encode_command("in.mkv", "o.mp4", "h264_vaapi", 23, 0)
        self.assertIn("h264_vaapi", vaapi)
        self.assertIn("-vaapi_device", vaapi)
        self.assertIn("hwupload", " ".join(vaapi))


class ChooseEncoderTests(unittest.TestCase):
    def test_cpu_is_libx264(self):
        self.assertEqual(compressor._choose_encoder("cpu", available=set()),
                         "libx264")

    def test_auto_falls_back_to_libx264(self):
        self.assertEqual(compressor._choose_encoder("auto", available=set()),
                         "libx264")

    def test_auto_prefers_nvenc_when_present(self):
        with mock.patch("compressor.shutil.which", return_value="/usr/bin/nvidia-smi"):
            self.assertEqual(
                compressor._choose_encoder("gpu", available={"h264_nvenc"}),
                "h264_nvenc")

    def test_auto_uses_vaapi_when_no_nvenc(self):
        with mock.patch("compressor.os.path.exists", return_value=True):
            self.assertEqual(
                compressor._choose_encoder("auto", available={"h264_vaapi"}),
                "h264_vaapi")


class OutputDestinationTests(unittest.TestCase):
    def test_next_to_source(self):
        self.assertEqual(
            output_destination("/v/a.mkv", "/v", None, True),
            Path("/v/a__compressed.mp4"))
        self.assertEqual(  # fallback keeps original bytes' extension
            output_destination("/v/a.mkv", "/v", None, False),
            Path("/v/a__compressed.mkv"))

    def test_output_root_preserves_relative_path(self):
        self.assertEqual(
            output_destination("/v/sub/a.mkv", "/v", "/out", True),
            Path("/out/sub/a.mp4"))

    def test_never_the_source_itself(self):
        dest = output_destination("/v/a.mp4", "/v", "/v", True)
        self.assertEqual(dest, Path("/v/a__compressed.mp4"))

    def test_existing_output_gets_suffix_unless_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "a.mp4").write_bytes(b"old")
            src = out / "a.mp4"  # different dir below avoids src==dest path
            dest = output_destination("/v/a.mp4", "/v", out, True)
            self.assertEqual(dest, out / "a__2.mp4")
            self.assertEqual(
                output_destination("/v/a.mp4", "/v", out, True, overwrite=True),
                out / "a.mp4")
            del src

    def test_taken_names_are_not_reused(self):
        taken = set()
        first = output_destination("/v/a.mkv", "/v", "/out", True, taken=taken)
        second = output_destination("/v/a.mkv", "/v", "/out", True, taken=taken)
        self.assertEqual(first, Path("/out/a.mp4"))
        self.assertEqual(second, Path("/out/a__2.mp4"))


class CacheTests(unittest.TestCase):
    def _make_cache(self, td):
        cache = Path(td)
        for name, size, mtime in (("old.mp4", 100, 1000),
                                  ("mid.mp4", 200, 2000),
                                  ("new.mp4", 300, 3000)):
            p = cache / name
            p.write_bytes(b"x" * size)
            os.utime(p, (mtime, mtime))
        (cache / "run.123.tmp.mp4").write_bytes(b"partial")  # ignored
        return cache

    def test_stats_clear_prune(self):
        with tempfile.TemporaryDirectory() as td:
            cache = self._make_cache(td)
            self.assertEqual(cache_stats(cache), (3, 600))
            removed, freed = prune_cache(400, cache_dir=cache)
            self.assertEqual((removed, freed), (2, 300))  # oldest first
            self.assertEqual(cache_stats(cache), (1, 300))
            removed, freed = clear_cache(cache_dir=cache)
            self.assertEqual((removed, freed), (1, 300))
            self.assertEqual(cache_stats(cache), (0, 0))
            self.assertTrue((cache / "run.123.tmp.mp4").exists())


class IterVideoFilesTests(unittest.TestCase):
    def test_skips_outputs_and_cache_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel in ("a.mkv", "sub/b.mp4", "sub/c__compressed.mp4",
                        "compressed_cache/d.mp4", "notes.txt"):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
            found = [str(p.relative_to(root)) for p in iter_video_files(root)]
            self.assertEqual(found, ["a.mkv", "sub/b.mp4"])


class SettingsTests(unittest.TestCase):
    def test_roundtrip_and_corrupt_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            save_settings({"preset": "Balanced", "dark": True}, path=path)
            self.assertEqual(load_settings(path)["preset"], "Balanced")
            path.write_text("not json")
            self.assertEqual(load_settings(path), {})
            self.assertEqual(load_settings(Path(td) / "missing.json"), {})


class AudioRetryTests(unittest.TestCase):
    """compress_video orchestration with the ffmpeg runner mocked out."""

    def _run(self, fake_run):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "clip.mkv"
            src.write_bytes(b"x" * 10_000)
            cache = root / "cache"
            cache.mkdir()
            with mock.patch.object(compressor, "_compress_cache_dir",
                                    lambda: cache), \
                    mock.patch.object(compressor, "_choose_encoder",
                                      lambda requested=None, available=None: "libx264"), \
                    mock.patch.object(compressor, "_run_ffmpeg", fake_run):
                return compressor.compress_video(src, encoder="cpu")

    def test_copy_failure_retries_same_encoder_with_aac(self):
        calls = []

        def fake_run(cmd, **_kw):
            calls.append(cmd)
            if len(calls) == 1:
                return 1, False, "could not copy audio"
            Path(cmd[-1]).write_bytes(b"y" * 100)
            return 0, False, ""

        out = self._run(fake_run)
        self.assertIsNotNone(out)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("-c:a") + 1], "aac")

    def test_cancel_stops_without_aac_retry(self):
        calls = []

        def fake_run(cmd, **_kw):
            calls.append(cmd)
            return -1, True, "cancelled"

        self.assertIsNone(self._run(fake_run))
        self.assertEqual(len(calls), 1)

    def test_no_gain_does_not_retry_audio(self):
        calls = []

        def fake_run(cmd, **_kw):
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"y" * 20_000)  # bigger than source
            return 0, False, ""

        self.assertIsNone(self._run(fake_run))
        self.assertEqual(len(calls), 1)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe not on PATH")
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.cache = self.root / "cache"
        def fake_cache_dir():
            self.cache.mkdir(parents=True, exist_ok=True)
            return self.cache

        patcher = mock.patch.object(compressor, "_compress_cache_dir",
                                    fake_cache_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_video(self, name, audio_codec="aac"):
        src = self.root / name
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error",
             "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "12",
             "-c:a", audio_codec, "-shortest", str(src)],
            check=True, capture_output=True)
        return src

    def test_compress_reports_progress_and_shrinks(self):
        src = self._make_video("clip.mkv")
        fractions = []
        out = compressor.compress_video(src, encoder="cpu", crf=28,
                                        max_height=720,
                                        progress_cb=fractions.append)
        self.assertIsNotNone(out)
        self.assertLess(out.stat().st_size, src.stat().st_size)
        self.assertTrue(fractions and fractions[-1] == 1.0)
        self.assertEqual(fractions, sorted(fractions))

    def test_pcm_audio_source_compresses(self):
        # PCM-in-MP4 copy may be rejected by the muxer; the AAC retry
        # must still produce a valid smaller MP4 either way.
        src = self._make_video("pcm.mkv", audio_codec="pcm_s16le")
        out = compressor.compress_video(src, encoder="cpu", crf=28,
                                        max_height=720)
        self.assertIsNotNone(out)
        self.assertTrue(compressor._is_valid_mp4(out))

    def test_cancelled_before_start_returns_none(self):
        src = self._make_video("clip.mkv")
        event = threading.Event()
        event.set()
        self.assertIsNone(compressor.compress_video(
            src, encoder="cpu", cancel_event=event))


if __name__ == "__main__":
    unittest.main()
