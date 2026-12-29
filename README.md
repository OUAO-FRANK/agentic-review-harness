# DiffLedger

DiffLedger 是面向 GitHub Pull Request 的证据审查工具。提交一份 unified diff，可以在本地用规则检查新增行。接入模型后，服务可以把同一个 PR 按文件分组审查，在报告中记录每条发现对应的文件、行号和代码证据。

项目基于一份已有代码快照继续开发。该快照的上游仓库、版本和许可证尚待核实。仓库保留了当时的[导入记录](https://github.com/OUAO-FRANK/agentic-review-harness/commit/165c031)。

## 核心能力

- **多 Agent 审查**：Lead 负责规划与综合，Security、Correctness/Reliability 和 Critic 分别负责专项调查与反例挑战。
- **证据约束输出**：Finding 需要绑定文件、行号、规则和证据，降低泛化建议与重复误报。
- **异步任务工作流**：任务状态、执行轨迹、预算、取消和 checkpoint 统一持久化。
- **安全修复闭环**：限定补丁路径，支持 AST/统一 Diff 校验，并要求修复前后测试证据。
- **GitHub 集成**：接收 PR Webhook，可选回写评论、创建独立修复分支。
- **可演进评测**：反馈样本进入 replay/holdout 流程，候选提示词和 Skill 通过门禁后才可激活。

## 离线评测

`evaluation_data/pr_diff_100.jsonl` 包含 100 个合成 fixture，其中 40 个有标注风险，60 个为干净样本。在这 100 个样本上，本地规则审查器的 Precision、Recall 和 F1 均为 1.000。这个结果可用来检查规则或评分实现是否发生回归，不代表真实生产 PR 的表现。

在仓库根目录运行下面的命令可复现规则基线。输出 JSON 的 `controlled.metrics` 包含评分，`controlled.dataset_contract` 记录样本数和仓库划分检查的结果。默认运行无需外部模型。

```powershell
python scripts/run_accuracy_experiment.py --output output/accuracy/evaluation.json
```

可复现的 PR 评测使用固定提交。给 `scripts/import_github_pr_dataset.py` 的 JSONL 标注清单需提供 `repository`、`pull_request`、`split`、`base_sha`、`head_sha`、`label_reference` 和人工标记的 `expected_findings`。其中 `base_sha` 是标注所用的 merge base，`label_reference` 应指向可供核查的标注版本或记录。导入时先通过 GitHub 核对 PR 所在仓库的公开状态以及当前记录的 head SHA，再下载两个固定 SHA 对应的 diff。请选择与 GitHub 当前记录的 head 一致的标注快照。

```powershell
python scripts/import_github_pr_dataset.py labels.jsonl public-prs.jsonl
python scripts/run_real_pr_benchmark.py public-prs.jsonl --output output/pr-benchmark.json
python scripts/run_real_pr_benchmark.py public-prs.jsonl --output output/pr-replay.json --verify-results output/pr-benchmark.json
```

报告包含输入和实现指纹、逐 PR 评分、延迟与成本字段，以及 precision、recall 和 F1 的 PR 级 95% bootstrap 区间。此命令运行本地规则基线，成本字段反映该运行；模型表现需要单独评测。可用 `--offline-fixture` 对项目自带数据验证报告与重放流程。

`--verify-results` 在相同的代码、数据和配置下核对逐 PR 评分、汇总指标和置信区间，允许实测耗时浮动。核对失败时，命令退出并保留现有输出。`--verify-manifest` 可单独核对运行清单。

[真实 PR 评测与发布压测](docs/validation/README.md) 包含 12 个公开 PR 的逐项评分、模型 token 用量、Redis 与 PostgreSQL 并发实测、进程中断恢复以及从入队到本机收到评论的 P95。可按同一口径在新机器复跑。

## 一次审查如何运行

```text
GitHub PR / REST API
        ↓
解析 Diff，建立风险与上下文
        ↓
Lead 分派任务 → Security / Correctness Worker 调查
        ↓                         ↓
        └──────── Critic 反例挑战 ─┘
                    ↓
          Finding Gate 校验证据与置信度
                    ↓
          Markdown 报告 / 可选安全修复
```

## 架构

```text
HTTP / GitHub Webhook
        │
        ▼
ReviewService ── TaskStore (SQLite / PostgreSQL)
        │
        ▼
AgentRuntime ── checkpoint / budget / trace
        │
        ├── DiffParser + ContextManager
        ├── SkillRegistry + ToolRegistry
        ├── Redis Streams (可选异步队列)
        └── Lead / Workers / Critic
```

## 快速开始

以下 PowerShell 命令使用 Python 3.11，在仓库根目录新建虚拟环境、安装项目并检查配置。默认配置可直接运行规则审查。从旧发行包迁移时也请使用新环境，两个发行包使用相同的 `evoagent` 导入路径和 `agentic-review` 命令。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
diffledger doctor
```

`doctor` 检查通过时返回 0，配置错误时返回 1。旧命令 `agentic-review` 继续可用。

接入 GitHub 前运行 `diffledger doctor --github`。它检查 GitHub App 或 PAT 的本地配置，按变量名报告缺失项。远端权限需在 GitHub 侧核实。

本地 Diff 可以从 stdin 或 UTF-8 文件审查：

```powershell
git diff | diffledger review
diffledger review change.diff
```

自动化场景使用稳定的 JSON 合约：

```powershell
git diff | diffledger review --format json
```

成功结果包含 `schema_version`、`status`、`reviewer`、`summary`、`files` 和
`findings`；失败结果包含 `schema_version`、`status` 和
`error.code`/`error.message`，同时返回非零退出码。JSON 模式只向 stdout
写入 JSON，默认文本模式保持适合终端阅读的输出。

### 用模型审查行为变化（可选）

默认 CLI 仍在本地执行规则。配置模型后，显式指定 `--contracts` 会把补丁和可用的相关源码发给所配置的推理服务。请仅对允许发送的代码使用。纯补丁和带仓库的两种调用如下。

```powershell
diffledger review change.diff --contracts --format json
$base = git merge-base origin/main HEAD
$head = git rev-parse HEAD
git diff --no-ext-diff --no-textconv $base $head | diffledger review --contracts --repository-root . --base-sha $base --head-sha $head --format json
```

提供仓库时，工具核对工作树、提交及补丁。无法核对时会使用纯补丁模式，在 `repository_context.reason` 记录原因。审查按变更区间分配任务，从可用源码提取调用方和分支证据，复核时尝试推翻每条候选。无法确认的候选计入 `collaboration.manual_review`，位置保存在 `pending_locations`，不会发为已确认评论。

服务端可设置 `EVOAGENT_CONTRACT_REVIEW=true` 启用同一流程。若要读取本地代码，管理员还需同时配置 `EVOAGENT_CONTRACT_REPOSITORY=owner/repo` 和 `EVOAGENT_CONTRACT_CHECKOUT`（绝对路径）。仅默认租户的匹配仓库可使用该目录。其他请求仅使用补丁，客户端指定的本地路径不会生效。该模式使用固定的初审和复核角色，请省略请求里的 `enabled_agents`、`enabled_skills`。GitHub 事件仍走原有队列和发布开关。

模型设置沿用 `EVOAGENT_LLM_PROVIDER`、`EVOAGENT_LLM_BASE_URL`、`EVOAGENT_LLM_MODEL` 和已有密钥配置。兼容接口的根地址不含 `/chat/completions`。按角色累计的令牌和时间上限分别由 `EVOAGENT_AGENT_TOKEN_BUDGET`、`EVOAGENT_AGENT_TIME_BUDGET_SECONDS` 控制，另有整体 `EVOAGENT_TIMEOUT_SECONDS`。大补丁可能超过默认预算，服务会明确报错。详见[行为审查的验证范围](docs/validation/behavior.md)。

任务执行成功时还需要看 `collaboration.quality`。`incomplete` 表示有未覆盖内容或无效候选，`pending` 表示有候选需要核实，只有 `complete` 表示本轮完成了可检查范围内的判定。复核详情由启用认证并具备 `review` 权限的调用方通过 `GET /v1/tasks/{id}/verification` 读取。模型、代码版本、预算和上下文模式见 `execution.runtime`。详见[审查流程和复现实验](docs/validation/review-core.md)。

GitHub Action 审查已准备好的 Diff 并上传报告。使用 `actions/checkout` 的工作流可声明以下权限。

```yaml
permissions:
  contents: read
```

Action 合约提供 `diff-path`、`mode`、`output-path` 和 `python-version` 输入，
并通过 `report-path` 输出结构化报告路径。当前预览版执行 `fast` 模式；
`deep` 已预留但会明确失败，待分阶段 Pipeline 和沙箱能力完成后开放。
Action 不接收 GitHub token 输入，由调用工作流控制权限。

运行 `python -m diffledger` 启动服务。打开 `http://127.0.0.1:8080/` 查看管理台，健康检查地址为 `http://127.0.0.1:8080/health`。需要启用登录时，在启动前设置 `EVOAGENT_AUTH_REQUIRED=true`、`EVOAGENT_AUTH_SECRET` 和管理员凭据。

配置模型并启动服务后，向 `POST /v1/reviews` 提交 Diff，再用返回的 `task_id` 请求 `GET /v1/tasks/{id}/report` 获取 Markdown 报告。仅使用本地规则时运行 `diffledger review`。

## 变化规划基础

审查前可以查看实际分组和排除的路径。下面的命令选取最近一次提交，输出各组的文件、稳定 ID 和预算。

```powershell
$base = git rev-parse HEAD~1
$head = git rev-parse HEAD
git diff $base $head | diffledger plan --base-sha $base --head-sha $head --max-files 4 --max-tokens 2048
```

也可以通过 Python 构建同一份计划。

```python
from diffledger.review import ChangePlanner, ChangeSet

source = "import math\n\ndef circumference(radius):\n    return math.tau * radius\n"
diff = "--- a/src/app.py\n+++ b/src/app.py\n@@ -3,0 +4 @@\n+    return math.tau * radius\n"
change = ChangeSet.from_diff(diff, "a" * 40, "b" * 40)
groups = ChangePlanner(max_files=2, max_tokens=256).plan(change)
print([(group.group_id, group.paths, group.token_budget) for group in groups])
```

分组按每条新增行 32 Token 估算，单文件超限时标记为 `oversized-file`。可以从 PR head 对应的源码目录为每组构建上下文：

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from diffledger.review import ContextBuilder

with TemporaryDirectory() as checkout:
    app = Path(checkout) / "src/app.py"
    app.parent.mkdir()
    app.write_text(source, encoding="utf-8")
    bundle = ContextBuilder(checkout, change).build(groups[0], token_budget=120)
    print(bundle.total_tokens, [(item.path, item.reason, item.content_hash) for item in bundle.items])
```

每条上下文记录路径、行范围、原文、选择理由、提取方法、估算 Token 和 SHA-256。构建器优先保留变更所在的符号，再补充 import。Python 按静态名称引用优先选取 import。JavaScript 和 TypeScript（含 JSX/TSX）提取静态 import，Go 提取 import 声明。构建器按内容哈希去重，并以分组和调用方指定的较低预算为上限。语法解析失败、扩展名未知或完整符号超预算时，构建器尝试保留预算内的完整变更行。当前可通过 Python API 调用。

## 分组审查流程

调用 `POST /v1/reviews` 时，可随 `diff` 成对提交实际对应的 40 位 `base_sha` 和 `head_sha`，同步和异步请求都支持。若提供 `repository_root`，它应指向 head 的源码目录，用来补充各组的 ContextBundle。

Planner 划分可审查文件，Worker 按组接收 Diff 和可用的上下文，每次审查最多同时执行两个组。Lead 汇总后，FindingGate 检查位置、证据和置信度。报告在 `collaboration.review_groups` 中列出分组。省略 SHA 对的调用沿用原审查流程和报告字段。

## Docker Compose

需要 PostgreSQL、Redis 和 Web 服务时，复制示例配置并填写必需密钥：

```powershell
Copy-Item .env.example .env
# 编辑 .env，填写认证密钥、管理员凭据和 AGENTIC_REVIEW_POSTGRES_PASSWORD
docker compose up --build
```

Compose 默认只将 Web 服务绑定到 `127.0.0.1:8080`。

升级使用同一 Redis Stream 的服务实例时，先停止旧版实例，再启动新版实例。新版可处理旧队列消息，新消息只携带任务和租户 ID，并从数据库读取审查参数。

Redis 可达时，worker 在任务执行期间续租。任务确认、重试入队和死信写入通过 Lua 检查消息归属。使用自定义 Redis ACL 时，需允许 `EVAL` 及脚本调用的 `XPENDING`、`XCLAIM`、`XADD` 和 `XACK`。未确认的任务可在租期到期后由其他 worker 接手，任务执行仍采用至少一次投递。

旧数据库在新版首次启动时会创建任务轨迹和 Agent 消息索引。历史数据较多时，首次启动耗时会增加。

SQLite 存储合约随单元测试运行。要同时验证 PostgreSQL，将 `DIFFLEDGER_TEST_POSTGRES_DSN` 指向有权创建 schema 的测试数据库，再运行 `python -m unittest discover -s tests -p test_storage_contract.py -v`。每项测试使用独立的临时 schema，并在结束后清理它。

## 模型配置

配置继续兼容 `EVOAGENT_*` 环境变量前缀。默认 `local` provider 使用确定性规则审查，不需要外部模型。需要多 Agent 模式时，选择一个 OpenAI Chat Completions 兼容 provider，并把密钥放在环境变量或本地 `.env` 中：

<details>
<summary>DeepSeek / OpenRouter / 自定义端点</summary>

```powershell
# DeepSeek
$env:EVOAGENT_LLM_PROVIDER = 'deepseek'
$env:EVOAGENT_DEEPSEEK_API_KEY = '<deepseek-api-key>'

# OpenRouter 免费预设
$env:EVOAGENT_LLM_PROVIDER = 'openrouter-deepseek-free'
$env:EVOAGENT_OPENROUTER_API_KEY = '<openrouter-api-key>'

# 其他 OpenAI 兼容端点
$env:EVOAGENT_LLM_PROVIDER = 'custom'
$env:EVOAGENT_LLM_BASE_URL = 'https://example.com/v1'
$env:EVOAGENT_LLM_API_KEY = '<token>'
$env:EVOAGENT_LLM_MODEL = '<model-name>'

python -m diffledger
```

更多参数见 `.env.example`。密钥只通过环境变量读取，不要提交到仓库。
</details>

## GitHub Webhook

推荐使用 GitHub App 接入多个仓库：安装令牌按安装范围签发，服务从 PR Webhook 的 `installation.id` 获取对应令牌。服务接收 `opened`、`reopened` 和 `synchronize` 事件，并异步创建审查任务。当前 Webhook 的 Agent 审查仍要求已配置模型；本地 CLI 的规则审查不受影响。

1. 在 GitHub **Settings → Developer settings → GitHub Apps → New GitHub App** 注册 App。Webhook URL 填 `https://<公网域名>/webhooks/github`，启用 Webhook、设置随机 Secret，并订阅 **Pull request** 事件。仓库权限至少为 `Contents: Read`、`Pull requests: Read`；开启回写评论时将 `Pull requests` 提升为 `Write`。只有启用自动修复并确需创建分支/提交时，才增加 `Contents: Write`。按需要安装到指定仓库。
2. 将生成的私钥文件保存在仓库之外，配置以下环境变量。Webhook Secret 与 GitHub App 私钥、登录密钥分别管理。

```powershell
$env:EVOAGENT_GITHUB_APP_ID = '<app-id>'
$env:EVOAGENT_GITHUB_APP_SLUG = '<app-slug>'
$env:EVOAGENT_GITHUB_PRIVATE_KEY_PATH = '<absolute-path-to-private-key.pem>'
$env:EVOAGENT_GITHUB_WEBHOOK_SECRET = '<webhook-secret>'
$env:EVOAGENT_PUBLIC_BASE_URL = 'https://<公网域名>'
$env:EVOAGENT_AUTO_POST_REVIEW = 'true'
```

3. 启动服务后打开 `/github/install` 进入 GitHub 安装页。App 的 Setup URL 可以填 `https://<公网域名>/github/setup`；当前该回调仅记录 GitHub 传来的 installation ID，不验证该 ID 的所有权，因此不要把回调记录本身当作授权依据。实际 API 调用仍由 GitHub 安装令牌和仓库访问权限控制。

本地单仓库试用也可以继续使用仓库 Webhook 与 fine-grained PAT：

<details>
<summary>配置 Webhook 和 PAT</summary>

```powershell
$webhookBytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($webhookBytes)
$env:EVOAGENT_GITHUB_WEBHOOK_SECRET = [Convert]::ToBase64String($webhookBytes)
$env:EVOAGENT_GITHUB_TOKEN = '<GitHub fine-grained PAT>'
$env:EVOAGENT_AUTO_POST_REVIEW = 'true'
```

在仓库 **Settings → Webhooks → Add webhook** 中填写：

- Payload URL：`https://<公网域名>/webhooks/github`
- Content type：`application/json`
- Secret：与 `EVOAGENT_GITHUB_WEBHOOK_SECRET` 相同
- Events：只选择 **Pull requests**

PAT 按需授予最小权限：读取 Diff 使用 `Contents: Read` 和 `Pull requests: Read`；回写评论或创建修复提交时再增加对应的写权限。Webhook Secret 与登录用的 `EVOAGENT_AUTH_SECRET` 是两套不同凭据。

启用 `EVOAGENT_AUTO_POST_REVIEW` 后，GitHub Webhook 触发的审查会在发布前校验当前 PR 的 diff。可定位的发现会批量发布到对应新增行，其他发现放在同一次 GitHub Review 的摘要里。PR 关闭或版本发生变化时，报告仍可在管理台查看。

同一租户下，同一个 PR 的 base 和 head 都相同时，重复 Webhook 返回已有任务 ID。head 推进后，服务只审查上次成功 head 到当前 head 的差异。首次审查、base 变化、force-push 导致历史分叉，以及无法验证增量完整性时，服务会使用当前 PR 的全量 diff。报告的 `collaboration.review_scope` 记录审查范围和原因。

同步 PR 审查会按租户、仓库和 PR 保存发现的生命周期，并把状态写入报告的 `collaboration.finding_lifecycle`。升级后的首次同步审查会以本次发现建立该租户的基线。旧版状态缺少租户归属，原记录保留供核查。

报告和待发布记录在同一个数据库事务中提交。同一 PR 的发布任务串行执行，不同 PR 可以同时发布。可通过 `GET /v1/tasks/{id}` 查看 `publication.status`。发送超时后，`SENDING` 表示服务正在核对 GitHub 回执，期间该 PR 的后续发布会等待。若 GitHub 一直查不到回执，这条记录会保留在 `SENDING`，需要核查远端结果。
</details>

GitHub 无法访问 `127.0.0.1`，可以使用 Cloudflare Quick Tunnel 或 ngrok：

```powershell
cloudflared tunnel --url http://127.0.0.1:8080
# 或
ngrok http 8080
```

临时转发会同时暴露管理台和 API，因此必须启用认证并使用强密码。自动修复只提交到独立的 `evoagent/fix-pr-*` 分支，不直接修改 PR 源分支。

## 接入方式

最小集成只需要向 `POST /v1/reviews` 提交仓库名、PR 编号、审查模式和 unified diff；任务完成后从 `/v1/tasks/{id}/report` 获取 Markdown 报告。GitHub Webhook 会自动完成这层适配。

`/health` 可用于部署探活，认证开启后其余业务请求使用登录接口返回的 Bearer Token。请求大小、任务步数和超时等边界可以在 `.env.example` 中调整。

## Skills

`skills/` 下的每个目录都是一个可加载的审查协议，包含 `SKILL.md` 和可选的文本资源。Lead 根据任务选择 Skill，Worker 只获得对应的规则和允许使用的工具；这样安全、可靠性等领域规则可以独立演进，而不必把所有内容塞进全局 prompt。

一个 Skill 的最小结构如下：

```text
skills/<skill-name>/
└── SKILL.md
```

`SKILL.md` 的 frontmatter 提供名称、描述和允许使用的工具；正文则定义 Worker 的调查步骤、证据标准和输出约束。

Skill 可以附带文本资源，运行时只把已选中的资源注册给对应 Worker。新增 Skill 时复制一个目录并补充 `SKILL.md` 即可。

## 项目结构

```text
diffledger/        服务启动入口、公开 Python API 与评测工具
evoagent/          核心服务、Runtime、审查器和存储
skills/            Agent Skill 协议与资源
web/               管理台前端
evaluation_data/   离线评测 fixture
scripts/           服务启动、评测和 fixture 工具
tests/             单元测试与集成测试
```

## 开发

```powershell
python -m unittest discover -s tests -v
python -m compileall -q diffledger evoagent scripts tests
```

在仓库根目录运行 `python -m scripts.benchmark_review_hotspots`，可测量文件分组、Python 上下文构建、ASCII token 估算、证据校验、SQLite 任务历史读取和评测发现匹配的耗时中位数。脚本同时输出结果指纹，便于比较不同版本的输出。数据库基准用临时库生成合成历史，耗时统计从读取开始。模型和网络延迟需要独立测量。

提交前请确认 `.env`、数据库文件、缓存和本地密钥没有进入 Git；可参考 `.gitignore` 和 `.env.example`。
