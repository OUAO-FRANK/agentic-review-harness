# 组件来源与交付范围

## 可以确认的范围

本仓库最早可追溯的代码来自 [导入提交 165c031](https://github.com/OUAO-FRANK/agentic-review-harness/commit/165c031866d0c2f144daecd3c444cb45b51e8a77)。现有记录无法确定原作者、上游仓库、版本、许可证和授权范围。仓库没有据此给这些文件补写许可证。后续文件移动、改名和改写，均不能单独证明来源。

下表比较导入时的 Git 树和 [平台改造前的固定快照 59b6501](https://github.com/OUAO-FRANK/agentic-review-harness/tree/59b6501053740a446051fbd1e808b438482bc399)。每行后三列依次统计同路径同内容、同路径内容变化、新路径文件。新路径可能包括拆分、移植和重命名。统计仅用于定位需要核实的材料。

| 范围 | 导入时 | 相同 | 已改 | 新路径 | 核实或替换方法 |
| --- | ---: | ---: | ---: | ---: | --- |
| `evoagent/*.py` | 40 | 17 | 23 | 9 | 核实编排、认证、存储、审查器、反馈与工具的原始授权。缺材料时从公开接口和独立行为用例重写并逐项验收 |
| `evoagent/review/` | 0 | 0 | 0 | 13 | 对照拆分前的审查器，追踪分组、验证和证据规则的历史来源 |
| `diffledger/` | 0 | 0 | 0 | 12 | 核对 CLI、评测实现与旧包的迁移关系，单独核验调用的模块 |
| `skills/` | 9 | 9 | 0 | 0 | 逐份核实协议文本、署名、允许分发的范围。缺依据时从规则需求重新编写 |
| `web/` | 4 | 1 | 3 | 0 | 核实 HTML、样式、脚本和视觉资源。替换时用交互验收清单验证功能 |
| `scripts/` | 7 | 0 | 7 | 5 | 追踪每个命令及复用的实现，分离开发脚本和运行时依赖 |
| `tests/` | 19 | 10 | 9 | 18 | 核实断言、示例数据和第三方样本，优先用自建最小用例复现契约 |
| `evaluation_data/` | 0 | 0 | 0 | 5 | 分开核实生成器、合成数据、外部标注和引用的 PR。保存引用版本、数据条款和允许用途 |

持续维护时用完整历史的检出目录执行以下命令。对新增文件也要检查是否从别处搬入。

```shell
git ls-tree -r 165c031
git diff --name-status --find-renames --find-copies-harder 165c031 59b6501 -- evoagent diffledger web skills tests scripts evaluation_data
git diff --stat 59b6501 HEAD -- evoagent diffledger web skills tests scripts evaluation_data
git log --follow -- evoagent/service.py
```

任务派发、用量账本、审查快照、行为证据、人工复核、数据留存和修复验证等模块的后续变更可从第三条命令定位。保留每次核实的组件路径、来源链接、版本、权利人、许可原文、NOTICE 材料、核实人和待解决项。历史文件的结论应随依赖关系传递到调用方的交付清单。

## Python 运行依赖

声明范围见 [requirements.txt](../requirements.txt)。下表按一次本地安装的包元数据记录。链接用于核对上游声明。版本区间内的下次安装可能不同，打包时以构建环境实际解析的版本和随包材料为准。

| 组件与核对版本 | 上游元数据中的许可证 | 用途 |
| --- | --- | --- |
| [psycopg 3.3.6](https://pypi.org/project/psycopg/)、[psycopg-binary 3.3.6](https://pypi.org/project/psycopg-binary/)、[psycopg-pool 3.3.4](https://pypi.org/project/psycopg-pool/) | LGPL-3.0-only | PostgreSQL 客户端、二进制扩展与连接池。二进制包内附库需另查 |
| [redis 6.4.0](https://pypi.org/project/redis/6.4.0/) | MIT | Python 客户端，服务端另计 |
| [PyJWT 2.15.0](https://pypi.org/project/PyJWT/)、[cryptography 50.0.1](https://pypi.org/project/cryptography/) | MIT、Apache-2.0 OR BSD-3-Clause | GitHub App 身份验证依赖 |
| [opentelemetry-sdk](https://pypi.org/project/opentelemetry-sdk/)、[opentelemetry-exporter-otlp-proto-http](https://pypi.org/project/opentelemetry-exporter-otlp-proto-http/) 1.44.0 | Apache-2.0 | 遥测与 OTLP HTTP 导出 |
| [PyYAML 6.0.3](https://pypi.org/project/PyYAML/) | MIT | 配置和协议元数据 |
| [tree-sitter 0.25.2](https://pypi.org/project/tree-sitter/0.25.2/)、[Go 0.25.0](https://pypi.org/project/tree-sitter-go/0.25.0/)、[JavaScript 0.25.0](https://pypi.org/project/tree-sitter-javascript/0.25.0/)、[TypeScript 0.23.2](https://pypi.org/project/tree-sitter-typescript/0.23.2/) | MIT | 语法树绑定与各语言语法包 |

## 交付检查

- **源码和 wheel**　[打包配置](../pyproject.toml) 包含两个 Python 包、工作台、Skill 文本和 JSONL 样本。逐件检查实际产物，源码归档和镜像的内容可能更广。
- **依赖与镜像**　在干净的构建环境执行 `python -m pip inspect` 保存实际版本清单。核对传递依赖、构建工具、二进制组件和各自随包的许可证。镜像另需记录 [基础镜像](../Dockerfile)、[PostgreSQL 和 Redis 服务](../docker-compose.yml) 的实际版本、摘要和系统包。不要用 Python 客户端的声明代替服务端的材料。
- **外部交付**　上游授权、署名、依赖条款或样本再分发范围未核实前，相关组件保留待核状态，不据本表声明全仓原创或授权他人再分发。能够核实的部分单独列出依据。需替换的部分保留独立实现说明和兼容测试结果，再重新检查产物。
