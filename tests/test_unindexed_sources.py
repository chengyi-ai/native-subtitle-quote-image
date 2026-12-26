"""没有时间索引的容器（TS、FLV、MPEG-PS）取帧必须与从头解码的真值逐像素一致。"""
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/native-subtitle-quote-image/scripts/native_subtitle_stitch.py"
SPEC = importlib.util.spec_from_file_location("stitch_unindexed", SCRIPT)
stitch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stitch)

DURATION = 24


def run(*args):
    return subprocess.run(
        [stitch.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
        check=True, capture_output=True,
    ).stdout


def truth(path, seconds):
    """不跳转，从头解码取第一帧时间戳不早于 seconds 的画面。"""
    png = run("-i", path, "-vf", f"trim=start={seconds:.3f}", "-frames:v", "1",
              "-f", "image2pipe", "-c:v", "png", "-")
    return Image.open(io.BytesIO(png)).convert("RGB").tobytes()


class UnindexedSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        # 长 GOP、非整数帧率：跳转最容易落到目标之后的关键帧。
        cls.mp4 = cls.base / "a.mp4"
        run("-f", "lavfi", "-i", f"testsrc2=s=320x180:r=24000/1001:d={DURATION}",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "250", cls.mp4)
        cls.ts = cls.base / "a.ts"
        run("-i", cls.mp4, "-c", "copy", cls.ts)

    def setUp(self):
        stitch.seekable_source.cache_clear()
        self.addCleanup(stitch.seekable_source.cache_clear)
        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def assert_matches_truth(self, path, times=(0, 0.745, 1.0, 3.04, 5.0, 10.01, 15.1, 23.8)):
        for seconds in times:
            with self.subTest(path=path.name, seconds=seconds):
                self.assertEqual(
                    stitch.grab_frame(path, seconds).tobytes(), truth(path, seconds)
                )

    def test_ts_flv_and_ps_match_truth(self):
        run("-i", self.mp4, "-c", "copy", self.base / "a.flv")
        run("-i", self.mp4, "-c:v", "mpeg2video", "-b:v", "2M", "-g", "200", "-bf", "2",
            self.base / "a.mpg")
        for name in ("a.ts", "a.flv", "a.mpg"):
            self.assert_matches_truth(self.base / name)
        self.assertNotIn("转封装失败", self.stderr.getvalue())

    def test_container_is_detected_by_content_not_extension(self):
        disguised = self.base / "disguised.mp4"
        disguised.write_bytes(self.ts.read_bytes())
        self.assert_matches_truth(disguised, (0, 10.01, 23.8))

    def test_video_starting_after_zero_keeps_timeline(self):
        # 音频先开始 0.5 秒的 FLV。
        late = self.base / "late.flv"
        run("-itsoffset", "0.5", "-i", self.mp4, "-f", "lavfi", "-i", f"sine=d={DURATION}",
            "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", late)
        self.assert_matches_truth(late)
        # 从 GOP 中间切开的直播片段：第一个关键帧之前没有可用画面。
        data = self.ts.read_bytes()
        cut = self.base / "cut.ts"
        cut.write_bytes(data[len(data) // 188 // 5 * 188:])
        self.assert_matches_truth(cut, (0, 1.0, 5.0, 10.01, 15.1))
        self.assertGreater(stitch.seekable_source(str(cut), None)[1], 0)

    def test_falls_back_to_full_decode_when_remux_fails(self):
        real = stitch.ffmpeg

        def broken(args, **kwargs):
            if "copy" in args:
                raise SystemExit("No space left on device")
            return real(args, **kwargs)

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            stitch, "TMP_DIR", folder
        ), mock.patch.object(stitch, "ffmpeg", side_effect=broken):
            self.assert_matches_truth(self.ts, (0, 10.01, 23.8))
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(self.stderr.getvalue().count("从头解码"), 1)

    def test_ffmpeg_without_movie_timescale_still_remuxes(self):
        real = stitch.ffmpeg

        def old(args, **kwargs):
            if "-movie_timescale" in args:
                raise SystemExit("Unrecognized option 'movie_timescale'")
            return real(args, **kwargs)

        with mock.patch.object(stitch, "ffmpeg", side_effect=old):
            self.assert_matches_truth(self.ts, (0, 10.01, 23.8))
        self.assertNotIn("转封装失败", self.stderr.getvalue())

    def test_indexed_container_is_read_directly(self):
        self.assertEqual(stitch.seekable_source(str(self.mp4), None), (str(self.mp4), 0.0))
        self.assertEqual(self.stderr.getvalue(), "")

    def test_cli_remuxes_once_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_dir = Path(folder) / "tmp"
            tmp_dir.mkdir()
            out = Path(folder) / "sheet.jpg"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "sample", str(self.ts), "--interval", "6",
                 "--out", str(out), "--tmp-dir", str(tmp_dir)],
                capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(out.is_file())
            self.assertEqual(result.stderr.count("无损转封装"), 1)
            self.assertEqual(list(tmp_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
