# Agent 驱动的反馈 → 发版工作流

本项目用一套 GitHub Actions 把「收集反馈 → 评估 → 编码测试 → PR → 审查合并 → 发包」串起来。Agent 负责评估、写代码、跑测试和初审，**合并永远由维护者决定**。

```
社区 / 社媒 / GitHub ──► ① Feedback Intake ──► issue（needs-triage）
                                                   │
                                                   ▼
                                         ② Agent Triage 评估可行性
                     ┌──────────────┬──────────────┼─────────────────┐
                needs-info       rejected /     accepted          accepted
               （追问用户）      duplicate     （自动条件满足）  （需维护者确认）
                                                   │                 │ 加 agent:implement
                                                   ▼                 ▼
                                         ③ Agent Implement 编码 + 测试
                                                   │
                                                   ▼
                                         ④ 自动提交 PR（agent/issue-N）
                                                   │
                                                   ▼
                          ⑤ Validate CI + Agent Review ──► 维护者审查合并（可 @claude 继续改）
                                                   │
                                                   ▼
                              ⑥ Release：按 release:* 标签升版本、打 tag、发 GitHub Release
```

## 各阶段

| 阶段 | 工作流 | 触发 | 产出 |
|---|---|---|---|
| ① 收集 | `feedback-intake.yml` | `repository_dispatch`（类型 `feedback`）、手动运行、Discussions 的 Ideas/Feedback 分类新帖 | 带 `needs-triage`、`source:*` 的 issue；按原帖链接去重 |
| ① 收集 | Issue 模板 | 用户在 GitHub 提 issue | 结构化的 bug / 功能建议 |
| ② 评估 | `agent-triage.yml` | 新 issue、维护者评论 `/triage`、被 ① 调用 | `triage:*`、`type:*`、`size:*`、`risk:*`、`release:*` 标签 + 评估评论 |
| ③ 编码 | `agent-implement.yml` | 满足自动条件、维护者加 `agent:implement`、手动运行 | 改动 + 测试，跑通 `validate_repo.py` 与 `unittest` |
| ④ PR | `.github/scripts/open_agent_pr.sh` | ③ 完成后，在独立的 `publish` job 里应用 Agent 交来的补丁 | `agent/issue-N` 分支上的 PR，`Closes #N`；测试失败则提交为草稿 |
| ⑤ 审查 | `validate.yml`、`agent-review.yml`、`release-label.yml`、`claude.yml` | PR 打开/更新；维护者 `@claude` | CI 结果、Agent 行内审查意见；`@claude` 可按意见继续改 |
| ⑥ 发包 | `release.yml` | 带 `release:patch/minor/major` 的 PR 合并；或手动运行 | 升版本号、`vX.Y.Z` tag、附 Skill 压缩包的 GitHub Release |
| ⓪ 自我改进 | `agent-rsi.yml` | 每周一定时、手动运行 | 基准报告；得分提升时开「抬高基线」PR；Agent 对最弱指标的 `source:rsi` 提案 issue，接入 ② |

已安装的 Skill 会通过 `check_update.py` 读取 Latest Release 提示用户升级，所以 ⑥ 发出的版本会自动触达用户。

## RSI 自我改进闭环

上面的流水线是被动的：有人提 issue 才会动。RSI（Recursive Self-Improvement）闭环让项目自己找问题：

```
⓪ 定时测量（agent-rsi.yml，每周一）
   │  scripts/rsi_bench.py 用合成视频跑 bench/scenarios.json 的全部场景并打分
   ├──► 得分明显高于基线 ──► 自动开 PR「ci: 抬高 RSI 基准基线」（只升不降，维护者合并）
   ▼
Agent 诊断（.github/agent/rsi.md）：挑一个最弱的指标，从代码里找到具体原因
   │  rsi_propose.py 校验：证据必须锚定在 scorecard 上、不得碰基准、不重复、不超过未关闭上限
   ▼
issue（needs-triage、source:rsi）──► ② 评估 ──► ③ 编码 ──► ④ PR ──► ⑤ 审查（rsi-bench 拦退步）──► ⑥ 发版
                                                                                                  │
                              下一轮测量看到提升 ──► 基线被抬高 ◄──────────────────────────────────┘
```

### 基准测什么

`scripts/rsi_bench.py` 每次重新生成确定性的合成视频（已知每段烧录字幕的位置和像素），不依赖任何外部素材或版权内容，全部场景约 10 秒跑完。

| 指标 | 含义 |
|---|---|
| `geometry` | 输出尺寸符合布局：固定布局比例和宽度正确，原比例布局保留源宽度 |
| `subtitle_integrity` | 原生模式每条字幕都完整出现：字幕“墨量”（亮于背景部分的亮度总和）与“源帧按同倍数 LANCZOS 缩放、同样 JPEG 编码”的理想参照一致（±3% 视为噪声），不贴边、不缺条 |
| `subtitle_sharpness` | 字幕墨图的边缘总量与理想参照相比（只罚不足，±3% 视为噪声），衡量模糊、多次重采样或过度压缩造成的发虚 |
| `text_inside_frame` | 脚本模式绘制的文字没有超出画面左右边缘 |
| `expected_failure` | 应当被拦下的输入（如静态封面）确实报错，且报错信息可读 |

本地运行：

```bash
python scripts/rsi_bench.py --check
```

报告写在 `.bench/report.md`，渲染出的图在 `.bench/out/` 下，可以直接打开看。退出码 0 表示没有退步，3 表示相对基线退步，其他非零值表示脚本本身出错（如缺 FFmpeg 或 DejaVu Sans 字体）。合成字幕固定使用 DejaVu Sans Bold，找不到时会直接报错，以免换了字体导致分数不可比。

### 防止“改尺子”

自我改进最大的风险是 Agent 学会改分数而不是改产出，所以：

- `bench/`（场景与基线）和 `scripts/rsi_bench.py` 被 `open_agent_pr.sh` 列为禁止修改，Agent 改了 PR 会直接中止；
- 提案 Agent 所在的 job 只能读 issue，Agent 运行之后不再执行任何仓库脚本（只在它之前跑一次受信任的 `status` 判断）；校验和建 issue 在另一个全新的 job 里完成，只经 artifact 接收 `rsi.json`，也不注入 Anthropic 密钥，Agent 即使被 issue 历史里的提示注入也碰不到密钥和写权限；
- `rsi_propose.py` 拒绝实现步骤里涉及基线、阈值、`--allow-duplicate-frames` / `--duplicate-ratio`、跳过检查的提案；
- 提案必须指向 scorecard 里真实存在且得分 < 0.98 的指标，同一指标已有未关闭提案时不重复登记，未关闭提案达到上限（默认 2）就停；
- 默认分支的基准相对基线退步时，本轮只报警、不提新改进；
- CI 的 `rsi-bench` 任务对每个 PR 跑基准，任何场景得分退步超过 0.03、或任一指标退步超过 0.05 都会失败；
- 基线只能由定时任务以 PR 形式抬高，或由维护者手动更新，合并都需要人工审批；
- 维护者用 `triage:rejected` 或 `agent:skip` 拒绝过的提案，即使 issue 已关闭，同一场景 + 指标也不会再被自动提出。

「抬高基线」PR 由 Agent RSI 工作流推送。配置了 `AGENT_GITHUB_TOKEN` 时它会正常触发 Validate；只用默认 `GITHUB_TOKEN` 时，GitHub 不会为它触发其他工作流，`rsi-bench` 等必需检查不会运行，需要在 Actions → Validate 里对 `rsi/raise-baseline` 分支手动 Run workflow 后才能合并（工作流日志里也会给出提示）。用默认 token 建 PR 还需要打开「一次性配置」第 2 步的开关。

新增场景或调整指标属于维护者的工作：改完 `bench/scenarios.json` 或 `scripts/rsi_bench.py` 后运行 `python scripts/rsi_bench.py --write-baseline` 重写基线，同一个 PR 提交。

`source:rsi` 视同维护者控制的入口：开启 `AGENT_AUTO_IMPLEMENT` 时，规模 S/M、风险非 high 的提案会被自动编码，否则等维护者加 `agent:implement`。

**信任边界**：RSI 提案的证据（场景、指标、分数）由 `rsi_propose.py` 对照 scorecard 校验，但 `problem`、`mechanism`、`plan` 等文字是 Agent 写的。Agent 读过可被他人编辑的 issue 历史，而禁用词检查只扫 `plan`，换个说法就能绕过。所以这些文字进入自动编码时，真正兜底的是：`AGENT_AUTO_IMPLEMENT` 开关、规模和风险条件、编码 Agent 不能改 `bench/` 与 `.github/`、CI 的 `rsi-bench` 退步检查，以及合并前的人工审批。建议先保持 `AGENT_AUTO_IMPLEMENT` 关闭，手动给 RSI 提案加 `agent:implement`，跑过几轮、确认提案质量后再开启自动编码。

## 什么时候自动进入编码

评估结论同时满足以下条件，Agent 才会**不经人工**直接开始编码：

- 仓库变量 `AGENT_AUTO_IMPLEMENT` 为 `true`（默认关闭）；
- 结论 `accepted`，类型是 bug / feature / docs，规模 `S` 或 `M`，风险不是 `high`；
- issue 作者是仓库 Owner / Member / Collaborator，或反馈来自维护者控制的收集入口（社媒、社区）。

其他 `accepted` 的 issue 会打上 `status:awaiting-maintainer`，维护者加 `agent:implement` 标签即可放行。不想让 Agent 碰的 issue 加 `agent:skip`。

## 一次性配置

1. **Agent 凭据**（Settings → Secrets and variables → Actions → Secrets，二选一）
   - `ANTHROPIC_API_KEY`：Anthropic API key；或
   - `CLAUDE_CODE_OAUTH_TOKEN`：在本地运行 `claude setup-token` 生成。
2. **允许 Actions 创建 PR**（Settings → Actions → General → Workflow permissions）：勾选 **Allow GitHub Actions to create and approve pull requests** 并保存。不打开时 Agent 能推送分支，但建 PR 会报 `GitHub Actions is not permitted to create or approve pull requests`；配置了 `AGENT_GITHUB_TOKEN` 则不依赖这个开关。
3. **可选 Secrets**
   - `AGENT_GITHUB_TOKEN`：fine-grained PAT 或 GitHub App token（权限 Contents、Pull requests、Issues 读写）。配置后 Agent 建的 PR 会正常触发 CI；不配置时工作流会用 `workflow_dispatch` 补触发 Validate 与 Agent Review。
   - `RELEASE_TOKEN`：能绕过 `main` 分支保护的 token，供发版时推送版本提交和 tag。`main` 未开保护时可不配。
4. **Variables**
   - `AGENT_AUTO_IMPLEMENT`：`true` 开启自动编码，默认关闭。
   - `AGENT_MODEL`：可选，指定 Agent 使用的模型；留空用默认值。
5. **标签**：Actions 页手动运行一次 **Sync Labels**（之后修改 `.github/labels.json` 会自动同步）。
6. **@claude 交互**：在本地 Claude Code 里运行 `/install-github-app`，或安装 [Claude GitHub App](https://github.com/apps/claude)。
7. **分支保护**（Settings → Branches → `main`）：要求 PR、至少 1 个审批、必需检查 `validate (3.10)`、`validate (3.13)`、`rsi-bench`、`check`（Release Label）。
8. **Discussions**（可选）：开启后建一个名为 `Ideas` 或 `Feedback` 的分类，新帖会自动转为 issue。

## 接入社媒 / 社区反馈

任何能发 HTTP 请求的工具（n8n、Zapier、飞书/企业微信机器人、定时爬取脚本）都可以把反馈送进来：

```bash
curl -X POST https://api.github.com/repos/chengyi-ai/native-subtitle-quote-image/dispatches \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -d '{"event_type":"feedback","client_payload":{
        "source":"social","platform":"小红书",
        "url":"https://www.xiaohongshu.com/explore/xxx",
        "author":"某用户","title":"希望支持 9:16 竖版","body":"原帖内容……"}}'
```

或者用仓库自带的命令行：

```bash
GITHUB_TOKEN=... python scripts/submit_feedback.py \
  --platform 微博 --url https://weibo.com/xxx --title "导出后字幕糊了" --body "原帖内容……"
```

也可以在 Actions → **Feedback Intake** → Run workflow 里手动填写。`source` 取 `social`（社媒）或 `community`（群聊、论坛、Discussions）。同一个 `url` 只会登记一次，再次收到只在原 issue 下追加记录。

用于调用 dispatch 的 token 只需要本仓库的 Contents 写权限；它代表维护者，所以经它登记的反馈视为已过一道人工筛选，可以走自动编码。

## 安全设计

- **用户文本不进 prompt**：issue 内容写入 `.agent-in/issue.json`，Agent 被告知它是不可信数据。
- **运行 Agent 的 job 和握有写权限的 job 分开**：issue 正文任何人都能写，提示注入可能让 Agent 改写仓库脚本，或放下遮蔽标准库的模块（`json.py`、被 `.gitignore` 忽略的 `.pyc` 等）。所以 Agent 所在的 job 只拿只读 token，产出经 `actions/upload-artifact` 交出；后续动作在**全新 runner、全新 checkout** 的另一个 job 里完成，Agent 对文件系统、`.git` 和 Python 环境的改动都带不过去，那个 job 也不注入 Anthropic 密钥。

  | 工作流 | Agent job（只读） | 交接物 | 写入 job |
  |---|---|---|---|
  | `agent-triage.yml` | `assess`：Read / Glob / Grep / Write | `triage.json` | `apply`：重新取 `author_association`，`python -I` 运行 `apply_triage.py` 写标签和评论 |
  | `agent-implement.yml` | `implement`：可编辑文件、运行 Python，改完在同一 job 跑校验与测试 | 相对起点提交的 `git diff --binary` 补丁、PR 标题/说明、测试日志 | `publish`：`git apply` 补丁后由 `open_agent_pr.sh` 检查改动边界、提交、推送、建 PR，不运行补丁里的任何代码 |

- **评估 Agent 没有执行权**：只有 Read / Glob / Grep / Write，不能运行命令，也没有 GitHub 写权限；标签和评论由 `apply_triage.py` 根据 JSON 结论写入，并用正则过滤疑似凭据（`apply` job 里没有 Anthropic 密钥，也就不存在“按值遮蔽”）。
- **编码 Agent 不能提交和推送**：checkout 不保留凭据，所在 job 的 token 只读，拿不到 `AGENT_GITHUB_TOKEN`。改动 `.github/`、`.codex-plugin/` 或 `VERSION` 的补丁会在 `publish` 里被拒绝：先把补丁应用到临时索引、按 `--no-renames` 列出新旧两侧路径检查，通过后才写入工作区，应用后再复查一次；`open_agent_pr.sh` 从仓库外的副本运行，补丁改不到正在执行的脚本；`git apply` 本身拒绝写入 `.git/` 和穿过符号链接的路径。
- **残余风险**：
  - 编码 Agent 有 `Bash(python:*)`，在自己的 job 里可能读到 Anthropic 凭据和只读的 `GITHUB_TOKEN`；后者在 job 结束后失效，前者需要定期轮换，并只给 Agent 专用的 key。
  - `implement` job 里的测试结果（决定 PR 是否为草稿）可被 Agent 伪造，只作参考；真正的门槛是 PR 上的 Validate CI 和维护者审查。
  - `implement` job 在 Agent 之后打包补丁时，会在 Agent 改过的 `.git` 里运行 `git add -A` / `git diff`，Agent 可以借 `.git/config`（如 `core.fsmonitor`）让这一步执行它控制的代码。这一步与 Agent 同在只读 job 里，能拿到的权限和 Agent 本身相同；它能伪造的只有补丁内容，而补丁照样要过 `publish` 的路径检查和 PR 审查。
  - 补丁可能修改 `.gitignore`、测试或任意 Skill 代码，这些都会出现在 PR diff 里，由维护者审查把关。
- **外部用户提的 issue 不会自动编码**，必须维护者加 `agent:implement`。
- **fork 来的 PR 不跑 Agent Review**（拿不到密钥），由维护者手动 `@claude` 或审查。
- **RSI 基准不能被 Agent 修改**，提案要过 `rsi_propose.py` 的校验，详见上文「防止“改尺子”」。
- **合并永远需要人工审批**，发版只在合并后、且 PR 带明确 `release:*` 标签时发生。

## 常用操作

| 想做什么 | 怎么做 |
|---|---|
| 重新评估某个 issue | 在 issue 下评论 `/triage` |
| 评估流程中止（Agent 没写出结论、超时或被取消） | 工作流会在 issue 下留言并补回 `needs-triage`；看运行日志后评论 `/triage` 重试 |
| 让 Agent 实现某个 issue | 加 `agent:implement` 标签 |
| 让 Agent 按审查意见修改 PR | 在 PR 下评论 `@claude 请按上面的意见修改` |
| Agent 报 “not permitted to create or approve pull requests” | 按「一次性配置」第 2 步打开开关，再给 issue 重新加 `agent:implement` |
| Agent 失败后接手 | 查看 `agent:failed` 的 issue 与运行日志，在草稿 PR 上继续 |
| 合并后不发版 | PR 用 `release:skip` |
| 手动发版 | Actions → Release → Run workflow，选 patch / minor / major |
| 本地升版本号 | `python scripts/bump_version.py patch` |
| 立即跑一轮 RSI | Actions → Agent RSI → Run workflow |
| 只测量不提案 | 运行 Agent RSI 时取消勾选 `propose` |
| 暂停 RSI 提案 | 在 Actions 页停用 Agent RSI，或给未关闭的 `source:rsi` issue 加 `agent:skip` |
| 本地跑基准 | `python scripts/rsi_bench.py --check` |
