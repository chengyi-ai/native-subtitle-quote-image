#!/usr/bin/env bash
# Agent 结束后：检查补丁路径 → 应用补丁 → 复查改动边界 → 提交并推送到 agent/issue-N → 创建或更新 PR。
# 工作流从 $RUNNER_TEMP 下的副本运行本脚本，补丁即使改到仓库里的这份文件，也影响不到正在执行的脚本。
# 在 agent-implement.yml 的 publish job 里运行：全新 checkout，.agent-out/ 是 implement job 交来的
# changes.patch、pr-title.txt、pr-body.md、test.log。这里握有推送 token，所以不执行补丁里的任何代码，
# 校验与测试已在没有写权限的 implement job 里跑过，结果通过 TESTS_OK 传入。
set -euo pipefail
issue="$1"
branch="agent/issue-${issue}"
title_file=.agent-out/pr-title.txt
body_file=.agent-out/pr-body.md
patch_file=.agent-out/changes.patch
touch "$body_file"

# Agent 不允许修改的路径。bench/ 与 rsi_bench.py 是 RSI 闭环的“尺子”，Agent 改它们等于给自己改分。
forbidden_re='^(\.github/|\.codex-plugin/|skills/native-subtitle-quote-image/VERSION$|bench/|scripts/rsi_bench\.py$)'

# 越界时脚本自己留言并打 agent:failed，然后以专用退出码 3 结束；
# 工作流据此跳过 report job 的通用“异常中止”留言，避免同一件事在 issue 上说两遍。
EXIT_FORBIDDEN=3

reject_forbidden() {
  printf '### 🤖 Agent 改动越界，已中止\n\n以下文件不允许由 Agent 修改：\n\n```\n%s\n```\n' "$1" > .agent-out/comment.md
  gh issue comment "$issue" --body-file .agent-out/comment.md
  gh issue edit "$issue" --add-label agent:failed --remove-label agent:in-progress
  exit "$EXIT_FORBIDDEN"
}

if [ -s "$patch_file" ]; then
  # 先审补丁里的路径再应用：越界的补丁一个字节都不落盘，包括对本脚本和工作流的修改。
  # 补丁先只应用到一个临时索引（不碰工作区），再用 --no-renames 列出改动：
  # 重命名会拆成“删旧路径 + 加新路径”，两侧都受检查（git apply --numstat 只给新路径，不能用）。
  scratch="$(mktemp -d)"
  GIT_INDEX_FILE="$scratch/index" git read-tree HEAD
  GIT_INDEX_FILE="$scratch/index" git apply --cached "$patch_file"
  patch_paths="$(GIT_INDEX_FILE="$scratch/index" git diff --cached --name-only --no-renames -z HEAD | tr '\0' '\n')"
  rm -rf "$scratch"
  forbidden="$(printf '%s\n' "$patch_paths" | grep -E "$forbidden_re" || true)"
  if [ -n "$forbidden" ]; then
    reject_forbidden "$forbidden"
  fi
  # git apply 拒绝写入 .git/ 和穿过符号链接的路径。
  git apply --whitespace=nowarn "$patch_file"
fi

changed="$(git -c core.quotePath=false status --porcelain --untracked-files=all | sed 's/^...//')"
if [ -z "$changed" ]; then
  {
    echo "### 🤖 Agent 未提交改动"
    echo
    cat "$body_file"
  } > .agent-out/comment.md
  gh issue comment "$issue" --body-file .agent-out/comment.md
  gh issue edit "$issue" --add-label agent:failed --remove-label agent:in-progress
  exit 0
fi

# 应用后再按工作区状态复查一次，兜住 numstat 没列出的情况。
forbidden="$(printf '%s\n' "$changed" | grep -E "$forbidden_re" || true)"
if [ -n "$forbidden" ]; then
  reject_forbidden "$forbidden"
fi

tests_ok=false
if [ "${TESTS_OK:-false}" = "true" ]; then
  tests_ok=true
fi
touch .agent-out/test.log

title="$(head -n 1 "$title_file" 2>/dev/null || true)"
[ -n "$title" ] || title="$(gh issue view "$issue" --json title --jq '"fix: " + .title')"

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git checkout -B "$branch"
git add -A
git commit -q -m "$title" -m "Closes #${issue}"
git push -q --force "https://x-access-token:${PUSH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git" "HEAD:refs/heads/${branch}"

{
  cat "$body_file"
  echo
  echo "---"
  echo
  if $tests_ok; then
    echo "✅ \`validate_repo.py\` 与单元测试已在 Agent 运行环境通过。"
  else
    echo "❌ 校验或测试未通过，已作为草稿 PR 提交，需要人工或 \`@claude\` 继续处理。"
    echo
    echo '<details><summary>测试输出（末尾 80 行）</summary>'
    echo
    echo '```'
    tail -n 80 .agent-out/test.log
    echo '```'
    echo
    echo '</details>'
  fi
  echo
  echo "Closes #${issue}"
  echo
  echo "_本 PR 由 Agent 根据 issue 自动生成，合并前需要维护者审查。_"
} > .agent-out/pr-final.md

# 把 issue 上的 release:* / type:* 标签带到 PR，决定合并后的发版级别和 Release 说明分类。
carried="$(gh issue view "$issue" --json labels --jq '[.labels[].name | select(startswith("release:") or startswith("type:"))] | join(",")')"
labels="agent-pr"
[ -n "$carried" ] && labels="${labels},${carried}"
$tests_ok || labels="${labels},agent:failed"

pr="$(gh pr list --head "$branch" --state open --json number --jq '.[0].number // ""')"
if [ -n "$pr" ]; then
  gh pr edit "$pr" --title "$title" --body-file .agent-out/pr-final.md --add-label "$labels"
else
  draft=()
  $tests_ok || draft=(--draft)
  gh pr create --base "${BASE_BRANCH:-main}" --head "$branch" --title "$title" \
    --body-file .agent-out/pr-final.md --label "$labels" "${draft[@]}"
  pr="$(gh pr list --head "$branch" --state open --json number --jq '.[0].number')"
fi

# 用默认 GITHUB_TOKEN 推送/建 PR 不会触发 pull_request 事件，这里手动补触发 CI 与审查。
if [ "${USING_FALLBACK_TOKEN:-false}" = "true" ]; then
  gh workflow run validate.yml --ref "$branch" || true
  gh workflow run agent-review.yml -f pr_number="$pr" || true
fi

gh issue edit "$issue" --add-label agent:pr-open --remove-label agent:in-progress
gh issue comment "$issue" --body "🤖 已提交 PR #${pr}，等待审查。"
echo "pr_number=${pr}" >> "${GITHUB_OUTPUT:-/dev/null}"
