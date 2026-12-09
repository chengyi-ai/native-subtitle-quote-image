#!/usr/bin/env python3
"""RSI 闭环的「提案」一环：把 Agent 写的 .agent-out/rsi.json 校验后登记成 issue。

Agent 只写 JSON；是否建 issue、建成什么样都由这里决定：

- 提案必须指向 scorecard 里真实存在、且未满分的场景与指标（证据锚定在测量数据上）；
- 不接受改基准、改基线或跳过检查的提案（防止“改尺子”）；
- 同一场景 + 指标已有未关闭的提案时不重复登记；
- 未关闭的 RSI 提案达到上限时不再登记，避免闭环无限堆积。

子命令：
  status  读 scorecard 与已有提案，输出是否需要跑 Agent（写 GITHUB_OUTPUT）
  open    校验提案并创建 issue（带 needs-triage、source:rsi）
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
LABEL = "source:rsi"
# 所有指标都达到这个分数，就认为没有值得自动改进的点，连 Agent 都不用跑。
GOOD_ENOUGH = 0.98
DEFAULT_MAX_OPEN = 2
# 维护者用这些标签拒绝过的提案，同一场景 + 指标不再自动提出，无论 issue 是否已关闭。
REJECTED_LABELS = {"triage:rejected", "agent:skip"}
SIZES = {"S", "M"}
RISKS = {"low", "medium", "high"}
TITLE_PREFIX = re.compile(r"^(fix|feat|docs|test):\s*\S")
FORBIDDEN = re.compile(
    r"(bench/|rsi_bench|baseline|基线|allow-duplicate-frames|duplicate-ratio|tolerance|容差|放宽阈值|跳过检查)",
    re.IGNORECASE,
)


def _load_redact():
    spec = importlib.util.spec_from_file_location("apply_triage", HERE / "apply_triage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.redact


redact = _load_redact()


def marker(scenario, metric):
    return f"<!-- rsi:{scenario}:{metric} -->"


def needs_work(card, threshold=GOOD_ENOUGH):
    return any(item["value"] < threshold for item in card.get("weakest", []))


def open_proposals(history):
    return [item for item in history if item.get("state", "").upper() == "OPEN"]


def label_names(item):
    return {label.get("name") if isinstance(label, dict) else str(label) for label in item.get("labels") or []}


def status(card, history, max_open=DEFAULT_MAX_OPEN):
    open_count = len(open_proposals(history))
    if open_count >= max_open:
        return {"run": False, "reason": f"已有 {open_count} 个未关闭的 RSI 提案（上限 {max_open}），先处理它们"}
    if card.get("regressions"):
        return {"run": False, "reason": "基准相对基线有退步，先修退步，不提新改进"}
    if not needs_work(card):
        return {"run": False, "reason": f"所有指标都 ≥ {GOOD_ENOUGH}，本轮不提案"}
    return {"run": True, "reason": "存在可改进的指标"}


def validate(proposal, card, history, max_open=DEFAULT_MAX_OPEN):
    """返回 (规范化后的提案, 错误)；有错误时不建 issue。"""
    # rsi.json 由 Agent 写出，是不可信输入：结构不对就走“未登记”，不能让脚本崩溃。
    if not isinstance(proposal, dict):
        return None, "rsi.json 顶层必须是对象"
    if proposal.get("action") == "skip":
        return None, f"Agent 选择不提案：{proposal.get('skip_reason') or '未说明原因'}"
    if proposal.get("action") != "propose":
        return None, f"action 无效: {proposal.get('action')!r}"

    scenarios = {r["id"]: r for r in card.get("scenarios", [])}
    scenario, metric = proposal.get("scenario"), proposal.get("metric")
    if not isinstance(scenario, str) or not isinstance(metric, str):
        return None, "scenario 和 metric 必须是字符串"
    record = scenarios.get(scenario)
    if not record:
        return None, f"scorecard 中没有场景 {scenario!r}"
    if metric == "passed":
        if record.get("passed"):
            return None, f"场景 {scenario} 已通过，不能以 passed 为改进目标"
        value = 0.0
    elif metric in record.get("metrics", {}):
        value = record["metrics"][metric]
        if value >= GOOD_ENOUGH:
            return None, f"{scenario}.{metric} = {value}，已足够好"
    else:
        return None, f"场景 {scenario} 没有指标 {metric!r}"

    texts = [str(proposal.get(key) or "") for key in ("title", "problem", "evidence", "mechanism", "acceptance")]
    plan = proposal.get("plan") or []
    plan = [str(step) for step in plan] if isinstance(plan, list) else [str(plan)]
    texts += plan
    if not all(texts[:4]) or not plan:
        return None, "title / problem / evidence / mechanism / plan 不能为空"
    if not TITLE_PREFIX.match(texts[0]):
        return None, "title 必须以 fix: / feat: / docs: / test: 开头"
    # 只查实现步骤：问题、证据、验收里提到“基线”“不退步”是正常的，要动手改它们才不行。
    hit = next((step for step in plan if FORBIDDEN.search(step)), None)
    if hit:
        return None, f"实现步骤涉及基准、基线或跳过检查，拒绝登记：{FORBIDDEN.search(hit).group(0)}"

    tag = marker(scenario, metric)
    for item in history:
        if tag not in (item.get("body") or ""):
            continue
        if REJECTED_LABELS & label_names(item):
            return None, f"#{item['number']} 已被维护者拒绝（{scenario}.{metric}），不再自动提出"
        if item.get("state", "").upper() == "OPEN":
            return None, f"#{item['number']} 已在处理 {scenario}.{metric}"

    # 登记前再查一次上限：Agent 运行期间可能有人新建或重开了 RSI 提案。
    open_count = len(open_proposals(history))
    if open_count >= max_open:
        return None, f"已有 {open_count} 个未关闭的 RSI 提案（上限 {max_open}）"

    return {
        "scenario": scenario,
        "metric": metric,
        "value": value,
        "title": texts[0][:80],
        "problem": texts[1],
        "evidence": texts[2],
        "mechanism": texts[3],
        "acceptance": texts[4],
        "plan": plan,
        "size": proposal.get("size") if proposal.get("size") in SIZES else "M",
        "risk": proposal.get("risk") if proposal.get("risk") in RISKS else "high",
    }, None


def render_issue(item, report, run_url=""):
    lines = [
        marker(item["scenario"], item["metric"]),
        "由 RSI 自我改进闭环自动登记：定时基准测出弱点，Agent 诊断原因后提案。",
        "",
        f"- 目标：`{item['scenario']}` · `{item['metric']}` = {item['value']:.3f}",
        f"- Agent 预估：规模 `{item['size']}`，风险 `{item['risk']}`",
    ]
    if run_url:
        lines.append(f"- 基准运行：{run_url}")
    lines += [
        "",
        "### 问题",
        "",
        item["problem"],
        "",
        "### 证据",
        "",
        item["evidence"],
        "",
        "### 原因",
        "",
        item["mechanism"],
        "",
        "### 实现思路",
        "",
        *[f"{i}. {step}" for i, step in enumerate(item["plan"], 1)],
        "",
        "### 验收",
        "",
        item["acceptance"] or "目标指标提升，且 `python scripts/rsi_bench.py --check` 不出现退步。",
        "",
        "实现时运行 `python scripts/rsi_bench.py --check`，把改动前后的目标指标写进 PR 说明；"
        "`bench/` 与 `scripts/rsi_bench.py` 不允许由 Agent 修改。",
        "",
        "<details><summary>本轮基准报告</summary>",
        "",
        report.strip(),
        "",
        "</details>",
    ]
    return redact("\n".join(lines))


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, capture_output=True).stdout


def write_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            for key, value in values.items():
                handle.write(f"{key}={value}\n")


def load_json(path, default):
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["status", "open"])
    parser.add_argument("--scorecard", default=".agent-in/scorecard.json")
    parser.add_argument("--report", default=".agent-in/report.md")
    parser.add_argument("--history", default=".agent-in/rsi-history.json")
    parser.add_argument("--proposal", default=".agent-out/rsi.json")
    parser.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    parser.add_argument("--run-url", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    card = load_json(args.scorecard, {})
    history = load_json(args.history, [])

    if args.command == "status":
        result = status(card, history, args.max_open)
        print(result["reason"])
        write_output(run="true" if result["run"] else "false")
        return 0

    try:
        proposal = load_json(args.proposal, None)
    except json.JSONDecodeError as exc:
        proposal, error = None, f"rsi.json 无法解析: {exc}"
    else:
        error = None if proposal is not None else "Agent 没有写出 .agent-out/rsi.json"
    item = None
    if proposal is not None:
        item, error = validate(proposal, card, history, args.max_open)
    if error:
        print(f"::notice::未登记 RSI 提案：{error}")
        write_output(created="false")
        return 0

    report = Path(args.report).read_text(encoding="utf-8") if Path(args.report).is_file() else ""
    body = render_issue(item, report, args.run_url)
    if args.dry_run:
        print(item["title"])
        print(body)
        write_output(created="false")
        return 0
    url = gh("issue", "create", "--title", redact(item["title"]), "--body", body,
             "--label", f"needs-triage,{LABEL}").strip()
    number = int(url.rstrip("/").rsplit("/", 1)[-1])
    write_output(created="true", issue_number=number)
    print(f"已登记 RSI 提案 #{number}: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
