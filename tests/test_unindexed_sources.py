"""TS / FLV 等没有时间索引的容器：取到的帧必须与从头解码的真值一致。"""
import contextlib
import importlib.util
import io
import os
import re
import subprocess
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

TIMES = [0.4, 1.0, 3.04, 5.24, 9.1, 12.345, 15.2]


def ffmpeg(*args):
    subprocess.run([stitch.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)], check=True)


class UnindexedSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = base = Path(cls.tmp.name)
        # GOP 6–8 秒，大于取帧时多解的 3 秒；画面比声音晚 0.7 秒开始。
        video = ["-itsoffset", "0.7", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=20"]
        audio = ["-f", "lavfi", "-i", "sine=d=20"]
        h264 = ["-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "150",
                "-bf", "2", "-pix_fmt", "yuv420p", "-c:a", "aac"]
        ffmpeg(*video, *audio, *h264, base / "a.ts")
        ffmpeg(*video, *audio, *h264, base / "b.flv")
        ffmpeg(*video, "-c:v", "flv1", "-g", "200", base / "c.flv")
        ffmpeg(*video, "-c:v", "mpeg2video", "-g", "200", "-sc_threshold", "1000000000", base / "d.mpg")
        # 从 GOP 中间截断：开头几秒没有可解码的画面。
        data = (base / "a.ts").read_bytes()
        (base / "e.ts").write_bytes(data[len(data) // 188 // 8 * 188:])

    def setUp(self):
        self.addCleanup(stitch.close_frame_sources)
        self.notes = io.StringIO()
        redirect = contextlib.redirect_stderr(self.notes)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def truth(self, video, seconds):
        """不跳转、从头解码，取文件起点之后 seconds 秒的第一帧。"""
        info = subprocess.run([stitch.FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True)
        start = float(re.search(rb"start: (-?[\d.]+)", info.stderr).group(1))
        target = self.base / "truth.png"
        target.unlink(missing_ok=True)
        # 截断文件开头大量帧无法解码，不能因此判整条命令失败。
        ffmpeg("-max_error_rate", "1", "-copyts", "-i", video,
               "-vf", f"trim=start={start + seconds:.6f}", "-frames:v", "1", target)
        with Image.open(target) as image:
            return image.convert("RGB").tobytes()

    def test_frames_match_full_decode(self):
        for name in ("a.ts", "b.flv", "c.flv", "d.mpg", "e.ts"):
            with self.subTest(name=name):
                video = self.base / name
                expected = [self.truth(video, seconds) for seconds in TIMES]
                batch = [frame.tobytes() for frame in stitch.grab_frames(video, TIMES)]
                single = [stitch.grab_frame(video, seconds).tobytes() for seconds in TIMES]
                self.assertEqual([a == b for a, b in zip(batch, expected)], [True] * len(TIMES))
                self.assertEqual([a == b for a, b in zip(single, expected)], [True] * len(TIMES))

    def test_remux_once_and_clean_up(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(stitch, "TMP_DIR", folder):
            stitch.grab_frames(self.base / "a.ts", [1.0, 2.0])
            stitch.grab_frame(self.base / "a.ts", 3.0)
            self.assertEqual(len(os.listdir(folder)), 1)
            self.assertEqual(self.notes.getvalue().count("转封装"), 1)
            stitch.close_frame_sources()
            self.assertEqual(os.listdir(folder), [])

    def test_failed_remux_is_reported_instead_of_wrong_frames(self):
        real = subprocess.run

        def broken(cmd, **kwargs):
            if "copy" in cmd:
                return subprocess.CompletedProcess(cmd, 1, b"", b"No space left on device")
            return real(cmd, **kwargs)

        with mock.patch.object(stitch.subprocess, "run", side_effect=broken):
            with self.assertRaisesRegex(SystemExit, "(?s)No space left.*--tmp-dir"):
                stitch.grab_frames(self.base / "a.ts", [1.0, 2.0])

    def test_indexed_source_is_used_directly(self):
        video = self.base / "f.mp4"
        ffmpeg("-i", self.base / "a.ts", "-c", "copy", video)
        source = stitch.frame_source(video)
        self.assertEqual((source.path, source.seek_args, source.batch), (str(video), [], True))


if __name__ == "__main__":
    unittest.main()
