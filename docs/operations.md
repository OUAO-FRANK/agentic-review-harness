# DiffLedger 运行与恢复手册

新环境先按 [README](../README.md#快速开始) 跑通一次本地审查。以下命令示例使用 PowerShell，路径、仓库和编号需要换成本机实际值。管理命令要求本机拥有数据库访问权限。不要在 PR 的构建步骤或不受信任的工作目录中运行管理命令。

## 团队接入

1. 选择存储。`EVOAGENT_DB_PATH` 指向 SQLite 文件，默认 `evoagent.db`。非空的 `EVOAGENT_DATABASE_URL` 优先，指向 PostgreSQL。多实例应配置同一数据库和 schema。`evoagent.admin` 与 `evoagent.maintenance` 只读取进程环境，先核对工作目录和目标库。
2. 新库运行 `python -m evoagent.maintenance migrate`，再运行 `python -m evoagent.maintenance status` 核对后端、schema 和任务数。已有库先按[备份与恢复](#备份与恢复)留存可恢复副本。
3. 通过运行环境提供 `EVOAGENT_AUTH_REQUIRED=true` 和至少 32 字节的随机 `EVOAGENT_AUTH_SECRET`。所有角色共享同一份会话配置。仅首次启动时可成对提供 `EVOAGENT_BOOTSTRAP_ADMIN_USERNAME` 和 `EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD`。后续启动不会重设已有用户的口令或角色。
4. 运行以下命令创建成员、限制目标仓库、绑定已经在 GitHub 管理界面核实的安装。没有使用 GitHub App 时省略最后一条。

```powershell
python -m evoagent.admin member --tenant team --username alice --role admin
python -m evoagent.admin member --tenant team --username robin --role developer
python -m evoagent.admin grant-repository --tenant team --repository org/app
python -m evoagent.admin bind-installation --tenant team --id 123456 --account org
```

新账号通过终端两次输入口令，最少 10 个字符。已有账号使用 `--existing` 在指定团队授予或修改角色，不需要重新输入口令。角色改变后旧会话需重新登录。多租户成员登录时指定 `tenant_id`。这些操作写入 `GET /api/audit`，不会变更 GitHub 仓库权限。

| 角色 | 能力 |
| --- | --- |
| `developer` | 查看报告、提交和取消审查、接收待核项、提交反馈 |
| `maintainer` | 开发者能力，加上符合策略的修复预览与验证 |
| `auditor` | 查看报告、审计、灰度对照记录和获准导出的元数据 |
| `admin` | 上述能力以及标签审批、重试管理、灰度配置与留存操作 |

仓库授权区分租户，仓库名忽略大小写。兼容已有单租户安装，未设置任何仓库授权时允许普通审查。第一条授权建立该租户的允许列表，之后先逐一登记所需仓库。默认没有修复权限。重复运行同一授权命令时，省略 `--allow-repair` 会关闭该仓库的修复权限。

`/github/setup` 只做浏览器跳转。已确认的绑定重复执行不会改变所属团队，冲突会失败。升级旧实例时应先核对 `installations` 表中历史回调保存的账户和租户。安装归属未核实前，不启用对该安装的事件接收。

## 仓库与策略

管理员在 PR 可写范围外放置 UTF-8 JSON 文件，将绝对路径传给 `EVOAGENT_REVIEW_POLICY`。下面的示例绑定 `team` 的 `org/app`。先将 `checkout` 换成操作系统认可的绝对路径，Windows 可用 `D:/mirrors/app.git`。未准备镜像时可省略该键。

```json
{
  "defaults": {
    "exclude": ["vendor/**", "generated/**"],
    "local_only": ["internal/**"],
    "allow_inline": false,
    "tenant_concurrency": 4,
    "reviews_per_minute": 30,
    "max_calls": 8,
    "max_tokens": 64000,
    "max_queries": 64
  },
  "tenants": {
    "team": {
      "rules": {"repository_concurrency": 2, "repository_reviews_per_minute": 10},
      "repositories": {
        "org/app": {
          "checkout": "/srv/mirrors/app.git",
          "rules": {"allow_export": true, "retention_days": 30},
          "paths": [
            {"match": "src/**", "skills": ["correctness-review"]},
            {"match": "private/**", "scope": "local"},
            {"match": "dist/**", "scope": "exclude"}
          ]
        }
      }
    }
  }
}
```

- **优先级**　依次合并全局默认、租户、仓库。`exclude` 和 `local_only` 累加，模型和端点允许列表求交集，上限取小值，权限开关均须允许。仓库键必须小写。`paths` 按顺序匹配，路径使用 `/` 和区分大小写的 `fnmatchcase`，最后匹配的 Skill 列表生效。目录只能进一步限制范围。报告中的 `execution.policy` 记录策略摘要和路径选择。
- **源码范围**　含本地限定或排除路径的变更会切换到本地处理，排除路径的补丁从审查输入移除，同时禁止该次审查回写。重命名核对新旧两侧。原始输入仍保存在受控数据库中。策略仅在加载时读取，变更后应协调重启各个角色并核对版本。
- **外部请求**　`models` 用于约束模型标识，`model_endpoints` 用于约束基础 URL。使用模型前先核对这两项。`max_cost_usd`、`tenant_cost_per_day` 和 `repository_cost_per_day` 分别限制任务及 UTC 自然日的团队和仓库费用。配置 `EVOAGENT_LLM_INPUT_COST_PER_MILLION` 和 `EVOAGENT_LLM_OUTPUT_COST_PER_MILLION` 的美元单价。有费用上限且无法定价时暂停新请求。账本区分预留、估算和供应方报告，缺失用量不等于零。
- **容量**　租户与仓库可分别设置并发和每分钟速率。`EVOAGENT_TENANT_CONCURRENCY`、`EVOAGENT_REPOSITORY_CONCURRENCY`、`EVOAGENT_TENANT_REVIEWS_PER_MINUTE` 提供服务级限制。配置容量后，HTTP 创建任务走异步队列，观察实际响应码。

### 用确定的源码重现一次审查

运行节点需能调用 Git，且本地只读镜像已经包含两个提交及其对象。服务只读 Git 对象，不会执行工作区里的变更。下例在该仓库中运行，`$policy` 指向绑定了同一 Git 历史的策略。

```powershell
$policy = $env:EVOAGENT_REVIEW_POLICY
$base = git rev-parse HEAD~1
$head = git rev-parse HEAD
git diff --no-ext-diff --no-textconv $base $head | diffledger review --detailed --format json --policy $policy --tenant team --repository org/app --base-sha $base --head-sha $head
```

打开 `execution.revision`、`execution.snapshot`、`execution.coverage` 和 `execution.behavior` 核对版本、缺失原因、逐文件状态和行为证据。完整 PR 使用 merge base，增量审查使用上一个可复用的 head 作为起点。没有可用镜像时，Diff 模式只处理提交的差异。

Git 快照每一侧最多读取 1,000 个普通文件、合计 8 MiB、每文件 256 KiB。未绑定镜像的 Webhook 可以显式启用 `EVOAGENT_GITHUB_CONTEXT=true`，按固定 SHA 从 GitHub 补充变更文件。两侧各最多 32 次文件请求，失败也占用名额，两侧共享 30 秒的取证时间预算。核对补丁后，Python 变更可在同一预算内补查最多 8 个候选路径，优先检查同目录入口、测试、静态导入目标和已读文件中的一层转发。只有对两个版本都可核实的未改动调用方才能用于确认回归。仅有变更文件时标记 `changed-files-only`，读到关联文件时标记 `bounded-source-search`。两者都不能证明已覆盖整个仓库。

### 合并已有 CI 诊断

在上面的命令中追加 `--sarif results.sarif`，或向 `POST /v1/reviews` 提交 `sarif` 对象。只接收 SARIF 2.1.0。每个 run 的 `versionControlProvenance` 必须有且只有一项，`revisionId` 与此次 head 相同。诊断需要工具名、规则、消息、相对文件路径及起始行，位置必须是本次新增行。最多导入 1,000 条诊断。

同位置、同规范化规则的诊断会并入发现并保留证据来源。来自 CI 的信息由调用者提供，部署方仍需确保产物来自可信流水线。

## 请求与人工复核

认证开启后，向 `POST /v1/auth/login` 提交 `username`、`password` 和所需的 `tenant_id`，后续请求携带 `Authorization: Bearer <access_token>`。业务 POST 使用 JSON，需要请求体。无其他参数时传 `{}`。不要在聊天、终端历史或日志里粘贴真实凭据。

| 目标 | 请求与结果 |
| --- | --- |
| 提交 | `POST /v1/reviews` 至少需要非空的 `repository` 和 unified `diff`。可传正整数 `pull_request`、成对的 `base_sha` 与 `head_sha`、`sarif`。强制排队用 `?async=true` |
| 查看 | `GET /v1/tasks/{id}` 返回状态、报告、允许的操作、`check_preview` 和可用发布信息。`GET /v1/tasks/{id}/report` 返回 Markdown。`GET /api/tasks?limit=50` 列出近期任务 |
| 取消或恢复 | `POST /v1/tasks/{id}/cancel` 可取消未完成任务，失去执行权的处理器不能提交结果。`POST /v1/tasks/{id}/resume` 可重试有输入的失败任务。已取消、过期的任务应重新提交 |
| 人工待核 | `GET /v1/cases?active=true` 获取待处理项。向 `POST /v1/cases/{id}/actions` 提交下例内容，使用该记录返回的版本标识 |
| 反馈 | `POST /v1/tasks/{id}/feedback` 接收 `category`、`finding_id`、`note` 和可选的 `event_key`。`false_positive`、`accepted`、`bad_fix`、`fixed` 关联原发现。`missed_issue` 需说明漏检内容 |
| 审核标签 | `GET /v1/labels?pending=true` 查看未审反馈。向 `POST /v1/labels/{id}/decision` 提交布尔字段 `approve` 和说明 `reason`。同一租户、仓库和 PR 的归组固定，区分开发、对照和留出样本 |

```json
{
  "action": "claim",
  "head_sha": "<case.head_sha>",
  "event_key": "<unique-action-id>"
}
```

认领后使用 `accept`、`reject` 或 `defer`，附上 `reason`。每个新动作使用新标识，网络重试复用相同标识和内容。服务会核对负责人和版本。新提交到达后，回到最新报告处理。等待人工操作期间不占用审查线程。

### 断线后重试提交

每次发起新审查时生成一个随机请求键，作为唯一的 `Idempotency-Key` 请求头发送。允许 1 到 128 个可见 ASCII 字符，不能包含空格。键按租户和当前账号隔离。请求超时、连接中断或收到 503 时，遵守 `Retry-After` 并复用同一键和原 JSON。未带键的独立提交各自创建任务。

| 返回码 | 调用方的下一步 |
| --- | --- |
| 201 | 同步审查成功，直接读取 `report` |
| 202 | 已受理，凭 `task_id` 查询进度。启用容量限制时，服务也会将同步请求排队 |
| 200 且 `replayed=true` | 原任务已结束，从 `GET /v1/tasks/{id}` 读取报告或失败信息 |
| 409 | 同一键已绑定其他输入或原任务已过期。核对输入后，为一次新审查生成新键 |

首次提交会在同一个事务内保存任务、输入、派发记录和创建审计。重试只返回原任务标识和状态，执行中的重试也会标注 `replayed=true`。JSON 对象字段顺序与 `async` 查询参数不参与区分，变更 diff 或 PR 编号需要新键。重试不会重跑已失败的任务。控制台在当前页面内保留未收到确认的请求键，刷新或退出后应先查阅近期任务。

## 发布与回复

建议先用 `GET /v1/tasks/{id}` 的 `check_preview` 确认报告。仅当状态为 `complete` 且未发现问题，预览结论才是 `success`。部分覆盖、待核、有发现等情况为 `neutral`。失败或取消的任务对应 `failure`。预览不表示 GitHub 已经收到 Check。

在隔离仓库准备好 App 权限后，可按需启用下列能力。

- **Review**　设置 `EVOAGENT_AUTO_POST_REVIEW=true`。仓库规则 `allow_comments=false` 会阻止 Review。`allow_inline=false` 仅保留摘要。发布前核对权限、策略、PR 开放状态、当前版本和可定位行。过期或重复的结果会跳过。
- **Check**　同时设置 `allow_checks=true` 并授予 [Checks 写权限](https://docs.github.com/en/rest/checks/runs)。服务为符合条件、有 head 的 GitHub 审查记录单独的 Check 投递意图。可在任务的 `updates` 中查看进度。
- **行内回复**　显式启用 `allow_comments=true`，提供 App slug，订阅 `pull_request_review_comment` 事件。仓库所有者、成员或协作者可在机器人行内评论下[直接回复](https://docs.github.com/en/rest/pulls/comments) `/diffledger explain`、`/diffledger false-positive` 或 `/diffledger recheck`。指令与原始评论、版本和事件身份绑定。

报告和回写意图在同一数据库事务中保存。写入超时后，发布器只查询远端回执，重启后继续累计查询次数。查询次数达到上限仍无法确认时，状态转为 `UNCERTAIN`。同一租户、仓库和 PR 下该提交的后续发布会跳过，新提交可以继续处理。升级前的记录从原任务恢复提交版本，版本也无法判明时保留阻断。

排查 `SENDING`、`sending` 或不确定状态时，按 PR、提交、任务和回执核实远端结果。不要直接清空记录或手工重复发送。服务和远端之间没有跨系统事务，无法绝对保证网络故障下的单次投递。

### GitHub 自动审查的故障恢复

使用仓库内置的 GitHub Actions 时，先在 PR 的 **Conversation** 核对机器人评论中的提交 SHA，再到 **Actions → DiffLedger Flash review** 查看同一轮的日志。上游的 **DiffLedger review request** 只负责触发。带凭据的任务运行受信任的 `main` 代码，因此修改审查器的 PR 仍由合并前的版本审查。

| 看到的结果 | 含义与处理 |
| --- | --- |
| `DeepSeek V4 Flash` | 至少一个初审 Agent 已完成模型审查。仍需查看文件覆盖范围和待复核项。 |
| `静态检查` 且提示 `Flash 未完成` | 模型请求失败。只展示在固定版本 Python 源码上核验的结果，未覆盖的文件需要另行检查。即使任务已成功写回评论，也不能据此判定整次审查通过。 |
| 只有静态检查且没有失败提示 | 纯删除等缺少可审新增行的补丁可以直接走静态检查。 |
| 没有评论 | 查看任务是否为 `skipped` 或 `stale`，再核对授权、变更范围和写入回执。不要手工重发写请求。 |

核对最后一步日志里的 `Flash calls=` 后的调用次数、失败次数和令牌用量，再对照评论中的数字。`coverage=partial` 表示存在覆盖或复核缺口，具体原因见评论。任务显示绿色只说明工作流正常结束，静态降级也可能成功写回。

发生认证错误时，检查 `diffledger-flash` 环境是否允许 `main`，确认 `DIFFLEDGER_REVIEW_API_KEY`、`DIFFLEDGER_REVIEW_BASE_URL`、`DIFFLEDGER_REVIEW_MODEL` 属于同一部署，且账号具备调用权限和可用额度。不要打印密钥或原始响应。模型标识缺失、不匹配或响应地址改变时，该次响应不会被计作成功调用。限流、网络错误和临时服务故障只在既有预算内重试。

公开报告只展示模型系列和统计数据。模型生成的文字若包含接口主机名或部署 ID，发布前会隐藏该字段。还可通过环境机密 `DIFFLEDGER_REVIEW_PRIVATE_TERMS` 配置额外需要隐藏的名称，用英文逗号分隔。不要在仓库文件或 PR 正文中填写这些值。

服务恢复后，如果 PR 仍然开放且提交未变，重新运行对应的 **DiffLedger Flash review**。同一提交已有临时评论时，新的模型报告会更新该评论正文，行级结果也会写入正文。再次运行可能产生模型调用费用。

- `published` 表示已核对新评论的回执，`updated` 表示已更新原评论，`reconciled` 表示写入响应丢失后通过回读确认。
- `already-static` 表示仍处于降级状态并保留了已有评论。出现 `already-reviewed` 时，程序在调用模型前已找到最终回执，或在写入前发现另一次运行已经完成。

## 模型与策略灰度

管理员通过 `POST /v1/deployments/llm-review` 登记版本。下例只用本地规则演练影子任务和回滚，选用尚未注册的版本号。

```json
{
  "stable_version": 201,
  "stable": {"profile": "local"},
  "candidate_version": 202,
  "candidate": {"profile": "local", "max_calls": 0},
  "canary_percent": 0,
  "shadow_percent": 100,
  "min_samples": 1,
  "auto_promote": true
}
```

1. 保存响应中的 `generation`，提交一份带新增行的非空 diff。成功后，影子任务异步使用同一份输入。它不会写 GitHub、创建待核项或接受反馈。若使用外部模型，影子请求仍会消耗配额。
2. 用 `GET /api/deployments/llm-review` 查看当前版本、样本和状态。管理员与审计员可在 `GET /api/deployments/llm-review/observations` 查看最近 50 条记录。无效基线不进入晋升样本。发现集合一致也不能证明业务判断正确。
3. 向 `POST /v1/deployments/llm-review/rollback` 提交 `{"generation":"<保存的 generation>"}`，再提交一个新任务，核对 `report.execution.release.version` 已回到稳定版本。过期的回滚请求会被拒绝。

灰度流量用于实际响应，影子流量用于对照，两项都是 0 到 100 的整数且总和不超过 100。显式版本的配置不可改写。模型服务可选 `classic` 和 `evidence`，切换到其他模型需策略明确允许。生产前应单独设置 `min_samples`、`max_error_rate`、`max_disagreement_rate` 和 `max_candidate_cost_usd`。自动晋升默认关闭，示例中的单样本只用于验证状态流转。

## 运行角色与监测

默认 `EVOAGENT_PROCESS_ROLE=all`。使用同一份代码、存储、镜像、认证与策略配置，分别启动 `python -m diffledger`。同主机上的每个进程需要不同的 `EVOAGENT_PORT`。

| 角色 | 工作 | 依赖 |
| --- | --- | --- |
| `all` | HTTP、派发、审查、可选发布 | 单机可用 SQLite 和本地队列 |
| `api` | 接入 Webhook、提交任务、工作台和业务接口 | 共享数据库、`EVOAGENT_REDIS_URL` |
| `worker` | 协调积压、领取任务、续租、写入检查点和结果 | 共享数据库、Redis、审查依赖 |
| `publisher` | 发布、回执核对和回复 | 共享数据库、GitHub 凭据、`EVOAGENT_AUTO_POST_REVIEW=true` |

独立 worker 和 publisher 只开放探针和指标。`GET /health` 检查进程，`GET /ready` 检查数据库及该角色依赖的队列，失败返回 503。探针不验证真实模型服务、GitHub 权限、其他进程的存活情况或后台业务吞吐。

`GET /api/dashboard` 的 `operations` 返回积压、最老等待时间、执行量、发布状态、用量和当前告警。`GET /metrics` 提供 Prometheus 格式的指标，启用认证时需要 Bearer 令牌。区分进程级计时与租户数据库窗口，避免对多个副本重复累加数据库计数。`EVOAGENT_ALERT_WINDOW_SECONDS` 默认 900，错误率告警还受 `EVOAGENT_ALERT_MIN_SAMPLES` 和 `EVOAGENT_ALERT_FAILURE_RATE` 约束。

### 小内存主机

单机可先用 `EVOAGENT_ASYNC_WORKERS=2` 和 `EVOAGENT_TENANT_CONCURRENCY=2`，让大 diff 在队列中等待，避免多个 HTTP 线程同时解析大文件。HTTP 服务有 16 个处理线程和 16 个等待位置，满载时返回 503 和 `Retry-After: 1`。新审查等待 SQLite 写锁超时也会返回 503，此时尚未插入任务。可通过 `evoagent_review_admission_busy_total` 区分这两种情况。读取连接的单次套接字超时为 30 秒。HTTP 并发量与实际审查并行度要分别观察。

服务运行时最多复用两个 SQLite 连接。应用沿用数据库的日志模式，命令行操作结束即关闭连接。数据库目录需要可写并持久化。使用 WAL 时，数据库及其伴随文件应放在同一主机的本地文件系统上，在线备份使用本手册的备份命令。检查容器内存时，同时看匿名内存、文件缓存、进程重启次数和主机可用内存。

正常停机时发送 SIGTERM，预留时间等待 HTTP 处理和队列工作完成。进程被强制中断后，运行中的同步任务与排队任务都能在租约过期后被接管。原 HTTP 连接会断开，`/ready` 恢复只代表服务可以接收请求。应继续核对原任务的终态。响应写回时断线会计入 `evoagent_http_client_disconnects_total`。任务可能执行多次，失去租约的工作进程不能覆盖新结果。

### 任务没有进展时

1. 查看 `/ready`、`operations.active_alerts`、任务状态和 `publication.status`。先区分待派发、正在审查、等待发布和核对回执。
2. 检查 worker 是否在读同一数据库和 Redis，是否受租户或仓库配额限制。`EVOAGENT_ASYNC_WORKERS` 控制进程内并行度。`EVOAGENT_QUEUE_LEASE_SECONDS` 控制租期，`EVOAGENT_QUEUE_MAX_ATTEMPTS` 控制重试次数。投递至少一次，处理结果按执行代次提交。
3. 恢复依赖后，等待租约重领并核对旧执行者未改写结果。管理员可用 `GET /api/queue/dead-letters` 查看本租户的失败投递，排除根因后向 `POST /v1/queue/dead-letters/replay` 传入 `message_id`。重放和重新发起审查应择一使用。
4. 使用 Redis ACL 时需允许 Streams、消费者组和 Lua 操作。切换版本时先排空并停止旧消费者，避免不同协议的进程混用同一条流。

## 数据留存与修复

- **导出**　允许导出的仓库配置 `allow_export=true`。由审计员或管理员向 `POST /v1/tasks/{id}/export` 发送 `{}`。导出只含版本、任务、覆盖、用量和发现 ID 等白名单元数据，操作可审计。该开关单独控制导出端点，团队内的报告读取仍由角色控制。
- **留存**　按策略配置 `retention_days`。向 `POST /v1/retention` 发送 `{}` 预览本租户符合条件的终态任务数量。审核后才可显式传 `{"apply":true}` 执行。仍在派发、发布或等待回执的任务不参与。本操作逻辑清空源码、补丁、明细等内容，保留最小状态和审计依据。数据库物理介质、备份、上游日志和 GitHub 上已经发布的内容需单独管理。
- **修复**　需同时满足维护者或管理员身份、`allow_repair=true`、显式仓库授权 `--allow-repair`、受信 Git 镜像、当前版本和已确认的 Python 行为证据。先看任务的 `actions.repairable`。`POST /v1/tasks/{id}/fix` 接收 `finding_id` 和可选的统一 diff `patch`，只产生预览。
- **审批**　核对补丁，再向 `POST /v1/repairs/{id}/approve` 提交预览的 `digest`、`head_sha` 和审批 `reason`。服务再次验证版本与策略，在隔离 Python 子进程内做语法、修改范围和已支持行为的前后对照。新补丁还需保留原先通过的独立调用。验证记录中的 `written` 为 `false`。不会运行 PR 内的测试命令、创建分支或直接改写仓库，合入前仍需项目自身的测试和人工审阅。

## 备份与恢复

当前数据库版本见 [`schema.VERSION`](../evoagent/schema.py)。备份只接收当前版本，恢复时同时验证版本、后端、字节数和摘要。升级旧库前先用旧版工具或数据库原生工具存档，恢复到独立环境，验证后再迁移。仅恢复受信任来源的归档，摘要只能检查内容是否改变。备份含源码、成员数据和凭据摘要，应按敏感数据管理。

从版本 4 起，评测样本、提示词版本、演进记录和激活选择按租户隔离。验证集和留出集各自优先选取该租户最近录入的样本，再用内置样本补足 `EVOAGENT_EVAL_MAX_CASES` 的额度。默认每组最多 5 条。

升级前停止所有服务进程。普通 `migrate` 将未标明租户的历史记录保存在 `legacy_evaluation_cases`、`legacy_skill_versions` 和 `legacy_evolution_runs` 中。更早版本的 Skill 表如果缺少租户列，也会加上 `legacy_` 前缀。服务不会向任何团队展示这些记录，也不会启用其中的提示词。已有租户标识的 Skill 表继续使用原归属。

只有已核实全部归档记录属于同一团队时，才在首次启动新版服务前执行 `python -m evoagent.maintenance migrate --legacy-evolution-tenant team`，把 `team` 换成该团队的实际标识。原单机默认租户为 `default`。导入保留旧表，写入审计，各目标表必须为空。多团队或归属不清的旧库请单独核实各条记录，按团队重新录入已确认的样本并重新评测提示词。

SQLite 使用 WAL 时，在线备份会在开始复制时固定读取快照。之后提交的请求仍保留在运行库中，需要下一份备份才能覆盖。复制期间旧日志页可能暂时无法回收，运行前应为快照文件和增长的 WAL 预留磁盘空间。较大的库可在独立进程或受资源限制的容器中备份，运行库所在目录应整体可读，包括 WAL 和共享内存文件。使用回滚日志模式的库仍按批次读取，建议在写入较少时备份。

以下每个输出目录和 SQLite 目标文件都必须尚不存在。恢复不会就地覆盖当前数据库。

```powershell
python -m evoagent.maintenance status
python -m evoagent.maintenance backup ./snapshot-a
python -m evoagent.maintenance restore ./snapshot-a --new-sqlite ./restored-a.sqlite
```

SQLite 使用 [在线备份接口](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)，对副本执行完整性与外键检查。PostgreSQL 需要与服务端版本兼容的 [pg_dump](https://www.postgresql.org/docs/16/app-pgdump.html) 和 [pg_restore](https://www.postgresql.org/docs/16/app-pgrestore.html)。将 `EVOAGENT_DATABASE_URL` 指向源库，`EVOAGENT_RESTORE_DATABASE_URL` 单独指向空目标库，确保搜索路径包含同名的应用 schema。使用专用 schema，单独保管角色和授权配置。

```powershell
python -m evoagent.maintenance status
python -m evoagent.maintenance backup ./snapshot-b
python -m evoagent.maintenance restore ./snapshot-b --new-postgres
```

恢复验证时先保持回写关闭，使用独立 Redis。核对任务总数与关键任务 ID、检查点、待派发记录和发布回执。记录 `snapshot_start` 与 `recovery_ms`，确认快照后产生的工作可从事件来源补回。数据库快照不覆盖 Redis、源码镜像、策略和外部服务的远端状态。恢复回写前必须先核对已经发送到远端的结果。

### SQLite 跨版本切换与回滚

以 v3 升级到 v5 为例。保留旧镜像、原数据库目录和独立备份，直到新版完成验收。备份清单里的版本必须与执行恢复的工具匹配。仅切回旧镜像会使旧程序读到不支持的新库。

1. 用旧版工具备份，再用同一版本的 `restore --new-sqlite` 恢复到全新目录。隔离网络和队列，在副本上验证旧版能读取历史任务。不要把尚未处理完的线上任务交给演练进程执行。
2. 暂停新请求，等在途任务和回写结束，停止连接该库的全部进程。用旧版工具做最终备份，保留包含 WAL 和共享内存文件的原目录。在另一个空目录恢复这份最终备份。
3. 确认 `EVOAGENT_DATABASE_URL` 未设置，令 `EVOAGENT_DB_PATH` 指向刚恢复的文件。用新版工具执行 `python -m evoagent.maintenance migrate` 和 `python -m evoagent.maintenance status`。按前文处理历史数据归属，再启动服务。
4. 重新开放写入前，核对版本、任务 ID、检查点、发布回执及一份历史报告，并检查 `/health` 和 `/ready`。同时使用 GitHub Actions 时，确认同一事件只有一条回写路径。切换成功后用新版工具再做一次备份和试恢复。

如果检查失败且新版尚未产生写入，停止新版，将旧镜像重新指向原目录，核对历史任务后再恢复入口。若新版已接受请求或写入远端，先保留新库，逐条核对新增任务、幂等键和远端回执，再决定如何补回差异。直接切回旧快照可能丢失新增任务或重复发评论。

## 离线验收

指定测试变量之前，请确认它们只指向可隔离的测试环境。`DIFFLEDGER_TEST_POSTGRES_DSN` 需要能建立临时 schema，`DIFFLEDGER_TEST_REDIS_URL` 指向独立 Redis，`DIFFLEDGER_TEST_RESTORE_DSN` 指向专用空恢复库。未提供对应依赖时，相关集成用例会跳过。下列测试和默认消息压测不需要推理凭据。

```powershell
python -m unittest discover -s tests -v
python -m compileall -q diffledger evoagent scripts tests
python -m scripts.benchmark_delivery --count 100 --workers 4 --output ./delivery.json
```

最后一条命令需要真实 PostgreSQL 和 Redis。它将审查发送至本机 HTTP 接收器，覆盖进程中断、重复投递和发布回执。检查 `restart.published` 为 1、`steady_batch.published` 等于提交量、`pending` 和 `dead_letters` 都是 0。延迟反映本机这套配置下的规则审查与消息投递，不含公网或模型时间。
