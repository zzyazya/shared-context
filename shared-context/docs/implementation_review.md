# shared-context 最终实现 Review

> Review 日期：2026-07-14
> Review 范围：公共治理底座、Route 1、Design Route、User Distillation Route，以及它们的中央服与使用端闭环
> 文档用途：说明当前产品能力、工程边界与验收口径。

## 1. 结论

公共事件与 Route 框架、Conversation Governance Runtime、Generated Asset Repository / Proposal Engine、Artifact Registry、Governed Scope Directory、Route 1、Design Route 和 User Distillation Route 使用同一套身份、权限、版本、任务与回执契约。

`progress_statistics` 仍是方案，不属于当前实现范围。

## 2. 用户现在得到什么

| 能力 | 当前结果 |
|---|---|
| 项目上下文资产 | Agent 可以发现当前项目中真正有用的 rules、skills、workflows、Agent assets 和 project tooling；本地优先使用原生文件工具，中央只登记安全 Manifest 与索引。 |
| 设计演进 | 从受控聊天投影与可信 Artifact 变更中维护产品、技术和美术持久设计对象，回答“当前方案是什么、为什么这样设计、某模块为什么改变”。 |
| 用户蒸馏 | 将 owner 的工作术语、判断框架、领域方法和协作约定沉淀为可确认、可修订、可分享的独立卡片，降低沟通摩擦。 |
| 跨 Agent / 跨设备 | Cursor、Codex、Claude Code 共用稳定 Source / Artifact / Generated Asset 身份；中央以权限过滤后的 catalog、change feed、exact revision 和 receipt 收敛。 |
| 按需使用 | 搜索先做权限与工程候选过滤，再在小候选集内判断；读取固定到 exact revision、hash、scope 和 grant，不把整库内容注入 Agent。 |

治理端允许慢、允许合并高频机会事件，也允许在预算恢复后继续；使用端只读取已经提交并建立索引的版本，不等待后台重新治理。

## 3. 公共底座

### 3.1 事件与 Route

事件只描述“发生了什么”，不携带 Route 动作。`EventDefinitionRegistry` 统一事件名、schema、隐私分类和 producer authority，`RouteRegistry` 负责订阅，Dispatcher 不引用具体 Route。

窗口长时静默是通用事实 `agent_window_long_silence_observed.v3`。Window Runtime v9 默认在可靠窗口静默 1800 秒后产生，持续静默最多每 21600 秒重复一次，只在最近活动后的 24 小时 horizon 内生产；之后由低频 `service_reconcile` 补偿。Sidecar 默认每 300 秒做一次轻量检查，但 timer tick 不是 ContextEvent。长静默必须携带 payload 外的 durable producer authority；generic emit 即使伪造完整 payload 也会被拒绝。Dispatcher 在派发前和 Route 执行期间持续复核 claim、lease、窗口 generation、workspace 与 payload facts，任一变化都禁止后续提交。

window identity 不包含 cwd，同一窗口可关联多个 workspace；observed-order CAS 阻止乱序 start 覆盖新 terminal。可靠 active 超过 2 小时只会转为 unknown，不会按 TTL 假装 idle；普通匿名活动保守抑制 4 小时，匿名 operation start 永久 fail-closed。用户可通过 `inspect -> exact target + generation -> confirm -> status` 显式确认崩溃窗口已经结束；known-active 不可清除，确认与 durable receipt 在同一事务提交并写审计。

### 3.2 Conversation Governance Runtime

公共 Runtime 的控制库使用 `conversation_governance.v4`，统一提供：

- 稳定 Source Catalog、受保护 locator vault 和 authenticated attribution；
- Route 独立 projection profile、consumer binding、cursor 和 processed outcome；
- adoption、backfill、catch-up、incremental、coverage 与 source unavailable 状态；
- 批处理、预算、任务 lease、过期回收、WAL、processing unit 和 Effect receipt；
- 当前窗口 Conversation Inbox 与跨 Agent Resolver，失败不推进 cursor，重放不重复副作用。

Design 首次接管最近 30 天的可靠历史；User Distillation 首次接管最近 14 天的 owner 工作表达。当前窗口 Inbox 正文采用 14 天 retention。原始聊天正文不进入 ContextEvent、audit、diagnostic 或中央服。

跨 Agent 历史发现按 Resolver 注册顺序使用持久候选游标，每次最多解析 200 个 transcript；首个有界页面完成 bootstrap，未穷尽时一小时后续页，穷尽后每 24 小时低频发现新来源。普通交互事件只写 marker / durable pending，不枚举历史也不运行治理 LLM；两次 discovery 之间的 reconcile 只刷新已绑定来源和 Hook Inbox。

policy 或 adoption epoch 变化会在一个事务中取消旧 pending / retryable / running task；commit 前再次复核 epoch。terminal、expired 或 cancelled task 清空 projection payload，Inbox 与投影 retention 由 Sidecar 后台主动维护，不依赖新的 capture 事件。

### 3.3 Artifact Registry

Artifact 表示可由授权事实源回读的外部文件；本机与中央 Registry 当前唯一 schema 分别为 `local_artifact_registry.v11` 和 `central_artifact_registry.v9`，不复制文件身份，也不把路径当身份：

- 本机一个随机 `lart` base 只保存物理身份、必填 `file_identity_key`、稳定 full digest、binding、版本与 lifecycle；唯一 file-id 且旧 locator 消失或严格复核的 case-only rename 保留 lart/binding 并升 revision，旧 locator 仍存在的 copy/hardlink 新建 lart；同 digest 但文件身份或稳定读取元数据变化也升 revision；
- 中央一个 `cart` base / source binding 对应同一外部 Artifact，每个 Route / Scope 使用独立 `cview/revision`、grant 与 terminal receipt；
- `resources.local.json` 只保存 owner-private 的可重建 base 投影，SQLite view 才是 Route 语义与权限真相；搜索和读取返回明确 view selector，多视图 `cart` 直接读取会 fail-closed；
- 中央 `artifact_search_documents / artifact_search_partitions / artifact_search_postings` 与 cview 发布、grant 变化、更新、撤销处于同一 SQLite 权威事务；一个 cview 进入 inherent owner/private partition，并只进入与当前 cview revision、cart revision/digest exact 匹配的 active grant scope partitions。query 最多 24 个 term，token 与空查询都固定最多召回并 exact 检查 256 个 cview candidate，响应回显 budget、scanned 与 `truncated`；
- Route 1 未先收录某个方法组件时，User Route 仍可从真实引用建立 metadata-only Manifest；
- 同一文件的 Route 1 project view、Design view 与 User owner-private view 共享 base/source binding，但权限绝不取并集；中央不保存正文、patch 或绝对路径。

旧 `ctx artifact`、`discover-personal`、`LocalSourceReader.manifest_for_file` 及其 generic file writer 已删除。外部文件只能由授权 Route / Resolver 形成 observation 后进入 Local Artifact Registry；`allowed_personal_asset_roots` 只是回读授权，不启动目录扫描。generic publish 在 Sidecar 与 Team Broker 两层拒绝 Artifact identity。

`local_file / owner_local_file` 不被冒充或适配为 Artifact：generic ingress 对它们单独 fail-closed，Sidecar 不再提供 same-device/public-checkout generic file reader。Artifact 正文只从 locator vault + exact view + grant 的专用链读取。

Artifact Command ingress 按 operation 与 route_scope 闭合 command、Manifest、content index、route claims 和 installation proof；Design Proposal ingress 闭合 envelope、route payload、design object、Manifest、revision ref 和 artifact members。两者都在 pending/command row 前拒绝未知字段、raw chat、reasoning、locator、绝对路径与越界 payload，失败请求不留权威状态。

读取 capability 固定 `cart + canonical record revision + cview/revision + source endpoint aview/revision + source binding/revision + route_scope + governed_scope_ref + grant_scope_ref + operation + full digest`。`governed_scope_ref` 是 view 自身范围，`grant_scope_ref` 是本次授权范围，二者独立；bare base、stale view 或任一字段不匹配均 fail-closed。

### 3.4 Generated Asset 与 Proposal

Design Note 和用户知识卡是不可由外部文件重建的正式生成资产。公共 Repository 为每个正式 revision 保存不可变完整 Markdown，并用 named heads 选择 owner、owner-confirmed 或具体 shared grant 当前可见的 exact revision。

中央 Generated 事实统一位于 `resources/generated/{canonical_resource_id}/manifest.json`、`heads.json`、`revisions/*` 与 `revision-access/*`；根级 `resources/{id}.json` 只属于通用 Context Resource，不存在 Generated 兼容读取。通用 Resource、Artifact cview、Generated Design 与 User Knowledge 分别使用 `indexes/search/*`、Artifact SQLite postings、`indexes/generated-route-search/design_thinking/*` 和 `indexes/user-handbook/generations/{generation}/postings.sqlite3` 四套隔离的召回平面；索引不是权限事实源。Design Generated 与 Handbook 都使用 immutable generation、最多 24 个 query term 和全请求固定 256 candidate budget，并回显 scanned、total hint 与 `truncated`。Handbook v3 由 `indexes/user-handbook/state.json` 指向全局 generation，每个 `latest_owner / latest_owner_confirmed / active latest_shared` 当前 exact revision 独立形成一个 `hdoc`；owner/shared-owner/shared ACL partitions 粗召回后逐项复核当前 canonical head、revision/hash、grant 与 scope。历史 revision 不进索引，但未删除时仍可 exact-read。

Generated 主搜索采用显式 route allowlist，当前只有 `design_thinking`。User Proposal commit、单卡 Owner Control 与多卡原子 control batch 都不读取或写入 `indexes/generated-route-search/user_distillation`，也不创建空 pointer；User 只维护 canonical catalog/feed 与全局 Handbook v3 postings generation，不存在全历史聚合 document、per-owner Handbook JSON、v2 reader 或兼容 fallback。

`/resources/search` 用 `source_statistics.generic / artifact / generated` 逐来源报告 candidate budget、scanned、truncated 和 index kind（240 / 256 / 256）；Generated 另带 total hint，顶层 `truncated` 只做三来源 OR，不再暴露 Generic 专属计数冒充跨来源总量。

本机 local revision 与中央 canonical revision 是两条时间线。Proposal 固定携带 canonical base revision / hash；中央通过 CAS、rebase、review、terminal receipt 和 binding 收敛，并通过分页 catalog 与 change feed 支持新设备恢复。系统不依赖 `latest / previous` 事实文件、diff 链或 `revision=0` 魔法读取。

Design / User 写入 `resources.local.json` 的 generic Manifest 仅是本机只读检索投影；Sidecar generic publish/revoke 与 Team Broker generic ingress 均按 `source_type / manifest_kind / identity_kind` 拒绝生成资产，不能绕过 Generated Proposal 或 Owner Control。

### 3.5 Principal、Scope 与提交一致性

所有中央请求先由 transport 绑定 `AuthenticatedPrincipal`，不能相信请求 body 自报 owner、endpoint 或 scope。`Governed Scope Directory` 统一 owner-private、project、team 等 scope 的 ACL version、lifecycle 和 membership；未登记或无权的 scope fail-closed。

endpoint 首次登记不能把 deployment bearer 当身份 authority。中央管理员只能在中央服本机通过 `ctx --team-home <central-team-home> enrollment issue --user-id ... --team-id ... --endpoint-id ...` 签发最长一小时、一次性且精确绑定 `user_id + team_id + endpoint_id` 的 opaque credential；中央只保存其 digest，也不暴露任何 HTTP 签发入口。`POST /owner-endpoints/register` 必须同时通过 deployment bearer 和 enrollment credential，并在同一中央状态锁与同一次写入中完成 credential consume + endpoint principal 建立；重放、过期、字段不符和 schema 不匹配全部 fail-closed。以后 Sidecar 固定先以 endpoint id + secret 调用 authenticated status refresh，只有中央明确返回 endpoint 未登记时才尝试首次 enrollment；缺少 credential 的 setup 明确降级为 `local_only`，不会把中央能力误报为可用。

本机 Identity 第一次创建后，`user_id + team_id + local_device_id` 是不可重绑的 authority；后续 setup 只能更新 display name。需要更换 owner 或 team 时必须使用另一份 local state，不能复用旧 endpoint。首次注册的读、校验和写处于同一个跨进程锁内。

Central Commit Coordinator 将 canonical revision、head、Manifest、搜索 generation 和 receipt 作为同一提交边界处理；崩溃恢复不能暴露半提交状态。

中央 Artifact、Generated、User Control / Knowledge 与 Commit Coordinator 的权威控制状态使用 SQLite WAL；JSON / Markdown 文件只承担目录、正文或可重建投影，不再把单个 JSON 文件当作跨进程事务数据库。

### 3.6 共享 LLM 执行预算

所有本机 Route 的真实 provider 调用共用一个 SQLite 日预算：默认 endpoint 128 次、单 workspace 48 次，并为 `explicit_refresh` 分别保留 16 / 8 次。后台 Route 事件总时限默认 300 秒，显式刷新默认 900 秒；all-workspaces 维护使用 durable round-robin cursor，达到时间或 endpoint 额度后立即停止并从后续 workspace 续跑。预算配置也写入共享 DB，不同 Sidecar 配置不一致时 fail-fast。

User Distillation 自身的每 cycle call/token reservation、owner 每 UTC 日 32 次自动调用和 8 次显式 owner draft 预算是叠加的更严限制；任一层拒绝都不会把“尚未请求 provider”误记成未知调用。

本机 User `state.db` 使用 schema 11。公共 Generated canonical-link 先落 terminal receipt，User receipt projector 再严格校验 route、owner、endpoint、Proposal、exact local revision/hash 与公共 binding，并以 receipt cursor 做 CAS 投影 `card_controls`；completed 才推进 exact accepted base，review_required / rejected 只推进终态 binding。LLM / deep-card 结果只为崩溃重放短暂保留：正式 effect 或 canonical commit 后立即压缩，异常未闭合副本最多保留 14 天。删除 evidence、卡片、owner draft 或中央 Proposal 时，durable relation index 会取消关联的非终态任务、围栏预算 replay 并执行 secure checkpoint，SQLite 主库与 WAL 都不继续保留已删除语义。

## 4. Route 实现结论

### 4.1 Route 1：项目上下文资产治理

Route 1 已按当前实现完成：候选收集、语义与项目绑定判断、Evidence、Manifest、Local Artifact Registry、中央 Artifact Command、terminal receipt、撤回与按权限回源形成闭环。

它不因 `workspace_enabled` 自动上传所有 Markdown，也不依赖 file watcher。Route 1 只订阅 `workspace_enabled`、`index_workspace`、`workspace_opened`、`explicit_refresh`、`service_reconcile` 与窗口长时静默；明确不订阅每次 `agent_user_input_observed` 或 `agent_document_candidate_changed`，避免用户交互和文件编辑触发 workspace 重扫。复制或新增的候选由窗口长时静默、再次打开 workspace、服务对账或显式刷新低频发现；是否收录仍由 Route 自己的 policy、Rule 和证据判断。

Route 1 将“完整 inventory”与“每批最多治理 300 项”分开：持久 source cursor 通过后续机会最终覆盖所有候选。root 不存在、walk/stat/README 异常会把 inventory 标为 incomplete，此时不判 missing、不发 unregister、也不提交 cursor；单文件不可读只记 uncertain。完整 inventory 中的 `missing + unregister outbox` 在 Local Artifact Registry 一个事务内提交，事务前失败零变化；事务后 JSON projection、hint 或 fingerprint 崩溃可从 SQLite 真相重放且不重复命令。`workspace_enabled / workspace_opened` 不运行 LLM；其它机会还受 Route 内 8 次 / 20 秒和共享日预算约束。

Route 1 rename 的中央闭环固定为 `publish_manifest -> move_binding -> publish_manifest`。首次 publish 尚无 completed receipt 时，后续命令复用最早 durable publish 的 `canonical_key`；收到 completed receipt 后只认 accepted key，因此 rename 不会按新路径创建第二个 cart。中央 move 会把已 unregistered 的 binding 复活并推进 revision，旧 exact cview/grant/search 失效，republish 再刷新当前 view。

Artifact terminal receipt 的中央 immutable JSON 与本机应用投影分存：receipt 使用 closed `terminal_status` shape，无 `status` alias，completed operation 不允许缺省 `binding_action`；本机另存 `local_projection_status / local_projection_reason`。当 rev1 publish receipt 晚于 rev2 本机状态到达时，receipt 仍 terminal 落盘并闭合命令，但本机标记 `skipped_superseded`、不覆盖 rev2，后续 unregister 继续收敛到 canonical unregistered binding。

### 4.2 Design Route：持久设计对象

Design 已完全使用公共 Conversation、Artifact 和 Generated 能力，保留以下产品语义：

- 只治理产品、技术、美术中具有长期维护价值的上层对象；
- Object Gate、Design Value Gate、Binding Gate 均通过后才形成 Proposal；
- source workspace 只证明材料来源，不自动成为 governed object 归属；
- 局部文档作为父对象的 Artifact member，分享稿、一次性内容和个人开发流程默认拒绝；
- 精确当前方案走工程快速路径，歧义、宽泛和原因类问题才调用中央 LLM。

### 4.3 User Distillation Route：工作知识 Handbook

User Distillation 最终治理四类独立卡片：

| 卡片 | 回答的问题 |
|---|---|
| User Lexicon Entry | “他在这个工作语境里说这个词是什么意思？” |
| User Judgment Lens | “他判断好坏时看哪些信号、怎样权衡、何时例外？” |
| User Method Playbook | “他解决这类问题通常怎样做、如何分支、怎样判断做够了？” |
| User Collaboration Protocol | “怎样向他提问、反馈和确认，才能减少误解？” |

自动治理只接受 authenticated owner 的工作表达，并依次检查工作范围、owner-specific、未来用途、复用周期、可操作性和安全迁移。生活内容、人格推测、敏感属性、能力评分、绩效、通用知识、一次性内容生产和无迁移依据的外部项目事实不会进入正式卡片。

Owner 可以通过 Agent / MCP 执行 teach、correct、review、confirm、share、unshare、revoke、delete 和 delete evidence。teach / correct 始终在发起 endpoint 本机形成持久 draft 和完整 local revision，中央只接收不含 owner 原文的 Proposal；中央 Owner Command 不接受 teach / correct，也不存在中央 `pending_draft`。对 canonical 卡修正时，endpoint 先做 Handbook exact read，严格复核 revision、hash、owner head generation、lifecycle 与 `latest_owner`；新设备据此建立真实 local canonical-base branch，再走同一条本机修正与 Proposal 链。scope 第一次创建分享 grant 时不带 grant id；更新同一 active grant 必须携带并匹配 exact grant id；withdrawn 后再次分享也不得携带旧 grant id，中央必须创建新 grant，旧 grant 永久保持 withdrawn。确定性的结构化操作不消耗 LLM 额度。

review 正文不是 receipt：本机和中央 durable receipt 只保存 resource selector、exact revision 与 content hash，status / list、command SQLite、receipt JSON 和 immutable change feed 均不保存正文。submit / retry 只在响应期间按 selector 临时 hydrate；exact 内容已撤销或删除时只返回 durable selector，不复活正文。Generated `review_required` 仅在 owner-only mutable open-review 中暂存完整 Proposal，immutable feed 保存 compact selector；解决后 mutable record 清除 Proposal 与 decision。

Handbook 使用端提供三条受控链路：

1. 搜索权限内卡片；未指定 owner 时只搜索 caller 可见的共享卡片。
2. 按搜索结果中的 canonical id、exact revision、content hash、scope 和 grant 读取。
3. 解析 Method Playbook 当前步骤需要的组件；组件仍由 Artifact Registry 独立授权，不因分享方法卡就分享全部 Markdown。

入口边界是闭合的：通用 `/resources/search` 的 Generated 分支只召回 Design，不召回 User 卡片；User 卡片只能由 `/user-handbook/search` 发现，并由 `/user-handbook/read-exact` 按搜索返回的 exact selector 读取。`/resources/get` 对 User canonical id 返回不可见，也不会回退到同名 generic shadow。这样 owner、`include_inferred`、confirmation、maintenance、scope 与 grant 的 Handbook 专用过滤不能被通用搜索旁路。

Owner 可把 unresolved component slot 绑定到 exact Artifact 版本，也可只授予目标组件的 read-through grant。绑定会形成新的 Playbook revision；授权组件不扩大整张方法卡或其它文件的权限。

Method Component 的中央关系固定 `cart + exact owner-private user_distillation cview/revision`。实际读取时，grant 进一步解析到 source endpoint 的 exact aview/revision；组件 view 的 governed scope 与对 caller 的 grant scope 分开保存。当前 `content_strategy` 只有 `local_only` 和 `owner_read_through`，不会因 Playbook 被分享而上传组件正文。

User Proposal 的 scope 唯一来自 manifest `governed_scope_applications[]` 与一一对应的 `scope_application_attestations[]`；envelope 不再保存第二份 scope authority。proposal hash、outbox 和中央 closed-schema 校验使用同一个 wire shape。

中央服只在同一 verified owner 与同一授权分区内执行 new、evolve、duplicate、new sense、conflict 和 supersede；不会把不同人的定义合并成一个“正确答案”。Owner 离线时，已中央持久化且已授权的卡片仍可读取；未授权组件明确返回不可用或替代契约。

## 5. 数据与权限边界

| 数据 | 规则 |
|---|---|
| 项目文件、方法组件 | 一个 Artifact base 保存物理版本；每个 Route / Scope view 独立登记 Manifest、摘要和权限，正文留在事实源。 |
| Design Note、用户知识卡 | 属于正式生成资产；每个 revision 保存完整正文并受 named head / grant 控制。 |
| 原始聊天 | 只在本机授权范围内形成安全投影；不进入事件、审计、诊断或中央。 |
| 证据 | 中央只接收安全 attestation / coverage，不接收原始聊天、思维链或本机 locator。 |
| 分享 | owner-private 是默认边界；只有显式 share / grant 才扩大可见性。 |
| 删除 | 普通删除先 fail-closed 失效搜索、grant 与关系，再通过 durable command、purge proof 和 ack 收敛。`delete_evidence` 固定为本机全量只读 CAS、中央 canonical 全量 CAS 并持久化计划；所有受影响卡的 manifest、head、revision access、目录、feed、搜索指针与 receipts 进入同一个 WAL commit，在单一 control transaction 中一次发布，任一卡冲突时零卡改变。Generated purge / canonical control 生效后，中央必须物理删除 `indexes/user-handbook/state.json` 与全部 generations，成功后才能写 `central_content_purge=completed`；删除失败保持 retryable。Handbook rebuild 与 purge 共用全局锁，不能在 purge 后写回旧 generation。中央提交后才下发 purge directive，最后由各 endpoint 删除本机 Ledger；中央冲突不能先删本机 Evidence。任何删除都不能把“已受理”冒充所有离线 endpoint 已物理删除。 |
| Reset | 在 LocalSidecar 与任何 schema 初始化前执行，只清插件派生 runtime、queue、logs、cache、generated 与 Artifact Registry 状态；即使旧 SQLite schema mismatch 也能直接清理。保留 Workspace、原生 transcript、Identity、Device、LocalPolicies、配置和认证凭据。 |

## 6. Route 边界

同一段材料可以被多个 Route 独立观察，但每条 Route 只治理自己的对象：

| 内容 | 归属 |
|---|---|
| 项目规则、团队 skill、workflow、project tooling | `project_context_assets` |
| 当前方案、设计原因、模块演进 | `design_thinking` |
| owner-specific 术语、判断、方法、协作约定 | `user_distillation` |
| 当前状态、阻塞、下一步与恢复点 | `progress_statistics`，方案待实现 |

Route 间通过稳定 Artifact base ref、明确的 `aview/cview`、Generated binding 和受控 relation 建立联系，不复制正文，不合并 sibling view ACL，也不复用另一条 Route 的 negative cache 代替自身判断。

## 7. Review 验收结论

| 检查项 | 结论 |
|---|---|
| 单一运行路径 | 公共 Runtime、Artifact、Generated、Scope 与三条已实现 Route 使用同一契约和 writer。 |
| 权限与身份 | principal 由 transport 绑定；scope / ACL / lifecycle / exact grant 在读取、搜索、命令和提交前校验。 |
| 身份不可重绑 | 本机 owner / team / device 创建后不可变；并发首次注册只能产生一个 authority。 |
| 跨 Route Artifact | 同一物理文件只有一个 base/source binding；Route / Scope views 独立保存语义与 ACL。 |
| 并发与恢复 | cursor、lease、WAL、CAS、receipt、catalog 和 change feed 覆盖重试、崩溃恢复与跨设备收敛。 |
| 低打扰 | 事件线程只捕获事实、引用和 marker；LLM 受 128/48 日预算、显式 reserve、事件时限和公平 cursor 约束。 |
| 使用端可解释 | 返回卡片来源级别、revision、scope、适用边界、组件 availability 与“不知道”的原因。 |
| 数据最小化 | 外部文件正文与原始聊天不上中央；生成资产正文按正式 revision 受控保存。 |
| 自动化验证 | 验收必须包含编译、全量测试、diff 检查与契约一致性静态扫描。 |

## 8. 当前未实现的内容

- `progress_statistics` Route；它仍需先确认事实口径和 `work_item_status_reported` 事件。
- 人格画像、心理推断、能力排名、绩效与 voice clone。
- 设置页 UI、云文档 Resolver 和中心数据库替换。
- 全 workspace 文件监听、全量 Markdown 上传或实时治理 SLA。

## 9. 后续产品验证

1. 用真实问题验收 Route 1、Design 与 Handbook 的价值、噪音、权限降级和跨设备恢复。
2. 真实试用稳定后，再决定 `progress_statistics`、UI、云文档与数据库方向。
