# 使用示例

从[快速开始](../README.md#快速开始)安装项目后，可在仓库根目录运行下面的示例。以下终端命令使用 PowerShell。

## 提交本地审查

在已激活的虚拟环境中启动服务。

```powershell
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

本地开发默认关闭登录并授予本地管理员能力。保持监听于回环地址。团队使用前按[接入说明](operations.md#团队接入)开启认证并限制仓库，先保持回写关闭。

## 命令行与 GitHub Action

```powershell
git diff | diffledger review
diffledger review change.diff --format json
$base = git rev-parse HEAD~1
$head = git rev-parse HEAD
git diff $base $head | diffledger review --detailed --format json --base-sha $base --head-sha $head
```

`diffledger review` 在临时库中使用本地引擎。默认 JSON 保留 `schema_version: 1`、`status`、`reviewer`、`summary`、`files`、`findings`。失败时返回非零退出码和结构化错误。`--detailed` 输出完整报告，支持纯删除、策略和 SARIF。需要仓库上下文时，按[手册](operations.md#仓库与策略)传入绑定到两个提交的只读 Git 仓库。旧命令 `agentic-review` 继续可用。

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

分组按每条新增行 32 Token 估算，单文件超限时标记为 `oversized-file`。可以从 PR head 对应的源码目录为每组构建上下文。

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

`docker compose up --build` 启动 PostgreSQL、Redis 和 Web 服务。先在运行环境中提供 `AGENTIC_REVIEW_POSTGRES_PASSWORD`、`EVOAGENT_AUTH_SECRET`、`EVOAGENT_BOOTSTRAP_ADMIN_USERNAME` 和 `EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD`，按 [Compose 配置](../docker-compose.yml) 核对其余变量。Web 端口默认只映射到 `127.0.0.1:8080`。

升级前按[备份与恢复](operations.md#备份与恢复)演练。分离 API、审查和发布进程时需要共享数据库、Redis、策略和源码对象。镜像中的原生 Git 和 PostgreSQL 客户端工具需要另行准备。

## 模型配置

配置继续兼容 `EVOAGENT_*` 环境变量。默认无模型配置时采用 `local`。在模型端点、模型名和凭据由运行环境提供后，可将 `EVOAGENT_REVIEW_ENGINE` 设为 `agentic`，用 `EVOAGENT_REVIEW_PROFILE` 选择 `classic` 或 `evidence`。选择模型路径但配置不全时，`diffledger doctor` 和服务启动都会报错。

自定义 OpenAI 兼容端点需要 `EVOAGENT_LLM_PROVIDER=custom`、`EVOAGENT_LLM_BASE_URL`、`EVOAGENT_LLM_MODEL` 和 `EVOAGENT_LLM_API_KEY`。地址填基础路径，如 `https://example.org/v1`。先核对允许发送的源码范围和计费策略，参见[运行手册](operations.md#仓库与策略)。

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

[真实 PR 评测与发布压测](validation/README.md) 包含 12 个公开 PR 的逐项评分、模型 token 用量、Redis 与 PostgreSQL 并发实测、进程中断恢复以及从入队到本机收到评论的 P95。可按同一口径在新机器复跑。

## 性能检查

在仓库根目录运行 `python -m scripts.benchmark_review_hotspots`，可测量文件分组、Python 上下文构建、ASCII token 估算、证据校验、SQLite 任务历史读取和评测发现匹配的耗时中位数。脚本同时输出结果指纹，便于比较不同版本的输出。数据库基准用临时库生成合成历史，耗时统计从读取开始。模型和网络延迟需要独立测量。

提交前请确认 `.env`、数据库文件、缓存和本地密钥没有进入 Git。可参考 `.gitignore` 和 `.env.example`。
