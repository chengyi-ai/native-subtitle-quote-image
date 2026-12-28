"""坏输入要在取帧前给出可读报错，不能抛 traceback。"""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "skills/native-subtitle-quote-image/scripts/native_subtitle_stitch.py"
)
SPEC = importlib.util.spec_from_file_location("stitch_input_errors", SCRIPT)
stitch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stitch)


class InputErrorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "中文 目录"
        self.dir.mkdir()
        self.video = self.dir / "视频.mp4"
        self.video.touch()
        self.gbk = self.dir / "gbk.json"
        self.gbk.write_bytes('{"title": "标题"}'.encode("gbk"))
        self.good = self.dir / "good.json"
        self.good.write_text(
            '{"lines": [{"t": 1, "text": "a"}, {"t": 3, "text": "b"}]}', encoding="utf-8"
        )

    def assert_rejected(self, expected, command, *args):
        argv = ["stitch", command, str(self.video), *map(str, args)]
        with mock.patch("sys.argv", argv), \
                mock.patch.object(stitch, "video_metadata", return_value=(640, 360, 8.0)), \
                mock.patch.object(stitch, "grab_frame", side_effect=AssertionError("不应开始取帧")), \
                mock.patch.object(stitch, "frame_source", side_effect=AssertionError("不应开始取帧")), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, expected):
                stitch.main()

    def test_output_without_image_extension(self):
        for name in ("noext", "x.txt"):
            out = self.dir / name
            with self.subTest(name=name):
                self.assert_rejected("图片扩展名", "sample", "--out", out)
                self.assert_rejected("图片扩展名", "band", "-t", 1, "--out", out)
                self.assert_rejected(
                    "图片扩展名", "render-script", "--script", self.good, "--out", out
                )

    def test_output_is_directory(self):
        self.assert_rejected("不能是目录", "sample", "--out", self.dir, "--overwrite")

    def test_non_utf8_json(self):
        self.assert_rejected(
            "manifest 不是 UTF-8", "render", "--manifest", self.gbk, "--out-dir", self.dir / "o"
        )
        self.assert_rejected(
            "台词脚本 不是 UTF-8", "render-script", "--script", self.gbk,
            "--out", self.dir / "o.jpg",
        )

    def test_overlong_title_stops_before_rendering(self):
        manifest = self.dir / "long.json"
        manifest.write_text(
            json.dumps({"images": [
                {"title": "正常", "times": [1, 3]},
                {"title": "长" * 300, "times": [4, 6]},
            ]}),
            encoding="utf-8",
        )
        for flag in ((), ("--keep-going",), ("--resume",)):
            with self.subTest(flag=flag):
                self.assert_rejected(
                    "缩短 manifest 的 title", "render", "--manifest", manifest,
                    "--out-dir", self.dir / "o", *flag,
                )

    def test_overlong_output_name(self):
        self.assert_rejected("文件名过长", "sample", "--out", self.dir / ("长" * 300 + ".jpg"))

    def test_output_dir_blocked_by_file(self):
        manifest = self.dir / "m.json"
        manifest.write_text('{"images": [{"title": "a", "times": [1, 3]}]}', encoding="utf-8")
        blocker = self.dir / "占用"
        blocker.touch()
        expected = "无法创建输出目录"
        self.assert_rejected(
            expected, "render", "--manifest", manifest, "--out-dir", blocker
        )
        self.assert_rejected(expected, "sample", "--out", blocker / "x.jpg")
        self.assert_rejected(expected, "band", "-t", 1, "--out", blocker / "x.jpg")
        self.assert_rejected(
            expected, "render-script", "--script", self.good, "--out", blocker / "x.jpg"
        )

    def test_supported_formats_still_accepted(self):
        for suffix in (".jpg", ".JPEG", ".png", ".webp", ".bmp", ".tiff"):
            with self.subTest(suffix=suffix):
                out = self.dir / f"图{suffix}"
                self.assertEqual(stitch.output_image(out), out.resolve())


if __name__ == "__main__":
    unittest.main()
