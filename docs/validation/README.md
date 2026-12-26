# 真实 PR 试评与发布链路压测

[Pro 初审与 Flash 复核的逐 PR 配对结果](pro-flash.md)覆盖已知误删回放、开发样本和独立确认样本。

## 可以据此做什么决定

这组数据适合排查审查器和基础设施的瓶颈。当前本地小模型的定位召回率很低，建议试运行时保留人工复核，关闭自动发评。这里使用的公开样本不能充当隐藏测试集，项目的 300 条样本、仓库隔离和独立留出集门槛仍然适用。

[逐 PR 结果与压测原始指标](pilot-results.json) 记录了模型摘要、数据指纹、每次调用的汇总用量、标注索引和延迟。代码仓库里只保存样本清单、摘要和链接。原始 diff 与标注由复现者按固定版本下载。[ReviewBench 来源说明](https://github.com/review-bench/ReviewBench) · [选样和摘要校验清单](../../evaluation_data/reviewbench_pilot.json)

## 公开 PR 评测

从 ReviewBench 的公开 PR 中选择了 11 个仓库的 12 个小改动，优先考虑能在本地模型窗口内放下的短 diff。每个样本至少有一个符合条件的问题，因此有选择偏差，无法据此估计干净 PR 的误报率。上游提供经人工复核的参考集，候选来源也包括模型。只使用被标为 TP、由当前 PR 引入或加剧、且标注区间含新增行的正确性、可靠性和性能问题。共 31 个参考问题。模型只收到审查输入，评分时才使用标注。

同一路径、预测新增行落在参考行区间内，一对一计分，行容差为零。表内的额外报告指通过现有解析器后未匹配这些位置的发现。位置相同仍可能描述了别的问题，标签也可能漏掉真实发现。此处没有执行 ReviewBench 的语义裁判，不能和其官方分数直接对比。

| 审查方法 | 命中 | 未匹配报告 | 漏掉的参考位置 | 定位精确率 | 定位召回率 | 平均 tokens/PR | 审查 P95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 本地规则与上下文规则 | 0 | 0 | 31 | 无预测 | 0% | 0 | 15 ms |
| 单模型 | 2 | 11 | 29 | 15.38% | 6.45% | 1,466 | 4.92 s |
| 多 Agent | 0 | 5 | 31 | 0% | 0% | 20,232 | 23.80 s |

本机使用 Ollama 0.13.5、`qwen3:1.7b`，模型摘要见 JSON。温度 0，seed 17，8,192 上下文窗口，关闭思考模式。单模型用结构化 findings，Agent 使用分角色 JSON 协议。早期试跑的 Lead 曾返回无效动作，补充动作格式说明后重新跑完整批次。执行失败时脚本退出，不能从失败样本中挑选成功项拼成报告。单模型重复实测命中在 1–2 处之间；同一随机种子无法保证模型逐字重放。下表压测与上述逐 PR 推理单独执行。

单模型 12 次调用，多 Agent 95 次调用。后者每个 PR 的平均 token 消耗约为前者的 13.8 倍。模型在本地运行，没有云 API 账单。报告中未定价的费用为 null。传入每百万输入和输出 token 的美元单价可估算等价推理费，未计电力、机器折旧和服务器租赁。

### 复现

安装项目依赖、GitHub CLI 并登录。下载时按固定的 ReviewBench 提交读取参考数据，再根据记录中的 base/head 从镜像读取比较 diff，两类输入均需通过 SHA-256 校验。使用已缓存的全部快照可离线复跑。上游标签不进入推理请求。只读取数据，不运行第三方 PR 代码。

```powershell
python -m scripts.benchmark_public_reviews --cache output/reviewbench --output output/rules.json
python -m scripts.benchmark_public_reviews --cache output/reviewbench --model qwen3:1.7b --output output/single.json
python -m scripts.benchmark_public_reviews --cache output/reviewbench --model qwen3:1.7b --agentic --output output/agent.json
```

本地模型模式需要已运行的 Ollama 及已安装的对应模型。可追加 `--usd-per-million INPUT OUTPUT`。只有完整运行才生成新报告，建议每轮指定独立输出路径。

## 入队到评论接收

使用 PostgreSQL 16.4、Redis Streams、实际审查运行器和持久化发布队列。对每条任务在提交到 Redis 前记录起点，本机 HTTP 接收器解析完 POST 后记录终点。包含入队、积压、审查、事务提交、发布轮询和本地 HTTP 写入。任务创建在计时前完成。GitHub 的读接口使用固定返回值，写入只到本机，未包含公网延迟、真实 GitHub 限流或线上可见时间。每项任务使用同一份三行合成变更、不同的 PR 编号。P95 取排序后第 ceil(0.95 × N) 项，包含排队时间。

| 配置 | 同时入队的任务数 | 每阶段线程 | P50 | P95 | P99 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 本地规则，逐事务建立连接 | 100 | 4 | 11.91 s | 22.36 s | 23.00 s |
| 本地规则，连接池 | 100 | 4 | 1.55 s | 1.87 s | 1.90 s |
| 单模型，连接池 | 24 | 2 | 13.00 s | 23.22 s | 24.23 s |
| 多 Agent，连接池 | 20 | 2 | 87.87 s | 176.98 s | 178.01 s |

规则路径在同机同输入下启用连接池前 P95 为 22.36 s，启用后四批为 1.87、1.93、1.66、1.47 s。单次基线仅用于诊断。模型两批的任务数不同，应分别看待，不能据此估算两者在生产的速度比。所有批次都检查了每个 PR 的唯一收件记录、发布终态、无积压和无死信。

**故障注入** 单独运行一个规则任务。接收器已保存评论，子进程在写回 PostgreSQL 发布成功状态和确认 Redis 消息前直接退出。检查一个未确认消息和 SENDING 状态，重建消费者和发布器，通过收据核对完成恢复。七次运行中每次仅收到一次该任务的 POST，恢复约 3.2–3.4 秒。测试使用短租约。这里验证了特定崩溃窗口，接收器和两个存储服务始终在线。

### 复现

用独立的 PostgreSQL 测试库和 Redis 7+ 实例。设置 `DIFFLEDGER_TEST_POSTGRES_DSN`、`DIFFLEDGER_TEST_REDIS_URL` 后运行。每次创建随机 schema 和专用 Redis 键，正常结束会清理这些测试资源。压测接收器仅监听回环地址。脚本会有意让专用子进程异常退出一次，该任务不计入常规批次。

```powershell
python -m scripts.benchmark_delivery --count 100 --workers 4 --output output/rules-delivery.json
python -m scripts.benchmark_delivery --count 24 --workers 2 --timeout 600 --model qwen3:1.7b --output output/single-delivery.json
python -m scripts.benchmark_delivery --count 20 --workers 2 --timeout 600 --model qwen3:1.7b --agentic --output output/agent-delivery.json
```

## 上服务器时的验收顺序

1. 在目标机核对依赖和环境配置，运行 `docker compose config --quiet`。PostgreSQL 每个服务进程的连接池上限是 8，按进程数预留数据库连接。
2. 从本机回环地址检查 `/health` 返回 200 且队列是 `redis-streams`。在独立测试数据库下复跑存储合约和发布压测，保留机器配置与模型版本。
3. 在专用测试仓库的单个 PR 上核对 GitHub 收据、行号和重启后的发布次数。把 webhook 收到、任务入队、GitHub 接收和评论可见分别计时。正式启用自动评论前，需在含干净 PR 的独立样本上复核误报和漏报。
