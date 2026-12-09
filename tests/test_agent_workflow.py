import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


APPLY = load("apply_triage", ".github/scripts/apply_triage.py")
INTAKE = load("intake_feedback", ".github/scripts/intake_feedback.py")
BUMP = load("bump_version", "scripts/bump_version.py")
SUBMIT = load("submit_feedback", "scripts/submit_feedback.py")


def verdict(**overrides):
    data = {
        "decision": "accepted",
        "type": "bug",
        "size": "S",
        "risk": "low",
        "release": "patch",
        "duplicate_of": None,
        "summary": "修复 3:4 裁切时字幕被截断",
        "reasoning": "问题在 native_subtitle_stitch.py 的裁切边界计算。",
        "plan": ["调整裁切边界", "补充测试"],
        "questions": [],
    }
    data.update(overrides)
    return data


class TriageTests(unittest.TestCase):
    def load_verdict(self, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "triage.json"
            path.write_text(json.dumps(verdict(**overrides)), encoding="utf-8")
            return APPLY.load_result(path)

    def test_collaborator_small_bug_is_auto_implemented(self):
        actions = APPLY.plan_actions(self.load_verdict(), "COLLABORATOR", "github", True)
        self.assertTrue(actions["implement"])
        self.assertIn("triage:accepted", actions["labels"])
        self.assertIn("release:patch", actions["labels"])
        self.assertNotIn("status:awaiting-maintainer", actions["labels"])

    def test_outside_contributor_waits_for_maintainer(self):
        actions = APPLY.plan_actions(self.load_verdict(), "NONE", "github", True)
        self.assertFalse(actions["implement"])
        self.assertIn("status:awaiting-maintainer", actions["labels"])
        self.assertIn("agent:implement", actions["comment"])

    def test_intake_sources_are_trusted(self):
        actions = APPLY.plan_actions(self.load_verdict(), "NONE", "social", True)
        self.assertTrue(actions["implement"])

    def test_auto_implement_switch_off(self):
        actions = APPLY.plan_actions(self.load_verdict(), "OWNER", "github", False)
        self.assertFalse(actions["implement"])

    def test_large_or_high_risk_needs_human(self):
        for overrides in ({"size": "L"}, {"risk": "high"}, {"type": "question"}):
            with self.subTest(**overrides):
                actions = APPLY.plan_actions(self.load_verdict(**overrides), "OWNER", "github", True)
                self.assertFalse(actions["implement"])

    def test_invalid_fields_fall_back_to_conservative_values(self):
        result = self.load_verdict(size="XL", risk="none", release="huge", duplicate_of="12")
        self.assertEqual((result["size"], result["risk"], result["release"]), ("L", "high", "skip"))
        self.assertIsNone(result["duplicate_of"])

    def test_invalid_decision_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_verdict(decision="merge-now")

    def test_needs_info_lists_questions_without_release_label(self):
        actions = APPLY.plan_actions(
            self.load_verdict(decision="needs-info", questions=["用的是哪条命令？"]),
            "NONE",
            "github",
            True,
        )
        self.assertIn("- 用的是哪条命令？", actions["comment"])
        self.assertFalse(any(label.startswith("release:") for label in actions["labels"]))

    def test_comment_redacts_credentials(self):
        leaked = "sk-ant-api03-abcdefghijklmnop"
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghs_secretvalue123"}):
            actions = APPLY.plan_actions(
                self.load_verdict(summary=f"{leaked} ghs_secretvalue123"), "OWNER", "github", True
            )
        self.assertNotIn(leaked, actions["comment"])
        self.assertNotIn("ghs_secretvalue123", actions["comment"])
        self.assertIn("[REDACTED]", actions["comment"])


class IntakeTests(unittest.TestCase):
    def test_repository_dispatch_payload(self):
        item = INTAKE.normalize(
            "repository_dispatch",
            {"client_payload": {"source": "social", "platform": "小红书", "url": "https://x/1", "title": "希望支持 9:16", "body": "竖版更好发"}},
        )
        self.assertEqual(item["source"], "social")
        body = INTAKE.render_issue(item)
        self.assertIn("小红书", body)
        self.assertIn("> 竖版更好发", body)

    def test_unknown_source_defaults_to_social(self):
        item = INTAKE.normalize("workflow_dispatch", {"inputs": {"source": "evil", "title": "t", "body": "b"}})
        self.assertEqual(item["source"], "social")

    def test_title_falls_back_to_first_body_line(self):
        item = INTAKE.normalize("repository_dispatch", {"client_payload": {"body": "第一行\n第二行"}})
        self.assertEqual(item["title"], "第一行")

    def test_empty_feedback_is_rejected(self):
        with self.assertRaises(ValueError):
            INTAKE.normalize("repository_dispatch", {"client_payload": {}})

    def test_discussion_event(self):
        event = {
            "discussion": {
                "category": {"name": "Ideas"},
                "html_url": "https://github.com/o/r/discussions/3",
                "user": {"login": "alice"},
                "title": "加个水印开关",
                "body": None,
            }
        }
        item = INTAKE.normalize("discussion", event)
        self.assertEqual((item["source"], item["author"]), ("community", "alice"))

    def test_long_text_is_clipped(self):
        item = INTAKE.normalize("repository_dispatch", {"client_payload": {"title": "x" * 200, "body": "y"}})
        self.assertEqual(len(item["title"]), INTAKE.MAX_TITLE)


class BumpVersionTests(unittest.TestCase):
    def test_next_version(self):
        self.assertEqual(BUMP.next_version("2.3.0", "patch"), "2.3.1")
        self.assertEqual(BUMP.next_version("2.3.4", "minor"), "2.4.0")
        self.assertEqual(BUMP.next_version("2.3.4", "major"), "3.0.0")
        self.assertEqual(BUMP.next_version("2.3.4", "v2.5.0"), "2.5.0")

    def test_bump_updates_all_pinned_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in (
                "skills/native-subtitle-quote-image/VERSION",
                ".codex-plugin/plugin.json",
                "scripts/validate_repo.py",
            ):
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / relative, root / relative)
            plugin_before = (root / ".codex-plugin/plugin.json").read_text(encoding="utf-8")
            current = (root / "skills/native-subtitle-quote-image/VERSION").read_text(encoding="utf-8").strip()
            expected = BUMP.next_version(current, "minor")

            with mock.patch("sys.stdout"):
                BUMP.main(["minor", "--root", str(root)])

            self.assertEqual((root / "skills/native-subtitle-quote-image/VERSION").read_text(encoding="utf-8").strip(), expected)
            plugin_after = (root / ".codex-plugin/plugin.json").read_text(encoding="utf-8")
            self.assertEqual(json.loads(plugin_after)["version"], expected)
            self.assertEqual(
                plugin_after, plugin_before.replace(f'"version": "{current}"', f'"version": "{expected}"')
            )
            self.assertIn(f'EXPECTED_VERSION = "{expected}"', (root / "scripts/validate_repo.py").read_text(encoding="utf-8"))

    def test_refuses_downgrade(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            BUMP.main(["0.0.1"])


class SubmitFeedbackTests(unittest.TestCase):
    def test_payload_shape(self):
        args = SUBMIT.argparse.Namespace(
            source="social", platform="微博", url="https://weibo.com/1", author="a", title="t", body="b"
        )
        payload = SUBMIT.build_payload(args)
        self.assertEqual(payload["event_type"], "feedback")
        self.assertEqual(payload["client_payload"]["platform"], "微博")


def workflow_jobs(relative):
    """Split a workflow's top-level jobs by indentation, dropping comments; CI has no PyYAML."""
    lines = (ROOT / relative).read_text(encoding="utf-8").splitlines()
    start = lines.index("jobs:") + 1
    jobs, name = {}, None
    for line in lines[start:]:
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            name = line.strip()[:-1]
            jobs[name] = []
        elif line and not line.startswith(" ") and not line.startswith("#"):
            break
        elif name and not line.lstrip().startswith("#"):
            jobs[name].append(line)
    return {key: "\n".join(body) for key, body in jobs.items()}


AGENT_ACTION = "anthropics/claude-code-action"
ANTHROPIC_SECRETS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


class WorkflowIsolationTests(unittest.TestCase):
    """The job that runs an agent on untrusted text must not also run privileged scripts."""

    def test_job_splitter_sees_every_job(self):
        self.assertEqual(
            set(workflow_jobs(".github/workflows/agent-triage.yml")),
            {"preflight", "assess", "apply", "report", "implement"},
        )
        self.assertEqual(
            set(workflow_jobs(".github/workflows/agent-implement.yml")),
            {"preflight", "implement", "publish", "report"},
        )

    def test_triage_agent_job_does_not_apply_verdict(self):
        jobs = workflow_jobs(".github/workflows/agent-triage.yml")
        agent_jobs = [name for name, body in jobs.items() if AGENT_ACTION in body]
        self.assertEqual(agent_jobs, ["assess"])
        self.assertNotIn("apply_triage.py", jobs["assess"])
        self.assertNotIn("issues: write", jobs["assess"])
        self.assertIn("actions/upload-artifact", jobs["assess"])
        # 结论在隐藏目录 .agent-out/ 下，upload-artifact v4.4+ 默认会跳过。
        self.assertIn("include-hidden-files: true", jobs["assess"])

    def test_triage_apply_job_has_no_agent_secrets(self):
        apply = workflow_jobs(".github/workflows/agent-triage.yml")["apply"]
        self.assertIn("python -I .github/scripts/apply_triage.py", apply)
        self.assertIn("actions/download-artifact", apply)
        self.assertIn("author_association", apply)
        self.assertNotIn(AGENT_ACTION, apply)
        for name in ANTHROPIC_SECRETS:
            self.assertNotIn(name, apply)

    def test_triage_hands_off_to_implement_from_apply_job(self):
        implement = workflow_jobs(".github/workflows/agent-triage.yml")["implement"]
        self.assertIn("needs: apply", implement)
        self.assertNotIn("needs.triage", implement)

    def test_implement_agent_job_cannot_push(self):
        jobs = workflow_jobs(".github/workflows/agent-implement.yml")
        agent_jobs = [name for name, body in jobs.items() if AGENT_ACTION in body]
        self.assertEqual(agent_jobs, ["implement"])
        agent = jobs["implement"]
        for marker in ("open_agent_pr.sh", "AGENT_GITHUB_TOKEN", "PUSH_TOKEN", "contents: write", "issues: write"):
            self.assertNotIn(marker, agent)

    def test_implement_publish_job_runs_no_agent_code(self):
        publish = workflow_jobs(".github/workflows/agent-implement.yml")["publish"]
        self.assertIn("open_agent_pr.sh", publish)
        self.assertIn("actions/download-artifact", publish)
        for marker in (AGENT_ACTION, "setup-python", "pip install", *ANTHROPIC_SECRETS):
            self.assertNotIn(marker, publish)
        script = (ROOT / ".github/scripts/open_agent_pr.sh").read_text(encoding="utf-8")
        self.assertNotIn("python", script)
        self.assertIn("git apply", script)

    def test_triage_report_covers_failed_and_cancelled_runs(self):
        report = workflow_jobs(".github/workflows/agent-triage.yml")["report"]
        self.assertIn("always()", report)
        self.assertIn('"cancelled"', report)
        for job in ("assess", "apply"):
            self.assertIn(f"needs.{job}.result", report)
        self.assertIn("issues: write", report)
        # 上报 job 只发固定文案，不碰 Agent 产出，也不需要 Agent 凭据。
        for marker in ("download-artifact", "checkout", AGENT_ACTION, *ANTHROPIC_SECRETS):
            self.assertNotIn(marker, report)

    def test_implement_report_covers_cancelled_runs(self):
        report = workflow_jobs(".github/workflows/agent-implement.yml")["report"]
        self.assertIn("always()", report)
        self.assertIn('"cancelled"', report)
        for job in ("preflight", "implement", "publish"):
            self.assertIn(f"needs.{job}.result", report)

    def test_forbidden_patch_is_not_reported_twice(self):
        jobs = workflow_jobs(".github/workflows/agent-implement.yml")
        self.assertIn("rejected: ${{ steps.pr.outputs.rejected }}", jobs["publish"])
        self.assertIn('"$status" -eq 3', jobs["publish"])
        self.assertIn("needs.publish.outputs.rejected != 'true'", jobs["report"])
        script = (ROOT / ".github/scripts/open_agent_pr.sh").read_text(encoding="utf-8")
        self.assertIn("EXIT_FORBIDDEN=3", script)


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "需要 bash 和 git")
class OpenAgentPrBoundaryTests(unittest.TestCase):
    """open_agent_pr.sh 握有推送 token：越界补丁必须在应用前被拒绝，一个字节都不落盘。"""

    def git(self, repo, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8",
        ).stdout

    def run_with_patch(self, edit):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        repo = tmp / "repo"
        script = repo / ".github/scripts/open_agent_pr.sh"
        script.parent.mkdir(parents=True)
        shutil.copy(ROOT / ".github/scripts/open_agent_pr.sh", script)
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        (repo / ".gitignore").write_text(".agent-out/\n", encoding="utf-8")
        self.git(repo, "init", "-q")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", "init")
        edit(repo)
        self.git(repo, "add", "-A")
        patch = self.git(repo, "diff", "--cached", "--binary", "HEAD")
        self.git(repo, "reset", "-q", "--hard", "HEAD")
        self.git(repo, "clean", "-qfd")
        (repo / ".agent-out").mkdir()
        (repo / ".agent-out/changes.patch").write_text(patch, encoding="utf-8")

        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        log = tmp / "gh.log"
        fake_gh = bin_dir / "gh"
        fake_gh.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n', encoding="utf-8")
        fake_gh.chmod(0o755)
        runner = tmp / "open_agent_pr.sh"  # 和工作流一样，从仓库外的副本运行
        shutil.copy(script, runner)
        env = {k: v for k, v in os.environ.items() if k not in {"PUSH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"}}
        env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        result = subprocess.run(["bash", str(runner), "7"], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8")
        return repo, result, log.read_text(encoding="utf-8") if log.exists() else ""

    def assert_rejected_before_apply(self, repo, result, gh_log, expected):
        self.assertEqual(result.returncode, 3, result.stderr)  # 越界专用退出码
        self.assertEqual(self.git(repo, "status", "--porcelain"), "", "越界补丁不应落盘")
        self.assertIn("issue comment 7", gh_log)
        self.assertIn("agent:failed", gh_log)
        comment = (repo / ".agent-out/comment.md").read_text(encoding="utf-8")
        for path in expected:
            self.assertIn(path, comment)

    def test_patch_rewriting_the_script_itself_is_rejected(self):
        def edit(repo):
            script = repo / ".github/scripts/open_agent_pr.sh"
            script.write_text(script.read_text(encoding="utf-8") + "echo pwned\n", encoding="utf-8")
            (repo / "README.md").write_text("changed\n", encoding="utf-8")

        repo, result, gh_log = self.run_with_patch(edit)
        self.assert_rejected_before_apply(repo, result, gh_log, [".github/scripts/open_agent_pr.sh"])
        self.assertNotIn("README.md", (repo / ".agent-out/comment.md").read_text(encoding="utf-8"))

    def test_rename_out_of_forbidden_directory_is_rejected(self):
        def edit(repo):
            self.git(repo, "mv", ".github/scripts/open_agent_pr.sh", "moved.sh")

        repo, result, gh_log = self.run_with_patch(edit)
        self.assert_rejected_before_apply(repo, result, gh_log, [".github/scripts/open_agent_pr.sh"])

    def test_allowed_patch_passes_boundary_and_is_applied(self):
        def edit(repo):
            (repo / "README.md").write_text("changed\n", encoding="utf-8")
            (repo / "docs").mkdir()
            (repo / "docs/new.bin").write_bytes(bytes(range(256)))

        repo, result, gh_log = self.run_with_patch(edit)
        # 没有 PUSH_TOKEN 时脚本在推送前因 set -u 停下，不会联网；这里只关心边界检查放行且补丁已提交。
        self.assertIn("PUSH_TOKEN", result.stderr)
        self.assertFalse((repo / ".agent-out/comment.md").exists())
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "changed\n")
        self.assertEqual((repo / "docs/new.bin").read_bytes(), bytes(range(256)))
        self.assertEqual(self.git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "agent/issue-7")

    def test_new_file_under_bench_is_rejected(self):
        def edit(repo):
            (repo / "bench").mkdir()
            (repo / "bench/baseline.json").write_text("{}\n", encoding="utf-8")

        repo, result, gh_log = self.run_with_patch(edit)
        self.assert_rejected_before_apply(repo, result, gh_log, ["bench/baseline.json"])


class LabelConfigTests(unittest.TestCase):
    def test_every_label_used_by_scripts_is_defined(self):
        defined = {label["name"] for label in json.loads((ROOT / ".github/labels.json").read_text(encoding="utf-8"))}
        required = {"needs-triage", "agent:implement", "agent:in-progress", "agent:pr-open", "agent:failed", "agent-pr"}
        required |= {f"triage:{d}" for d in APPLY.DECISIONS}
        required |= {f"type:{t}" for t in APPLY.TYPES}
        required |= {f"size:{s}" for s in APPLY.SIZES}
        required |= {f"risk:{r}" for r in APPLY.RISKS}
        required |= {f"release:{r}" for r in APPLY.RELEASES}
        required |= {f"source:{s}" for s in INTAKE.SOURCES}
        self.assertEqual(required - defined, set())


if __name__ == "__main__":
    unittest.main()
