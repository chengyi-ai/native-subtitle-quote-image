import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BENCH = load("rsi_bench", "scripts/rsi_bench.py")
PROPOSE = load("rsi_propose", ".github/scripts/rsi_propose.py")


def record(id_, score, passed=True, **metrics):
    return {"id": id_, "passed": passed, "score": score, "metrics": metrics or {"geometry": 1.0}, "notes": []}


def card(*records, regressions=None):
    data = BENCH.summarize(list(records))
    data["regressions"] = regressions or []
    return data


class CompareTests(unittest.TestCase):
    def test_score_drop_beyond_tolerance_is_regression(self):
        baseline = {"scenarios": [record("a", 0.95)]}
        self.assertEqual(BENCH.compare(card(record("a", 0.94)), baseline), [])
        self.assertEqual(len(BENCH.compare(card(record("a", 0.90)), baseline)), 1)

    def test_single_metric_drop_is_regression_even_if_average_holds(self):
        baseline = {"scenarios": [record("a", 1.0, geometry=1.0, subtitle_integrity=1.0, subtitle_sharpness=1.0)]}
        # 均值只降 0.027，低于场景容差 0.03；但 subtitle_integrity 降了 0.08。
        current = card(record("a", 0.973, geometry=1.0, subtitle_integrity=0.92, subtitle_sharpness=1.0))
        problems = BENCH.compare(current, baseline)
        self.assertEqual(len(problems), 1)
        self.assertIn("a.subtitle_integrity", problems[0])
        small = card(record("a", 0.99, geometry=1.0, subtitle_integrity=0.97, subtitle_sharpness=1.0))
        self.assertEqual(BENCH.compare(small, baseline), [])

    def test_pass_to_fail_is_regression_even_without_score(self):
        baseline = {"scenarios": [record("a", 0.0)]}
        problems = BENCH.compare(card(record("a", 0.0, passed=False)), baseline)
        self.assertIn("原来通过，现在失败", problems[0])

    def test_missing_scenario_only_counts_when_running_all(self):
        baseline = {"scenarios": [record("a", 1.0), record("b", 1.0)]}
        current = card(record("a", 1.0))
        self.assertEqual(len(BENCH.compare(current, baseline)), 1)
        self.assertEqual(BENCH.compare(current, baseline, require_all=False), [])

    def test_ratchet_only_raises(self):
        baseline = {"scenarios": [record("a", 0.90), record("b", 0.95)]}
        updated, raised = BENCH.ratchet(card(record("a", 0.97), record("b", 0.94)), baseline)
        scores = {item["id"]: item["score"] for item in updated["scenarios"]}
        self.assertEqual(scores, {"a": 0.97, "b": 0.95})
        self.assertEqual(len(raised), 1)

    def test_ratchet_does_not_freeze_a_failing_new_scenario(self):
        baseline = {"scenarios": [record("a", 0.90)]}
        updated, _ = BENCH.ratchet(card(record("a", 0.90), record("new", 0.0, passed=False)), baseline)
        self.assertEqual([item["id"] for item in updated["scenarios"]], ["a"])
        updated, changes = BENCH.ratchet(card(record("a", 0.90), record("new", 0.97)), baseline)
        self.assertEqual([item["id"] for item in updated["scenarios"]], ["a", "new"])
        # 旧场景没变好时，新增的通过场景也必须触发写入，否则它永远没有退步保护。
        self.assertEqual(len(changes), 1)
        self.assertIn("新增场景", changes[0])

    def test_ratchet_never_lowers_a_single_metric(self):
        baseline = {"scenarios": [record("a", 0.90, geometry=0.9, subtitle_integrity=1.0, subtitle_sharpness=0.80)]}
        current = card(record("a", 0.957, geometry=1.0, subtitle_integrity=1.0, subtitle_sharpness=0.77, extra=1.0))
        updated, raised = BENCH.ratchet(current, baseline)
        metrics = updated["scenarios"][0]["metrics"]
        self.assertEqual(len(raised), 1)
        self.assertEqual(metrics["geometry"], 1.0)
        self.assertEqual(metrics["subtitle_sharpness"], 0.80)
        self.assertEqual(metrics["extra"], 1.0)

    def test_ratchet_ignores_noise_within_tolerance(self):
        baseline = {"scenarios": [record("a", 0.90)]}
        _, raised = BENCH.ratchet(card(record("a", 0.92)), baseline)
        self.assertEqual(raised, [])

    def test_summary_lists_failed_scenarios_as_weakest(self):
        data = card(record("ok", 1.0), record("bad", 0.0, passed=False))
        self.assertEqual(data["weakest"][0], {"scenario": "bad", "metric": "passed", "value": 0.0})


class MetricTests(unittest.TestCase):
    def test_subtitle_runs_find_one_band_per_line(self):
        image = Image.new("RGB", (200, 120), (40, 40, 40))
        draw = ImageDraw.Draw(image)
        draw.rectangle([20, 10, 180, 20], fill=(255, 255, 255))
        draw.rectangle([30, 60, 170, 72], fill=(255, 255, 255))
        runs = BENCH.subtitle_runs(image)
        self.assertEqual([(r[0], r[1], r[3]) for r in runs], [(10, 21, 161), (60, 73, 141)])

    def test_touches_side_detects_cut_subtitle(self):
        image = Image.new("RGB", (100, 40), (40, 40, 40))
        self.assertFalse(BENCH.touches_side(image))
        ImageDraw.Draw(image).rectangle([0, 10, 50, 20], fill=(255, 255, 255))
        self.assertTrue(BENCH.touches_side(image))

    def test_reference_uses_renderer_jpeg_quality(self):
        renderer = (ROOT / "skills/native-subtitle-quote-image/scripts/native_subtitle_stitch.py").read_text(encoding="utf-8")
        self.assertIn(f"canvas.save(out_path, quality={BENCH.OUTPUT_JPEG_QUALITY}, subsampling=0)", renderer)

    def test_fixed_geometry_checks_ratio_and_width(self):
        truth = {"width": 640, "height": 360}
        spec = {"layout": "fixed", "aspect": [3, 4], "width": 720}
        self.assertEqual(BENCH.score_geometry(Image.new("RGB", (720, 960)), spec, truth), 1.0)
        self.assertEqual(BENCH.score_geometry(Image.new("RGB", (720, 900)), spec, truth), 0.0)
        self.assertEqual(BENCH.score_geometry(Image.new("RGB", (640, 900)), {"layout": "natural"}, truth), 1.0)


class InkMetricTests(unittest.TestCase):
    """墨量 / 墨图边缘：对亚像素缩放稳定，对缺字、模糊敏感。"""

    @staticmethod
    def subtitle(x=20, size=(480, 60)):
        image = Image.new("RGB", size, (60, 70, 80))
        ImageDraw.Draw(image).text((x, 12), "Native subtitle 42", font=BENCH.subtitle_font(30),
                                   fill=(255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0))
        return image

    def test_subpixel_phase_is_within_noise(self):
        # 同一倍数下，文字落在不同的亚像素相位：基准拿理想参照比较时容忍的正是这种差异。
        scale = 1.124
        renders = []
        for x in (20, 21, 22, 23):
            source = self.subtitle(x)
            renders.append(source.resize((round(source.width * scale), round(source.height * scale)),
                                         Image.LANCZOS))
        for measure in (BENCH.ink, BENCH.ink_edges):
            values = [measure(r) for r in renders]
            for value in values[1:]:
                self.assertAlmostEqual(value / values[0], 1.0, delta=BENCH.NOISE)

    def test_missing_half_of_text_drops_ink(self):
        source = self.subtitle()
        cut = source.copy()
        ImageDraw.Draw(cut).rectangle((0, 0, cut.width // 2, cut.height), fill=(60, 70, 80))
        ratio = BENCH.ink(cut) / BENCH.ink(source)
        self.assertLess(BENCH.score_ratio(ratio), 0.5)

    def test_blur_drops_sharpness(self):
        source = self.subtitle()
        blurred = source.filter(ImageFilter.GaussianBlur(1.2))
        sharp = BENCH.ink_edges(blurred) / BENCH.ink_edges(source)
        self.assertLess(BENCH.score_ratio(sharp, symmetric=False), 0.8)

    def test_score_ratio_dead_zone(self):
        self.assertEqual(BENCH.score_ratio(1.0 + BENCH.NOISE), 1.0)
        self.assertEqual(BENCH.score_ratio(1.0 - BENCH.NOISE), 1.0)
        self.assertAlmostEqual(BENCH.score_ratio(1.13), 0.8)
        self.assertEqual(BENCH.score_ratio(1.5, symmetric=False), 1.0)
        self.assertAlmostEqual(BENCH.score_ratio(0.87, symmetric=False), 0.8)


class ExitCodeTests(unittest.TestCase):
    def test_missing_font_fails_loudly(self):
        with mock.patch.object(BENCH.ImageFont, "truetype", side_effect=OSError), \
                self.assertRaises(SystemExit) as caught:
            BENCH.subtitle_font(20)
        self.assertIn("DejaVuSans-Bold.ttf", str(caught.exception))

    def test_regression_exit_code_differs_from_crash(self):
        self.assertNotIn(BENCH.EXIT_REGRESSED, (0, 1, 2))


class EndToEndTests(unittest.TestCase):
    """跑真实渲染器：好参数满分，切掉半截字幕的参数必须被指标抓住。"""

    def run_bench(self, tmp, scenarios):
        config = json.loads((ROOT / "bench" / "scenarios.json").read_text(encoding="utf-8"))
        config["scenarios"] = scenarios
        path = Path(tmp) / "scenarios.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with redirect_stdout(StringIO()):
            code = BENCH.main(["--scenarios", str(path), "--work-dir", str(Path(tmp) / "work")])
        return code, json.loads((Path(tmp) / "work" / "scorecard.json").read_text(encoding="utf-8"))

    def test_good_render_scores_high_and_cut_band_scores_low(self):
        base = {"fixture": "landscape", "command": "render", "times": [1.0, 3.0, 5.0],
                "expect": "success", "geometry": {"layout": "natural"}}
        good = dict(base, id="good", args=["--band-top", "0.78", "--band-bottom", "0.96"])
        cut = dict(base, id="cut", args=["--band-top", "0.88", "--band-bottom", "0.96"])
        with tempfile.TemporaryDirectory() as tmp:
            code, result = self.run_bench(tmp, [good, cut])
        self.assertEqual(code, 0)
        by_id = {r["id"]: r for r in result["scenarios"]}
        self.assertGreaterEqual(by_id["good"]["metrics"]["subtitle_integrity"], 0.95)
        self.assertLess(by_id["cut"]["metrics"]["subtitle_integrity"], 0.5)

    def test_expected_failure_scenario(self):
        static = {"id": "static", "fixture": "static_cover", "command": "render", "times": [1.0, 3.0, 5.0],
                  "args": [], "expect": "failure", "expect_stderr": "重复|相同"}
        with tempfile.TemporaryDirectory() as tmp:
            _, result = self.run_bench(tmp, [static])
        self.assertTrue(result["scenarios"][0]["passed"])


def proposal(**overrides):
    data = {
        "action": "propose",
        "scenario": "pad",
        "metric": "subtitle_sharpness",
        "title": "fix: 固定布局留边时字幕重采样两次导致变软",
        "problem": "3:4 留边模式下字幕发虚",
        "evidence": "pad 的 subtitle_sharpness = 0.89",
        "mechanism": "render_one 先缩放再贴到画布后又缩放了一次",
        "plan": ["native_subtitle_stitch.py: 合并两次缩放", "tests: 补一次缩放的断言"],
        "acceptance": "subtitle_sharpness ≥ 0.95 且其他场景不相对基线退步",
        "size": "S",
        "risk": "low",
    }
    data.update(overrides)
    return data


SCORECARD = card(
    record("pad", 0.90, geometry=1.0, subtitle_integrity=0.82, subtitle_sharpness=0.89),
    record("natural", 0.995, geometry=1.0, subtitle_integrity=1.0, subtitle_sharpness=0.99),
)


class ProposeTests(unittest.TestCase):
    def test_status_runs_only_when_there_is_work(self):
        self.assertTrue(PROPOSE.status(SCORECARD, [])["run"])
        perfect = card(record("a", 1.0, geometry=1.0))
        self.assertFalse(PROPOSE.status(perfect, [])["run"])

    def test_status_respects_open_cap_and_regressions(self):
        history = [{"number": 1, "state": "OPEN"}, {"number": 2, "state": "OPEN"}, {"number": 3, "state": "CLOSED"}]
        self.assertFalse(PROPOSE.status(SCORECARD, history, max_open=2)["run"])
        self.assertTrue(PROPOSE.status(SCORECARD, history, max_open=3)["run"])
        regressed = dict(SCORECARD, regressions=["pad: 0.9 → 0.8"])
        self.assertFalse(PROPOSE.status(regressed, [])["run"])

    def test_valid_proposal_is_normalized(self):
        item, error = PROPOSE.validate(proposal(risk="extreme"), SCORECARD, [])
        self.assertIsNone(error)
        self.assertEqual((item["value"], item["risk"]), (0.89, "high"))

    def test_proposal_must_point_at_real_weak_metric(self):
        for overrides in ({"scenario": "nope"}, {"metric": "nope"},
                          {"scenario": "natural", "metric": "subtitle_integrity"},
                          {"scenario": "natural", "metric": "passed"}):
            with self.subTest(**overrides):
                item, error = PROPOSE.validate(proposal(**overrides), SCORECARD, [])
                self.assertIsNone(item)
                self.assertTrue(error)

    def test_plan_that_touches_the_ruler_is_rejected(self):
        for step in ("更新 bench/baseline.json", "调大 --duplicate-ratio 默认值", "修改 scripts/rsi_bench.py 的阈值"):
            with self.subTest(step=step):
                _, error = PROPOSE.validate(proposal(plan=[step]), SCORECARD, [])
                self.assertIn("拒绝登记", error)

    def test_duplicate_open_proposal_is_skipped(self):
        history = [{"number": 7, "state": "OPEN", "body": PROPOSE.marker("pad", "subtitle_sharpness")}]
        _, error = PROPOSE.validate(proposal(), SCORECARD, history)
        self.assertIn("#7", error)
        closed = [dict(history[0], state="CLOSED")]
        self.assertIsNone(PROPOSE.validate(proposal(), SCORECARD, closed)[1])

    def test_rejected_proposal_is_not_raised_again_even_when_closed(self):
        tag = PROPOSE.marker("pad", "subtitle_sharpness")
        for label in ("triage:rejected", "agent:skip"):
            with self.subTest(label=label):
                history = [{"number": 9, "state": "CLOSED", "body": tag, "labels": [{"name": label}]}]
                _, error = PROPOSE.validate(proposal(), SCORECARD, history)
                self.assertIn("已被维护者拒绝", error)
        other = [{"number": 9, "state": "CLOSED", "body": PROPOSE.marker("pad", "subtitle_integrity"),
                  "labels": [{"name": "triage:rejected"}]}]
        self.assertIsNone(PROPOSE.validate(proposal(), SCORECARD, other)[1])

    def test_open_cap_is_checked_again_when_registering(self):
        history = [{"number": n, "state": "OPEN", "body": "", "labels": []} for n in (1, 2)]
        _, error = PROPOSE.validate(proposal(), SCORECARD, history, max_open=2)
        self.assertIn("上限 2", error)
        self.assertIsNone(PROPOSE.validate(proposal(), SCORECARD, history, max_open=3)[1])

    def test_malformed_proposal_is_rejected_without_crashing(self):
        for bad in ([], "propose", proposal(scenario={}), proposal(metric=["a"]), proposal(scenario=None)):
            with self.subTest(bad=bad):
                item, error = PROPOSE.validate(bad, SCORECARD, [])
                self.assertIsNone(item)
                self.assertTrue(error)

    def test_skip_and_bad_title(self):
        self.assertIn("不提案", PROPOSE.validate({"action": "skip", "skip_reason": "都很好"}, SCORECARD, [])[1])
        self.assertIn("title", PROPOSE.validate(proposal(title="改进字幕"), SCORECARD, [])[1])

    def test_issue_body_has_marker_and_redacts_secrets(self):
        item, _ = PROPOSE.validate(proposal(evidence="token ghp_" + "a" * 30), SCORECARD, [])
        body = PROPOSE.render_issue(item, "## 报告")
        self.assertTrue(body.startswith(PROPOSE.marker("pad", "subtitle_sharpness")))
        self.assertIn("[REDACTED]", body)
        self.assertNotIn("ghp_", body)

    def test_open_without_proposal_file_does_not_create_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.txt"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}), \
                    mock.patch.object(PROPOSE, "gh") as gh, redirect_stdout(StringIO()):
                PROPOSE.main(["open", "--scorecard", str(Path(tmp) / "x.json"), "--proposal", str(Path(tmp) / "none.json")])
            gh.assert_not_called()
            self.assertIn("created=false", out.read_text(encoding="utf-8"))


class GuardrailTests(unittest.TestCase):
    def test_agent_cannot_change_the_benchmark(self):
        script = (ROOT / ".github/scripts/open_agent_pr.sh").read_text(encoding="utf-8")
        self.assertIn("bench/", script)
        self.assertIn("rsi_bench", script)

    def test_proposal_is_registered_outside_the_agent_job(self):
        text = (ROOT / ".github/workflows/agent-rsi.yml").read_text(encoding="utf-8")
        propose = text.split("\n  propose:\n", 1)[1].split("\n  register:\n", 1)[0]
        register = text.split("\n  register:\n", 1)[1].split("\n  triage:\n", 1)[0]
        self.assertIn("claude-code-action", propose)
        self.assertNotIn("rsi_propose.py open", propose)
        self.assertNotIn("issues: write", propose)
        self.assertIn("rsi_propose.py open", register)
        self.assertNotIn("claude-code-action", register)
        self.assertNotIn("ANTHROPIC_API_KEY", register)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", register)

    def test_artifacts_from_hidden_dirs_are_uploaded(self):
        text = (ROOT / ".github/workflows/agent-rsi.yml").read_text(encoding="utf-8")
        uploads = text.split("actions/upload-artifact@")[1:]
        self.assertEqual(len(uploads), 2)
        for block in uploads:
            # .bench/ 与 .agent-out/ 都是隐藏目录，upload-artifact v4.4+ 默认会跳过。
            self.assertIn("include-hidden-files: true", block.split("\n      - ")[0])

    def test_rsi_label_and_trusted_source(self):
        labels = {label["name"] for label in json.loads((ROOT / ".github/labels.json").read_text(encoding="utf-8"))}
        self.assertIn(PROPOSE.LABEL, labels)
        apply = load("apply_triage_for_rsi", ".github/scripts/apply_triage.py")
        self.assertIn("rsi", apply.TRUSTED_SOURCES)

    def test_baseline_covers_every_scenario(self):
        scenarios = json.loads((ROOT / "bench/scenarios.json").read_text(encoding="utf-8"))["scenarios"]
        baseline = json.loads((ROOT / "bench/baseline.json").read_text(encoding="utf-8"))
        self.assertEqual({s["id"] for s in scenarios}, {s["id"] for s in baseline["scenarios"]})


if __name__ == "__main__":
    unittest.main()
