# DiffLedger

DiffLedger 用同一套服务审查本地 diff、API 请求和 GitHub Pull Request。报告会列出审查了哪些文件、哪些内容没能检查、每条发现引用了什么证据。无需模型或 GitHub 账号就能在本机走完提交、查看报告和反馈的流程。

[运行与恢复手册](docs/operations.md) · [组件来源与交付范围](docs/provenance.md) · [历史验证记录](docs/validation/README.md)

项目基于一份已有代码快照继续开发。该快照的上游仓库、版本和许可证尚待核实。仓库保留了当时的[导入记录](https://github.com/OUAO-FRANK/agentic-review-harness/commit/165c031)。

## 快速开始

在 Python 3.11 环境和仓库根目录执行以下 PowerShell 命令。若已设置模型或远程数据库环境变量，请使用隔离的开发环境。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
diffledger doctor
$env:EVOAGENT_REVIEW_ENGINE = 'local'
python -m diffledger
```

打开 [工作台](http://127.0.0.1:8080/)，或在第二个终端提交一次本地审查。

```powershell
$url = "http://127.0.0.1:8080"
Invoke-RestMethod "$url/ready"
$inputData = @{
  repository = "demo/app"
  pull_request = 7
  diff = "--- a/app.py`n+++ b/app.py`n@@ -1 +1 @@`n-count = 1`n+count = 2`n"
}
$task = Invoke-RestMethod "$url/v1/reviews" -Method Post -ContentType "application/json" -Body ($inputData | ConvertTo-Json)
$task.report.execution.coverage
Invoke-RestMethod "$url/v1/tasks/$($task.task_id)/report"
```

默认单进程、SQLite、同步模式返回 `201` 和完整报告。请求 `?async=true`、启用队列配额或独立 API 角色时返回 `202`，用 `GET /v1/tasks/{id}` 查询状态。运行完成和覆盖完整需要分开看。没有发现问题时也应检查 `execution.coverage` 的 `status`、`unreviewed`、`excluded` 和 `reasons`。

本地开发默认关闭登录并授予本地管理员能力。保持监听于回环地址。团队使用前按[接入说明](docs/operations.md#团队接入)开启认证并限制仓库，先保持回写关闭。

## 一次审查如何运行

```text
CLI / REST / GitHub Webhook
          ↓
    ReviewService → 任务与投递记录 → SQLite / PostgreSQL
          ↓                 ↓
    同步执行          本地队列或 Redis Streams → Worker
          └─────────────────┘
                    ↓
          版本和策略 → 只读快照 → 选择审查器 → 行为证据与 SARIF
                    ↓
          报告、覆盖、检查点、人工复核、待发布记录
                    ↓
          工作台 / JSON / Markdown / 可选 GitHub Review 和 Check
```

| 审查路径 | 适用场景 | 运行边界 |
| --- | --- | --- |
| `local` | 命令行、离线服务和基础检查 | 规则检查新增行。绑定 Git 快照后可验证部分跨文件行为。无模型请求 |
| `agentic` + `classic` | 分组审查 | Lead 规划，Worker 使用允许的 Skill 和上下文，Critic 复核。保留分组进度与失败原因 |
| `agentic` + `evidence` | 先直接发现问题，再补查证据 | 首轮候选保留。缺少结构化字段时最多批量补问一轮。独立证据不足的候选进入人工复核 |

Python 的静态分析支持部分跨函数返回链、分支和可重放的具体输入。JavaScript 和 TypeScript 可以对照具名导出的同步函数与另一文件中未变的单条断言，验证安全整数范围内的加、减、乘。支持 `node:assert/strict` 的 `equal` 和显式导入的 Vitest `expect(...).toBe(...)`。仅类型导入、异步返回和不唯一的模块路径不能作为确认依据。对照旧、新版本的结果时不执行 PR 中的源码或脚本。动态分派、解析歧义和预算不足会限制可验证范围。上下文提取支持的语言多于行为验证支持的语言。

## 自动审查 GitHub PR

从本仓库的分支向 `main` 发起非草稿 PR，或把草稿转为可审查状态。更新分支或重新打开 PR 也会触发审查。无密钥的 [DiffLedger review request](.github/workflows/flash-request.yml) 完成后，由 `main` 上的 [DiffLedger Flash review](.github/workflows/flash-review.yml) 核对 GitHub 记录的 PR 编号与提交，再从 API 读取差异。两个任务之间不传递代码或构建产物。在 PR 的 Conversation 中查看机器人提交的 Review，在 Files changed 中查看能定位到新增行的已确认问题。该流程不会批准、阻止或合并 PR。

工作流只接受本仓库的拥有者、成员和协作者提交的同仓库 PR，跳过机器人和外部 fork。它用临时的 `GITHUB_TOKEN` 读取变更和提交评论，只运行 `main` 上的审查代码。受理的 PR diff 会发送给 DeepSeek 并产生 API 费用。审查由 GitHub 托管运行器独立执行，不依赖本机隧道，结果不会同步到自建控制台。

### 配置和排查

1. 在 GitHub 的 Settings → Environments 新建 `diffledger-flash`，只允许名为 `main` 的分支使用。在该环境下添加机密 `DIFFLEDGER_FLASH_KEY`，值为 DeepSeek 官方 API 凭据。不要放入仓库文件。工作流使用 `deepseek-v4-flash` 调用名，实际服务版本见 [DeepSeek 模型说明](https://api-docs.deepseek.com/)。
2. 每个 PR 同时最多运行一轮。机器人按 PR 和 head SHA 识别已有回执。新提交会重新检查完整 PR 差异，发布前再次核对 base 和 head。审查范围仅含变更，长内容可能压缩。待人工复核的线索不计入已确认问题。单轮上限为 96 KiB diff、14 次模型调用和 96,000 令牌预算。
3. 在 Actions 中查看运行状态。如果变更不完整、命中受限路径或疑似密钥、没有可审查新增行、没有成功的 Flash 初审，流程会停止，不发布通过结论。路径和凭据检查无法识别所有敏感信息，请在推送前自行检查。如果 POST 的结果不确定，先检查 PR 上是否已有对应提交的机器人 Review，再按需重新运行。相同提交已有回执时跳过推理和评论。

暂停自动评论可在 Actions 页面停用该工作流。已有的本地扫描 Action 和下面的 GitHub App 服务可独立运行，请避免在同一仓库开启两套自动回写。

## 命令行与 GitHub Action

```powershell
git diff | diffledger review
diffledger review change.diff --format json
$base = git rev-parse HEAD~1
$head = git rev-parse HEAD
git diff $base $head | diffledger review --detailed --format json --base-sha $base --head-sha $head
```

`diffledger review` 在临时库中使用本地引擎。默认 JSON 保留 `schema_version: 1`、`status`、`reviewer`、`summary`、`files`、`findings`。失败时返回非零退出码和结构化错误。`--detailed` 输出完整报告，支持纯删除、策略和 SARIF。需要仓库上下文时，按[手册](docs/operations.md#仓库与策略)传入绑定到两个提交的只读 Git 仓库。旧命令 `agentic-review` 继续可用。

GitHub Action 读取已有 diff，执行 `fast` 模式，上传报告并返回 `report-path`。输入为 `diff-path`、`mode`、`output-path`、`python-version`，`deep` 模式会明确报错。Action 不接收访问令牌。使用 `actions/checkout` 的工作流可声明以下权限。

```yaml
permissions:
  contents: read
```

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

每条上下文记录路径、行范围、原文、选择理由、提取方法、估算 Token 和 SHA-256。构建器优先保留变更所在的符号，再补充 import。Python 按静态名称引用优先选取 import。JavaScript 和 TypeScript（含 JSX/TSX）提取静态 import，Go 提取 import 声明。构建器按内容哈希去重，并以分组和调用方指定的较低预算为上限。语法解析失败、扩展名未知或完整符号超预算时，构建器尝试保留预算内的完整变更行。

## 分组与快照

向 `POST /v1/reviews` 成对提交实际 diff 对应的 40 位 `base_sha` 和 `head_sha`。通过服务端策略绑定仓库。请求中的 `repository_root` 只能与该绑定一致。未绑定时，CLI 和普通 API 只使用输入中的 diff，报告的 `execution.snapshot.mode` 为 `diff`。

`classic` 路径按组记录进度，任务重试时可以复用版本和策略相符的检查点。`execution.coverage.files` 提供逐文件状态。纯删除、二进制文件、元数据变更、证据不足和输入截断都有独立的处理结果。在不支持行为验证的场景中，报告会保留待核理由。

## Docker Compose

`docker compose up --build` 启动 PostgreSQL、Redis 和 Web 服务。先在运行环境中提供 `AGENTIC_REVIEW_POSTGRES_PASSWORD`、`EVOAGENT_AUTH_SECRET`、`EVOAGENT_BOOTSTRAP_ADMIN_USERNAME` 和 `EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD`，按 [Compose 配置](docker-compose.yml) 核对其余变量。Web 端口默认只映射到 `127.0.0.1:8080`。

升级前按[备份与恢复](docs/operations.md#备份与恢复)演练。分离 API、审查和发布进程时需要共享数据库、Redis、策略和源码对象。镜像中的原生 Git 和 PostgreSQL 客户端工具需要另行准备。

## 模型配置

配置继续兼容 `EVOAGENT_*` 环境变量。默认无模型配置时采用 `local`。在模型端点、模型名和凭据由运行环境提供后，可将 `EVOAGENT_REVIEW_ENGINE` 设为 `agentic`，用 `EVOAGENT_REVIEW_PROFILE` 选择 `classic` 或 `evidence`。选择模型路径但配置不全时，`diffledger doctor` 和服务启动都会报错。

自定义 OpenAI 兼容端点需要 `EVOAGENT_LLM_PROVIDER=custom`、`EVOAGENT_LLM_BASE_URL`、`EVOAGENT_LLM_MODEL` 和 `EVOAGENT_LLM_API_KEY`。地址填基础路径，如 `https://example.org/v1`。先核对允许发送的源码范围和计费策略，参见[运行手册](docs/operations.md#仓库与策略)。

## GitHub Webhook

多仓库推荐使用 GitHub App。可先用本地规则审查，关闭自动回写，在工作台核对版本和覆盖情况。

1. 注册 App，将 Webhook URL 设为 `https://<host>/webhooks/github`，使用 JSON 负载。设置单独的 Webhook Secret，订阅 Pull request 事件。仅拉取 diff 和源码时使用 `Contents: Read`、`Pull requests: Read`。按需添加 [Review 写入权限](https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request) 和 [Checks 写入权限](https://docs.github.com/en/rest/checks/runs#create-a-check-run)。
2. 在服务端提供 `EVOAGENT_GITHUB_APP_ID`、`EVOAGENT_GITHUB_APP_SLUG`、`EVOAGENT_GITHUB_PRIVATE_KEY_PATH`、`EVOAGENT_GITHUB_WEBHOOK_SECRET` 和对外的 `EVOAGENT_PUBLIC_BASE_URL`。私钥保存在仓库外。`diffledger doctor --github` 只检查本地配置。
3. 通过 `/github/install` 安装到选定仓库。可将 App Setup URL 设为 `https://<host>/github/setup`。回调仅跳回控制台。操作人员需独立核实账户和安装 ID，再用[本机管理命令](docs/operations.md#团队接入)显式绑定。服务拒绝未绑定的安装事件。
4. 单仓库也可使用仓库 Webhook 和 fine-grained PAT，将访问令牌通过 `EVOAGENT_GITHUB_TOKEN` 提供。不含安装信息的事件使用默认租户。先限制仓库范围。

`opened`、`reopened` 和 `synchronize` 事件创建异步任务。同版本触发可复用任务。head 前进且基线有效时，服务审查增量。首次审查、base 变化、历史分叉或无法确认增量完整时回到全量。详见 `collaboration.review_scope`。

`EVOAGENT_AUTO_POST_REVIEW` 默认关闭。开启后仍须满足仓库策略、当前 PR 版本和发布条件。发送超时后先核对回执。Check、指令回复和补丁审批的条件见[操作手册](docs/operations.md#发布与回复)。

## 接入方式

`GET /health` 用于进程探活，`GET /ready` 检查依赖。认证开启后，业务 API 使用 `POST /v1/auth/login` 返回的 Bearer 令牌。任务、报告、人工复核、反馈、取消、灰度和恢复的请求示例见[运行手册](docs/operations.md)。

## Skills

`skills/` 下的每个目录都是一个可加载的审查协议，包含 `SKILL.md` 和可选的文本资源。在分组模式中，Lead 根据任务选择 Skill，Worker 只获得对应规则和允许使用的工具。

下面是最小目录结构。

```text
skills/<skill-name>/
└── SKILL.md
```

`SKILL.md` 的 frontmatter 提供名称、描述和允许使用的工具。正文则定义 Worker 的调查步骤、证据标准和输出约束。

Skill 可以附带文本资源，运行时只把已选中的资源注册给对应 Worker。新增 Skill 时复制一个目录并补充 `SKILL.md` 即可。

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

报告包含输入和实现指纹、逐 PR 评分、延迟与成本字段，以及 precision、recall 和 F1 的 PR 级 95% bootstrap 区间。此命令运行本地规则基线，只记录该次运行的成本。可用 `--offline-fixture` 对项目自带数据验证报告与重放流程。

`--verify-results` 在相同的代码、数据和配置下核对逐 PR 评分、汇总指标和置信区间，允许实测耗时浮动。核对失败时，命令退出并保留现有输出。`--verify-manifest` 可单独核对运行清单。

[真实 PR 评测与发布压测](docs/validation/README.md) 包含 12 个公开 PR 的逐项评分、模型 token 用量、Redis 与 PostgreSQL 并发实测、进程中断恢复以及从入队到本机收到评论的 P95。可按同一口径在新机器复跑。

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

提交前请确认 `.env`、数据库文件、缓存和本地密钥没有进入 Git。可参考 `.gitignore` 和 `.env.example`。
