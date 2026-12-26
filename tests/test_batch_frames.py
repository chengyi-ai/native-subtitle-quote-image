"""批量取帧：结果必须与逐帧 grab_frame 完全一致，不适合批量的情况要退回逐帧。"""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/native-subtitle-quote-image/scripts/native_subtitle_stitch.py"
SPEC = importlib.util.spec_from_file_location("stitch_batch", SCRIPT)
stitch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stitch)


class GroupTimesTests(unittest.TestCase):
    def test_splits_on_gap_and_size(self):
        self.assertEqual(stitch.group_times([1, 3, 20, 24, 40]), [[1, 3], [20, 24], [40]])
        many = [index * 0.5 for index in range(stitch.FRAME_GROUP_SIZE + 3)]
        self.assertEqual(
            [len(group) for group in stitch.group_times(many)], [stitch.FRAME_GROUP_SIZE, 3]
        )


class BatchFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        base = Path(cls.tmp.name)
        # 长 GOP、非整数帧率：最容易暴露跳转和时间戳舍入造成的错帧。
        cls.video = base / "a.mp4"
        subprocess.run(
            [stitch.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30000/1001:d=16",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "300", "-bf", "2",
             "-pix_fmt", "yuv420p", str(cls.video)],
            check=True,
        )

    def test_batch_matches_single_frames(self):
        times = [0.0, 1.001, 2.5, 3.0, 3.337, 5.005, 7.2054, 11.9, 12.345, 15.2]
        expected = [stitch.grab_frame(self.video, seconds).tobytes() for seconds in times]
        with mock.patch.object(stitch, "grab_frame", side_effect=AssertionError("不应退回逐帧")):
            frames = stitch.grab_frames(self.video, times)
        self.assertEqual([frame.tobytes() for frame in frames], expected)

    def test_low_fps_and_frame_boundaries_match_single_frames(self):
        # 低帧率最容易被补帧或丢帧；整数秒恰好落在帧边界上。
        video = Path(self.tmp.name) / "slow.mkv"
        subprocess.run(
            [stitch.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=s=320x180:r=1/2:d=40",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)],
            check=True,
        )
        times = [0.0, 2.0, 5.1, 8.0, 12.0, 16.5, 20.0, 24.0]
        expected = [stitch.grab_frame(video, seconds).tobytes() for seconds in times]
        with mock.patch.object(stitch, "grab_frame", side_effect=AssertionError("不应退回逐帧")):
            frames = stitch.grab_frames(video, times)
        self.assertEqual([frame.tobytes() for frame in frames], expected)

    def test_two_times_on_the_same_frame_fall_back(self):
        times = [5.001, 5.002]
        self.assertIsNone(stitch.grab_group(self.video, times))
        first, second = stitch.grab_frames(self.video, times)
        self.assertEqual(first.tobytes(), second.tobytes())
        self.assertEqual(first.tobytes(), stitch.grab_frame(self.video, 5.001).tobytes())

    def test_missing_frame_falls_back_to_single_error(self):
        self.assertIsNone(stitch.grab_group(self.video, [14.0, 30.0]))
        with self.assertRaisesRegex(SystemExit, "30.00s"):
            stitch.grab_frames(self.video, [14.0, 30.0])

    def test_prefetch_keeps_order_and_isolates_failures(self):
        cards = [[1.0, 2.0], [14.0, 30.0], [5.0, 6.0], [7.0, 8.0], [9.0, 10.0]]
        loaded = list(stitch.prefetch_cards(self.video, cards))
        self.assertIsNone(loaded[1])
        for times, frames in zip(cards, loaded):
            if frames is not None:
                self.assertEqual(
                    [frame.tobytes() for frame in frames],
                    [stitch.grab_frame(self.video, seconds).tobytes() for seconds in times],
                )

    def render_cards(self, folder):
        manifest = Path(folder) / "m.json"
        cards = [{"title": f"c{k}", "times": [1 + k * 2, 2 + k * 2, 3 + k * 2]} for k in range(4)]
        manifest.write_text(json.dumps({"images": cards}), encoding="utf-8")
        out = Path(folder) / "out"
        argv = ["stitch", "render", str(self.video), "--manifest", str(manifest),
                "--out-dir", str(out), "--allow-duplicate-frames"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            stitch.main()
        return {path.name: path.read_bytes() for path in out.glob("*.jpg")}

    def test_render_output_is_the_same_without_prefetch(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            with mock.patch.object(stitch, "grab_frame", side_effect=AssertionError("不应退回逐帧")):
                prefetched = self.render_cards(one)
            with mock.patch.object(stitch, "grab_batches", side_effect=lambda path, groups, *_: [None] * len(groups)):
                single = self.render_cards(two)
        self.assertEqual(len(prefetched), 5)
        self.assertEqual(prefetched, single)

    def test_temporary_files_are_removed(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(stitch, "TMP_DIR", folder):
            stitch.grab_frames(self.video, [1.0, 2.0])
            self.assertEqual(list(Path(folder).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
