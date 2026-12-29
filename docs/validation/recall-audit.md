# 89 条未命中问题的逐项复查

上一轮的 20 个 PR 共 92 条可评分参考问题。按文件、触发条件、故障原因和后果复核，3 条确认命中均已保留。下表列出其余 89 条，编号沿用固定快照中从 0 开始的原始参考编号。每条保留文件、标注行范围和一条能复查的检查思路。表内的触发情形是对参考意见的转述。没有对第三方补丁做运行时复现，部分参考意见依赖项目假设。

## 定位审查流程的损失

对照归档的 42 条初审、复核决定和 30 条保留评论。按文件和行范围，依次检查初审候选有无覆盖同一位置、同一文件。每条参考独立统计，因此不等于一对一的位置计分。原始模型回复在解析器之前的内容没有存档，无法把模型没有提出和解析时丢弃进一步分开。

- **文件未覆盖**：初审有效候选中没有这个文件。优先给遗漏文件保留独立的检查机会。
- **文件内遗漏**：该文件有候选，但没有评论落在这个参考区间。需要追踪具体输入、状态和调用链。
- **同区间异因**：有候选落在标注范围内，指出的原因不相同。只修坐标不能解决这类漏检。
- **上下文**直接沿用数据集作者标识。补丁、关联文件、项目三档表示参考审核者认为复核需要的范围，不是对模型内在推理的推测。涉及外部约定、偏好和前置条件的意见只作为核对线索。

三条确认命中均未在复核阶段丢失。上一次的 89 条漏检不能归因于 Flash 全部误删。增加复核轮次无法凭空产生未提出的候选。此组仅用来诊断，避免把这批的答案用于新样本推理。


按初审覆盖面统计，共有同区间异因 10 条、文件内遗漏 28 条、文件未覆盖 51 条。按标注所需上下文分，关联文件 65 条、项目 7 条、补丁 17 条。按触发机制分，边界 27 条、状态 20 条、顺序 17 条、配套文件 14 条、环境 10 条、资源 1 条。

## 逐项记录

### [dotnet/android #11084](https://github.com/dotnet/android/pull/11084)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `src/Xamarin.Android.Build.Tasks/Tasks/PreTrimmingFixLegacyDesigner.cs` L62–74 | 同区间异因 | 关联文件 | 状态 | 解析器返回 false，待修正程序集没写出，后续仍可能使用旧版本 | 走完失败返回和发布列表 |
| 1 | `src/Xamarin.Android.Build.Tasks/Microsoft.Android.Sdk/targets/Microsoft.Android.Sdk.TypeMap.LlvmIr.targets` L238–244 | 文件内遗漏 | 项目 | 顺序 | 两个构建目标挂在同一阶段，先收集时可能遗漏稍后才添加的设计器程序集 | 核实构建依赖的先后顺序 |
| 4 | `src/Xamarin.Android.Build.Tasks/Tasks/PreTrimmingFixLegacyDesigner.cs` L75–87 | 同区间异因 | 关联文件 | 配套文件 | 写出符号文件时，只登记 DLL，清理步骤会漏掉 PDB | 核对生成清单与实际产物 |
| 5 | `src/Xamarin.Android.Build.Tasks/Microsoft.Android.Sdk/targets/Microsoft.Android.Sdk.TypeMap.LlvmIr.targets` L274–282 | 同区间异因 | 项目 | 配套文件 | 发布列表替换了 DLL，却仍可能指向原目录的符号文件 | 对照发布、调试和实际写入路径 |

### [Nixbug/entebus-android-operator #67](https://github.com/Nixbug/entebus-android-operator/pull/67)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreenViewModel.kt` L298–344 | 文件未覆盖 | 关联文件 | 边界 | 姓名或手机清空后校验通过，提交的 null 被服务端拒绝 | 跟踪空白输入到保存 |
| 1 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreenViewModel.kt` L240–245 | 文件未覆盖 | 关联文件 | 边界 | 原值为 null 时空串比较为不同，未编辑的字段也进入更新请求 | 比较归一化前后的等价输入 |
| 2 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreen.kt` L52–107 | 文件内遗漏 | 关联文件 | 状态 | 请求卡住时同时禁用了返回与取消，用户可能一直留在编辑页 | 验证退出和超时是否可达 |
| 3 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreen.kt` L111–119 | 文件内遗漏 | 关联文件 | 顺序 | 数据未加载完成就可进入编辑，初始空值变成编辑副本 | 追踪加载回调和编辑初始化 |
| 4 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreenViewModel.kt` L123–133 | 文件未覆盖 | 关联文件 | 边界 | 缺失性别显示为占位文本，编辑态可能把占位符当作实际选项 | 检查展示到提交的双向转换 |
| 10 | `app/src/main/java/com/nixbug/entebus/presentation/screens/personaldetails/PersonalDetailsScreenViewModel.kt` L218–222 | 文件未覆盖 | 补丁 | 边界 | 连续空格等合法姓名会被过严的规则排除 | 基于实际业务约束检查输入边界 |

### [wspulse/client-kt #24](https://github.com/wspulse/client-kt/pull/24)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 13 | `src/test/kotlin/com/wspulse/client/component/ComponentTestBase.kt` L48–53 | 文件内遗漏 | 补丁 | 顺序 | 虚拟时间最后一次推进后没有再次判断，截止时已满足条件也会失败 | 复盘截止前后两次观测 |

### [EtienneLescot/n8n-as-code #295](https://github.com/EtienneLescot/n8n-as-code/pull/295)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 2 | `packages/cli/src/core/services/sync-manager.ts` L379–381 | 文件内遗漏 | 关联文件 | 环境 | 用 POSIX 引号构造提示命令，Windows 命令行会保留单引号 | 按目标平台检查命令参数 |
| 3 | `packages/cli/src/services/config-service.ts` L822–829 | 文件内遗漏 | 关联文件 | 状态 | 依赖项缺少时未清掉派生目录，旧值仍留在配置里 | 覆盖依赖从存在到缺失 |
| 4 | `packages/cli/src/core/services/sync-manager.ts` L358–361 | 文件内遗漏 | 补丁 | 边界 | 嵌套路径示例给出绝对路径，调用者要求相对工作目录的路径 | 核对建议与消费接口 |
| 5 | `packages/cli/src/core/services/sync-manager.ts` L317–322 | 文件内遗漏 | 补丁 | 环境 | Windows 分隔符和生成的引号组合可能让文件名建议不可直接使用 | 按平台追踪路径变换 |
| 9 | `packages/cli/src/services/config-service.ts` L822–829 | 文件内遗漏 | 关联文件 | 状态 | 内存中重算目录后持久化标志仍为 false，升级配置可能没写回 | 检查加载到落盘的完整链路 |

### [demaconsulting/TemplateDotNetLibrary #84](https://github.com/demaconsulting/TemplateDotNetLibrary/pull/84)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `lint.bat` L70–71 | 文件内遗漏 | 关联文件 | 环境 | 批处理调用的 lint 选项缺少工具版本支持证据，可能让检查全失败 | 需要工具契约或运行验证 |
| 1 | `lint.sh` L63–64 | 文件未覆盖 | 关联文件 | 环境 | Shell 脚本使用同一未验证的命令参数，也可能无法执行 | 核对跨平台脚本参数 |
| 5 | `lint.sh` L38–38 | 文件未覆盖 | 关联文件 | 环境 | Shell 安装时跳过浏览器下载，后续绘图可能缺少运行时 | 检查依赖的后续使用条件 |
| 6 | `lint.bat` L41–41 | 同区间异因 | 关联文件 | 环境 | 批处理跳过浏览器安装后，复用该安装目录的后续调用可能不可用 | 对照安装和使用阶段 |

### [EdV4H/usketch #534](https://github.com/EdV4H/usketch/pull/534)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 2 | `apps/server/src/rooms/yjs-sync.ts` L99–109 | 文件未覆盖 | 关联文件 | 状态 | 文档尚未初始化时返回已接受，实际未应用更新 | 检查首次加载与重启后的返回语义 |
| 3 | `apps/server/src/rooms/yjs-sync.ts` L29–31 | 文件未覆盖 | 补丁 | 顺序 | 多个调用等待同一加载任务，失败时后续等待者没有走相同恢复路径 | 区分发起者和等待者 |
| 4 | `apps/server/src/rooms/partition-manager.ts` L136–138 | 文件未覆盖 | 补丁 | 顺序 | 分区管理器同样把共享任务的失败直接交给等待者 | 验证平行入口的错误处理 |
| 6 | `packages/shared/src/utils/rotation.ts` L84–86 | 文件内遗漏 | 关联文件 | 边界 | 吸附角度在接近上界时可能返回 360，打破约定范围 | 取舍入前后的端点 |
| 11 | `packages/canvas-engine/src/components/shape-layer.tsx` L33–34 | 文件未覆盖 | 关联文件 | 配套文件 | 旧渲染层应用旋转，实际使用的 DOM 路径却没有应用 | 核实运行时注册的渲染器 |
| 12 | `apps/server/src/rooms/yjs-sync.ts` L61–67 | 文件未覆盖 | 补丁 | 顺序 | 异步落盘期间仍保留调度标志，新更新不会再次触发保存 | 构造两次操作交错的轨迹 |
| 13 | `apps/server/src/rooms/partition-manager.ts` L48–56 | 文件未覆盖 | 补丁 | 顺序 | 分区落盘的防抖也会把写入中的新更新遗漏 | 检查等待期间的状态和后续调度 |
| 14 | `plugins/usketch-plugin-shape-basic/src/plugin.tsx` L46–48 | 文件未覆盖 | 关联文件 | 配套文件 | 命中测试按旋转后几何计算，另一渲染路径仍显示旧方向 | 核对交互与实际绘制 |

### [thomHayner/bicycle-repair-stations #6](https://github.com/thomHayner/bicycle-repair-stations/pull/6)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 3 | `src/components/LoadingOverlay.tsx` L9–14 | 文件未覆盖 | 补丁 | 状态 | 隐藏时直接卸载遮罩，退出动画来不及执行 | 比较旧组件生命周期 |
| 8 | `src/components/Menu/MenuDrawer.tsx` L46–93 | 文件未覆盖 | 关联文件 | 顺序 | 弹窗处理 Escape 后未停止传播，上层快捷键也可能响应 | 沿事件传播顺序核对调用 |

### [cybershoe/PingBar #4](https://github.com/cybershoe/PingBar/pull/4)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `icon.py` L206–213 | 文件未覆盖 | 关联文件 | 边界 | 系统图标查找可能返回空值，后续无法绘制 | 核对操作系统返回契约 |
| 1 | `app.py` L58–62 | 文件未覆盖 | 关联文件 | 边界 | 保存的显示模式无效时构造菜单会抛异常 | 测试旧配置和非法枚举值 |
| 3 | `app.py` L202–207 | 文件未覆盖 | 项目 | 状态 | 计时回调抛出的异常会被框架吞掉，外部状态不会更新 | 核对回调失败传播 |
| 10 | `app.py` L48–55 | 文件未覆盖 | 关联文件 | 状态 | 首次回调前初始图标忽略选中的显示模式 | 检查初始化到第一次刷新的时间窗 |
| 12 | `icon.py` L55–58 | 文件未覆盖 | 关联文件 | 边界 | 两项指标中只有一项缺失时，另一项有效的严重状态也会被当作无数据 | 枚举独立缺失组合 |

### [PaulStSmith/figlet-comment-generator #32](https://github.com/PaulStSmith/figlet-comment-generator/pull/32)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `FIGLet.VSCodeExtension/src/BannerUtils.ts` L62–75 | 文件未覆盖 | 补丁 | 状态 | 编辑器选区替换改为插入，原选中文字仍被保留 | 核对 API 行为变化 |
| 2 | `.github/workflows/publish-figlet-nuget.yml` L8–8 | 文件未覆盖 | 关联文件 | 配套文件 | NuGet 路径只剩源文件，项目版本或资源变动不再触发发布 | 核对触发器与项目文件 |
| 3 | `.github/workflows/publish-vscode-extension.yml` L8–9 | 文件未覆盖 | 关联文件 | 配套文件 | 编辑器扩展仅监听 TS，打包清单或依赖变动无法触发 | 检查构建输入的覆盖面 |
| 5 | `.github/workflows/publish-figprint.yml` L8–8 | 文件未覆盖 | 关联文件 | 配套文件 | 打印组件版本文件独立变化时不会触发发布 | 独立检查每个触发器 |
| 6 | `.github/workflows/publish-vs-extension.yml` L8–9 | 文件未覆盖 | 关联文件 | 配套文件 | VS 扩展资源和项目定义不在新监听范围内 | 对照打包使用的文件类型 |
| 8 | `.github/workflows/publish-figlet-py.yml` L8–8 | 文件未覆盖 | 关联文件 | 配套文件 | Python 包版本元数据变化不再触发发布 | 核对语言包元数据 |
| 9 | `.github/workflows/publish-figlet-ts.yml` L8–9 | 文件未覆盖 | 关联文件 | 配套文件 | TypeScript 包的版本和配置文件被排除 | 核对发布产物生成所需的输入 |

### [AY2526S2-CS2103T-W14-3/tp #152](https://github.com/AY2526S2-CS2103T-W14-3/tp/pull/152)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 32 | `src/main/java/seedu/address/model/AddressBook.java` L79–80 | 文件未覆盖 | 关联文件 | 状态 | 把同一对象的映射传回自身时，先清空再拷贝会丢笔记 | 检查参数是否共享底层对象 |

### [muir/libschema #353](https://github.com/muir/libschema/pull/353)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `apply.go` L462–468 | 同区间异因 | 关联文件 | 状态 | 解锁失败时仍保留已加锁状态，后续清理可能重复解锁 | 检查返回前的所有权状态 |
| 1 | `apply.go` L352–357 | 文件内遗漏 | 关联文件 | 顺序 | 异步迁移可触发重连，后台更换共享连接时前台仍在使用 | 核对选项组合与执行时序 |
| 2 | `apply.go` L475–476 | 文件内遗漏 | 关联文件 | 顺序 | 连接读取和替换可并发发生，缺少统一同步 | 给读写两侧构造交错执行 |
| 5 | `lsmysql/mysql.go` L124–132 | 文件未覆盖 | 关联文件 | 边界 | 关闭默认数据库且连接工厂为空时仍调用工厂 | 覆盖可选参数同时缺失 |
| 7 | `lsmysql/mysql.go` L85–90 | 文件未覆盖 | 补丁 | 边界 | 新导出选项直接解引用允许为空的数据库对象 | 沿公开选项调用到第一次读取 |
| 28 | `apply.go` L483–486 | 文件内遗漏 | 项目 | 状态 | 重新加锁成功但加载状态失败，锁标记和实际连接清理不一致 | 核对每个失败出口 |
| 31 | `apply.go` L462–466 | 同区间异因 | 关联文件 | 顺序 | 重连先释放迁移锁再重新获取，期间其他实例能推进同一批迁移 | 构造另一进程进入的窗口 |

### [concord-consortium/collaborative-learning #2816](https://github.com/concord-consortium/collaborative-learning/pull/2816)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `src/plugins/bar-graph/chart-area.tsx` L104–128 | 同区间异因 | 关联文件 | 边界 | 找不到当前图形时索引为负一，方向键导航会跳错元素 | 检查列表更新后的查找失败 |
| 3 | `src/components/toolbar/tile-toolbar.tsx` L146–154 | 文件未覆盖 | 关联文件 | 顺序 | 工具栏向前 Tab 的后备顺序跳过预期目标 | 对照声明的正向循环与缺失控件 |
| 4 | `src/components/tiles/tile-component.tsx` L554–557 | 文件内遗漏 | 关联文件 | 顺序 | 正向进入焦点圈缺少缩放手柄，仅剩手柄时无法进入 | 对照正反入口缺省链 |
| 6 | `src/plugins/bar-graph/chart-area.tsx` L149–153 | 文件内遗漏 | 项目 | 状态 | 激活回调捕获渲染时的选中状态，外部更新后播报内容可能反向 | 比较读值时间和使用时间 |
| 10 | `src/plugins/bar-graph/chart-area.tsx` L48–51 | 文件内遗漏 | 补丁 | 状态 | 下一帧播报没有卸载清理，卸载后仍可能执行 | 检查组件卸载前未完成的操作 |
| 24 | `src/components/tiles/tile-component.tsx` L524–525 | 文件内遗漏 | 关联文件 | 边界 | 容器本身不在子元素列表里，从容器按 Tab 会跨过全部子元素 | 检查起点不在集合内时的分支 |

### [ls1intum/Artemis #12479](https://github.com/ls1intum/Artemis/pull/12479)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `src/main/webapp/app/exam/overview/services/exam-participation-live-events.service.ts` L318–347 | 文件未覆盖 | 补丁 | 状态 | 回填历史事件的订阅没有错误处理，失败后可能停止补全 | 沿异步失败通道检查恢复 |
| 1 | `src/main/webapp/app/exam/overview/services/exam-participation-live-events.service.ts` L133–138 | 文件未覆盖 | 补丁 | 顺序 | 集中重连改为立即拉取，可能使大量学生同时请求 | 比较初始加载与重连是否分散 |
| 5 | `src/main/java/de/tum/cit/aet/artemis/exercise/service/ParticipationService.java` L659–662 | 文件未覆盖 | 关联文件 | 边界 | 后备查询缺少测试运行类型约束，可能选到其他参与记录 | 对照主查询与兜底查询的过滤条件 |
| 6 | `run-e2e-tests-local-fast.sh` L133–144 | 文件内遗漏 | 补丁 | 状态 | 停止流程复用启动时的端口检查，失败退出阻止其余服务清理 | 核实复用函数在另一调用点的退出效果 |
| 19 | `src/main/webapp/app/exam/overview/services/exam-participation-live-events.service.ts` L195–203 | 文件未覆盖 | 关联文件 | 配套文件 | 离开页面时实际生命周期调用未发出触发重置的事件 | 核对销毁入口与订阅链 |

### [openai/openai-dotnet #1104](https://github.com/openai/openai-dotnet/pull/1104)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 4 | `src/Custom/Responses/ResponsesClientOptions.cs` L84–87 | 文件未覆盖 | 关联文件 | 边界 | 相对地址不能解析为绝对地址时配置被悄悄丢弃，客户端选用错误默认端点 | 对照非法配置和缺省配置 |

### [bndF1/wavely #198](https://github.com/bndF1/wavely/pull/198)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 3 | `src/app/core/services/radio-api.service.ts` L43–50 | 同区间异因 | 补丁 | 配套文件 | 国家码既写入路径又写入查询，调用与接口约定不一致 | 核实请求与端点参数表 |
| 4 | `src/app/features/browse/browse.page.ts` L247–249 | 文件未覆盖 | 关联文件 | 顺序 | 用户点击即上报播放，失败的流也被算成成功点击 | 把统计触发点与实际成功事件对齐 |
| 6 | `src/app/features/player/mini-player/mini-player.component.html` L11–12 | 文件未覆盖 | 关联文件 | 状态 | 隐藏进度条仍占据布局空间，迷你播放器出现空白 | 比较隐藏与移除元素的区别 |
| 13 | `src/app/core/services/audio.service.ts` L320–320 | 文件未覆盖 | 关联文件 | 状态 | 处理函数直接读仓库里的直播标志，与其他回调维护的活动播放状态不一致 | 比较相邻回调采用的状态源 |

### [ComposioHQ/agent-orchestrator #1277](https://github.com/ComposioHQ/agent-orchestrator/pull/1277)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 1 | `packages/cli/src/assets/scripts/ao-doctor.sh` L31–38 | 文件未覆盖 | 关联文件 | 环境 | 诊断脚本按原目录层级推导项目根目录，打包后落到资源目录 | 分别代入源码和安装后的路径 |
| 2 | `packages/cli/src/commands/update.ts` L78–88 | 文件未覆盖 | 关联文件 | 环境 | 源码安装缺少更新脚本时直接回退全局安装，改变了原本安装方式 | 核对回退流程的持久副作用 |
| 11 | `packages/cli/src/lib/update-check.ts` L93–93 | 文件未覆盖 | 关联文件 | 环境 | 仅凭父目录存在版本目录便识别为源码安装，嵌套安装可能分类错误 | 区分包自身和调用方工作区 |
| 13 | `packages/cli/src/lib/script-runner.ts` L36–36 | 文件内遗漏 | 关联文件 | 环境 | 调用方设置的布局标记能使打包版误用源码版依赖检查 | 检查环境约定是否与实际目录一致 |
| 14 | `packages/cli/src/commands/update.ts` L81–81 | 文件未覆盖 | 关联文件 | 顺序 | 检查脚本存在后到执行前文件可能已变化，更新提示会失效 | 区分预先判断和执行结果 |

### [Martian-Engineering/lossless-claw #307](https://github.com/Martian-Engineering/lossless-claw/pull/307)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 4 | `src/engine.ts` L2868–2868 | 文件未覆盖 | 关联文件 | 资源 | 外层调用已有计数却没传入，热路径多查一次数据库 | 核实可复用的传参与内部查询 |

### [github/copilot-sdk #1049](https://github.com/github/copilot-sdk/pull/1049)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 0 | `go/definetool.go` L112–130 | 文件内遗漏 | 关联文件 | 边界 | 结构化值仅因具有内容列表就被转换，普通对象的其他字段可能丢失 | 区分普通用户数据和约定返回对象 |
| 1 | `python/copilot/tools.py` L302–302 | 文件内遗漏 | 关联文件 | 边界 | 缺少文本的块仍追加空串，拼接时产生额外换行 | 对照缺字段与空串输出 |
| 2 | `go/definetool.go` L136–155 | 文件内遗漏 | 关联文件 | 边界 | 空列表使逐项判断自然通过，原有对象被替换为空结果 | 跟踪空集合分支 |
| 3 | `nodejs/src/client.ts` L1933–1935 | 文件未覆盖 | 关联文件 | 配套文件 | 新的规范化分支没填入其他返回分支都提供的遥测字段 | 并列对照各分支的返回字段 |
| 7 | `python/copilot/tools.py` L283–290 | 同区间异因 | 项目 | 边界 | Python 分支仅识别字典，SDK 的同形数据对象会错走普通序列化 | 区分接口返回形态 |
| 9 | `dotnet/src/Types.cs` L401–401 | 文件未覆盖 | 关联文件 | 配套文件 | 序列化使用全局默认选项，忽略每个调用者自己的设置 | 核对调用点是否透传选项 |
| 15 | `nodejs/src/types.ts` L207–230 | 文件内遗漏 | 补丁 | 边界 | 只检查内容块的类型字段，缺少必需属性的元素仍会被接纳 | 比较识别条件和下游读取 |
| 21 | `dotnet/src/Types.cs` L334–344 | 文件未覆盖 | 关联文件 | 边界 | 只接受 JSON 元素，强类型工具结果未走转换分支 | 核对实际运行时对象类型 |
| 23 | `go/definetool.go` L130–133 | 文件内遗漏 | 关联文件 | 边界 | Go 分支仅匹配通用类型切片，常见的具体映射切片无法匹配 | 分别跟踪反序列化和手工构造的值 |

### [jongalloway/DiagramForge #101](https://github.com/jongalloway/DiagramForge/pull/101)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 2 | `src/DiagramForge/Layout/DefaultLayoutEngine.cs` L490–492 | 文件未覆盖 | 关联文件 | 边界 | 注释高度用节点字号，渲染用独立字号，较大字号会超出空间 | 用不同字号核对预留高度 |
| 3 | `src/DiagramForge/Layout/DefaultLayoutEngine.cs` L490–492 | 文件未覆盖 | 关联文件 | 边界 | 布局每条注释只计一行，渲染会展开多行，导致内容重叠 | 构造含换行的标签 |
| 18 | `src/DiagramForge/Layout/DefaultLayoutEngine.cs` L506–509 | 文件未覆盖 | 关联文件 | 边界 | 隔间高度按标签数计算，渲染展开多行后超过边界 | 逐项对比测量与实际行数 |
| 20 | `src/DiagramForge/Layout/DefaultLayoutEngine.cs` L436–441 | 文件未覆盖 | 关联文件 | 状态 | 删除所有隔间后旧的标签中心位置仍被沿用 | 比较首次布局和重复布局 |

### [stuckj/mkvdup #180](https://github.com/stuckj/mkvdup/pull/180)

|标注序号|变更文件与行|初审结果|上下文|失误机制|未命中的问题|应该怎样核对|
|---:|---|---|---|---|---|---|
| 2 | `internal/matcher/matcher_parallel.go` L697–726 | 文件内遗漏 | 关联文件 | 边界 | 覆盖表仅预建当前批次的范围，跨批扩张超出局部记录区域 | 核对分片与完整处理的边界 |
| 5 | `internal/matcher/matcher_parallel.go` L428–479 | 同区间异因 | 关联文件 | 边界 | 批次交界只重试第一个片段，同一首包的后续片段错过补偿 | 枚举含多个片段的边界包 |
| 13 | `internal/matcher/matcher_parallel.go` L160–163 | 文件内遗漏 | 项目 | 状态 | 每批重置局部连续状态，边界同步只恢复视频，音频缺失上批提示 | 对照不同媒体类型的边界恢复 |
| 14 | `internal/matcher/matcher_parallel.go` L126–132 | 文件内遗漏 | 关联文件 | 顺序 | 批次各自更新匹配状态，跨批覆盖没有同步到下一批的记录 | 核对局部结果与合并后的状态 |
