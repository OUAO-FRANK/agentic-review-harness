# DiffLedger

[![CI](https://github.com/OUAO-FRANK/agentic-review-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/OUAO-FRANK/agentic-review-harness/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)

**面向 GitHub PR 的代码审查 Agent。** 从一行改动追到受影响的调用方，给出变更前后的行为差异，标明哪些结论还有待核实。支持本地 CLI、HTTP 服务和 GitHub 自动评论。

[快速开始](#快速开始) · [审查自己的代码](#审查自己的代码) · [自动审查 GitHub PR](#自动审查-github-pr) · [运行手册](docs/operations.md) · [验证记录](docs/validation/README.md)

## 一行改动会让哪个测试失败？

假设定价函数改了一个运算符，开票逻辑和测试都没有改动。

```diff
 def price(n):
-    return n + 1
+    return n - 1
```

| 证据位置 | 变更前 | 变更后 |
| --- | --- | --- |
| `shop/pricing.py:2` 计算单价 `price(3)` | 4 | 2 |
| `shop/invoice.py:3` 接收单价并在下一行乘以 2 | 8 | 4 |
| `shop/test_invoice.py:4` 检查 `actual == 8` | 通过 | 失败 |

只看 diff，两个算式都合法。未改动的调用方给出了输入，原有断言给出了预期值。DiffLedger 在相同输入上静态推导两个版本的结果，并把这条调用链保存在报告里。

## 快速开始

需要 Git 和 Python 3.11 或更高版本。下面的例子无需 GitHub 账号、模型密钥或数据库服务。

```sh
git clone https://github.com/OUAO-FRANK/agentic-review-harness.git
cd agentic-review-harness
python -m venv .venv
```

在 macOS / Linux 上运行 `source .venv/bin/activate`，在 Windows PowerShell 中运行 `.\.venv\Scripts\Activate.ps1`。然后执行

```sh
python -m pip install -e .
python -m examples.review_flow
```

[示例](examples/review_flow.py) 在内存中构造上面的三个文件和两个版本，调用仓库实际使用的静态分析器。预期输出如下。

```text
shop/test_invoice.py:3 -> shop/invoice.py:3 -> shop/pricing.py:2
assertion at shop/test_invoice.py:4
expected=8 before=8 after=4
confirmed assertion-no-longer-holds
```

## 审查自己的代码

在要检查的 Git 仓库中运行。默认命令读取统一差异，在临时 SQLite 库中执行本地规则检查。

```sh
git diff | diffledger review
git diff --cached | diffledger review --format json
git diff HEAD~1 HEAD | diffledger plan --base-sha "$(git rev-parse HEAD~1)" --head-sha "$(git rev-parse HEAD)" --max-files 4 --max-tokens 2048
```

只有 diff 时无法看到未改动的调用方。要复现上面的跨文件分析，请按[固定提交的源码审查](docs/operations.md#用确定的源码重现一次审查)绑定只读 Git 仓库，并传入与补丁一致的 base 和 head SHA。加 `--detailed --format json` 可查看完整报告。

| 想确认什么 | 报告字段 |
| --- | --- |
| 哪次提交、哪些文件被检查过 | `execution.revision`、`execution.coverage.files` |
| 哪条调用链支持结论，哪些路径被条件挡住 | `execution.behavior.decisions`（有源码快照时） |
| 哪些候选缺证据或存在分歧 | `execution.candidates`、`execution.coverage.reasons` |
| 使用了多少次推理和多少令牌 | `execution.llm_calls`、`execution.total_tokens` |

**先看覆盖范围，再看问题数量。** 当 `execution.coverage.status` 是 `partial` 时，零条发现仍可能伴随未审文件、输入截断或待复核的线索。

## 审查流程

```mermaid
flowchart LR
    A[PR 或本地差异] --> B[版本与路径策略]
    B --> C[分组初审]
    B --> D[只读源码快照]
    D --> E[调用链与行为对照]
    C --> F[证据核验]
    E --> F
    F --> G[确认的发现]
    F --> H[待人工复核]
    G --> I[报告与可选评论]
    H --> I
```

| 模式 | 适合的场景 | 证据如何使用 |
| --- | --- | --- |
| `local` | 离线检查、CI 基线 | 规则扫描新增行。有固定版本源码时可补做行为对照 |
| `agentic` + `classic` | 按模块分组审查 | Lead 分配任务，Worker 初审和返工，Critic 查找反证。保留初审候选和分组检查点 |
| `agentic` + `evidence` | 直接提出候选并核实调用方 | 缺少字段时最多批量追问一次，独立行为证据决定能否确认 |

Python 分析能追踪静态导入、别名、赋值、选中的分支、跨文件返回值、部分整数运算和相等断言。JavaScript / TypeScript 支持部分具名同步导出与断言。遇到动态分派、无法求值的分支、歧义导入或预算耗尽时，证据可能不完整。静态行为对照不会导入或执行 PR 中的程序。

## 自动审查 GitHub PR

**只需要本地规则检查**时，可在 CI 中使用[仓库 Action](action.yml)。它读取已有的 diff 文件，执行 `fast` 模式，输出 `report-path`，无需模型。使用 checkout 的作业可将代码权限限制为 `contents: read`。

**希望自动评论**时，使用仓库内置的 [Review request](.github/workflows/flash-request.yml) 和 [Flash review](.github/workflows/flash-review.yml)。

1. 在 GitHub 的 Settings → Environments 创建 `diffledger-flash`，仅允许 `main` 使用。在这个环境中分别设置 `DIFFLEDGER_REVIEW_API_KEY`、`DIFFLEDGER_REVIEW_BASE_URL` 和 `DIFFLEDGER_REVIEW_MODEL` 三项机密，填写 API 密钥、HTTPS 接口根地址（不含 `/chat/completions`）和 DeepSeek V4 Flash 部署 ID。
2. 从同一仓库的分支向 `main` 发起非草稿 PR。工作流只处理拥有者、成员或协作者的合格 PR，跳过外部 fork 和机器人。带凭据的任务只检出 `main`。
3. 在 Conversation 查看摘要，在 Files changed 查看新增行评论。删除行的行为变化会标明原版本位置。重复事件按 head SHA 核对回执，写入前会再次核对 PR 版本。

模型审查会把符合条件的 diff 发送给配置的 DeepSeek V4 Flash 服务，可能产生 API 费用。每轮上限为 96 KiB diff、14 次调用和 96,000 个令牌。Python 源码补查在运行器内完成，额外读取的调用方源码不会随 diff 发送给模型。只删除保护条件时，可以直接使用静态证据。敏感路径和凭据模式检查不能覆盖所有情况，请勿提交密钥。

如果评论提示 **Flash 未完成**，本次只提供静态检查结果。服务恢复后可重跑同一提交的审查，模型报告会更新原评论。详见[自动审查故障恢复](docs/operations.md#github-自动审查的故障恢复)。

这套工作流独立于自建服务，不会自动批准或合并 PR。如需自建队列、增量审查和持久化回执，请使用下方的服务端接入方式，避免重复开启两套回写。

## GitHub Webhook

多仓库部署推荐使用 GitHub App。订阅 Pull request 事件，授予 `Contents: Read` 和 `Pull requests: Read`，按需另开评论和检查写入权限。Webhook 地址为 `https://<host>/webhooks/github`。

- 在服务端配置 `EVOAGENT_GITHUB_APP_ID`、`EVOAGENT_GITHUB_APP_SLUG`、`EVOAGENT_GITHUB_PRIVATE_KEY_PATH`、`EVOAGENT_GITHUB_WEBHOOK_SECRET` 和 `EVOAGENT_PUBLIC_BASE_URL`。用 `diffledger doctor --github` 检查本机配置。
- 从 `/github/install` 安装，回调地址为 `/github/setup`。完成[团队和仓库绑定](docs/operations.md#团队接入)后再接收事件。单仓库也支持 fine-grained PAT。
- 同一版本可以复用结果。有效基线上的新提交走增量审查，基线变化、历史分叉或增量不完整时回退全量。默认关闭自动回写。

## 接入方式

在独立开发环境中运行 `diffledger doctor` 和 `python -m diffledger`，打开[本地工作台](http://127.0.0.1:8080/)。默认本地开发模式未启用登录，请保持回环监听。服务配置使用 `EVOAGENT_*` 环境变量，兼容旧命令 `agentic-review`。

| 下一步 | 文档 |
| --- | --- |
| 提交 HTTP 审查、查看报告、使用规划器 | [命令与示例](docs/usage.md) |
| 设置模型、路径权限、只读镜像和 SARIF | [仓库与策略](docs/operations.md#仓库与策略) |
| 引入 PostgreSQL、Redis 和独立 Worker | [运行角色与监测](docs/operations.md#运行角色与监测) |
| 审批、发布、重试和恢复 | [发布与回复](docs/operations.md#发布与回复) · [备份与恢复](docs/operations.md#备份与恢复) |
| 扩展审查规则和 Agent Skills | [Skills](docs/usage.md#skills) · [内置技能](skills/) |

## 开发与验证

```sh
python -m unittest discover -s tests -v
python -m compileall -q diffledger evoagent scripts tests
```

[调用链回归](tests/test_call_flow.py)验证了返回值如何到达断言，[复核测试](tests/test_candidate_policy.py)覆盖了空返工、投票冲突和无关工具证据。历史规则基线使用合成 fixture，不代表真实生产 PR 的召回率或误报水平。详见[验证方法与历史结果](docs/validation/README.md)。
