# shared-context 实现 Review

> Review 日期：2026-07-30
> Review 范围：公共治理底座、Route 1、Design Route、User Distillation Route、Public Project Work Progress Route，以及它们的中央服与使用端闭环
> 文档用途：说明当前产品能力、工程边界与验收口径。

## 1. 结论

公共事件与 Route 框架、Conversation Governance Runtime、Generated Asset Repository / Proposal Engine、Artifact Registry、Governed Scope Directory、Route 1、Design Route、User Distillation Route 和 Public Project Work Progress Route 使用同一套身份、权限、版本、任务与回执契约。

`public_project_work_progress` 的 Route、后台抽取、Control Store、Contribution / Verification、Note / Feature 派生、专用查询和六工具 Application Command 最终面已经 clean cutover；整批 Catalog 由一个 expected revision 和一个事务原子提交。使用端进一步完成了 Hook → persistent Sidecar → Assist Ticket → `assist_checkpoint.v2` request / `assist_checkpoint_result.v3` response → Consumption Kernel → 四 Route Adapter → Cross Route Evidence Composer → Notification Decision 的唯一链路，并补齐授权 Source Collector / Composer。当前没有为了开发顺序保留的中间产品、旧 schema reader、双写、别名、feature flag 或第二 writer。

实现完成不等于真实环境的产品验收已经闭合。`assist_checkpoint.v2`、Route 1 typed guidance、Route 2 real delta / reported conflict、Cross Route Composer、网络总预算、Sidecar 单 owner 与 Hook ingress lease 已通过定向测试、MCP / Hook / End-to-End、原四条 Route 回归和发布级完整回归，工程自动化验收已闭合。当前剩余工作只是真实 Host 与真实协作场景的产品验收：Cursor Host Probe、Claude Code Host Probe、最新安装服务上的 Codex Stop continuation、全新 Agent 黑盒体验和多人 public project 体验。

## 2. 用户现在得到什么

| 能力 | 当前结果 |
|---|---|
| 项目上下文资产 | Agent 可以发现当前项目中真正有用的 Project / Cursor Rule、Workflow、Codex / Cursor / Project Skill、Context Note / Asset；文件、模块、阶段等适用 fence 通过后，消费端直接形成步骤、前置条件、检查项和 action delta。本地优先使用原生文件工具，中央只登记安全 Manifest 与索引。 |
| 设计演进 | 从受控聊天投影与可信 Artifact 变更中维护产品、技术和美术持久设计对象，回答“当前方案是什么、为什么这样设计、某模块为什么改变”；Design Watch 只返回可复核 revision 的真实语义 Delta，Agent 报告的代码事实还要经 Sidecar 重新读取正式依据才形成冲突。 |
| 用户蒸馏 | 将 owner 的工作术语、判断框架、领域方法和协作约定沉淀为可修订、默认团队可见的独立卡片；关闭 Route 3 权限即可统一关闭非 owner 消费。 |
| 公共项目工作进度 | 围绕 public project 的 Workstream / Feature / Work Package 提供原子 Catalog、Contribution、Verification、Participation、exact query/read、三层 Focus、Work Pulse 和 Completion Gate；自动化契约与事务验收已通过，仍需真实多人场景校准体验。 |
| 跨 Agent / 跨设备 | Cursor、Codex、Claude Code 共用稳定 Source / Artifact / Generated Asset 身份；中央以权限过滤后的 catalog、change feed、exact revision 和 receipt 收敛。 |
| 按需使用 | 搜索先做权限与工程候选过滤，再在小候选集内判断；读取固定到 exact revision、hash、scope 和 grant，不把整库内容注入 Agent。 |
| 低压力主动辅助 | Agent 在关键检查点提交有界任务声明；Sidecar 复用 Context Lease，只在动作价值成立时消费。跨 Route 只比较显式可比较事实，不从文本猜冲突；用户可见性由独立 Notification Decision 和任务级 AttentionPolicy 控制，静音不删除 Agent 上下文。 |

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

endpoint 首次登记使用低心智自动流程：deployment bearer 作为受控团队安装的首次接入 authority，`setup_identity` 或 workspace 事件 worker 提交本机已确定的 `user_id + team_id + local_device_id + endpoint secret`。中央在同一状态锁内原子创建 `authenticated_endpoints.v3` 记录；精确重复请求幂等，任何 owner、team 或 secret 冲突均 fail-closed，旧 schema 直接要求重置且没有兼容读取。后续 Sidecar 固定先以 endpoint id + secret 调用 authenticated status refresh，只有中央明确返回 endpoint 未登记时才自动注册。中央不可用或配置错误时，identity setup 明确降级；workspace setup 仍完成本机启用并返回 `pending_background`，由事件 worker 持久重试中央收敛。系统不存在人工签发、复制或临时保存首次登记凭证的流程。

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

Broker / Sidecar `/health` 同时发布 service contract、`shared_context_clean_cutover.v4` build contract、包版本和完整 schema map；map 的 key 集合和值都必须 exact 匹配，缺项或多出旧项同样要求重启。Sidecar map 除 User state v17、Handbook selector / local index、Design member、Generated exact-read、LLM budget、event admission、owner read capability、authenticated endpoints 与 user owner sync 外，还显式覆盖 Route 4 本机状态、`assist_runtime_local.v9`、`assist_task_aggregate.v6`、`hook_governance_ingress.v5`、Native Hook wire、`assist_host_capability.v2`、checkpoint request / result、attention、Catalog Source Collector / Composer 及其两个本机权威库。Assist 的 Application Cursor v3、Evidence Binding v4、Context Lease v3 与双 applicability payload 通过 Aggregate 的闭合 schema 校验，不存在旧 reader/default。Broker map 同时覆盖 Public Project Work control / index / projection、六工具 Application wire、selector、Work View Token、continuation 与 Assist delta v3；两端还把 exact Shutdown request / response wire 纳入 map。`ctx doctor` 必须先比对 contract；旧进程 fail-visible，不能因为端口可连通而显示 ready。Generic storage health 只返回 maintenance 已发布的 O(1) immutable-generation hint，不调用 `list_resources()`、不遍历 authority、也不修索引。中央 LLM doctor 是认证的 Broker HTTP 操作，默认只检查 Broker 进程实际加载的配置，`--check-llm` 才由该进程执行最长 15 秒的真实 ping。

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

workspace setup 只提交本机 Workspace fact 和 durable `workspace_enabled`，不检查 Route 1、不等待中央服或索引。独立事件 worker 准备默认团队可访问、治理状态为 private 的 project / scope，再由 Dispatcher 按订阅执行 Route 与 command/receipt sync；显式 Route 1 workflow 仍可同步完成这条用户明确要求的链。中央或 Project scope 不可用时，Route 1 为高置信资产建立显式 local-workspace `aview`，只服务创建它的 endpoint、owner 与当前 workspace 本机推荐，不伪造中央 scope 或 outbox；精确 scope 到达后在同一 SQLite 事务只将对应 workspace view 替换为 governed project view，不影响 sibling，再发布。`reset_local_state` 保留 enabled Workspace，Sidecar 从 Workspace fact 恢复事件投递；Route 1 在自己的 `service_reconcile` 内检查 baseline / local-workspace view 并修复，setup 不参与。`reset_all` 删除 `workspaces.json`，重启不会重建旧项目，只有重新显式启用的 workspace 才产生新代次。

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

这三条 Sidecar 能力都接受 `user_handbook_read_selector.v1`，而不是只接受中央 canonical 参数。本机 selector 只允许当前 owner，并固定 local revision/hash；中央 selector 固定 canonical revision/hash/scope/grant。两种字段形状不能混用，Agent 也不能从展示字段重建 selector。

Handbook read-exact 的领域失败使用闭合产品状态：授权失败为 `needs_permission`，revision/hash/head/grant 冲突为 `stale`，缺失为 `not_found`；只有 Broker transport 不可达或团队 Broker 被关闭时才映射 `owner_offline`。失败响应不夹带正文，权限或冲突不能被统一包装为离线。

Handbook 持久索引为 `user_collaboration_handbook_index.v11`，本机索引为 `local_user_handbook_index.v6`。索引贯通 `transferable_application_contexts` 和 `person_specific_delta`：跨项目适用场景与人物差异参与人物能力召回；`origin_examples` 只随授权卡片返回用于解释证据边界，不进入一级搜索词；不读取或双写旧 `application_contexts`。它不改变 256 candidate 上界或 ACL，完整卡片仍只在 exact selector 和 Route 权限复核后读取。直接人物问题由 `consume_user_handbook_tool` 自动完成搜索、exact revision 读取和四类 intent-specific 投影，只返回受卡片约束的解释、行动、边界或步骤，不返回整张 Markdown 与原始 evidence。

中央 canonical 维护使用专用 `user_knowledge_canonical_maintenance.v3`，不复用 Generic Steward 提示词。候选先按同 owner、ACL、card type 与语义锚点收窄，再 exact hydrate 至多两个完整候选；其它候选只给有界 excerpt。`evolve / supersede` 只能基于完整候选，决策携带 observed target revision/hash 并在提交前 CAS。即使是没有 current / candidate 的第一张卡，也必须由 Central Steward 返回闭合 `new` 决策；LLM 不可用、输出不闭合或 target stale 时保持 retryable，不生成确定性 canonical revision 或 terminal receipt。

入口边界是闭合的：通用 `/resources/search` 的 Generated 分支只召回 Design，不召回 User 卡片；User 卡片只能由 `/user-handbook/search` 发现，并由 `/user-handbook/read-exact` 按搜索返回的 exact selector 读取。`/resources/get` 对 User canonical id 返回不可见，也不会回退到同名 generic shadow。这样 owner、`include_inferred`、confirmation、maintenance、scope 与 grant 的 Handbook 专用过滤不能被通用搜索旁路。

Owner 可把 unresolved component slot 绑定到 exact Artifact 版本，也可只授予目标组件的 read-through grant。绑定会形成新的 Playbook revision；授权组件不扩大整张方法卡或其它文件的权限。

Method Component 的中央关系固定 `cart + exact owner-private user_distillation cview/revision`。实际读取时，grant 进一步解析到 source endpoint 的 exact aview/revision；组件 view 的 governed scope 与对 caller 的 grant scope 分开保存。当前 `content_strategy` 只有 `local_only` 和 `owner_read_through`，不会因 Playbook 被分享而上传组件正文。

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

正式使用链是 Native Hook 薄客户端通过 Bearer-authenticated loopback HTTP 连接 persistent Sidecar；高频 Hook 的同步 Assist 路径只做 Assist Ticket 与 dirty-key Gate，不启动 LLM、中央查询、正文读取或每步 Python composition root。完整窗口语义由 Agent 在 `plan / replan / verify` checkpoint 中提交闭合 `assist_checkpoint.v2` 声明，Sidecar 以 `assist_task_aggregate.v6` 和 `assist_runtime_local.v9` 做单 revision CAS。Aggregate 原子保存 `assist_evidence_binding.v4`、`assist_context_lease.v3`、Professional Lens / Project Guard Mode、`assist_application_cursor.v3`、Ledger、Resume / Usage Receipt 与 TaskAttentionPolicy；新 `plan` 创建 generation，`replan` 留在当前 generation，连续 `verify` 始终留在同一 generation。

每条 Binding 同时固定 declaration-side `assist_binding_applicability_scope.v1` 与 source-side `assist_binding_source_applicability.v1`。前者覆盖 workspace、project、实体、goal、planned actions、output 和 phase，后者覆盖模块、文件、Feature、阶段、工具、反适用与 advisory 条件。只有当前 `valid` Binding 派生 `covered_context_types`；scope 或来源适用性变化会先撤销 coverage，成功复核产生新的 Binding identity，失败则在本次 checkpoint 有限收敛为 `invalid`，不能永久 dirty，也不能发生 invalid→valid ABA。`completion_gate` 只有正式 Gate passed 后才可建立 coverage Binding。

Hook Runtime 对每条合法 Native observation 固定先写 `hook_governance_ingress.v5` SQLite WAL，再提交轻量 WindowActivity，最后进入 Assist Gate。Ingress 持久化 activity pending / committed 调度状态；`window_activity.v11` 则把 request identity 去重回执与 activity mutation（含 identity / workspace 缺失的确定性 no-op）放在 WindowActivity 自己的同一 SQLite 事务。即使进程在 activity commit 后、Ingress ack 前崩溃，worker 也会通过同一 observation identity 重放回执，而不是再次推进 activity generation；只有 activity 已获得 durable ack，worker 才以 `window_activity_pre_recorded=true` 继续治理。WindowActivity 回执固定保留 8 天并按批次清理，覆盖 24 小时投递上限与 7 天 Ingress receipt / 重启安全期；仍受保护的 pending observation 不进入清理批次。

隐私边界是两层而不是“原文从不经过 Sidecar”：Host 提供的完整 Native payload 在大小上限内经本机 loopback 进入 durable governance ingress。成功或永久失败时，在清空 raw payload 的同一事务设置 durable `redaction_pending`；只有 secure WAL checkpoint 完成后才解除该栅栏。checkpoint 暂时失败时由维护、重启和关机流程续做，栅栏解除前对应回执不可清理。关机先进入 `draining`；残余 checkpoint 失败时健康与 Assist 状态显式 fail-closed 为 `blocked`，相同 service identity 可重复 shutdown 只续做同一 fence，不提前释放 owner。失败最多尝试 8 次且原文最多保留 24 小时，边界到达后转为不可再 claim 的 `terminal_failed`，同时清除 raw、整个 activity result、activity committed time 与 agent/event/workspace 等可识别字段，只保留 digest、错误类型、次数、原因和时间。completed / terminal receipt 默认 7 天后有界清理。Assist Core 只接收 Hook Runtime 抽取的有界 opaque / 文件 / 工具 / 状态 / 长度与哈希投影，不接收完整 prompt、命令、工具结果、transcript 或正文；原始 payload 不写诊断日志或中央服。治理成功后若 Conversation Runtime / Route 已准入其中的聊天或证据，相关本机 Inbox、投影与 retention 继续服从治理端既有契约，不属于 Assist Core 留存。文件写入只形成 activity、治理观察和有限 dirty key，不直接触发中央 Recall 或 Exact Read。`agent_name` 在 Hook CLI、wire、Host Adapter 与持久状态中统一使用公共 `canonical_agent_name`，未知产品标识保持 unknown，不猜测到其它 Host 身份分区。

Broker 与 Sidecar 的启动均以同一类跨进程 launch lock 串行化 service discovery / start，HTTP Server 再持有进程级 owner lock，避免两个服务同时声称同一运行时 authority。Bearer token 的 authority 位于 auth state，不写 service record；每次受管启动生成随机 `service_instance_id` 并写 record，健康端在 Bearer 认证后回报 build/runtime contract、instance id 和自身 PID。status 通过 exact health contract 确认 record 对应当前服务；stop 不把一次 health probe 当作后续发信号的授权，而是调用 service-token-only 的精确 `/control/shutdown`，由服务进程原子核对 service、instance id、PID 与 Bearer，并先闭合 redaction fence。只有 fence 完成才确认关闭并自行退出；`draining / blocked`、认证不可达、响应不闭合或退出超时都保留 record，绝不向裸 PID 发信号。启动未就绪时只允许使用本轮持有的 `Popen` handle 清理。关闭响应完成发送后，服务才从非 request-handler 线程退出；所有 serve 入口最终执行 `server_close()`，Sidecar 随后收口 worker 与 owner lock。`stop_all` 聚合失败，reset 在全部服务确认 stopped / not-running 前零删除。Governance ingress 的 running job 由 lease token + expiry 保护，只有过期 lease 且未超尝试 / 原文期限才可恢复，worker complete / fail 都必须携带当前 lease token；进程崩溃由 OS 文件锁释放和 lease expiry 收敛，而不是初始化时抢回全部 running job。

所有需要文件级跨进程互斥的路径统一复用公共 `process_file_lock`：Windows 使用 `msvcrt` byte-range lock，Unix 使用 `fcntl.lockf`，本进程再按 canonical path 串行线程。锁文件作为持久 inode 保留，release 不 unlink；owner 异常退出时由操作系统释放，不使用 PID metadata、stale reaper 或裸进程探测。JsonStore、Broker / Sidecar launch、HTTP owner、Progress 公共状态、Generic Search generation、Generated Commit Coordinator 与 Assist checkpoint guard 均服从同一绝对 timeout 契约。

Hook mutation、同 revision observation 以及没有 Aggregate 的 ignored / no-op / deferred decision 统一使用 `request_receipts.request_id` 主键；payload hash 或 operation 不同即冲突，不存在与 mutation 竞态的第二张 decision 表。无 Aggregate receipt 默认按 7 天 recovery window 有界清理。首次 Host binding 使用固定 64 个 identity lock stripes：相同 host alias 即使来自不同 session 也串行，无关窗口不会被一把全局锁阻塞。

Assist checkpoint 另使用按 task id 哈希的固定 256 个跨进程 stripes；取得 guard 后才重新核对 replay、revision 与 directive nonce，再执行 Recall / Exact Read，SQLite CAS 继续作为最终提交 authority。同 revision 并发只允许一次权威读取。6 秒等待超时后再次检查 receipt 和 Aggregate：已经提交则 replay / stale，未变化则返回 retryable `assist_checkpoint_evaluation_busy`；首次 `plan` 尚无 durable Aggregate 时不伪造 Ticket。

MCP 生产入口唯一为 `shared_context.mcp.server.main() -> FastMCP stdio`。Assist 四工具与已有业务工具共享同一个 FastMCP Registry 和进程级 singleton Sidecar；生产包没有手写 JSON-RPC parser、第二 stdio server 或另一套工具入口。

Consumption Kernel 通过 Project Context、Design Decision、User Professional Lens、Public Work 四个 Adapter 消费现有 Route 数据。跨 Route 结果不固定截断 top-3，而按权威顺序服从 `max_context_tokens`；超预算 Envelope 对应的未交付 Binding / Mode / Cursor 不推进。权威查询软 / 硬 deadline 为 1.5 / 4 秒；同一 checkpoint 的 Recall 与各 Adapter 共享 absolute RequestBudget，有界 executor 在 running + pending capacity 耗尽时快速返回 partial，超时会取消未开始 Future，运行中的 HTTP connect / body chunk 也只能使用剩余预算，不能由客户端默认 10 秒突破 Kernel 总 deadline。Route 3 共享消费只接受 project binding、owner-team Handbook scope 和 current `latest_shared[grant]`，Owner Review 是修正控制面，旧 revision grant 原子 withdrawn；Route 4 的 Focus 同时支持 Workstream / Feature / Work Package，并在中央有界解析父子 closure。

Route 1～3 的完成复核由唯一 route-neutral Verification Sweep Coordinator 管理，并保存为唯一 `verification_sweep_cursor_payload.v1` Cursor。首次 `verify` 冻结稳定语义 target、selector、content/permission/lifecycle fence、双 applicability 和验证要求集合；target identity 不依赖可变 Binding ID。每个 checkpoint 对 Route 1 / 2 / 3 最多分别 Exact Read 2 / 2 / 4 个目标，并拥有新的独立 RequestBudget。全集未完成时结果固定为 `incomplete`，Aggregate 原子保存 proof 与剩余位置，`assist_checkpoint_result.v3.next_checkpoint_directive` 携带新 Ticket nonce 要求连续 `verify`；SQLite 重启从剩余目标继续。proof 建立前必须使用目标 Binding 的 exact selector 与 fragment locator，连同 claim、comparison key 和 semantic value 重算每条 `evidence_claim_ref`；selector、fragment 或 claim ref 任一不闭合，整批 fail-closed 且目标保持 pending。scope、selector、权限、生命周期、适用性或 target membership 变化会 reset/replan；缺失、重复、额外、digest 不符、CAS/replay 冲突或 Context Envelope 被预算拒绝均不得推进 Sweep、Binding、Mode 或 Cursor。各 Route 完成自己的末尾 authority validation；这里只承诺每个 Route 的终检事件边界，不宣称跨 Route 原子 ACL snapshot。

Route 4 内部 Delta transport 已 clean cutover 为 request / response v3：总相关项最多 16，单页最多 3；HMAC-sealed continuation 固定 principal、project、三层 focus、snapshot、Work View Token、offset 与 page size。普通 plan / replan 每次读取一页，把 continuation 留在 dirty Work Pulse Cursor，并由 `assist_checkpoint_result.v3.next_checkpoint_directive` 携带新 Ticket nonce 要求立即续接。Route 4 `verify` 与 Route 1～3 Sweep 不同：它在一个 checkpoint 的同一 absolute RequestBudget 内从 `known token=null / continuation=null` 取得首次冻结快照，续读全部不超过 16 项并逐项 Exact Read Completion Gate；全部 exact read 完成后，再用相同 query/focus 和首次 token 调用 `query_delta`，只有 `not_modified`、`coverage_complete=true`、token 完全相同、items 为空且 continuation 为空才通过 final barrier。超过上限、预算耗尽、无正文 Exact Read、权限或 snapshot/token 改变、continuation reset 都 fail-closed，不能跨 verify 拼接快照或让 compact Delta 冒充 Gate 证据。

Project Context Adapter 已收敛到真实资源类型 `project_rule / cursor_rule / workflow / codex_skill / cursor_skill / project_skill / context_note / context_asset`，Recall query 包含任务直接涉及的 files。它只把显式 module / file pattern / phase / tool / anti-applicability 当硬 fence，自由文本 applicability 仅作为前置条件；适用资源编译为 `ActionGuidance.steps / preconditions / checks` 和当前 phase 的 `action_delta`，其它模块或不匹配文件稳定 `no_op`。Route 1 / 2 终检只使用各数据面的真实 meta/change/permission/catalog authority；Generated 的 `permission_version` 只是 identity hash，不能冒充 ACL epoch，必要时以正式 catalog revision 或末尾 Exact Read 闭合。Route 3 在全部卡片消费后逐 selector 调用正式 Handbook exact summary validation，不能只凭先前 compact candidate 通过。

Design Decision Adapter 的 Watch 在 revision 变化时分别读取旧、新 Exact Selector，并按语义 clause 只返回新增 / 变更和移除项；相同 summary 返回 `design_watch_semantically_not_modified`，旧基线不可读返回 `design_watch_baseline_unavailable` 且不推进未经交付的新 Binding。`assist_checkpoint.v2` 新增必填 `reported_conflicts`：普通调用传 `[]`；Agent 只有在引用此前交付的 Design Binding / Evidence Claim 且已观察到有界代码事实时才能报告。Sidecar 重新 Exact Read 并核对 selector、claim ref 与正式 claim 后才生成 `code_vs_official_design` Conflict View；错误 binding、错误 claim 或 stale selector 均拒绝，输入不携带原始代码、Diff 或隐藏推理。

`consumption_envelope.v2 / evidence_claim.v2 / evidence_claims_payload.v2 / conflict_item.v2 / conflict_view.v2` 已 clean cutover。Cross Route Evidence Composer 只比较 Route 显式提供的 `comparison_key + semantic_value`，绝不从自然语言相似度猜冲突。两个 current 正式 claim 冲突时保留双方并形成 `user_direction / ask_user`；带比较元数据的 Professional Lens 与正式事实冲突时保留正式 Envelope、抑制 Lens Envelope，且不推进被抑制 Lens 的新 Binding / Mode，输出 `automatic_precedence`。Route 1 / Route 2 可透传 candidate / Exact Read 的显式比较元数据；当前普通 Route 3 Handbook 响应尚不提供该元数据，因此不会对现有 Handbook 文本强行推断冲突，也不能把 typed 机制写成所有 Lens 内容已端到端自动对齐。

`assist_checkpoint_result.v3` 将动作价值 `intervention` 与实际用户可见性 `notification_decision` 分开，并增加 typed `next_checkpoint_directive` 承载同任务续页 / replan。权限拒绝由 Adapter 形成 typed `permission_boundary`，正式 conflict 形成 `authority_conflict`，完成声明越界形成 `safety_boundary`，verify 未通过形成 `completion_gate`；Kernel 不从 `skipped.reason` 猜测。强制类型不受静音或降频影响，但同一 exact notice 去重。可选提示只在用户明确 dismiss 后按 1 / 2 / 4 / 8 次机会降频，历史固定 512 条；容量满不能静音新的强制边界。独立 `assist_control_task_attention_tool` 只接受 `explicit_user_request`，CAS 修改本任务策略，不改变 Envelope、Route 数据、权限或公共 Progress Attention；新 generation 恢复 standard。

完成复核不会把所有任务强行绑定 Public Work Gate：只有当前 Work focus / need、`valid / dirty` 待复核 Binding、活动 Cursor 或本轮 Envelope 真正进入 Progress scope 时才要求正式 Completion Gate，历史 `invalid / closed` 状态不能永久启用 Gate。blocked / incomplete Gate 不建立 `completion_gate` Binding，只有正式 passed Gate 才提供 coverage。Route 1 / Design 可以复核自身 exact 边界；Professional Lens 权威可读只证明方法卡可用，不能单独证明实现完成。任务暂停或 Host 无可靠 continuation 时写有界 Resume Receipt；恢复只加载已验证状态和 Delta，paused / dirty Mode 或 Cursor 必须重新复核。

Catalog 编排是另一条显式链：Collector 只签发 Current Turn、Conversation safe projection、已披露 Artifact View 三类 sealed Handle；Central / Progress Handle 只能来自现有 exact response。Composer 对五类 Handle 做 mandatory seal + live exact preflight、Evidence Graph、Catalog Alignment、Decision Compression 和 dry-run，只返回整体 Proposal。用户确认后仍由唯一 `apply_public_project_work_catalog_tool` 一次原子写入，Composer 没有 writer。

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
| Reset | 在 LocalSidecar 与任何 Route schema 初始化前执行，但必须先通过服务实例认证确认目标均 stopped / not-running。任一 unverified / failed 时 safety error 且零删除。`reset_local_state` 只清插件派生 runtime、queue、logs、cache、generated 与 Artifact Registry 状态并保留 Workspace；`reset_all` 还删除 Workspace 登记，避免旧项目重启重建。两者均保留原生 transcript、Identity、Device、LocalPolicies、配置、认证凭据和业务文件；中央只有在 URL、端口与 service record 精确证明为本机部署时才允许清理。 |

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
| 权限与身份 | principal 由 transport 绑定；scope / ACL / lifecycle / exact grant 在读取、搜索、命令和提交前校验。无 Hook 的首次 Assist plan 只从已启用的本机 `WorkspaceRecord` canonicalize workspace id/root，并只从当前 principal 已授权的唯一 Project scope 取得 project id；未启用路径和 caller 自报冲突 fail-closed，Hook Ticket 则继续以 Aggregate 为 workspace authority。 |
| 身份不可重绑 | 本机 owner / team / device 创建后不可变；并发首次注册只能产生一个 authority。 |
| 跨 Route Artifact | 同一物理文件只有一个 base/source binding；Route / Scope views 独立保存语义与 ACL。 |
| 并发与恢复 | cursor、lease、WAL、CAS、receipt、catalog 和 change feed 覆盖重试、崩溃恢复与跨设备收敛。 |
| 低打扰 | 事件线程只捕获事实、引用和 marker；事件时限和公平 cursor 始终生效，128/48 日额度与显式 reserve 可由统一预算开关启用，默认不限额。 |
| 使用端可解释 | 返回卡片来源级别、revision、scope、适用边界、组件 availability 与“不知道”的原因。 |
| Assist 消费闭环 | Hook / MCP / Sidecar / Aggregate / Kernel / 四 Adapter / checkpoint request v2 / result v3 / Cross Route Composer / NotificationDecision / Resume 使用同一 durable CAS 链；静音不改变证据或权威状态。Route 1 guidance、Route 2 real delta / reported conflict 与跨 Route precedence 已实现，定向、整链和发布级完整自动化回归均已通过。 |
| Host Hook 证据 | Codex 已按当前契约接线，仍需在最新安装服务上复验 Stop continuation 与 `stop_hook_active` 围栏；Cursor / Claude Code 的候选 B 契约尚无真实 Host Probe，运行时能力因此 fail-closed 为 `candidate_unverified / E / explicit_mcp_only`。其 Native 事件只进入治理 observation，不调用 Assist facade、不创建隐藏 Aggregate，也不会执行或发布候选同轮注入。 |
| 四平面用户概览 | `central_user_inspect.v1` 分别报告 Generic、Artifact、Design、Handbook 的 budget/scanned/truncated/version；不可见资源和项目不通过计数、标题或摘要侧漏。 |
| 运行态契约 | Broker / Sidecar health 的 service/build/package/schema map 完整匹配；Generic health 为 O(1) maintained hint，旧进程必须 restart。 |
| 数据最小化 | 外部文件正文与原始聊天不上中央；Assist Core 不接收 Native 原文。完整 Native Hook payload 只在本机 ingress 按 8 次 / 24 小时双边界承运，成功和 terminal 均物理脱敏；生成资产正文按正式 revision 受控保存。 |
| Progress MCP 产品面 | **实现与自动化验收通过**：最终六工具 Registry、真实 FastMCP schema、7 Feature + 22 Work Package 单 revision Transaction、失败零写入、幂等重放、权限分离和 Participation preview/confirm 均已通过；后续只在全新 Agent 黑盒和多人 public project 中校准话术、噪音与决策压力。 |
| 自动化验证 | **工程自动化已通过**：Assist Domain / Application、Route 1 / 2、跨 Route Composer、RequestBudget / bounded executor、Sidecar owner / token / ingress lease、MCP / Hook / End-to-End、原四条 Route 定向回归，以及 compile、diff check 和发布级完整回归均已闭合。 |

## 8. 当前未实现的内容

- 人格画像、心理推断、能力排名、绩效与 voice clone。
- 设置页 UI、云文档 Resolver 和把多套权威数据面强行合并为单一数据库。
- 全 workspace 文件监听、全量 Markdown 上传或实时治理 SLA。
- 外部任务系统、CI 与测试平台接入；当前 Demo 只接受认证 tester / acceptance owner 的正式 Attestation，不为未接入系统保留 stub、空表或兼容层。

## 9. 后续真实环境产品验收

工程自动化已经闭合；以下事项只验证真实 Host 行为和真实协作体验，不再引入中间产品、临时协议或第二条运行路径：

1. 使用真实 Cursor Host Probe 验证同轮注入、MCP 驱动、事件承运、fail-open、漏调用、循环和完成边界；通过前保持候选能力与安全降级口径。
2. 使用真实 Claude Code Host Probe 验证同轮注入、MCP 驱动、事件承运、fail-open、漏调用、循环和完成边界；通过前保持候选能力与安全降级口径。
3. 安装最新服务后，在 Codex 复验 pending verify 的 Stop continuation 与 `stop_hook_active` 循环围栏。
4. 在不读取本地源码、contracts 或 tests 的全新 Agent 窗口做黑盒体验验收：工具 schema 不得出现 `unknown`；`assist_checkpoint.v2` 默认提交 `reported_conflicts=[]`；Route 1 guidance、Route 2 Delta、正式冲突复核、Handbook 边界、Work Pulse、通知降频、权限降级与恢复应形成连贯链路。
5. 从 revision 0 的用户授权材料出发，在一次确认后用一次 Catalog application command 原子建立真实任务，并在多人 public project 中验收查询、成员 Proposal、Contribution 合并、required / optional Work Package、Feature / Work Package Attestation、Verification、Participation preview、Work Pulse、撤回与重新打开、绑定文档重新授权，以及项目切换后的恢复与收敛体验。
