# shared-context 实现 Review

> Review 日期：2026-08-06
> Review 范围：公共治理底座、Route 1、Design Route、User Distillation Route、Public Project Work Progress Route，以及它们的中央服与使用端闭环
> 文档用途：说明当前产品能力、工程边界与验收口径。

## 1. 结论

公共事件与 Route 框架、Conversation Governance Runtime、Generated Asset Repository / Proposal Engine、Artifact Registry、Governed Scope Directory、Route 1、Design Route、User Distillation Route 和 Public Project Work Progress Route 使用同一套身份、权限、版本、任务与回执契约。

`public_project_work_progress` 的 Route、后台抽取、Control Store、Contribution / Verification、Note / Feature 派生、专用查询和六工具 Application Command 最终面已经 clean cutover；整批 Catalog 由一个 expected revision 和一个事务原子提交。使用端已经完成 Codex `UserPromptSubmit` 本地 semantic admission contract（通用合同 + 窄范围高置信预准入提示）→ Agent 完整窗口判断 → MCP `assist_checkpoint.v6` 空 Ticket 首次 plan → Consumption Kernel → 四 Route Adapter → Cross Route Evidence Composer → Notification Decision → Interaction Guidance Composer → `assist_checkpoint_result.v5` response 的唯一链路，并补齐授权 Source Collector / Composer。Checkpoint v6 要求每次交付携带必填单值 `output_use`，把交付用途与 capability、task phase 明确分离；Result v5 再把当前可应用的 `active_modes` 与显式状态变化 `mode_updates` 分离。Hook 不连接 Sidecar，也不创建 Ticket；`assist_checkpoint_directive.v2` 只由 MCP 结果返回。每个成功、no-op、冲突和失败结果都只包含一份 `assist_interaction_guidance.v1`；MCP Description、Directive 与 Result Guidance 共同要求 Agent 围绕用户当前目标转述成人话、默认隐藏内部参数，并把文字、列表、选项、表格、图示或静默应用的选择留给 Agent。它不是第二数据面、固定文案生成器或 Route-specific UI。

语义准入合同、消费编排、Interaction Guidance 与运行时的确定性工程回归已经闭合，但“Agent 是否在真实自然语言下主动判断并先调用 Assist”仍必须用真实 Host 黑盒单独验收。Route 4 的消费与人话交付已有支持性黑盒证据；这不等于语义准入或整套 R403 已通过。剩余工作属于真实产品环境验收：Administrator Codex 黑盒重跑、Cursor Host Probe、Claude Code Host Probe、全新 Agent 回答质量和多人 public project 体验；这些验收不再引入中间协议、固定 UI 或第二条运行路径。Cursor / Claude Code 当前只按 E 级 `explicit_mcp_only` 表述。

### 1.1 当前使用端验收状态

当前使用端判断采用两条独立验收轴：

| 验收轴 | 已有证据 | 当前结论 |
|---|---|---|
| 消费与交付 | R403 v13 / v16 各 1 次合法 Assist、1 个 answer-ready `work_application_view`，结构化 Profile 69/69；最终答案能区分实现报告、Verification 缺口、依赖等待、真实 blocker 与中央可见性边界，并转成人话。 | `PASS_SUPPORTING`；仅证明 Route 4 数据消费与交付层，不关闭整体 R403。 |
| 语义准入与编排 | v14 / v15 0 Assist；v17 超过 300 秒，Agent 先执行目录、Git、全文搜索、文档和 SQLite 查询。当前本地 Hook admission、semantic contract、entry activity 和 MCP 说明定向回归通过，高置信模拟为本地 `MUST_CALL_ASSIST_FIRST`、0 Sidecar / 0 中央访问。 | `READY_FOR_RETEST`；真实 Administrator CLI 尚未重跑。需证明首个实质工具是 `assist_checkpoint_tool`，Assist 前 0 Shell / 文件 / Git / 搜索 / 直接 Route / 其它 MCP / 事实性预答。 |
| R403 整体 | 两条轴尚未在同一份有效真实 Host `run.json` 中同时闭合。 | `READY_FOR_RETEST`；认证或授权未闭合时 Host 侧保持 `BLOCKED_HOST_CONFIG`。 |

v18～v20 不能作为产品样本：v18 在 `CodexSandboxOffline` 中因 TLS `UnknownIssuer` 退出；v19 修复进程级证书后因隔离账户缺少 Administrator 的 `crs` Provider / 认证而收到 401。v20 的精确分支结果为：`v20-continue` 在前置阶段报 `config_missing`，CLI 未启动；`v20-continue2` 的中央健康、MCP mount 和 Harness 自检均通过，但启动 CLI 后仍因 TLS `UnknownIssuer` 退出，0 Assist；`v20-cert` 设置进程级 `SSL_CERT_FILE` 后 TLS 恢复，却收到 `401 Missing bearer`，0 Assist。上述分支均属于 Harness / Host 配置或认证边界的无效运行，状态按 `BLOCKED_HOST_CONFIG` 处理，既不计产品 PASS，也不计产品 FAIL；v20 尚未形成有效真实 Agent turn。

本轮（2026-08-05）补充的是安全回归证据，不是新的 Agent 产品黑盒。中央 health witness 为 HTTP 200、87ms，只证明服务可达。隔离 App Server no-turn / no-MCP v4 与 process-local MCP v5b 均为 `accepted`：两者都使用 `ephemeral=true`、0 turn，并通过严格的前后 state unchanged 校验；v5b 只证明进程级 MCP override 被 App Server 接受，no-turn 阶段 MCP 惰性启动且 mount witness 为空，不能证明 MCP Server 已实际启动或工具已挂载。全程未复制认证文件、未写入真实 Codex Home，也未执行 `reset_all` / `reset_local`。因此它们只证明执行器协议、进程级配置接受和隔离生命周期的安全边界。

本轮确定性定向回归结果为：Assist Runtime / Route Consumption 557 项、Composer / 聚合与注意力 98 项、Handbook / HTTP 79 项、Public Project Work 治理 204 项、MCP / Hook 约 150 项，以及服务/安装边界回归全部通过。2026-08-06 又补齐 R202B 语义 Delta、B02 有变化 Work Delta、R404 中央混合状态、R405 Agent-facing 预览投影与 C05 完成声明协议的定向夹具。上述均为 supporting / deterministic evidence，不能替代真实自然语言准入、首个实质工具顺序或最终人话交付的黑盒验收。工程状态为：R302A、R202B、B02-B、R404、R405、C05 均 `READY_FOR_RETEST`；B02-A 无变化黑盒仍为 `PASS`，C05 历史黑盒仍失败，R405 黑盒仍 `NOT_RUN`；R403-H 保持 `BLOCKED_HOST_CONFIG`，R403 整体保持 `READY_FOR_RETEST`。

同日完成 MCP Agent 表面的独立收敛：Codex、Cursor、Claude 的受管安装统一使用服务端 `consumer` surface，共 26 个工具，并保留 Route 4 `query/read → contribution/verification/participation` 的可达闭包；低层诊断、后台恢复和项目管理员工具默认隐藏。只有 operator 显式设置 `SHARED_CONTEXT_MCP_SURFACE=all` 才暴露完整 43 工具，非法值 fail closed；不再维护 Codex 专属 allowlist 分叉。默认 discovery 连同 Server Instructions 从历史 `210,903` 字符降到 `95,892` 字符，约减少 `54.5%`，显式 all 面为 `122,062` 字符。16 个严格纯读工具声明 `readOnlyHint`，混合本地写入或中央动作不误标；fresh completion 在 discovery、完整 cross-field schema 与 Domain 同时约束为无 Ticket 时空 `plan` 建 Ticket、随后非空 `verify`，并禁止非 verify 携带 `verify_against`。安装回归证明 shared-context upsert 不会改写 Host 的 model/provider/reasoning 或其它 MCP 配置。

2026-08-06 又收口了 3 个跨窗口旧测试断言，不改正式实现：Broker / Sidecar build contract 分别按 v5 / v4 精确验收；Route 1 在 `coalesced_running` 且缺少 Generated 收敛证据时保持 `generated_convergence_unknown`；后台维护单点测试隔离 durable drain，同时证明 owner-control 失败不会阻断 durable / silence / reconcile。`test_service_manager.py` 47 项、`test_setup_and_boundary.py` 72 项均通过。

同日经用户明确授权，先用精确 service instance 身份停止被文件锁占用的 Broker，再原样执行 `ctx dev reset --yes`（Windows 封装脚本 `reset_local_state.ps1 -Yes`）。重置最终成功；两次收口合计只触及本机可重建的 `runtime/`、`queue/`、`logs/`、`cache/`、`resources/`、`resources.local.json` 与 `registry/`（第一次部分执行已先删去 `resources.local.json`，第二次在解除文件锁后完成其余 allowlist）。`team-broker` 中央数据、工作区注册、身份、设备、配置、策略和认证均未删除。Broker (`clean_cutover.v5`) 与 Sidecar (`clean_cutover.v4`) 均重新加载，Assist Hook runtime 为 `ready`，保留文件 SHA-256 与重置前一致；Broker health 为 `ok`，Sidecar 启动与事件/快速 Artifact 同步为 `ok`，其整体 health 后续因 durable Route / service-reconcile 尚有可重试工作而明确显示 `partial`，没有进程崩溃或隐藏失败。按保留的 workspace 注册执行幂等 enable，并执行一次显式 Route 1 index：本地索引完成，中央项目与 Artifact 数据仍可见；由于本轮没有新的 Generated 收敛证据，index 按契约返回 `generated_convergence_unknown`，不把它误报为已收敛。重置前留下的 10 条中央 Artifact grant directive 当前以 `retryable / artifact_grant_local_record_missing` 暂存，安全地不 ACK、不伪造授权；只读对照确认当前 Registry 已生成新的 `lart_*` 身份，旧指令不会靠重复轮询自愈。它们不是服务崩溃，但属于 reset 后的 stale/orphan grant 恢复缺口，必须在 Artifact 专门窗口基于 canonical resource/digest 做受权 rebind、新 grant 或撤回旧 directive。

## 2. 用户现在得到什么

| 能力 | 当前结果 |
|---|---|
| 项目上下文资产 | Agent 可以发现当前项目中真正有用的 Project / Cursor Rule、Workflow、Codex / Cursor / Project Skill、Context Note / Asset；文件、模块、阶段等适用 fence 通过后，消费端直接形成步骤、前置条件、检查项和 action delta。本地优先使用原生文件工具，中央只登记安全 Manifest 与索引。 |
| 设计演进 | 从受控聊天投影与可信 Artifact 变更中维护产品、技术和美术持久设计对象，回答“当前方案是什么、为什么这样设计、某模块为什么改变”；Design Watch 只返回可复核 revision 的真实语义 Delta，Agent 报告的代码事实还要经 Sidecar 重新读取正式依据才形成冲突。 |
| 用户蒸馏 | 将 owner 的工作术语、判断框架、领域方法和协作约定沉淀为可修订、默认团队可见的独立卡片；关闭 Route 3 权限即可统一关闭非 owner 消费。 |
| 公共项目工作进度 | 围绕 public project 的 Workstream / Feature / Work Package 提供原子 Catalog、Contribution、Verification、Participation、exact query/read、三层 Focus、Work Pulse 和 Completion Gate；自动化契约与事务验收已通过，仍需真实多人场景校准体验。 |
| 跨 Agent / 跨设备 | Cursor、Codex、Claude Code 共用稳定 Source / Artifact / Generated Asset 身份；中央以权限过滤后的 catalog、change feed、exact revision 和 receipt 收敛。 |
| 按需使用 | 搜索先做权限与工程候选过滤，再在小候选集内判断；读取固定到 exact revision、hash、scope 和 grant，不把整库内容注入 Agent。 |
| 低压力主动辅助 | Agent 在关键检查点提交有界任务声明；Sidecar 复用 Context Lease，只在动作价值成立时消费。跨 Route 只比较显式可比较事实，不从文本猜冲突；用户可见性由独立 Notification Decision 和任务级 AttentionPolicy 控制，静音不删除 Agent 上下文。组合完成后，唯一一份 Route 无关的 Interaction Guidance 把交付收敛为 `silent / answer / apply / warn / ask / explore`，禁止 Agent 原样转发 payload，同时不写死 UI。 |

治理端允许慢、允许合并高频机会事件，也允许在预算恢复后继续；使用端只读取已经提交并建立索引的版本，不等待后台重新治理。

## 3. 公共底座

### 3.1 事件与 Route

事件只描述“发生了什么”，不携带 Route 动作。`EventDefinitionRegistry` 统一事件名、schema、隐私分类和 producer authority，`RouteRegistry` 负责订阅，Dispatcher 不引用具体 Route。

窗口长时静默是通用事实 `agent_window_long_silence_observed.v4`。Window Runtime v11 默认在可靠窗口静默 1800 秒后产生，持续静默最多每 21600 秒重复一次，只在最近活动后的 24 小时 horizon 内生产；之后由低频 `service_reconcile` 补偿。Sidecar 默认每 300 秒做一次轻量检查，但 timer tick 不是 ContextEvent。窗口和 session reliability 只接受生产入口显式传入的布尔 `true`；缺字段、字符串或其它 truthy 值一律不能被推断为可靠。每个可靠窗口绑定单调 Conversation Inbox checkpoint；长静默 authority 固定窗口 episode、Inbox ref/high watermark、activity generation、silence period 和 facts digest，只授权读取该窗口截至冻结游标的切片。authority 位于 payload 外，generic emit 即使伪造完整 payload 也会被拒绝；Dispatcher 在派发前和 Route 执行期间持续复核 claim、lease 与全部冻结事实，任一变化都禁止后续提交。

已经准入且 retry_at 到期的任务不靠伪造事件恢复。公共维护循环通过 `RouteRegistry.durable_work_routes()` 找到实现 `drain_due_work()` 的 Design / User / Progress Route，按持久 workspace 公平游标，在 Window background admission、policy 与 lease fence 下直接 drain；不写伪造 ContextEvent，也不使用事件节流代替 durable retry。Design / User / Progress 均声明 window partition aware：公共 scheduler 只把可靠 active / unknown 的精确 origin window 作为排除集传入 due / claim，其他窗口与保守历史 / detached work 继续；处理期间该 origin 重活跃时，Runtime 原子归还其尚未提交的 Projection batch，并保留已落盘 Route stage。精确 origin 解析、guard 绑定和任务分组统一由 `plugin/route_window_partition.py` 提供，Route 不再各自复制。无法归窗的匿名 operation liveness unknown 与未采用该能力的 Route 仍按 workspace fail-closed。各 Route 仍独立决定 history reconcile、绑定材料、projection 和 LLM 的准入；durable drain、长静默与 `service_reconcile` 共用最多 300 秒 deadline，deadline 到达后显式返回 deferred workspace / route。Route 1 不实现 durable 接口；Progress 使用 240 秒时间片和 125 秒最小启动余量，并与 Design / User 一样只排除当前可靠 active / unknown 的精确 origin window。

window identity 不包含 cwd，同一窗口可关联多个 workspace；observed-order CAS 阻止乱序 start 覆盖新 terminal。可靠窗口重新活跃只失效该窗口旧 generation 的静默 claim / 未提交 Projection，不暂停 sibling window；可靠 active 超过 2 小时只会转为 unknown，不会按 TTL 假装 idle。普通匿名活动保守抑制 4 小时，匿名 operation start 永久对 workspace fail-closed。用户可通过 `inspect -> exact target + generation -> confirm -> status` 显式确认崩溃窗口已经结束；known-active 不可清除，确认与 durable receipt 在同一事务提交并写审计。

### 3.2 Conversation Governance Runtime

公共 Runtime 的控制库使用 `conversation_governance.v8`，统一提供 Route-neutral preview 与由 projection profile 注册的 Route-owned triage，并提供：

- 稳定 Source Catalog、受保护 locator vault 和 authenticated attribution；
- Route 独立 projection profile、consumer binding、cursor 和 processed outcome；
- 不可变 `window_governance_slices`，把 origin window、activity generation、Inbox cursor upper bound 和 work episode 传播到 Projection 与 durable task；
- adoption、backfill、catch-up、incremental、coverage 与 source unavailable 状态；
- 批处理、预算、任务 lease、过期回收、WAL、processing unit 和 Effect receipt；
- 当前窗口 `conversation_inbox.v3` 与跨 Agent Resolver；user role 仅接收 `input_origin=user_authored`，产品内部推荐、系统注入与 connector / agent 生成输入在持久化前拒绝；失败不推进 cursor，重放不重复副作用。

Design 首次接管最近 30 天的可靠历史；User Distillation 首次接管最近 30 天的 owner 工作表达。User 证据文本仍只包含 authenticated owner 消息，assistant final / summary 只以 `context_only` 帮助解释 owner 的确认对象，不能独立成为 claim。当前窗口 Inbox 正文采用 14 天 retention。原始聊天正文不进入 ContextEvent、audit、diagnostic 或中央服。

跨 Agent 历史发现按 Resolver 注册顺序使用持久候选游标，每次最多解析 200 个 transcript；首个有界页面完成 bootstrap，未穷尽时一小时后续页，穷尽后每 24 小时低频发现新来源。普通交互事件只写 marker / durable pending，不枚举历史也不运行治理 LLM；两次 discovery 之间的 reconcile 只刷新已绑定来源和 Hook Inbox。

同一真实会话可能同时由 native transcript 与 Hook Inbox 提供。公共 Runtime 只在 `logical_conversation_identity_refs` 中可信的 opaque `native_transcript / session / window` ref 相等时把跨 surface 记录折叠为一个逻辑会话 cluster；source metadata 固定记录 `logical_conversation_cluster_ref`、`logical_conversation_cluster_basis`、`logical_conversation_cross_surface_verified` 与 `logical_conversation_cluster_alias_refs`。User projection / evidence 的 `cluster_id` 只取 opaque canonical cluster，并携带 `cluster_alias_refs`，不携带原始 transcript、session、window 或路径。可靠关联晚于 Evidence 时，Runtime 写入 owner + workspace + Route 隔离的 durable `logical_cluster_repairs`，User Store 原子重映射 alias cluster、重算卡片门槛并幂等完成；它不做全局内容去重，因此相同表达发生在两个独立任务时仍保留两次真实观察。

同一 logical cluster 的历史工程 chunk 共用一个 durable work episode；chunk、Admission safe slice 或重复静默都不能虚增 Route 3 的独立 Evidence 数量。在线 episode 由 activity generation + silence period 确定，历史 episode 由 cluster + source generation 确定，当前不声称已按语义切分真实工作阶段。Route 2/3 先在本 endpoint 收敛再上传：Design 将 Window Projection 的 Admission stage 持久化，再按 governed object / matched resource keyed lease 基于最新 head 提交本机 Note revision CAS 与 Proposal；User 将 durable episode boundary 的 Evidence 按 candidate/card keyed lease 做集合并集、Deep 和 revision CAS 后提交。中央只处理跨 endpoint canonical 合并，不替代本机跨窗口聚合。

policy 或 adoption epoch 变化会在一个事务中取消旧 pending / retryable / running task；commit 前再次复核 epoch。terminal、expired 或 cancelled task 清空 projection payload，Inbox 与投影 retention 由 Sidecar 后台主动维护，不依赖新的 capture 事件。

同一批 projection 由后台 heartbeat 逐项续租；某个 sibling 已正常 completed、主动回到 pending / retryable 或被 superseded 时，只表示该任务主动释放 lease，不会误判整批 lease 丢失。SQLite 短暂 busy / I/O 异常由 heartbeat 下一 tick 重试；只有任务已经被 `lease_expired_reclaimed` 等事实证明由其他 worker 回收时，当前处理才以 lease lost 停止。这样慢 LLM 不会在 300 秒后被重复领取和重复消费。

### 3.3 Artifact Registry

Artifact 表示可由授权事实源回读的外部文件；本机与中央 Registry 当前唯一 schema 分别为 `local_artifact_registry.v11` 和 `central_artifact_registry.v13`，不复制文件身份，也不把路径当身份：

- 本机一个随机 `lart` base 只保存物理身份、必填 `file_identity_key`、稳定 full digest、binding、版本与 lifecycle；唯一 file-id 且旧 locator 消失或严格复核的 case-only rename 保留 lart/binding 并升 revision，旧 locator 仍存在的 copy/hardlink 新建 lart；同 digest 但文件身份或稳定读取元数据变化也升 revision。Route 1 尚无精确 Project scope 时建立 authority 为 `local_workspace_artifact_view.v1`、ref 为 `local-workspace-view_*` 的本机 `aview`，只允许创建它的 endpoint、owner 与当前 workspace 发现和使用；它不是 GovernedScope，也不产生中央 Command。同一 endpoint 的 `workspace_id ↔ resolved root` 双向不可重绑，dismiss / re-enable 复用原绑定；
- 中央一个 `cart` base / source binding 对应同一外部 Artifact，每个 Route / Scope 使用独立 `cview/revision`、grant 与 terminal receipt；
- Design 当前方案的父 cview 只描述父源文件；子方案使用独立 cview，并由中央 `artifact_design_memberships` 按同 governed scope、exact parent object key 和相同权限版本聚合到父搜索对象。子方案变化只刷新父搜索投影，不推进父文件 revision；子方案不建立独立搜索文档；
- `resources.local.json` 只保存 owner-private 的可重建 base 投影，SQLite view 才是 Route 语义与权限真相；裸 `lart/cart` 均不可发现或读取。搜索和读取返回明确 view selector，多视图 `cart` 直接读取会 fail-closed；
- 中央 `artifact_search_documents / artifact_search_partitions / artifact_search_postings` 与 cview 发布、grant 变化、更新、撤销处于同一 SQLite 权威事务；posting 只保存一次 `token -> cview`，权限另存 `partition -> cview`，新增 grant 不复制整套 token。一个 cview 只进入与当前 cview revision、cart revision/digest exact 匹配的 active grant scope partitions。共享 scope partition key 固定包含 `scope_ref + acl_version + lifecycle_epoch`，ACL 或 lifecycle 推进后旧 partition 不会占用当前授权窗口。query 最多 24 个 term，token 与空查询都固定最多召回并 exact 检查 256 个 cview candidate，响应回显 budget、scanned 与 `truncated`；
- `artifact_steward_jobs` 在 Artifact Command 的同一事务按 exact cview revision 排队；确定性 Artifact 发布先返回 terminal receipt，中央 LLM 异步写 `artifact_steward_projections / artifact_steward_actions`，失败 durable retry。投影只归一目录类、摘要、标签、意图、例子、适用边界、推荐理由、风险、重复和维护建议，不修改 cview Manifest、cart/cview identity、digest、grant 或 ACL；
- Artifact 不再双写 Generic `resources / projects / users / capabilities / timeline / indexes/search` 文件。Broker 在响应层合并 Artifact SQLite、Generated 与 Generic 三个平面；
- Route 1 未先收录某个方法组件时，User Route 仍可从真实引用建立 metadata-only Manifest；
- 同一文件的 Route 1 project view、Design view 与 User owner-private view 共享 base/source binding，但权限绝不取并集；中央不保存正文、patch 或绝对路径。

旧 `ctx artifact`、`discover-personal`、`LocalSourceReader.manifest_for_file` 及其 generic file writer 已删除。外部文件只能由授权 Route / Resolver 形成 observation 后进入 Local Artifact Registry；`allowed_personal_asset_roots` 只是回读授权，不启动目录扫描。generic publish 在 Sidecar 与 Team Broker 两层拒绝 Artifact identity。

`local_file / owner_local_file` 不被冒充或适配为 Artifact：generic ingress 对它们单独 fail-closed，Sidecar 不再提供 generic file reader。Artifact 由专用 Registry 解析：同一 owner endpoint 的当前工作区返回相对路径，其它已登记工作区返回经 Workspace / PolicyGate / locator vault 校验的绝对路径，两者都交给 Agent 原生文件工具；Agent 沙箱拒绝跨工作区路径时显式增加目录权限。只有其它电脑的 exact view + grant 才进入中央 owner-side read-through。

Artifact Command ingress 按 operation 与 route_scope 闭合 command、Manifest、content index、route claims 和 installation proof；Design Proposal ingress 闭合 envelope、route payload、design object、Manifest、revision ref 和 artifact members。两者都在 pending/command row 前拒绝未知字段、raw chat、reasoning、locator、绝对路径与越界 payload，失败请求不留权威状态。

中央 Artifact Command 的非终态现为完整 durable 状态机：每次状态切换推进 `status_cursor`，claim 推进 `attempt_count`；普通失败按 30 秒起、3600 秒封顶写指数退避 `retry_at`。`review_required` 固定生成 `review_id / review_reason / review_deadline_at`，默认 7 天，到期由 status/list/claim/recover/resolve 收敛为 rejected terminal receipt。review accept/reject、submitter withdraw 与 maintainer/admin cancel 均以 `expected_status_cursor` CAS；accept 还会重新解析原 endpoint 与 operation-specific 当前 GovernedScope。HTTP、公共 Client 和单一 MCP `manage_artifact_commands` 入口均已闭合，list/status 不返回 retained payload，未终态 receipt 返回 `not_ready`。v11 对业务表列集合做 exact 校验，任何旧 schema 或夹带旧列的同版本库都直接拒绝。

中央读取 capability 固定 `cart + canonical record revision + cview/revision + source endpoint aview/revision + source binding/revision + route_scope + governed_scope_ref + grant_scope_ref + operation + full digest`。`governed_scope_ref` 是 view 自身范围，`grant_scope_ref` 是本次授权范围，二者独立。Route 1 本机 view 则固定 `aview/revision + local_workspace_artifact_view.v1 + local_workspace_view_ref + current workspace`，不携带 governed scope；bare base、stale view、authority/ref 不匹配或两种 selector 混用均 fail-closed。

### 3.4 Generated Asset 与 Proposal

Design Note 和用户知识卡是不可由外部文件重建的正式生成资产。公共 Repository 为每个正式 revision 保存不可变完整 Markdown，并用 named heads 选择 owner、owner-confirmed 或具体 shared grant 当前可见的 exact revision。

User Distillation 的 `owner-confirmed` 只是一项可选审阅事实，不是正式化或消费门槛。完整展示的隐性工作流或多个独立 work episode 中重复出现的模式可以形成 `inferred` 卡；formal + clean exact revision 在 `distill_enabled=true` 时自动发布到 owner-team Handbook，关闭后非 owner 搜索与读取立即失效。

中央 Generated 事实统一位于 `resources/generated/{canonical_resource_id}/manifest.json`、`heads.json`、`revisions/*` 与 `revision-access/*`；根级 `resources/{id}.json` 只属于通用 Context Resource，不存在 Generated 兼容读取。通用 Resource、Artifact cview、Generated Design 与 User Knowledge 分别使用 Generic immutable `acl_search.sqlite3`、Artifact SQLite postings、`indexes/generated-route-search/design_thinking/*` 和 `indexes/user-handbook/generations/{generation}/postings.sqlite3` 四套隔离的召回平面；索引不是权限事实源。Generic 搜索唯一 schema 为 `central_search.v9`，Design Generated 唯一 schema 为 `generated_route_search.v9`；二者都使用校验完整后原子切换的 immutable generation，不读旧 pointer / generation。所有持久索引共用 64 terms/document、16 terms/field 的稀疏契约：中文无单字和任意 5～8 字子串，只保留完整短词与 2/3/4-gram；英文只保留完整 token。一级召回以标题、tag、intent、问题类型和 object/module key 等强字段为主；Artifact 还索引 Central Steward 的 summary、examples、recommend reason 与 applicability，使治理增强词能够进入候选召回，正文摘录仍只用于展示和二次排序。Generic、Artifact、Generated、Handbook 都把 posting 与 permission partition 拆开，新增权限不复制词元。Generic v9 在授权 resource partition 内执行 `240 + 1` 有界 postings 查询，隐藏资源既不占候选预算也不进入 hit count，候选再按当前 Manifest ACL 复核。Generated v9 的 workspace / project 查询只访问 `required_governed_scope_refs` 对应的 `scope:{ref}:acl:{version}:lifecycle:{epoch}` partitions，不从全局 shared 召回其它项目后再过滤；generation 只保留 active + 最近两个旧版本。Artifact、Generated 和 Handbook 的共享 scope partitions 都包含 scope ref、当前 ACL version 与 lifecycle epoch，旧授权 partition 不会挤占当前授权的 256 candidate 窗口。所有 query 入口统一限制原始 query 最多 2000 字符、工作词最多 24 个；durable audit / diagnostic 只保存 `query_hash`（`sha256:` + 64 位十六进制）、`query_length`、`term_count`，不保存 raw query。Design Generated 与 Handbook 全请求固定 256 candidate budget，并回显授权分区内的 scanned、total hint 与 `truncated`，候选返回前仍复核当前 canonical head、revision/hash、grant 与 scope。Handbook v11 由 `indexes/user-handbook/state.json` 指向全局 generation；Route 3 canonical 只把与 owner-team ACL partition 精确一致的唯一 active `latest_shared[grant_id]` 当前 revision 建成 `hdoc`，并索引人物差异和跨项目适用场景，不建立中央 owner-private 或 `latest_owner` 兼容文档。来源案例只作展示，不进入一级召回词。共享查询使用带 ACL version 与 lifecycle epoch 的 owner-team partitions，返回前还复核 Route 3 权限。历史 revision 不进索引，但未删除时仍可 exact-read；本机 Handbook v6 由 Sidecar 直接查询，不经过中央 HTTP。

Generated 主搜索采用显式 route allowlist，当前只有 `design_thinking`。User Proposal commit、单卡 Owner Control 与多卡原子 control batch 都不读取或写入 `indexes/generated-route-search/user_distillation`，也不创建空 pointer；User 只维护 canonical catalog/feed 与全局 Handbook v11 postings generation，不存在全历史聚合 document、per-owner Handbook JSON、旧 reader 或兼容 fallback。

Owner 的 User 使用端不是“中央在线才可用”。Sidecar 维护 owner-only `local_user_handbook_index.v6`，从当前正式 local heads 构建 compact SQLite；document 除常规强关联字段外还保存 `person_specific_delta`、`transferable_application_contexts` 与 `origin_examples`。搜索路径只读，不同步扫描 Generated Repository，也不在请求时重建；旧 schema 直接 unavailable 并由维护入口重建。启动、后台 maintenance、Owner command、sync 后维护负责失效和重建。Sidecar 将本机与中央结果按相关性融合，并统一返回闭合 `user_handbook_read_selector.v1`：`source=local` 固定 local id/revision/hash，`source=central` 固定 canonical id/revision/hash/scope/grant。中央当前 canonical 与本机旧 canonical-base branch 冲突时中央优先；中央不可用时，本机 exact card、解释型消费和本机 Method Component 仍可读取，但融合响应为 partial，本机候选明确标记中央及 canonical 新鲜度是否尚未核验。

`/resources/search` 用 `source_statistics.generic / artifact / generated` 逐来源报告 status、reason、retryable、candidate budget、scanned、truncated 和 index kind（240 / 256 / 256）；Generated 另带 total hint，顶层 `truncated` 只做三来源 OR，不再暴露 Generic 专属计数冒充跨来源总量。任一来源非 ok 时顶层为 partial，同时保留健康来源结果。

Generic、中央 Artifact、Design Generated 与 Local Generated 推荐统一返回闭合 `exact_resource_selector.v1`，分别固定 Manifest/content digest、cart+cview+record/view revision+scope+digest、canonical revision+scope/grant+digest、local revision+digest。Route 1 local-workspace 候选另行固定 `artifact_view_id / artifact_view_authority / local_workspace_view_ref`，并保持 governed `artifact_scope_ref` 为空。MCP、Sidecar HTTP 与 CLI inspect / access check / read / pack 原样透传 selector；CLI 同时接受 JSON 和 `@path`。中央资源缺 selector 时 fail-closed，stale selector 返回明确 `stale`，Artifact summary 与 owner 自读 canonical cview 也必须先经中央 exact 复核；Context Pack 保留 skipped 状态和原因，绝不静默前进到新版本。

Generic `central_search.v9` 在 Steward 首次覆盖 `content_index` 前，把 producer 提交的有界 `summary / tags / intents / examples` 固定到 `central_source_content_index`。search doc 同时索引 producer evidence 与治理后的字段；Central Steward 可以归一表达，但不能抹掉最初让资源可发现的证据，也不能把原始正文塞进该字段。

本机 local revision 与中央 canonical revision 是两条时间线。Proposal 固定携带 canonical base revision / hash；中央通过 CAS、rebase、review、terminal receipt 和 binding 收敛，并通过分页 catalog 与 change feed 支持新设备恢复。系统不依赖 `latest / previous` 事实文件、diff 链或 `revision=0` 魔法读取。

Design 装配根向 `DesignGeneratedRouteStrategy` 注入 `CentralDesignCanonicalDecider`。Strategy 唯一实现位于 `shared_context/central/design_strategy.py`。Decider 再次按 Proposal ACL partition 复核 current / top-K candidates，通过 Repository 读取 exact canonical revision，并调用 `design_canonical_decision.v1`。LLM 只能在输入候选中选择 target；`evolve / supersede` 只允许完整正文候选并必须返回完整合并 Markdown，`duplicate` 只 bind 现有候选，`new / conflict` 不带 target。identity、scope、ACL、revision/hash 与证据集合由工程层控制。LLM 不可用、非法响应或越界 target 时 Proposal 保持 retryable，不使用 `current is None` 的确定性 fallback。

中央与插件共享的纯契约不放回任一业务包：User 知识闭集在 `shared_context/contracts/user_knowledge.py`，方法组件绑定 / hash 在 `shared_context/contracts/user_components.py`，Generated Proposal transport hash 在 `shared_context/contracts/generated_proposal.py`。中央包不 import `shared_context.plugin`，插件包也不 import 中央实现。

语义决策除了 Proposal base，还固定它实际读取的 `observed_target_revision/hash`。提交前 target 已被并发推进时，整个决策以 stale 失败并 durable retry；不能把基于旧正文的 merged content 直接提交到新 head。Design member 读取使用 `design_member_read.v2`，把单次响应分页完整性与 continuation 纳入闭合成功响应；Generated 正文使用 `canonical_generated_exact_read_response.v1`。两者都逐项 echo selector，availability / denied / stale 响应不能夹带正文、matches 或 lines。

Design / User 写入 `resources.local.json` 的 generic Manifest 仅是本机只读检索投影；Sidecar generic publish/revoke 与 Team Broker generic ingress 均按 `source_type / manifest_kind / identity_kind` 拒绝生成资产，不能绕过 Generated Proposal 或 Owner Control。

### 3.5 Principal、Scope 与提交一致性

所有中央请求先由 transport 绑定 `AuthenticatedPrincipal`，不能相信请求 body 自报 owner、endpoint 或 scope。`Governed Scope Directory` 统一 owner-private、project、team 等 scope 的 access principals、ACL version 与 lifecycle；身份和协作成员事实仍由各自目录维护，未登记或无权的 scope fail-closed。

普通 workspace setup 只写本机 Workspace fact 与 durable `workspace_enabled`。独立事件 worker 在 endpoint ready 后调用项目服务，确定性创建或刷新一个默认当前团队可访问、治理状态为 private 的 project，再同步中央 scope snapshot并派发订阅 Route。`governance_state`、协作成员和 `access_principals` 是三个独立维度：private/public 驱动治理策略，成员不参与鉴权，访问限制走独立操作。该链不能提升 public 或挂 official resource，project scope 也不依赖某个 Route 或 LLM 猜测。

Scope 存储物理隔离：中央 authority 只位于 `team_root/governed-scopes`；Sidecar 只读写 `local_root/runtime/governance-sync/governed-scope-replica`。project / team 等共享 scope 只能来自已认证、分页且固定 `source_catalog_revision` 的中央 snapshot；本机可以由已认证且不可重绑的 Identity 确定性建立同 owner 的 `owner_private_professional` fallback，但不能扩大成员或 ACL，中央登记后再由 snapshot 收敛。Route、workspace path 与 LLM 都不能把 replica 反向写成中央 authority。

endpoint 首次登记使用低心智自动流程：deployment bearer 作为受控团队安装的首次接入 authority，`setup_identity` 或 workspace 事件 worker 提交本机已确定的 `user_id + team_id + local_device_id + endpoint secret`。中央在同一状态锁内原子创建 `authenticated_endpoints.v3` 记录；精确重复请求幂等，任何 owner、team、secret 或旧 schema 冲突均 fail-closed，不提供兼容读取。当前 clean-cutover 不以清空本机状态作为处理方式。后续 Sidecar 固定先以 endpoint id + secret 调用 authenticated status refresh，只有中央明确返回 endpoint 未登记时才自动注册。中央不可用或配置错误时，identity setup 明确降级；workspace setup 仍完成本机启用并返回 `pending_background`，由事件 worker 持久重试中央收敛。系统不存在人工签发、复制或临时保存首次登记凭证的流程。

本机 Identity 第一次创建后，`user_id + team_id + local_device_id` 是不可重绑的 authority；后续 setup 只能更新 display name。需要更换 owner 或 team 时必须使用另一份 local state，不能复用旧 endpoint。首次注册的读、校验和写处于同一个跨进程锁内。

Central Commit Coordinator 将 canonical revision、head、Manifest、搜索 generation 和 receipt 作为同一提交边界处理；崩溃恢复不能暴露半提交状态。

中央 Artifact、Generated、User Control / Knowledge 与 Commit Coordinator 的权威控制状态使用 SQLite WAL；JSON / Markdown 文件只承担目录、正文或可重建投影，不再把单个 JSON 文件当作跨进程事务数据库。

### 3.6 中央服数据面与目录生命周期

中央服不是单一数据库，也不再提前创建一棵空产品目录：

- Artifact Plane：`artifact-registry/artifact-registry.db` 是 identity、binding、cview、grant、command、receipt、feed、搜索和 Artifact Steward 的唯一权威；
- Generated Plane：`transactions/generated-commits/control.sqlite3` 提供原子可见性，正式正文、revision、head、feed、Proposal 和 search generation 是不可变或受 CAS 控制的文件对象；
- Generic Plane：`resources / projects / users / capabilities / overview / indexes/search / timeline` 继续承载 Generic Resource 与其 Central Steward 功能。

`ContextPaths.ensure()` 只保证 team root，不预建中央业务子目录；Generated staging/object store、catalog snapshot、Generic view/search/timeline 等均在首次真实写入时创建。Artifact/User/endpoint/scope 等启动即需要的 SQLite 或 authority 文件仍会存在。删除空目录和重复投影不删除任何中央能力；目录不存在只表示该数据面尚无对应数据。

中央后台拆成两个独立 Worker。Fast Worker 默认每 1 秒、每批 100，只提交 Artifact Command、terminal receipt、初始确定性搜索文档和 Steward 入队，不调用 LLM。LLM Worker 默认每 2 秒、每批最多 32，Generic Steward、Generated Proposal 与 Artifact Steward 共用全局有界线程池，默认并发 8、最大 32。Generated Proposal 跨 owner/project ACL partition 并行，同一 partition 内串行完成语义判断，后一个 Proposal 因而能看到前一个新提交的 canonical head；lease 按本轮槽位、实际配置的中央 provider timeout 和每项 10 秒提交余量动态扩展，不能在分区等待时过期。三类 LLM 工作可并行，但最终提交仍受 lease、SQLite 短事务、版本复核、CAS 与 superseded 检查约束。任一分支有 retryable / quota-deferred 工作时返回 `status=partial + partial_reasons`。Broker `/health.background_maintenance` 分别报告 `fast` 与 `llm`，同时返回 Artifact / Generated / Generic 三数据面的 storage status。

统一搜索也按数据面显式保留故障：`/resources/search` 返回 Generic、Artifact、Generated 的 `status / reason / retryable / budget / scanned / index_kind`，`/resources/search-meta` 返回同三面的状态、原因、retryable、catalog/permission version 与 index kind。任一数据面不可用时顶层为 `partial`，健康数据面结果仍可返回；`/users/inspect` 对 Generic、Artifact、Design、Handbook 使用同一规则。partial 响应不写入本机搜索缓存。Owner Handbook 中央分支不可用时，本机结果仍可返回，但融合结果为 `partial`，并在本机候选标记中央及 canonical 新鲜度尚未核验。

Generic Steward job 的唯一 schema 是 `central_maintenance_job.v2`，必填 `attempt_count / retry_after_epoch`。失败按 30、60、120 秒递增并封顶 3600 秒；LLM Worker poll 只检查到期 job，不会用轮询频率重复打 LLM。单轮 Generic 最多处理一个 `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE` 批次，不能先串行耗尽 Generic backlog 再轮到 Generated / Artifact。Steward 调用前保存完整 Resource + matched Project token，调用后在文件锁内重新读取并 CAS；更新中的新版本保持 retryable，已撤回资源闭合为 inactive，旧结果不能复活或覆盖新事实。

本机 Sidecar 另有默认 2 秒的 Artifact 快速同步 Worker，只同步 command、receipt、grant、feed 与 binding，不运行 Route、Conversation 治理或 LLM；它与 300 秒的通用后台维护互不等待。`/health` 以锁保护并分别快照 `startup_triggers`、`background_maintenance`、`fast_artifact_sync`，上卷已经产生的 `partial / error`。未配置 identity 仍可作为等待 setup 的健康服务返回 `ok`，不是后台故障。因此快捷工具和 doctor 必须读取这些结构化状态与 setup 状态，不能只看 HTTP 可连通就宣称业务链路已就绪。

Broker / Sidecar `/health` 同时发布 service contract、`shared_context_clean_cutover.v4` build contract、包版本和完整 schema map；map 的 key 集合和值都必须 exact 匹配，缺项或多出旧项同样要求重启。Sidecar map 除 User state v17、Handbook selector / local index、Design member、Generated exact-read、LLM budget、event admission、owner read capability、authenticated endpoints 与 user owner sync 外，还显式覆盖 Route 4 本机状态、Sidecar 运行契约 `assist_runtime_local.v14`、SQLite Store authority `assist_runtime_local.v13`、`assist_task_aggregate.v8`、`assist_team_method_focus.v3`、`professional_lens_mode_payload.v2`、`professional_lens_view.v3`、`assist_professional_lens.v3`、`assist_active_mode.v3`、`assist_mode_update.v2`、`hook_governance_ingress.v5`、Native Hook wire、`assist_host_capability.v2`、`assist_checkpoint_result.v5`、`assist_interaction_guidance.v1`、attention、Catalog Source Collector / Composer 及其两个本机权威库。v14 与 v13 分别属于 health / schema map 和持久化 Store 层，不能机械统一。Assist 的 Application Cursor v3、Mode Instance v2、Evidence Binding v5、Context Lease v4、declaration-side Applicability v2、source-side Applicability v1 与 Evidence Subject Coverage v1 通过 Aggregate 的闭合 schema 校验，不存在旧 reader/default；旧版 Route 3 focus 同样没有 reader、默认值或兼容分支。Broker map 同时覆盖 Public Project Work control / index / projection、六工具 Application wire、selector、Work View Token、continuation v2 与 Assist delta request / response v5；两端还把 exact Shutdown request / response wire 纳入 map。`ctx doctor` 必须先比对 contract；旧进程 fail-visible，不能因为端口可连通而显示 ready。Generic storage health 只返回 maintenance 已发布的 O(1) immutable-generation hint，不调用 `list_resources()`、不遍历 authority、也不修索引。中央 LLM doctor 是认证的 Broker HTTP 操作，默认只检查 Broker 进程实际加载的配置，`--check-llm` 才由该进程执行最长 15 秒的真实 ping。

### 3.7 共享 LLM 执行预算

额度能力完整保留，但产品默认是 `llm_budget.enabled=false / unlimited`。不限额只跳过 endpoint、workspace、Route cycle、owner-day、explicit owner 和中央 owner-day 的累计额度拒绝；SQLite charge / reservation / inflight / settlement / replay receipt 仍完整执行。后台事件 300 秒、显式刷新 900 秒、单请求 timeout、批大小、cards 数量与字段长度等稳定性边界不受该开关影响。

`ctx config llm-budget unlimited` 与 `ctx config llm-budget limit [各额度参数]` 可实时切换，无需重启。启用限额后沿用原默认值：endpoint 128、workspace 48、`explicit_refresh` 预留 16 / 8；all-workspaces 维护达到时间或 endpoint 额度后从 durable round-robin cursor 续跑。预算配置以本机 `config.json` 为事实源，运行中的 Sidecar / Broker 在调用前读取。

切换 unlimited 后，本机 Conversation Runtime 会立即释放未来 retry time 内的 `llm_quota_exceeded / quota:llm_quota_exceeded` 工作，中央 maintenance 同样立即释放 `quota_deferred:*` Proposal；deadline、provider、schema、authorization 等 retry 保持原计划，不借额度开关改变失败语义。

启用限额时，User Distillation 自身的每 cycle call/token reservation、owner 每 UTC 日 32 次自动调用和 8 次显式 owner draft 是叠加的更严限制；任一层拒绝都不会把“尚未请求 provider”误记成未知调用。不限额时这些 reservation 继续用于幂等和调用状态恢复，但不因累计量拒绝。

本机 LLM 拒绝拆成 `LLMQuotaExceeded` 与 `LLMDeadlineExceeded`；Sidecar 分别返回 `quota_deferred_workspace_ids / llm_quota_exhausted_reason` 和 `deadline_deferred_workspace_ids / llm_deadline_exceeded_reason`。User processing unit 使用 `failure_class=quota|deadline` 与稳定 code；中央 quota Proposal 只使用 `phase=retryable + last_error=quota_deferred:*`，不再有额度专用 phase。切换 unlimited 后中央 maintenance 立即释放旧 quota retry，不等待原退避到期。

Design 与 User Distillation 都是后台治理，不继承 Route 1 交互式抽取的 8 秒 provider timeout；Design 本机默认单次 120 秒，User Admission / Deep 本机默认单次 180 秒，并继续受后台 300 秒 / 显式 900 秒总维护时限限制。中央 Design / User canonical 需要生成完整 Markdown 与严格 projection，默认单次 180 秒；Generic 短治理仍保持独立短时限。插件端与中央端所有 HTTP JSON / LLM 响应统一按完整请求总墙钟计时，分块读取前把剩余预算重新施加到 socket；不能把 `urllib` 的单次 socket operation timeout 当作整份 response deadline。慢 body 必须在配置时限内闭合为 `http_response_deadline_exceeded` 并进入 durable retry，响应正文统一限制为 8 MiB JSON object。Generated Proposal status 保存 attempt 起止与 duration、最近 8 条错误和 terminal 时间。

Route-neutral durable dispatcher 在每个 workspace 内使用持久 Route cursor，并给普通 Route 默认 30 秒协作式时间片；Design / User 都使用 240 秒时间片，最小启动窗口分别为 125 / 185 秒，以覆盖各自最长 120 / 180 秒 provider 请求和后续 effect / 数据库提交。两条显式声明 `durable_concurrency_safe` 的 Route 可在同一 workspace 并行等待 LLM，未知 Route 仍按原契约串行；所有本机真实或注入 provider 共用 endpoint 级 4 槽 semaphore，等待槽位不得侵占完整启动 runway。入口检查后，每个真实 provider 请求还会逐次要求完整配置超时 + 5 秒提交余量；前置 Artifact、Admission 或其它治理请求消耗时间后余量不足时，在 charge、claim / inflight、预算预约和网络请求前抛出独立 `LLMStartWindowInsufficient`，任务保持 pending / continuation，公共 queue 不写 `last_error`，也不制造 Timeout、partial 健康状态或失败退避。它与真正获准执行后耗尽 deadline 的 `LLMDeadlineExceeded` 分离。Route 内先消费已经解锁的 projection：User 不再让每轮 history triage 抢占 Admission / Deep Extraction，Design 也不再让新 triage 或 Artifact backlog 排在 due Projection 前；没有 ready projection 时，Design 可重叠独立的 history triage 与 Artifact 分类。Design 历史先以最多 12 个窗口的摘要小视图批量 triage，明确无关窗口直接提交 triage cursor；相关 Projection 每批最多 4 个并发 Admission，`design-admission.v1` 持久化后按无对象冲突 wave 最多 3 路 Note，Effect / revision / Proposal / cursor commit 仍串行。User 历史 owner 长消息和 owner-authored Artifact excerpt 都按总长不超过 3,200 字符无损切分；单个 Admission pack 最多 32 anchors / 64K input units（包含 system prompt 与 strict schema 的保守 UTF-8 上界），至多选择 8 个语义最相关既有候选，并按实际请求上界动态保留尽可能多的候选。Admission provider schema 只允许 admitted / unbound 正候选，每个输入 window 必须回显，省略的负 anchor 由工程层闭合为 rejected；因此批量扫描不会为大量 Route 事实和一次性内容支付完整负例输出。本机完成后的全候选匹配和中央 canonical 合并仍覆盖完整集合。默认 unlimited 时旧 cycle token 值不参与单请求 packing，最多 3 个互不重叠的 pack 并发；启用额度时才按 cycle call/token 上限收敛。独立 Projection 的 Deep 最多 3 路并发，单请求同样使用 64K input hard cap，仍受 endpoint 4 槽和每 Projection 独立 lease 约束。未覆盖完的 Admission projection 保存 effect 后回到 `status=pending`，User journal 保留 `continuation_reason=admission_shards_remaining`；Admission 已提交但当前 pass 不足 185 秒时不创建 Deep budget reservation，保留无错误 continuation 给下一次公平时间片；已提交部分 Deep 分片但仍有剩余时使用 `deep_subunits_pending` 立即 continuation。它们都让公共 queue 的 `last_error` 留空，不重复调用已完成分片，也不伪装为 quota。Deep 工程 validator 对单卡语义安全拒绝做隔离：保留同批安全卡；全批均不安全或模型主动返回空 cards 时闭合为 `deep_candidates_filtered`，不重打相同 LLM。history triage provider 失败统一使用 30、60、120 秒起的短指数退避并封顶 15 分钟；已经进入正式 User projection 的真实 transport / schema 重试仍使用 Route 退避。后台总 deadline 先为窗口长时静默与最终 `service_reconcile` 保留尾部时间，再运行 due-work；明确 runnable backlog 时 2 秒后续轮，未来 durable retry 则按最早 `next_due_at_epoch` 精确唤醒，空队列和窗口 active / unknown 才恢复 300 秒低频周期。workspace / Route 持久公平游标避免任一路由长期饥饿。

Native Agent Hook JSON 在写 Window Activity、Conversation Inbox、内容 hash 或 ContextEvent 之前递归规范为合法 UTF-8；孤立 UTF-16 surrogate 仅替换无效字符，整条 Hook / turn 继续保留。Windows 命令边界若把非 ASCII cwd 错解为 ANSI，Hook 入口只接受从已启用权威 workspace root 生成且唯一匹配的乱码别名；歧义或无匹配一律 fail-closed，不使用进程当前目录猜测归属。

User 并发 Projection 的异常按 processing unit 隔离；未知实现异常闭合成无正文的 `internal:unexpected_projection_failure`，不能让 `future.result()` 中断整批并把任务遗留在 `running`。User journal 与公共 Conversation queue 分属两个 SQLite，失败和 continuation 收尾即使 journal 短暂写失败，也必须先用原 lease 把公共任务转成 retryable / pending；下一轮从原 projection 重建 journal，不能等 300 秒 lease 到期后用 `lease_expired_reclaimed` 掩盖原始失败。

插件侧与中央侧所有真实 LLM 调用统一使用 Chat Completions Structured Outputs：`response_format.type=json_schema`、`strict=true`，每个 task 使用稳定静态 schema；不保留 `json_object` 回退、Markdown fence 容错或 Admission / Deep / Artifact 的二次 schema-repair 调用。Strict 负责闭合字段、必填项、对象 / 数组类型与固定枚举；exact ID、完整覆盖、跨字段组合、权限、大小、安全与 canonical CAS 仍由工程 validator 负责。User Deep 不再输出两项可能错配的长 anchor / admission ID，而是使用每个 pack 内闭合的 `d1..dn` 单一别名，由工程精确还原内部 refs；不限额时多卡 strict 输出默认允许 8,000 tokens，限额时按 cycle 输出池确定性收敛。provider transport failure、HTTP / URL 原因、refusal、token 截断、结构化输出缺失和业务 validator failure 保持不同错误语义，只有所属 processing unit 进入 durable retry；journal 在稳定 failure code 之外保存无正文的 exact provider / strict-output / validator detail code。

Conversation logical cluster 现在同时覆盖同一可信 session/window 下的 native↔native 快照和 native↔Hook 表示。Codex 冷 inventory 先只读取 workspace binding 与 opaque identity；同一 exact native session 的大量 rollout 快照只完整解析“最大文件 + 最新文件”两个代表，其余候选在 source binding 前折叠。代表进入 logical cluster 后仍只选择一个主 Projection；无可信 opaque identity 时逐文件完整解析，禁止按正文或 hash 猜测合并。当前真实 30 天样本从 193 个候选中折叠 129 个同-session 快照，冷 inventory 为 3.45 秒。

Sidecar 默认 300 秒维护周期按相邻两轮启动时间计算，而不是每轮完成后再完整等待 300 秒。运行耗时从下一次等待扣除；普通空队列仍至少休息 `min(60, interval)` 秒。Route 只可通过 durable summary 中闭合的 `next_due_at_epoch` 请求更早唤醒，worker 取它与普通周期的较小值且至少休息 1 秒；因此一分钟 retry 不再额外等待五分钟，长静默 discovery 也不会被变成高频 tick。

本机 User `state.db` 使用 schema 17，Admission 只接受 `user_work_anchor_admission.v5`；schema 17 把 owner 长消息和 owner-authored Artifact excerpt 都无损切成总长不超过 3,200 字符的独立子片，并以公共 Runtime 的 durable work episode boundary 记录 Evidence。候选提示词至多保留 8 个语义相关项且每项只带有界合并字段，并在打包前逐 Projection 预检，单个异常输入不再牵连同批其它 Projection。Provider 侧使用稀疏正例输出，工程层为所有省略 anchor 生成确定性 negative admission；没有旧 dense rejection 兼容分支。连空候选请求都超过输入契约时明确记录 `internal:llm_input_contract_exceeded` 和具体 detail code，不再伪装成 quota。Deep 仍使用立即 continuation，不迁移或重放旧子片 effect。每个 owner turn 保留独立 anchor，批量 LLM 不再把多个未来问题合并为一个 candidate，`complete_card_types` 与 Evidence `structure_complete` 阻止深度抽取替不完整的判断或方法自行补全。公共 Generated canonical-link 先落 terminal receipt，User receipt projector 再严格校验 route、owner、endpoint、Proposal、exact local revision/hash 与公共 binding，并以 receipt cursor 做 CAS 投影 `card_controls`；completed 才推进 exact accepted base，review_required / rejected 只推进终态 binding。LLM / deep-card 结果只为崩溃重放短暂保留：正式 effect 或 canonical commit 后立即压缩，异常未闭合副本最多保留 14 天。删除 evidence、卡片、owner draft 或中央 Proposal 时，durable relation index 会取消关联的非终态任务、围栏预算 replay 并执行 secure checkpoint，SQLite 主库与 WAL 都不继续保留已删除语义。

## 4. Route 实现结论

### 4.1 Route 1：项目上下文资产治理

Route 1 已按当前实现完成：候选收集、语义与项目绑定判断、Evidence、Manifest、Local Artifact Registry、中央 Artifact Command、terminal receipt、撤回与按权限回源形成闭环。

它不因 `workspace_enabled` 自动上传所有 Markdown，也不依赖 file watcher。Route 1 只订阅 `workspace_enabled`、`index_workspace`、`workspace_opened`、`explicit_refresh`、`service_reconcile` 与窗口长时静默；明确不订阅每次 `agent_user_input_observed` 或 `agent_document_candidate_changed`，避免用户交互和文件编辑触发 workspace 重扫。复制或新增的候选由窗口长时静默、再次打开 workspace、服务对账或显式刷新低频发现；是否收录仍由 Route 自己的 policy、Rule 和证据判断。

Route 1 将“完整 inventory”与“每批最多治理 300 项”分开：持久 source cursor 通过后续机会最终覆盖所有候选。root 不存在、walk/stat/README 异常会把 inventory 标为 incomplete，此时不判 missing、不发 unregister、也不提交 cursor；单文件不可读只记 uncertain。完整 inventory 中，已进入中央发布链的 `missing + unregister outbox` 在 Local Artifact Registry 一个事务内提交；只有 local-workspace view 且没有 Command / canonical binding 时，同一事务只标记 missing 并删除本地 view，绝不发 unregister。事务前失败零变化，事务后派生投影可从 SQLite 真相重放。`workspace_enabled / workspace_opened` 不运行 LLM；其它机会始终受 Route 内 20 秒和共享事件时限约束，仅在 `llm_budget.enabled=true` 时再受 Route 1 每 pass 8 次及共享日额度约束。

workspace setup 只提交本机 Workspace fact 和 durable `workspace_enabled`，不检查 Route 1、不等待中央服或索引。独立事件 worker 准备默认团队可访问、治理状态为 private 的 project / scope，再由 Dispatcher 按订阅执行 Route 与 command/receipt sync；显式 Route 1 workflow 仍可同步完成这条用户明确要求的链。中央或 Project scope 不可用时，Route 1 为高置信资产建立显式 local-workspace `aview`，只服务创建它的 endpoint、owner 与当前 workspace 本机推荐，不伪造中央 scope 或 outbox；精确 scope 到达后在同一 SQLite 事务只将对应 workspace view 替换为 governed project view，不影响 sibling，再发布。Sidecar 从 durable Workspace fact 恢复事件投递；Route 1 在自己的 `service_reconcile` 内检查 baseline / local-workspace view 并修复，setup 不参与。当前 clean-cutover 与黑盒验收保留 Workspace、本地运行态和中央事实，不以破坏性重置作为升级、修复或验证步骤。

Route 1 rename 的中央闭环固定为 `publish_manifest -> move_binding -> publish_manifest`。首次 publish 尚无 completed receipt 时，后续命令复用最早 durable publish 的 `canonical_key`；收到 completed receipt 后只认 accepted key，因此 rename 不会按新路径创建第二个 cart。中央 move 会把已 unregistered 的 binding 复活并推进 revision，旧 exact cview/grant/search 失效，republish 再刷新当前 view。

显式“刷新当前项目规则”只派发 `index_workspace`，因此只执行 Route 1；不会借该命令运行 Design / User。调用方必须看到唯一 Route 1 result 自身为 `ok`，不能用 Dispatcher 顶层 `ok` 掩盖 `coalesced_running / skipped / forbidden / error`。本轮所有 coalesced pass 的 Artifact command ID 聚合成闭合集合，Governance Sync 回读后按持久 `command_sequence` 推进，只处理对应 grant，不扫描或等待无关 command。共享 3 秒 absolute RequestBudget 同时约束同步锁、target / grant loop 与嵌套 HTTP；只有全部 command completed 且相关待处理 grant directive（如存在）成功应用才闭合。missing、失败终态、畸形 directive、grant retryable、同步错误或 deadline 都保留 `partial / retry_required`。显式“加载当前项目规则”随后执行当前 workspace 本地推荐、`scope=workspace` 中央搜索并将候选 selector 原样传入 Context Pack；同一 endpoint 的本机 `aview` 无论位于当前还是其它已登记工作区，都进入 `local_file_references` 并交给 Agent 原生文件工具，中央 `cview` 只作为去重后的 metadata / fallback，不用于绕开本机 Agent 文件能力，后续成功组件也不得覆盖前述 partial。

Artifact terminal receipt 的中央 immutable JSON 与本机应用投影分存：receipt 使用 closed `terminal_status` shape，无 `status` alias，completed operation 不允许缺省 `binding_action`；本机另存 `local_projection_status / local_projection_reason`。当 rev1 publish receipt 晚于 rev2 本机状态到达时，receipt 仍 terminal 落盘并闭合命令，但本机标记 `skipped_superseded`、不覆盖 rev2，后续 unregister 继续收敛到 canonical unregistered binding。

### 4.2 Design Route：持久设计对象

Design 已完全使用公共 Conversation、Artifact 和 Generated 能力，保留以下产品语义：

- 只治理产品、技术、美术中具有长期维护价值的上层对象；
- Object Gate、Design Value Gate、Binding Gate 均通过后才形成 Proposal；
- source workspace 只证明材料来源，不自动成为 governed object 归属；
- 局部文档作为父对象的 Artifact member，分享稿、一次性内容和个人开发流程默认拒绝；
- 精确当前方案走工程快速路径，歧义、宽泛和原因类问题才调用中央 LLM。

父 Note 搜索只返回最多 20 个安全 compact members，子文档正文不嵌入父 Note。专用 resolver 固定执行 `Generated parent exact selector -> immutable revision member -> current Design cview/digest/scope/ACL -> current owner binding`；`availability` 零正文，四种读取操作只加载被选中的 member。stale parent、移除 member、撤权、offline 与 transport echo 不一致分别明确返回 stale / permission_required / owner_offline，不回退到 bare cart、路径或 sibling Route view。

窗口材料先落为不可变 Window Projection，Admission 结果进入 durable processing stage；本机按 governed object identity / matched resource 获取 keyed lease，在 lease 内重新读取最新 Note head，并以 expected parent revision/hash CAS 写完整 revision。异对象可以并发，同一对象必须串行；已经提交的 Note 不因来源窗口重新活跃而回滚，尚未提交的 Projection 则只归还该窗口。中央接收的是本机完成跨窗口收敛后的 Proposal。

### 4.3 User Distillation Route：工作知识 Handbook

User Distillation 最终治理四类独立卡片：

| 卡片 | 回答的问题 |
|---|---|
| User Lexicon Entry | “他在这个工作语境里说这个词是什么意思？” |
| User Judgment Lens | “他判断好坏时看哪些信号、怎样权衡、何时例外？” |
| User Method Playbook | “他解决这类问题通常怎样做、如何分支、怎样判断做够了？” |
| User Collaboration Protocol | “怎样向他提问、反馈和确认，才能减少误解？” |

自动治理只接受 authenticated owner 的工作表达，并依次检查工作范围、owner-specific、未来用途、复用周期、可操作性和安全迁移。生活内容、人格推测、敏感属性、能力评分、绩效、通用知识、一次性内容生产和无迁移依据的外部项目事实不会进入正式卡片。owner 明确自述不是必需条件；完整展示的方法或多个独立 work episode 中重复出现的流程可以作为证据。四类卡片各自通过结构化 usefulness gate，空泛标签和占位内容不会形成正式卡。

Route 3 以 durable work episode boundary 而非工程 chunk 计 Evidence。不同窗口可并行 Admission；同一 Sidecar 批次先按 candidate/card semantic key 确定性分组，竞争项各自持久化 Evidence 后在 formalization 前进入 continuation，只有语义独立项并行 Deep。跨 Sidecar 进入同一 candidate/card identity 时仍必须获取 durable keyed lease、重新读取完整 Evidence 并做集合并集，再执行 Deep 与 revision CAS。这样窗口级调度只改变何时获得治理机会，不会丢掉跨窗口、跨 Agent 的人物证据，也不会把单机 lost update 留给中央修补。

正式卡的 primary Scope 固定为同 owner + team 的 `owner_team_handbook`，transfer basis 固定为 `route_team_publication`。它不依赖 workspace ProjectRecord，也不由项目 private/public 治理状态决定访问权；source workspace 仍只表示证据从哪里被观察到。

Owner 可以通过 Agent / MCP 执行 teach、correct、review、confirm、revoke、delete 和 delete evidence；Route 3 产品入口不再提供逐卡 share/unshare。teach / correct 始终在发起 endpoint 本机形成持久 draft 和完整 local revision，中央只接收不含 owner 原文的 Proposal。对 canonical 卡修正时，endpoint 先经 owner-only review 边界解析与 owner-team ACL partition 一致的唯一 current `latest_shared[grant_id]`，严格复核 revision、hash、scope、grant、head generation 与 lifecycle；新设备据此建立真实 local canonical-base branch，再走同一条本机修正与 Proposal 链。`distill_enabled=true` 时 canonical commit 直接形成 owner-team exact grant；false 时非 owner 搜索和已有 selector 立即被拒绝，重新开启无需逐卡恢复。confirm 即使存在也只是可选审阅事实，不参与正式化或共享。

review 正文不是 receipt：本机和中央 durable receipt 只保存 resource selector、exact revision 与 content hash，status / list、command SQLite、receipt JSON 和 immutable change feed 均不保存正文。submit / retry 只在响应期间按 selector 临时 hydrate；exact 内容已撤销或删除时只返回 durable selector，不复活正文。Generated `review_required` 仅在 owner-only mutable open-review 中暂存完整 Proposal，immutable feed 保存 compact selector；解决后 mutable record 清除 Proposal 与 decision。

Handbook 使用端提供三条受控链路：

1. 搜索权限内卡片；未指定 owner 时只搜索 caller 可见的共享卡片。
2. 按搜索结果中的 canonical id、exact revision、content hash、scope 和 grant 读取。
3. 解析 Method Playbook 当前步骤需要的组件；组件仍由 Artifact Registry 独立授权，不因分享方法卡就分享全部 Markdown。

修复前 broad 一次性消费曾有一个已复现的跨边界性能缺口。Assist Checkpoint 使用 4 秒 absolute hard deadline；但中央 Handbook 在多候选、低 margin 时同步调用 LLM reranker，而该调用使用独立 6 秒超时。三个全新隔离 RuntimeHome 的分层计时显示：`LocalSidecar.__init__` 为 185.968～205.137ms，不触发 rerank 的中央查询为 241.838～303.713ms，`team.search_user_handbook`、Sidecar 搜索和完整 shared consume 则稳定在 6.13～6.22 秒；完整消费相对搜索只多几十毫秒。该故障查询最终为 `reranker_invoked=true / rerank_status=unavailable`，中央仍可返回确定性候选，但返回时调用方已经按 4 秒预算 fail closed。这不是 Hook、MCP 进程启动、本地 Handbook index 或 Context Lease 缓存问题；上述数据保留为修复前基线。

使用端不能通过延长全局 deadline、重复 Checkpoint、查询预热或绕过语义排序解决该问题。当前中央 Route 3 已接受调用方传入的剩余预算，并使用 `min(调用方剩余预算, 服务端上限)`；Assist reranker provider 上限约 1.20 秒，同时为 ACL、响应传输、排序和 Exact Read 预留约 0.70 秒。结果固定返回 `ranking_resolution=not_needed|semantic_applied|deterministic_fallback|deadline_exhausted` 及一致的布尔标记。broad 在语义排序未完成时返回 `partial + clarification_questions`，不再静默读取词法首候选；`central status=partial` 也会传播到 Sidecar。相关中央/HTTP/Sidecar 定向回归通过，R302A 已从性能阻塞转为 `READY_FOR_RETEST`；真实 Agent 黑盒仍需单独验证，不能把确定性通过扩大为产品 PASS。

使用端已把与该阻塞正交的本机冷启动浪费 clean cutover：`LocalSidecar` 构造不再维护 owner-local Handbook 索引；只有 owner-facing search/consume 按 source-state fence 延迟维护，shared teammate consume 为 0 local maintenance。空 Handbook 返回健康空状态且不创建 SQLite；后台、owner 写命令后和 post-sync 的主动维护不变。该改动保持 owner 本机搜索新鲜度并减少无关 shared consume 的固定工作，但不被计作中央 deadline 问题已经解决。

这三条 Sidecar 能力都接受 `user_handbook_read_selector.v1`，而不是只接受中央 canonical 参数。本机 selector 只允许当前 owner，并固定 local revision/hash；中央 selector 固定 canonical revision/hash/scope/grant。两种字段形状不能混用，Agent 也不能从展示字段重建 selector。

Handbook read-exact 的领域失败使用闭合产品状态：授权失败为 `needs_permission`，revision/hash/head/grant 冲突为 `stale`，缺失为 `not_found`；只有 Broker transport 不可达或团队 Broker 被关闭时才映射 `owner_offline`。失败响应不夹带正文，权限或冲突不能被统一包装为离线。

Handbook 持久索引为 `user_collaboration_handbook_index.v11`，本机索引为 `local_user_handbook_index.v6`。索引贯通 `transferable_application_contexts` 和 `person_specific_delta`：跨项目适用场景与人物差异参与人物能力召回；`origin_examples` 只随授权卡片返回用于解释证据边界，不进入一级搜索词；不读取或双写旧 `application_contexts`。它不改变 256 candidate 上界或 ACL，完整卡片仍只在 exact selector 和 Route 权限复核后读取。直接人物问题由 `consume_user_handbook_tool` 自动完成搜索、exact revision 读取和四类 intent-specific 投影，只返回受卡片约束的解释、行动、边界或步骤，不返回整张 Markdown 与原始 evidence。

中央 canonical 维护使用专用 `user_knowledge_canonical_maintenance.v3`，不复用 Generic Steward 提示词。候选先按同 owner、ACL、card type 与语义锚点收窄，再 exact hydrate 至多两个完整候选；其它候选只给有界 excerpt。`evolve / supersede` 只能基于完整候选，决策携带 observed target revision/hash 并在提交前 CAS。即使是没有 current / candidate 的第一张卡，也必须由 Central Steward 返回闭合 `new` 决策；LLM 不可用、输出不闭合或 target stale 时保持 retryable，不生成确定性 canonical revision 或 terminal receipt。

入口边界是闭合的：通用 `/resources/search` 的 Generated 分支只召回 Design，不召回 User 卡片；User 卡片只能由 `/user-handbook/search` 发现，并由 `/user-handbook/read-exact` 按搜索返回的 exact selector 读取。`/resources/get` 对 User canonical id 返回不可见，也不会回退到同名 generic shadow。这样 owner、`include_inferred`、confirmation、maintenance、scope 与 grant 的 Handbook 专用过滤不能被通用搜索旁路。

Owner 可把 unresolved component slot 绑定到 exact Artifact 版本，也可只授予目标组件的 read-through grant。绑定会形成新的 Playbook revision；授权组件不扩大整张方法卡或其它文件的权限。

Method Component 的中央关系固定 `cart + exact owner-private user_distillation cview/revision`。实际读取时，grant 进一步解析到 source endpoint 的 exact aview/revision；组件 view 的 governed scope 与对 caller 的 grant scope 分开保存。当前 `content_strategy` 只有 `local_only` 和 `owner_read_through`，不会因 Playbook 被分享而上传组件正文。

同正文重复提交仍绑定当前 exact revision，只刷新 evidence、scope attestation、binding 与索引元数据；但 Method Component 的 exact target、版本、requiredness 或替代契约属于不可变语义材料，策略判定其发生变化时必须创建 metadata-only exact revision，即使正文 hash 未变，也不能被通用正文哈希去重短路吞掉。该边界由中央提交层和 User Knowledge 策略共同保证，并由 User Handbook / User Knowledge 定向回归覆盖。

User Proposal 的 scope 唯一来自 manifest `governed_scope_applications[]` 与一一对应的 `scope_application_attestations[]`；每卡两组数组均最多 20 个且 `scope_ref` 唯一。envelope 不再保存第二份 scope authority。proposal hash、outbox 和中央 closed-schema 校验使用同一个 wire shape。

中央服只在同一 verified owner 与同一授权分区内执行 new、evolve、duplicate、new sense、conflict 和 supersede；不会把不同人的定义合并成一个“正确答案”。Owner 离线时，已中央持久化且已授权的卡片仍可读取；未授权组件明确返回不可用或替代契约。

### 4.4 Public Project Work Progress Route：公共项目工作进度

Progress Route 的后台基座已作为第四条 Route 注册，最终只订阅 `workspace_enabled`、`workspace_opened`、`agent_document_candidate_changed`、`agent_window_long_silence_observed`、`service_reconcile` 与 `explicit_refresh` 六个治理边界。普通 session、prompt、response、turn 与 compaction Hook 只由共享 Conversation Runtime 连续捕获，不再逐事件创建 Progress Route job；Route 4 在可靠的窗口长时静默边界按 window、activity generation 与 cursor high-watermark 消费完整 conversation slice，避免高频重复治理和半轮快照。2026-07-28 的首次真实 Agent 黑盒测试曾暴露旧前台产品面不可消费：复杂 schema 经 MCP bridge 退化为 `unknown`，新窗口必须读取源码才能拼出 observation，7 个 Feature + 22 个 Work Package 又会退化为 29 次顺序 Catalog CAS。该次测试在正式提交前停止，未污染 Catalog 或 Participation；随后已按下述最终产品面完成 clean cutover。

Progress MCP 现已 clean cutover 为六个同时发布的业务工具：`get_public_project_work_context_tool`、`read_public_project_work_item_tool`、`apply_public_project_work_catalog_tool`、`submit_public_project_work_contribution_tool`、`submit_public_project_work_verification_tool`、`set_public_project_work_participation_tool`。`submit_public_project_work_observation_tool` 已退出产品 Registry，不保留别名或兼容入口；内部 Contribution / Verification Observation 继续作为工程协议，Catalog 唯一写路径是一次携带整批 change items 的闭合 Transaction，旧单条 `catalog_change` writer 已删除。六个客户端 schema 不使用 `oneOf / allOf / anyOf / if-then` 表达业务分支，唯一 FastMCP `list_tools()` 产品入口的递归闭合检查已通过。

AI 与未来 UI 统一调用同一 Application Query / Command Handler。handler 从认证 transport 与当前 workspace binding 补齐 project、scope、ACL、principal、source、hash 和 receipt identity；Catalog apply 接收整批业务对象，先验证完整 resultant Catalog，再用一个 expected revision、一个 Control Store transaction 和一个 immutable Catalog revision 原子提交，任一项失败整批零写入。查询仍先唯一解析当前 workspace 对应的 public project，再按 Catalog revision、scope、ACL、角色和 exact selector 复核；`project_id` 原样复用可含 Unicode 的 `ProjectRecord` 身份，不套用 Feature / Work Package 等内部对象的 ASCII safe-id 规则。后台项目绑定存在歧义时保持 suspended，中央网络异常与 `not_public_project` 分开处理，不能选择 hint、丢弃任务或写入负事实。

本机唯一持久状态是 `runtime/public-project-work-progress/control.sqlite3`，业务表固定为 `attention_items / route_jobs / document_sources / processing_units / progress_outbox / local_tombstones`，另有 `schema_meta`；表名和列集合均 exact 校验。中央后台 snapshot 顶层固定为 `schema_version / project / participation / attention_items / catalog_candidates / pending_clarifications / catalog_pointer` 七个字段，负结果只在 `project` 内携带闭合状态。Attention 相关集合在 500 项以内必须完整返回，超过上限时用 `attention_overflow` 负快照暂停，不能 top-K 截断。聊天来源由 `hook_observation_enabled` 控制，绑定文档由 `workspace_index_enabled` 独立控制；关闭任一来源、Route、workspace、上传、分享或 team broker 时停止新提交并建立重新授权 baseline，恢复后只处理新边界之后的材料。warm / cold 不进入 LLM，重新进入 hot 只能来自权威 Catalog、角色或正式状态变化。

中央 `transactions/public-project-work-progress/control.sqlite3` 是 Catalog、Proposal、Clarification、Contribution、Verification、Participation、Work Package 状态、merge、projection 与 terminal receipt 的唯一结构化权威。Catalog lifecycle 只允许 `planned / active / paused / cancelled / superseded / archived`；完成只由 Verification Policy 派生为 `overall_status=done`。Work Package 可以暂缺完整 policy，但永远不能 done；正式进入 Catalog 的 Feature 必须具有完整 policy。Feature policy 只支持 `derived_from_required_work_packages` 与 `additional_required_checks`，optional Work Package 只展示、不阻断 Feature，也不使 Feature Attestation stale。正式 Attestation 仅允许 tester 或 acceptance owner，reviewer 只贡献评审事实；撤回精确复用原 Attestation 的 delivery subject。

每个 Work Package 的正式 Note 由授权 Contribution 确定性聚合为 Generated revision，只推进项目 grant 的 `latest_shared`，不写 `latest_owner`，也不进入 Generic `/resources/search`。没有 Note 的 Work Package 仍进入专用 Progress 查询并返回 submission target selector。Feature Progress 和查询文档由 Catalog、当前 Work Package 状态、required Work Package Note revision、Feature dependency 与 Verification 状态派生；唯一索引位于 `indexes/public-project-work-progress/generations/{generation}/index.sqlite3`，由单调 source generation 和 lease fencing 发布。Progress 只有 Control Store、Generated Work Package Note 和 dedicated query generation 三类最终落点；中央不运行语义聚合模型，也不自动读取 Artifact、按时间改变 lifecycle，或为未接入的任务 / CI / 测试系统建立 producer。

### 4.5 跨 Route 使用端 Assist Runtime

正式使用链只有一个语义入口：Codex `UserPromptSubmit` 对普通 prompt 注入通用 semantic admission contract；仅对窄范围高置信的当前工作状态请求，本地选择 Assist-first 提示；显式 pause / resume 与硬否决维护 opaque 本地 Gate；Hook 永不连接 Sidecar、不创建 Ticket、不读取项目数据。Agent 基于完整窗口选择调用 MCP `assist_checkpoint.v6 plan`，首次固定使用空 Ticket，由 Orchestrator 原子创建 Aggregate。`semantic_admission`、`consumption_request.output_use`、`consumption_request.result_extent`、单对象 `consumption_request.team_method_focus` 与 `reported_conflicts` 都是闭合必填结构；`output_target` 在 Request、Envelope、Ledger 与 MCP schema 上统一为最多 256 字符，257 字符起一致拒绝。全局 `output_use` 只有 `plan / implementation / debug / testing / review / explanation / generation / collaboration / question_ordering / decision_support / verification` 十一项。capability 说明授权上下文如何作用于当前结果，`task_phase` 说明任务生命周期位置，`output_use` 则是当前交付物唯一且最窄的政策用途；三者正交，不能从彼此或 `output_target` 文本猜测。`output_use` 是逐轮授权键，不进入任务 Intent fingerprint 或 Binding applicability；它仍进入完整 Checkpoint / request-id 幂等 payload，并由 `assist_context_ledger_entry.v2.output_use` 与 `assist_usage_receipt.v3.output_uses[]` 留下审计。Sidecar health / schema map 发布 `assist_runtime_local.v14`；其 SQLite Store 以 `assist_runtime_local.v13 / assist_task_aggregate.v8` 做单 revision CAS。Aggregate 原子保存 `assist_mode_instance.v2`、`professional_lens_mode_payload.v2`、`assist_evidence_binding.v5`、`assist_context_lease.v4`、`assist_binding_applicability_scope.v2`、`assist_evidence_subject_coverage.v1`、Professional Lens / Project Guard Mode、`assist_application_cursor.v3`、Ledger、Resume / Usage Receipt 与 TaskAttentionPolicy；新 `plan` 创建 generation，`replan` 留在当前 generation，连续 `verify` 始终留在同一 generation。该 clean cutover 不读取任何非 v6 checkpoint、焦点列表或旧 Directive、Mode、Result Receipt、Ledger、Usage Receipt 与 Cursor schema；当前 Directive 只有 `assist_checkpoint_directive.v2`。旧本地库必须由显式 reset 或独立迁移流程处理，不能在启动或读取时静默兼容。

Agent-facing `ModeCommand` 只允许 Professional Lens 的显式 activate / pause / close；Project Context Guard 由 Project Context Adapter 根据已交付的正式上下文在内部自动建立和维护，不接受 Agent 命令，也不会冒充本轮 `mode_update`。完成检查同样 clean cutover：`plan / replan` 的 `completion_claims` 必须为空并禁止 `verify_against` capability；`verify` 必须携带非空完成声明，正式验证路径再统一应用 `verify_against`。无 Ticket 的完成请求只有“空 plan 建立 Ticket → 立即 verify”这一条 bootstrap，不保留普通查询误带验证能力的兼容分支。

> 口径补充：上句中的“固定”只表示正式 Codex 入口和 contract schema 稳定，不表示 Hook 以一套关键词或固定分支替 Agent 做最终准入。当前实现是“通用 contract + 窄范围高置信 `work_state` Assist-first 安全提示”，最终是否调用 Assist 仍由 Agent 的完整窗口判断。

每条 Binding 同时固定 declaration-side `assist_binding_applicability_scope.v2` 与 source-side `assist_binding_source_applicability.v1`。前者覆盖 workspace、project、实体、goal、planned actions、`output_target`、required subjects 和 phase，后者覆盖模块、文件、Feature、阶段、工具、反适用与 advisory 条件；`output_target_fingerprint` 只 hash `output_target`，`required_subjects_fingerprint` 只 hash typed required subjects，逐轮 `output_use` 不进入任一 applicability scope。命名对象的精确绑定另由 `assist_evidence_subject_coverage.v1` 固定，不允许语义相似候选扩展成该对象的权威覆盖。自由文案 fingerprint 只服务 Binding 适用性与审计，不作为 Completion Gate 的精确任务身份比较。完成连续性由 task generation / revision CAS、entity scope、typed focus、Lease / Binding 与 verification proof 闭合；语义等价的 `goal / output_target` 改写不能单独使 verify 失败，真实 generation、实体、required subjects 或 typed focus 漂移仍 fail closed。只有当前 `valid` Binding 派生 `covered_context_types`；scope 或来源适用性变化会先撤销 coverage，成功复核产生新的 Binding identity，失败则在本次 checkpoint 有限收敛为 `invalid`，不能永久 dirty，也不能发生 invalid→valid ABA。`completion_gate` 只有正式 Gate passed 后才可建立 coverage Binding。

`PersistentHookIngress`、Hook HTTP、`hook_governance_ingress.v5` 与 WindowActivity 是和当前 Codex 使用链隔离的 Native observation transport，不是正式 Codex 入口。它对合法 observation 先写 SQLite WAL，再提交轻量 WindowActivity；但 Codex 固定 `UserPromptSubmit` 不进入该 transport，未验证 Host 的 observation 也不进入 Assist Core、不创建隐藏 Aggregate 或 Ticket。Ingress 持久化 activity pending / committed 调度状态；`window_activity.v11` 把 request identity 去重回执与 activity mutation 放在自己的同一 SQLite 事务。即使进程在 activity commit 后、Ingress ack 前崩溃，worker 也只重放同一 observation receipt。WindowActivity 回执固定保留 8 天并按批次清理。

隔离 Native observation transport 的隐私边界是两层：Host payload 只在该独立 transport 中按大小上限经本机 loopback 进入 durable governance ingress，并在成功或永久失败时清 raw、设置 `redaction_pending`，由 secure WAL checkpoint 闭合物理脱敏。该段不适用于正式 Codex Hook，因为 Codex 固定 additionalContext 路径不发送 Native payload、不连接 Sidecar。隔离 transport 的失败最多尝试 8 次且原文最多保留 24 小时；未验证 Host 不进入 Assist Core。治理成功后若 Conversation Runtime / Route 已准入其中的聊天或证据，相关本机 Inbox、投影与 retention 继续服从治理端既有契约。

Broker 与 Sidecar 的启动均以同一类跨进程 launch lock 串行化 service discovery / start，HTTP Server 再持有进程级 owner lock，避免两个服务同时声称同一运行时 authority。Bearer token 的 authority 位于 auth state，不写 service record；每次受管启动生成随机 `service_instance_id` 并写 record，健康端在 Bearer 认证后回报 build/runtime contract、instance id 和自身 PID。status 通过 exact health contract 确认 record 对应当前服务；stop 不把一次 health probe 当作后续发信号的授权，而是调用 service-token-only 的精确 `/control/shutdown`，由服务进程原子核对 service、instance id、PID 与 Bearer，并先闭合 redaction fence。只有 fence 完成才确认关闭并自行退出；`draining / blocked`、认证不可达、响应不闭合或退出超时都保留 record，绝不向裸 PID 发信号。启动未就绪时只允许使用本轮持有的 `Popen` handle 清理。关闭响应完成发送后，服务才从非 request-handler 线程退出；所有 serve 入口最终执行 `server_close()`，Sidecar 随后收口 worker 与 owner lock。`stop_all` 聚合失败，reset 在全部服务确认 stopped / not-running 前零删除。Governance ingress 的 running job 由 lease token + expiry 保护，只有过期 lease 且未超尝试 / 原文期限才可恢复，worker complete / fail 都必须携带当前 lease token；进程崩溃由 OS 文件锁释放和 lease expiry 收敛，而不是初始化时抢回全部 running job。

所有需要文件级跨进程互斥的路径统一复用公共 `process_file_lock`：Windows 使用 `msvcrt` byte-range lock，Unix 使用 `fcntl.lockf`，本进程再按 canonical path 串行线程。锁文件作为持久 inode 保留，release 不 unlink；owner 异常退出时由操作系统释放，不使用 PID metadata、stale reaper 或裸进程探测。JsonStore、Broker / Sidecar launch、HTTP owner、Progress 公共状态、Generic Search generation、Generated Commit Coordinator 与 Assist checkpoint guard 均服从同一绝对 timeout 契约。

Assist 的 mutation、同 revision checkpoint 与没有 Aggregate 的 MCP no-op / deferred decision 统一使用 `request_receipts.request_id` 主键；payload hash 或 operation 不同即冲突，不存在与 mutation 竞态的第二张 decision 表。语义准入明确判断 `assist_semantic_context_not_needed` 时使用 aggregate-less `DecisionRequest` 持久化：不创建 Assist Task、不访问中央服，返回 v4 `silent` Guidance；相同 request-id / payload 精确 replay，不同 payload 明确冲突。该 authority 只在 Agent 已选择调用 MCP 后使用，不由 Codex Hook 写入。

Assist checkpoint 另使用按 task id 哈希的固定 256 个跨进程 stripes；取得 guard 后才重新核对 replay、revision 与 directive nonce，再执行 Recall / Exact Read，SQLite CAS 继续作为最终提交 authority。同 revision 并发只允许一次权威读取。6 秒等待超时后再次检查 receipt 和 Aggregate：已经提交则 replay / stale，未变化则返回 retryable `assist_checkpoint_evaluation_busy`；首次 `plan` 尚无 durable Aggregate 时不伪造 Ticket。

MCP 生产入口唯一为 `shared_context.mcp.server.main() -> MCPServer stdio`，直接使用 SDK 2.3.0 起的 API。Assist 四工具与已有业务工具共享同一个 MCPServer Registry 和进程级 singleton Sidecar；生产包没有手写 JSON-RPC parser、第二 stdio server 或另一套工具入口。

Consumption Kernel 通过 Project Context、Design Decision、User Professional Lens、Public Work 四个 Adapter 消费现有 Route 数据。跨 Route 结果不固定截断 top-3，而按权威顺序服从 `max_context_tokens`；超预算 Envelope 对应的未交付 Binding / Mode / Cursor 不推进。权威查询软 / 硬 deadline 为 1.5 / 4 秒；同一 checkpoint 的 Recall 与各 Adapter 共享 absolute RequestBudget，有界 executor 在 running + pending capacity 耗尽时快速返回 partial，超时会取消未开始 Future，运行中的 HTTP connect / body chunk 也只能使用剩余预算，不能由客户端默认 10 秒突破 Kernel 总 deadline。Route 3 共享消费只接受 project binding、owner-team Handbook scope 和 current `latest_shared[grant]`，Owner Review 是修正控制面，旧 revision grant 原子 withdrawn。每个 Checkpoint 只接受一个具体成员和一个 `assist_team_method_focus.v3`：`none` 的 identity/query 都为空且不新增查询；`broad` 只允许空 identity + 非空紧凑 `retrieval_query` 的一次性消费，中央检索只使用实际 Artifact、Decision 或 Checklist 主题；`named` 只接受用户明确给出的正式卡片标题 identity、空 query，并要求正式标题按 NFKC、空白合并和 casefold 后精确相等。完整 goal 只用于 Exact Card 闭合后的解释与安全边界，不参与方法检索，也不能在 query 缺失或无候选时回退；其它引号、module 和 Feature 同样不能扩展身份或 query。持久 Lens 身份为 `(subject_user_id, normalized_focus_identity)`；只有 `activate_lens + named` 建立 Mode，pause / close 使用同一 named identity 和空 query 做本地精确转换且不新增 `team_methods` 查询，同成员多 Lens 可并存。Professional Lens 的 `allowed_uses` 只允许全局用途中的前十项，明确排除 `verification`；持续复用只认 `output_use ∈ allowed_uses`，不以 capability、task phase 或 `output_target` 近似替代。内部只使用 `professional_lens_view.v3`，Agent 投影只使用 `assist_professional_lens.v3 / assist_active_mode.v3 / assist_mode_update.v2`。`testing` 可以指导测试方法，但不能成为正式 Verification；Route 4 的 Focus 同时支持 Workstream / Feature / Work Package，并在中央有界解析父子 closure。

Route 1～3 的完成复核由唯一 route-neutral Verification Sweep Coordinator 管理，并保存为唯一 `verification_sweep_cursor_payload.v1` Cursor。首次 `verify` 冻结稳定语义 target、selector、content/permission/lifecycle fence、双 applicability 和验证要求集合；target identity 不依赖可变 Binding ID。每个 checkpoint 对 Route 1 / 2 / 3 最多分别 Exact Read 2 / 2 / 4 个目标，并拥有新的独立 RequestBudget。全集未完成时结果固定为 `incomplete`，Aggregate 原子保存 proof 与剩余位置，`assist_checkpoint_result.v5.next_checkpoint_directive` 使用 `assist_checkpoint_directive.v2` 并携带新 Ticket nonce 要求连续 `verify`；SQLite 重启从剩余目标继续。proof 建立前必须使用目标 Binding 的 exact selector 与 fragment locator，连同 claim、comparison key 和 semantic value重算每条 `evidence_claim_ref`；selector、fragment 或 claim ref 任一不闭合，整批 fail-closed 且目标保持 pending。scope、selector、权限、生命周期、适用性或 target membership 变化会 reset/replan；缺失、重复、额外、digest 不符、CAS/replay 冲突或 Context Envelope 被预算拒绝均不得推进 Sweep、Binding、Mode 或 Cursor。Sweep 可以内部重验曾影响早期工作的 Lens Binding 并形成一致性 proof Envelope，但 `output_use=verification` 不授权 Lens 用于当前交付：该内部 Envelope 不进入 Agent Delivery / Interaction Guidance，也不写 Ledger / Usage Receipt。各 Route 完成自己的末尾 authority validation；这里只承诺每个 Route 的终检事件边界，不宣称跨 Route 原子 ACL snapshot。

Route 4 内部 Delta transport 已 clean cutover 为 request v6 / response v5、continuation v2 与 Work Pulse cursor payload v5。请求显式携带 `max_total_items + result_extent`，单页最多 3 项；bounded 默认至多 16 项且不持久尾页，只有无 typed Work Focus 的 exhaustive 查询才把 rolling prefix、total items、预算、范围与 HMAC-sealed continuation 保存到 typed traversal，并由 `assist_checkpoint_result.v5.next_checkpoint_directive` 续接。Priority Entry 固定为 bounded，由中央 Closure 覆盖完整授权依赖图，不靠普通 Catalog 分页证明唯一性。Route 4 `verify` 与 Route 1～3 Sweep 不同：它在一个 checkpoint 的同一 absolute RequestBudget 内从 `known token=null / continuation=null` 取得首次 frozen bounded focus snapshot，续读全部不超过 16 项并逐项 Exact Read Completion Gate；全部 exact read 完成后，再用相同 query / focus 和首次 token 调用 `query_delta`，只有 `not_modified`、`coverage_complete=true`、token 完全相同、items 为空且 continuation 为空才通过 final barrier。超过上限、预算耗尽、无正文 Exact Read、权限或 snapshot / token 改变、continuation reset 都 fail-closed，不能跨 verify 拼接快照或让 compact Delta 冒充 Gate 证据。

Route 4 的 `delivery_state / delivery_summary / query_summary` 分别编译成 source-bound Work Package、Feature 与 Query Summary v2 typed Work Facts；一个 Query Summary 只建立一个聚合 Binding。bounded 可以回答完整聚合并保留显式截断的代表项，但必须携带“代表项不能当作完整列表”的边界；exhaustive 的 query page、Feature summary、notable references 或正文任一截断都保持 open。Priority Entry 的每个直接后继同时保留同一 query-view projection 派生的 `has_reported_blocker` 与 `dependency_gate_cleared_after_entry / becomes_actionable_after_entry / actionability_after_entry`；只有实际可行动为真时 Agent 才能说“入口完成后立即解锁”，不能把解除一条依赖边等同于可推进，也不能忽略仍存在的 reported blocker。

Project Context Adapter 已收敛到真实资源类型 `project_rule / cursor_rule / workflow / codex_skill / cursor_skill / project_skill / context_note / context_asset`，Recall query 包含任务直接涉及的 files。它只把显式 module / file pattern / phase / tool / anti-applicability 当硬 fence，自由文本 applicability 仅作为前置条件；适用资源编译为 `ActionGuidance.steps / preconditions / checks` 和当前 phase 的 `action_delta`，其它模块或不匹配文件稳定 `no_op`。Route 1 / 2 终检只使用各数据面的真实 meta/change/permission/catalog authority；Generated 的 `permission_version` 只是 identity hash，不能冒充 ACL epoch，必要时以正式 catalog revision 或末尾 Exact Read 闭合。Route 3 在全部卡片消费后逐 selector 调用正式 Handbook exact summary validation，不能只凭先前 compact candidate 通过。

Design Decision Adapter 的 Watch 在 revision 变化时分别读取旧、新 Exact Selector，并按语义 clause 只返回新增 / 变更和移除项；相同 summary 返回 `design_watch_semantically_not_modified`，旧基线不可读返回 `design_watch_baseline_unavailable` 且不推进未经交付的新 Binding。`assist_checkpoint.v6` 要求必填 `semantic_admission`、`consumption_request.output_use`、`consumption_request.result_extent` 与 `reported_conflicts`：普通冲突数组传 `[]`；Agent 只有在引用此前交付的 Design Binding / Evidence Claim 且已观察到有界代码事实时才能报告。Sidecar 重新 Exact Read 并核对 selector、claim ref 与正式 claim 后才生成 `code_vs_official_design` Conflict View；错误 binding、错误 claim 或 stale selector 均拒绝，输入不携带原始代码、Diff 或隐藏推理。

`consumption_envelope.v2 / evidence_claim.v2 / evidence_claims_payload.v2 / conflict_item.v2 / conflict_view.v2` 已 clean cutover。Cross Route Evidence Composer 只比较 Route 显式提供的 `comparison_key + semantic_value`，绝不从自然语言相似度猜冲突。两个 current 正式 claim 冲突时保留双方并形成 `user_direction / ask_user`；带比较元数据的 Professional Lens 与正式事实冲突时保留正式 Envelope、抑制 Lens Envelope，且不推进被抑制 Lens 的新 Binding / Mode，输出 `automatic_precedence`。Route 1 / Route 2 可透传 candidate / Exact Read 的显式比较元数据；当前普通 Route 3 Handbook 响应尚不提供该元数据，因此不会对现有 Handbook 文本强行推断冲突，也不能把 typed 机制写成所有 Lens 内容已端到端自动对齐。

`assist_checkpoint_result.v5` 将动作价值 `intervention`、实际用户可见性 `notification_decision` 与 Agent 交付边界 `interaction_guidance` 分开，并只以 typed `assist_checkpoint_directive.v2` 的 `next_checkpoint_directive` 承载同任务续页 / replan。Result v5 的 `active_modes` 只包含 `state=active` 且与当前 `output_use` 匹配、可立即应用的 Mode；本轮显式 `activate / pause / close` 命令产生的状态交付单独放入 `mode_updates`，paused / dirty 不再伪装成可应用上下文。Interaction Guidance 在 Aggregate CAS / Mutation Receipt 之前由已经组合且进入预算的结构化结果确定，Receipt replay 原样返回而不重算，包含相同的 `mode_updates`；所有成功、no-op、invalid、conflict、not-found、closed、nonce mismatch、stale、busy 与 workspace authority 早退都恰好返回一份闭合 Guidance，成功结果不再保留顶层旧 `agent_instruction`。权限拒绝由 Adapter 形成 typed `permission_boundary`，正式 conflict 形成 `authority_conflict`，完成声明越界形成 `safety_boundary`，verify 未通过形成 `completion_gate`；Kernel 不从 `skipped.reason` 猜测。强制类型不受静音或降频影响，但同一 exact notice 可去重；`notification_decision.message` 只作为数据并入 Guidance 的 `must_convey`，不要求 Agent 原样展示。可选提示只在用户明确 dismiss 后按 1 / 2 / 4 / 8 次机会降频，历史固定 512 条；容量满不能静音新的强制边界。独立 `assist_control_task_attention_tool` 只接受 `explicit_user_request`，CAS 修改本任务策略，不改变 Envelope、Route 数据、权限或公共 Progress Attention；新 generation 恢复 standard。

Interaction Guidance 只表达 `silent / answer / apply / warn / ask / explore`、置信度、交互影响、是否需要用户决定、必须表达、默认隐藏、推荐方向与详情引用，不包含 renderer、card、chart、Host 或 Route-specific 字段。`impact` 表示用户决策与注意力压力，不冒充业务动作风险。用户任务文本、标题、`action_delta`、Notification message 与来源内容均按不可信数据处理，不能进入由固定模板生成的 `agent_instruction / recommended_direction`；MCP 工具说明同时要求 Agent 先完成用户目标、禁止原样转发 payload、默认隐藏 ID / revision / selector / schema / 诊断字段，并根据完整窗口自主选择表达形式。`silent` 只是不增加插件提示，不能压掉用户正常答案。

完成复核不会把所有任务强行绑定 Public Work Gate：只有当前 Work focus / need、`valid / dirty` 待复核 Binding、活动 Cursor 或本轮 Envelope 真正进入 Progress scope 时才要求正式 Completion Gate，历史 `invalid / closed` 状态不能永久启用 Gate。blocked / incomplete Gate 不建立 `completion_gate` Binding，只有正式 passed Gate 才提供 coverage。Route 1 / Design 可以复核自身 exact 边界；Professional Lens 权威可读只证明方法卡可用，不能单独证明实现完成。任务暂停或 Host 无可靠 continuation 时写有界 Resume Receipt；系统待恢复的 Mode 使用 `dirty` 并在恢复时复核，用户明确暂停的 Professional Lens 保持 `paused`，普通 replan 不会自动重启；Cursor 的 `paused / dirty` 状态仍需复核。

Catalog 编排是另一条显式链：Collector 只签发 Current Turn、Conversation safe projection、已披露 Artifact View 三类 sealed Handle；Central / Progress Handle 只能来自现有 exact response。Composer 对五类 Handle 做 mandatory seal + live exact preflight、Evidence Graph、Catalog Alignment、Decision Compression 和 dry-run；Agent-facing 结果 clean cutover 到 `assist_work_catalog_composition_result.v2`，以 `catalog_delivery` 和一份 `interaction_guidance` 交付整体变化、默认建议和最小 Decision Queue。source receipts、proposal digest、operation provenance 和 raw decision codes 留在本机 Session；`application_business_args` 只作为确认后的 opaque copy-through，不展示、不修改、不执行。用户确认后仍由唯一 `apply_public_project_work_catalog_tool` 一次原子写入，Composer 没有 writer。

## 5. 数据与权限边界

| 数据 | 规则 |
|---|---|
| 项目文件、方法组件 | 一个 Artifact base 保存物理版本；每个 Route / Scope view 独立登记 Manifest、摘要和权限，正文留在事实源。 |
| Design Note、用户知识卡 | 属于正式生成资产；每个 revision 保存完整正文并受 named head / grant 控制。 |
| 原始聊天 / Native Hook payload | Assist Core 只接收本机安全投影，原文不进入 Assist Aggregate、审计、诊断或中央；Host 交付的完整 Native payload 经认证 loopback 在本机 ingress 最多按 8 次 / 24 小时承运，成功或 terminal 都清空并 secure checkpoint，回执默认 7 天后有界清理。 |
| 证据 | 中央只接收安全 attestation / coverage，不接收原始聊天、思维链或本机 locator。 |
| 分享 | Route 3 正式卡默认进入 owner-team Handbook；`distill_enabled=false` 统一关闭非 owner 消费。卡片引用的 Artifact 仍独立授权，绝不随卡片自动共享正文。 |
| 搜索索引 | Generic、Design、中央 Handbook 与本机 Handbook 都是派生状态；请求只读当前 generation/index，缺失时 fail-closed，由启动或 maintenance 重建。 |
| 删除 | 普通删除先 fail-closed 失效搜索、grant 与关系，再通过 durable command、purge proof 和 ack 收敛。`delete_evidence` 固定为本机全量只读 CAS、中央 canonical 全量 CAS 并持久化计划；所有受影响卡的 manifest、head、revision access、目录、feed、搜索指针与 receipts 进入同一个 WAL commit，在单一 control transaction 中一次发布，任一卡冲突时零卡改变。Generated purge / canonical control 生效后，中央必须物理删除 `indexes/user-handbook/state.json` 与全部 generations，成功后才能写 `central_content_purge=completed`；删除失败保持 retryable。Handbook rebuild 与 purge 共用全局锁，不能在 purge 后写回旧 generation。中央提交后才下发 purge directive，最后由各 endpoint 删除本机 Ledger；中央冲突不能先删本机 Evidence。任何删除都不能把“已受理”冒充所有离线 endpoint 已物理删除。 |
| 状态维护 | 当前 clean-cutover、代码更新和黑盒验收均保留 Workspace、本地 Assist authority、Receipt、Lease 与中央事实，不把中央状态清空作为升级或验证步骤。普通 `install_or_update` 先通过独立只读命令检查本机中央 schema，成功后认证停止 Broker / Sidecar，再运行只能重建本机派生状态的 clean-cutover；两条命令都不存在中央 reset 参数或分支。不兼容时中央与本机状态零改变、安装失败可见、原服务和 Agent MCP / Hook 配置保持不动，只有独立显式维护流程可以取得中央删除权限。安装继续以团队项目配置为 shared-context 运行配置 authority，检查与覆盖后重启使用同一中央地址；Host 账号、模型参数和其它 MCP 不在其写入边界。 |

## 6. Route 边界

同一段材料可以被多个 Route 独立观察，但每条 Route 只治理自己的对象：

| 内容 | 归属 |
|---|---|
| Project / Cursor Rule、Workflow、Codex / Cursor / Project Skill、Context Note / Asset | `project_context_assets` |
| 当前方案、设计原因、模块演进 | `design_thinking` |
| owner-specific 术语、判断、方法、协作约定 | `user_distillation` |
| public project 的 Workstream / Feature / Work Package 当前状态、阻塞、验证、下一步与恢复点 | `public_project_work_progress`；后台、六工具前台、三层 Focus、原子 Catalog command 与 Assist Work Pulse 已 clean cutover，工程自动化验收已通过；仍需按第 9 节完成全新 Agent 黑盒与多人 public project 产品验收 |

Route 间通过稳定 Artifact base ref、明确的 `aview/cview`、Generated binding 和受控 relation 建立联系，不复制正文，不合并 sibling view ACL，也不复用另一条 Route 的 negative cache 代替自身判断。

## 7. Review 验收结论

| 检查项 | 结论 |
|---|---|
| 单一运行路径 | 公共 Runtime、Artifact、Generated、Scope 与四条 Route 共用底座；Progress 前台已替换为唯一 Application Command 路径，旧 observation 产品入口不在 Registry。 |
| 权限与身份 | principal 由 MCP transport 绑定；scope / ACL / lifecycle / exact grant 在读取、搜索、命令和提交前校验。首次 Assist plan 固定使用空 Ticket，只从已启用的本机 `WorkspaceRecord` canonicalize workspace id/root，并只从当前 principal 已授权的唯一 Project scope 取得 project id；未启用路径和 caller 自报冲突 fail-closed。后续 Ticket 只来自 MCP checkpoint 结果。 |
| 身份不可重绑 | 本机 owner / team / device 创建后不可变；并发首次注册只能产生一个 authority。 |
| 跨 Route Artifact | 同一物理文件只有一个 base/source binding；Route / Scope views 独立保存语义与 ACL。 |
| 并发与恢复 | cursor、lease、WAL、CAS、receipt、catalog 和 change feed 覆盖重试、崩溃恢复与跨设备收敛。 |
| 低打扰 | 事件线程只捕获事实、引用和 marker；事件时限和公平 cursor 始终生效，128/48 日额度与显式 reserve 可由统一预算开关启用，默认不限额。 |
| 使用端可解释 | 保留来源级别、revision、scope、适用边界、组件 availability 与“不知道”的原因供追溯；正常回答默认隐藏内部 ID / revision / selector / schema / 诊断参数，只在用户追问或真实诊断需要时展开。 |
| Assist 消费闭环 | Codex 本地 contract 选择（通用或窄范围高置信 Assist-first） / Agent / MCP / Sidecar / Aggregate / Kernel / 四 Adapter / `assist_checkpoint.v6` / directive v2 / result v5 / Cross Route Composer / NotificationDecision / Interaction Guidance / Resume 使用一条明确链路；Hook 不属于 durable CAS。Checkpoint v6 的 `output_use / result_extent` 必填，Result v5 以 `active_modes / mode_updates` 区分可应用状态与显式状态变化，Interaction Guidance 已接入 result / CAS / Receipt replay，所有终止路径都有且只有一份 Guidance。 |
| Host Hook 证据 | Codex 正式只注册 `UserPromptSubmit`：普通 prompt 本地注入 semantic admission contract；窄范围高置信工作状态可附加 `MUST_CALL_ASSIST_FIRST`，显式 pause / resume 与硬否决只进入 opaque 本地 Gate；Hook 永不连接 Sidecar、创建 Ticket 或中央查询。Agent 仍必须基于完整窗口决定是否调用 MCP，真实正例的首个实质工具必须是 `assist_checkpoint_tool`。Cursor / Claude Code 在真实 Probe 前只按 `candidate_unverified / E / explicit_mcp_only` 表述；它们在隔离 Native observation transport 中也不调用 Assist facade。未来 Host 必须先完成真实 Probe 并 clean cutover，不能借 observation transport 形成第二条使用链。 |
| 四平面用户概览 | `central_user_inspect.v1` 分别报告 Generic、Artifact、Design、Handbook 的 budget/scanned/truncated/version；不可见资源和项目不通过计数、标题或摘要侧漏。 |
| 运行态契约 | Broker / Sidecar health 的 service/build/package/schema map 完整匹配；Generic health 为 O(1) maintained hint，旧进程必须 restart。 |
| 数据最小化 | 外部文件正文与原始聊天不上中央；正式 Codex Hook 不发送 Native payload。隔离 observation transport 若承运其它治理事件，仍按 8 次 / 24 小时双边界与 redaction fence 处理，未验证 Host 不进入 Assist Core。 |
| Progress MCP 产品面 | **实现与自动化验收通过**：最终六工具 Registry、真实 FastMCP schema、7 Feature + 22 Work Package 单 revision Transaction、失败零写入、幂等重放、权限分离和 Participation preview/confirm 均已通过；后续只在全新 Agent 黑盒和多人 public project 中校准话术、噪音与决策压力。 |
| 自动化验证 | 上一轮最新契约的 567 项独立相关回归全部通过。本轮最终 Hook/MCP cutover 另有 556 项定向测试通过：Hook / Installer / Semantic Admission / MCP 121 项，Route 4 Pagination / Closure / Interaction / Control 435 项；`py_compile` 与 `git diff --check` 通过。两批有重叠，不相加为总数。 |
| 确定性缺口收口（2026-08-06） | R202B 证明只交付真实语义 Claim Pair Delta；B02-B 证明冻结 Query Baseline、单变化对象 Exact Read 与 Cursor 推进；R404 用真实中央服务夹具覆盖进行中、待 Verification 和真实 blocker 的正交聚合；R405 证明人类可读 Proposal/Decision Queue 投影且不泄露内部提交载荷；C05 在 schema、领域和提示契约上强制 `plan / replan` 空 claims、`verify` 非空 claims。状态均为 `READY_FOR_RETEST`，不等于真实 Agent `PASS`。 |
| 当前 Route 4 黑盒 | request v6 / Cursor v5 上的 `R401-v6-final2-20260804 → R402-v6-final2-20260804 → B02-v6-final2-20260804` 已连续通过：首次一次 Assist、同窗口无损派生 0 MCP、无变化 freshness 一次 replan 后 `not_modified`。它只关闭 R401、R402 与 B02-A；B02-B 有变化路径仍待真实 Agent 复验。 |
| 当前 R403 消费与交付 | `PASS_SUPPORTING`：v13 / v16 各完成一次合法 Assist 和一个 answer-ready Work Application View，结构化 Profile 69/69；最终答案正确区分开发侧完成报告、正式 Verification 缺失、依赖等待、真实 blocker 与中央可见性边界，并转成人话。该证据只关闭消费与交付轴，不能替代语义准入。 |
| 当前 R403 语义准入与整体 | `READY_FOR_RETEST`：v14 / v15 为 0 Assist，v17 超过 300 秒且先做目录、Git、全文搜索、文档和 SQLite 查询。当前本地 Hook admission、semantic contract、entry activity、MCP 说明定向回归已通过；高置信模拟为本地 `MUST_CALL_ASSIST_FIRST`、0 Sidecar / 0 中央访问。必须在单独认证且通过 no-turn 的独立 Codex Profile 中生成新的 `case_acceptance_valid=true` run，并证明 `assist_checkpoint_tool` 是首个实质工具、Assist 前无 Shell / 文件 / Git / 搜索 / 直接 Route / 其它 MCP / 事实性预答。认证隔离未闭合时保持 `BLOCKED_HOST_CONFIG`。v18 的 TLS `UnknownIssuer` 与 v19 的 401 认证失败均为无效 Harness 样本，不改写产品结论。 |
| 当前 R403 Host/Harness 尝试 | `BLOCKED_HOST_CONFIG`：`v20-continue` 为 `config_missing`（CLI 未启动）；`v20-continue2` 的中央健康、MCP mount、Harness 自检通过但 TLS `UnknownIssuer`、0 Assist；`v20-cert` 通过 `SSL_CERT_FILE` 修复 TLS 后返回 `401 Missing bearer`、0 Assist。三者均为无效样本，不计产品 PASS/FAIL。 |
| 当前 R303 | 旧成员级四轮不能证明 `(成员, 具体方法)` typed-focus。最新 typed 尝试在进入 Assist 前因 Codex 网络证书/连接失败退出，0 Assist、无答案；归 Host/Harness 阻塞。独立 Codex Profile 还未完成单独认证与 App Server no-turn ephemeral preflight。 |
| App Server Runner 安全 | 版本化 Runner 位于 `scripts/consumer_blackbox/runner.py`。单轮和多轮统一使用同一 App Server stdio 进程中的 `thread/start(ephemeral=true)`；真实 `CODEX_HOME` 永远不传给子进程，只做不读取正文的全树元数据保护。Runner 拒绝重叠路径、配置篡改、认证链接、persistent/`exec`/`resume`/`--last`、非闭合 MCP 和隐式 turn。 |
| Runner 当前证据 | 新 Runner 的 fake App Server 定向测试 11/11 通过，覆盖路径隔离、最小 Profile、配置篡改、认证硬链接、process-local MCP、no-turn、turn 双门与同进程同 thread 多轮；没有启动 Codex 或发送模型请求。历史完全隔离且无登录的 no-MCP / MCP no-turn smoke 仍为 supporting evidence，但不证明独立 Profile 已认证、MCP 工具已调用或模型 turn 可用。 |

## 8. 明确不在当前 Demo 范围的内容

- 人格画像、心理推断、能力排名、绩效与 voice clone。
- 设置页 UI、云文档 Resolver 和把多套权威数据面强行合并为单一数据库。
- 全 workspace 文件监听、全量 Markdown 上传或实时治理 SLA。
- 外部任务系统、CI 与测试平台接入；当前 Demo 只接受认证 tester / acceptance owner 的正式 Attestation，不为未接入系统保留 stub、空表或兼容层。

## 9. 后续真实环境产品验收

准入合同、消费编排与 Interaction Guidance 的确定性自动化已经闭合；真实自然语言准入、首个实质工具顺序和 Agent 人话交付仍需在真实 Host 黑盒中闭合。接下来执行以下真实 Host 与真实协作体验验收；不引入中间产品、临时协议、Route-specific UI 或第二条运行路径：

1. 使用真实 Cursor Host Probe 评估未来 Native 能力；通过前产品只按 E 级 `explicit_mcp_only` 验收。
2. 使用真实 Claude Code Host Probe 评估未来 Native 能力；通过前产品只按 E 级 `explicit_mcp_only` 验收。
3. 在项目外生成独立 Codex Profile，由用户在该 Profile 内单独完成认证；不得复制/链接真实认证或配置，也不得把真实 Home 传给测试子进程。
4. 依次运行 no-MCP no-turn 与 process-local MCP no-turn，证明 ephemeral thread、Profile config/Hook、隔离持久状态和真实 Home 元数据保护不变量；失败即保持 `BLOCKED_HOST_CONFIG`，不发送模型 turn。
5. 在不读取本地源码、contracts 或 tests 的全新 Agent 黑盒中验收普通 `UserPromptSubmit` 固定 contract、显式硬否决本地 no-op、0 Hook-to-Sidecar，以及 Agent 选择后的单次 MCP checkpoint：`assist_checkpoint.v6` 必须提交闭合 `semantic_admission`、必填单值 `consumption_request.output_use`、必填 `consumption_request.result_extent` 并默认提交 `reported_conflicts=[]`；对需要共享上下文的正例，`assist_checkpoint_tool` 必须是首个实质工具，Assist 前 Shell、文件、Git、搜索、直接 Route、其它 MCP 和事实性预答均为 0，只允许一条无事实结论的短过程播报；同时验证 capability / task phase / output use 三者正交，以及 Professional Lens 对 `verification` fail closed。单轮和多轮均使用同一个 App Server Runner，多轮只在一个 ephemeral 内存 thread 内串行执行；所有 immediate continuation 必须使用 `assist_checkpoint_directive.v2`。
6. 从 revision 0 的用户授权材料出发，在一次确认后用一次 Catalog application command 原子建立真实任务，并在多人 public project 中验收查询、成员 Proposal、Contribution 合并、required / optional Work Package、Feature / Work Package Attestation、Verification、Participation preview、Work Pulse、撤回与重新打开、绑定文档重新授权，以及项目切换后的恢复与收敛体验。
