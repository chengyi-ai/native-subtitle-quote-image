"""TS / FLV / AVI 等不能直接跳转的容器：取到的帧必须与从头解码的真值一致。"""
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


class CheckedSeekTests(unittest.TestCase):
    """AVI / WTV：不转封装，核对跳转落点后按原时间戳选帧。"""

    # 开头几秒、关键帧前后、差一帧的边界（4.946）、靠近片尾都要覆盖。
    TIMES = [0.0, 0.211, 1.341, 4.946, 5.306, 7.071, 8.35, 8.45, 9.5]
    SIZE = (320, 180)

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = base = Path(cls.tmp.name)
        source = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=10"]
        ntsc = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30000/1001:d=10"]
        audio = ["-f", "lavfi", "-i", "sine=d=10", "-c:a", "libmp3lame"]
        h264 = ["-c:v", "libx264", "-preset", "veryfast", "-g", "250", "-pix_fmt", "yuv420p"]
        xvid = ["-c:v", "mpeg4", "-vtag", "XVID", "-g", "250", "-sc_threshold", "1000000000", "-q:v", "5"]
        ffmpeg(*source, *audio, *h264, base / "h264_b.avi")
        ffmpeg(*ntsc, *h264, "-bf", "0", base / "h264_ntsc.avi")
        ffmpeg(*source, *xvid, "-bf", "2", base / "xvid_b.avi")
        ffmpeg(*source, *xvid, "-bf", "0", base / "xvid.avi")
        ffmpeg(*source, *h264, "-bsf:v", "h264_mp4toannexb", base / "h264.wtv")
        # 没写完的 AVI：末尾没有 idx1 索引。
        data = (base / "h264_b.avi").read_bytes()
        (base / "no_index.avi").write_bytes(data[:data.rindex(b"idx1")])
        # 坏索引：每个包都标成关键帧（第 5 字节起的 flags 含 0x10）。
        data = bytearray((base / "xvid_b.avi").read_bytes())
        index = data.rindex(b"idx1")
        size = int.from_bytes(data[index + 4:index + 8], "little")
        for entry in range(index + 8, index + 8 + size, 16):
            data[entry + 4] |= 0x10
        (base / "bad_index.avi").write_bytes(data)

    def setUp(self):
        self.addCleanup(stitch.close_frame_sources)
        self.notes = io.StringIO()
        redirect = contextlib.redirect_stderr(self.notes)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def truth(self, video, times):
        """从头完整解码，按时间戳取每个时间点及之后的第一帧。

        不用 trim / 输出端 -ss 当参考：它们会按 AVI 一帧一格的时间基四舍五入。
        """
        proc = subprocess.run(
            [stitch.FFMPEG, "-hide_banner", "-copyts", "-i", str(video), "-an",
             # 重排成 1000 秒一格，避免 FFmpeg 按帧率补帧或丢帧。
             "-vf", "showinfo,format=rgb24,settb=1/1000,setpts=N*1000000", "-r", "1/1000", "-f", "rawvideo", "-"],
            capture_output=True, check=True,
        )
        start = float(re.search(rb"start: (-?[\d.]+)", proc.stderr).group(1))
        stamps = [float(value) for value in re.findall(rb" pts_time:(\S+)", proc.stderr)]
        length = self.SIZE[0] * self.SIZE[1] * 3
        self.assertEqual(len(stamps) * length, len(proc.stdout))
        picked = [next(i for i, pts in enumerate(stamps) if pts >= start + t - 1e-5) for t in times]
        return [proc.stdout[i * length:(i + 1) * length] for i in picked]

    def check(self, *names):
        for name in names:
            with self.subTest(name=name):
                video = self.base / name
                expected = self.truth(video, self.TIMES)
                single = [stitch.grab_frame(video, seconds).tobytes() for seconds in self.TIMES]
                with mock.patch.object(stitch, "grab_frame", side_effect=AssertionError("不应退回逐帧")):
                    batch = [frame.tobytes() for frame in stitch.grab_frames(video, self.TIMES)]
                self.assertEqual([a == b for a, b in zip(single, expected)], [True] * len(expected))
                self.assertEqual([a == b for a, b in zip(batch, expected)], [True] * len(expected))

    def test_indexed_avi_matches_full_decode(self):
        self.check("h264_b.avi", "h264_ntsc.avi", "xvid_b.avi", "xvid.avi")
        self.assertEqual(self.notes.getvalue(), "")

    def test_unreliable_index_falls_back_to_full_decode(self):
        self.check("no_index.avi", "bad_index.avi", "h264.wtv")
        # 每个文件只提示一次。
        self.assertEqual(self.notes.getvalue().count("从头解码"), 3)

    def test_time_past_end_is_reported(self):
        video = self.base / "h264_b.avi"
        with self.assertRaisesRegex(SystemExit, "取帧失败 @ 30.00s"):
            stitch.grab_frame(video, 30.0)
        with self.assertRaisesRegex(SystemExit, "取帧失败 @ 30.00s"):
            stitch.grab_frames(video, [9.0, 30.0])


if __name__ == "__main__":
    unittest.main()
