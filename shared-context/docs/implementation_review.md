# shared-context 实现 Review

> 日期：2026-07-13
> 工程目录：`D:\aiapp\main\governance\agents\共享上下文能力推荐插件\shared-context`  
> 当前版本：v1.0.0  
> Review 口径：按截至 2026-07-13 用户确认的产品决策更新

## 1. 当前实现结论

正式工程的大部分产品链路已完成，治理端 Route 1 已按“项目上下文资产治理”重写。`workspace_enabled` 只是触发事件之一，旧触发型代码不作为兼容对象：

```text
MCP / CLI
  -> Local Sidecar
  -> Local State / Source Reader / PolicyGate
  -> Team Broker
  -> overview / resources / projects / users / capabilities / timeline / indexes
  -> Owner-side Read-through
  -> Context Pack
```

本轮额外补齐了内网 HTTP Broker 主链路、团队默认中央服配置、Agent 对话式低心智启用、多 Agent MCP 一键安装、授权摘要快照 fallback、Context Pack token 裁剪、中央服最终目录视图、公共项目显式创建入口、项目负责人 CLI 配置、visible catalog cache、Central Steward 动作、服务器侧 LLM 必需调用和配置诊断，并移除了尚未明确方案的进度统计入口。

2026-07-08 LLM 概念追加，2026-07-09 更新：插件侧 LLM 和中央服 LLM 必须分离。插件侧 LLM 服务本机抽取 / Ability 辅助，只处理本机授权材料；当前已接入可选的客户端预处理，默认复用 `CHAT_*` 环境变量，优先复用已有 description，缺失时补 summary / tags / intents / examples / `project_context_role` / evidence，失败时降级到确定性摘要。中央服 Central Steward LLM 服务团队仓库治理，只处理中央服 manifest / view slice / 授权摘要；它是必需治理能力，缺失或输出非法时资源挂起等待重试，不使用写死逻辑分类。

2026-07-08 追加对齐：项目启用、公共项目和中央服目录已重新从产品目的推导。启用项目表示当前目录进入本机可读、可索引、可路由范围；公共项目表示项目识别器、项目索引视图和 official resource 权限边界；独立路由预设配置待后续补齐，当前路由线索先通过 route hint、steward action 和 indexes 表达。中央服最终应围绕 overview / resources / projects / users / capabilities / timeline / indexes 管理 Manifest、视图、索引和审计，不缓存项目源文件。

2026-07-08 结构重构：正式代码已拆成 `contracts / plugin / mcp / central` 四个实现目录。根包只保留 `cli.py`、`installer.py`、`version.py` 和包初始化文件。Local Sidecar 未配置中央服时只做本机能力，发布、公共项目和跨用户 read-through 会返回 `central_not_configured`，不再在插件进程内直接实例化 Team Broker。

2026-07-08 治理端 Review 追加：旧 `workspace_enabled` 实现已走 `ContextEvent -> SourceCollector -> MaterialBundle -> SignalDetector -> RouteRule -> Ability -> EffectApplier`。2026-07-09 口径更新：Route 不再按触发时机定义；Route 1 已改为项目上下文资产治理，`workspace_enabled` 只是触发事件之一，旧触发型语义不再保留兼容。

2026-07-10 事件与 Route 装配重构：新增代码级 `EventDefinitionRegistry`，统一事件名、schema、节流和基础 payload 校验；新增 `RouteRegistry` / Route Protocol，`ContextEventDispatcher` 不再 import 或实例化具体 Route；自动发布通过通用 `RouteRuntimeServices.publish_manifest_ids` 注入；`workspace_enabled` 在真实启用后始终发出，Route 1 是否做初始处理由事件 payload 自己判断。Route 设计原则、Hook 边界、中央搜索 LLM 小候选判断和新增 Route Review 清单已固化到 `routes/路由设计原则与落地清单.md`。

2026-07-10 非空 workspace 接管实现：`design_thinking` 已把 `workspace_enabled` 解释为接管一个可能已经存在长期跨 Agent 聊天历史的治理对象，按 adoption -> backfill -> catch-up -> incremental -> reconcile 运行。Codex / Claude Code Resolver 使用历史 cwd / Agent project binding 确定归属；Cursor workspaceStorage 能确定 workspace 但不能可靠解码正文时返回 unavailable coverage。source inventory、bootstrap boundary、live high watermark、cursor、retryable task 和 coverage 均持久化，失败不推进 cursor，历史与实时合入同一 Note revision。

2026-07-13 Design 历史治理收口：首次接管不再无限回放全部聊天，只读取 adoption boundary 之前最近 14 天且具有可靠消息 / turn 时间戳的窗口。Codex Resolver 使用 `compacted.message`、用户输入、`task_complete.last_agent_message` 和 `turn_aborted` 重建窗口安全投影；去除 `event_msg` / `response_item` 双重表示、reasoning、工具调用 / 输出、token、patch 和 assistant 过程播报。当前增量与显式请求优先于 backfill，失败的旧历史任务降权并指数退避。真实 `weiguang` 数据从 18 个窗口 / 6965 条安全消息收敛为最近 14 天 5 个窗口 / 63 条窗口级材料。

2026-07-13 Design 真实回补复核修正：`weiguang` 清库重启后命中 4 个 Codex 窗口 / 37 条安全投影，排除 14 个过期窗口；其中共享蒸馏平台窗口明确包含“通用 Agent 方向 -> 共享平台 -> 无感提取 / 主动使用 -> 默认反监控边界”的设计演进。首次治理未生成 Note 的根因是中等窗口继承了过短 LLM 超时，同时 AGENTS/environment 等运行时注入占用材料。当前实现排除 AGENTS/environment/system-reminder/中断标记等强签名整条注入消息，并给 Design 后台治理独立 120 秒默认超时；失败仍保持 retryable 且不推进 cursor。

2026-07-13 Design 中央召回复核修正：历史回补成功生成“团队技能无感蒸馏与主动调用系统”和“Vibecoding 技术分享的叙事框架与案例组织”两份 revision 1，本机与中央正文逐字一致，并进入 `current_solution / design_rationale / module_change_reason` 索引。方案查询不再先调用异构通用 rerank 再调用 Design 判断，而是直接对工程预筛和权限过滤后的 Design candidates 运行专用中央 LLM；专用 LLM 超时仍明确回退工程排序。

2026-07-13 Design 产品语义 Review：上述结果证明历史读取、LLM 生成、中央 revision、索引和三问召回链路工程可用，但也暴露出准入定义错误。“Vibecoding 技术分享的叙事框架与案例组织”总结内容准确，却只是一份分享稿的叙事与案例编排过程，不是持久产品、技术框架或美术风格，应判定为 false positive；“团队技能无感蒸馏与主动调用系统”具有产品定位与隐私边界演进价值，但聊天发生在 `weiguang` workspace 不能证明对象属于该项目，现有 project binding 需要重新判断。因此“抽取得准确”不能继续等同于“值得入 Design Evolution”。

2026-07-13 Design 方案修正已实现：Route 已收紧为产品、技术、美术三类 Persistent Design Object；Detector 按 Object Gate -> Design Value Gate -> Binding Gate 运行，并拆成轻量 Admission Pass 与通过后的 Note Maintenance Pass。source workspace binding 与 governed object binding 已分离；resource_id 基于 owner + governed scope + domain + object key；有效但归属不明的内容只进入本机 `unbound_design_candidate`，一次性内容进入 Route 专属 rejected / negative cache。未绑定候选按稳定对象身份合并、后续补证转正并默认 30 天过期。中央服拒收 unbound / 缺失对象身份或 binding evidence 的资源，搜索 schema v3 包含对象字段。Note 正文仍保持自然语言“当前摘要 + 演进过程”，没有新增个人权限；旧中央历史资源不做运行时迁移，由试用环境清库重建。

2026-07-13 Design Artifact 闭环已实现：Cursor/Claude Hook 与 Codex/Claude transcript tool header 只提取 Agent 实际创建、修改或删除的 `.md/.mdc`，在事件节流前写本机 Artifact Inbox；普通 workspace 文件变化不作为 Agent 修改证据。后台 LLM 将持久方案文档登记为 manifest-only `design_artifact`，中央不保存文件正文、patch 或绝对路径；删除使用 tombstone 和可重试中央撤销。`design_artifact` 与 `design_evolution` 通过 `by_design_object` 关联，`current_solution` 优先真实 Artifact，原因类问题优先 Note。中央搜索升级为 schema v4、原子 generation pointer、compact snapshot 和候选 ID 优先 Manifest hydrate，不再逐请求遍历全部 Resource/搜索文档。

2026-07-13 Design 粒度、跨 Agent 治理与速度收口：Artifact 分类改为每批一次 LLM 父对象分组；只有产品 / 主要能力、系统 / 框架 / 跨模块约束和整体视觉系统成为独立 Resource，具体路由、组件与动效进入父对象 `artifact_members` 或 negative cache。聊天治理本地只生成 `design_change_proposal.v1`，中央 Broker 独立后台 worker 在不读取原始聊天或项目正文的前提下，按 governed scope + 上层 object identity 合并不同窗口、Codex / Cursor / Claude Code 和 endpoint 的 Proposal，维护一个 canonical revision；兼容变化合并，冲突不覆盖。related canonical 候选严格保持既有权限维度：项目共享对象只能和项目共享对象归并，用户私有对象只能在同 owner 内归并。精确 current-solution / artifact-member 查询走工程快速路径，歧义、宽泛和原因类问题才调用中央 LLM；语义缓存按实际 top-K candidate digest 失效，无关 catalog generation 不击穿缓存。Artifact 分类 schema 校验失败会把错误反馈给 LLM 做一次受控修正；JSON 原子写使用 UUID 临时文件并处理 Windows 短暂共享冲突。

2026-07-13 Design Binding 与调度试用修正：原始 Codex transcript 证明“团队技能无感蒸馏”确实在 `weiguang` 的月度 Agent 选题中孵化，并写入 `weiguang/plan`，Resolver 没有串读其它项目；错误发生在对象归属。Admission 现在显式输出 `scope_relation + binding_basis`，repo fingerprint / session cwd / source workspace / 临时讨论稿只保留为 provenance；明确“通用、任何项目可用、不属于当前项目”时必须 unbound。新对象缺少合法对象级 binding 时，即使 LLM 返回 bound，工程层也在本机降级为 unbound，不进入 Note Maintenance 或中央。调度侧新增跨 MCP / Sidecar 进程的 durable wake signal，常驻 Sidecar 默认 1 秒轻量检查，300 秒只作兜底；任务改为逐个动态 claim，adoption 新生成的首批 backfill 在同一 worker pass 继续消费，默认批次由 4 提至 8，消除两轮 5 分钟的结构性等待。只有到期 runnable task 才续发 wake，指数退避中的 retryable 不会造成忙循环。

2026-07-13 Design 历史窗口试用调整：为了纳入三到四周前仍有价值的测试用例，首次历史回补固定为滚动 30 天；时间戳缺失和 30 天之前的记录仍跳过，不迁移旧 14 天 adoption。当前 Hook Conversation Inbox 的稳态原文 retention 仍保持 14 天，与首次历史回补窗口分开；本机 unbound / low-confidence candidate retention 为 30 天。

2026-07-13 Design 旧逻辑删除：移除 one-pass LLM 输出验证、旧 Codex 无 turn 边界 transcript 降级、Artifact 单文件 analyzer、14→30 天 adoption 迁移和本地 Note 直发中央分支。外部 generated-content 发布只接受 `design_change_proposal.v1`；canonical revision 只允许中央治理器内部落盘。批量分类中单项 schema 失败仍可调用受控 repair，这属于当前契约的错误恢复，不是旧单文件分类兼容。

2026-07-13 Design 试用产物复核与 Artifact 分类修正：微光 30 天历史产出的 AIMC2 六次 compatible merge、AIHOST 命名收束和 AIMC 独立事实判断框架均具有真实来源且对象边界合理；“weiguang 小局变更守门系统”虽然确实来自微光聊天，但本质是面向开发者的 Codex skill / 变更工作流，不属于产品运行时设计。Admission、Artifact batch / repair 和中央 canonical steward 均新增 developer-tooling 反例：开发 skill、守门 Agent、代码审查 / 测试评测工具和个人开发流程默认拒绝，只有明确面向最终用户的产品能力证据才可重新判断。Artifact LLM schema 删除冗余 `is_design_artifact`，以 `artifact_disposition` 为唯一结论，内部布尔状态由工程派生；单项 repair 仍失败时只重试该 observation，同批合法项继续落地。

2026-07-13 Design 稳态聊天收口：adoption 完成后写入 `history_inventory_closed_at`，普通 reconcile 只 inventory 本机 Hook inbox，不再枚举 Agent 历史目录。HookCollector 在事件节流前捕获 user / compact summary / assistant final，使用单调 cursor 与 turn/content hash 去重；Codex / Claude Code Stop 只读上一个 Hook transcript byte offset 之后的新增尾部，Cursor 历史不可读时从启用后的 Hook 开始。Route 每次只把未处理 cursor range 交给 LLM。inbox 正文采用 14 天 retention cutoff，活跃窗口按日机会式清理、后台 reconcile 清理 workspace，清理不复用 cursor，并显式记录 coverage gap；原文始终不进入 ContextEvent、audit、diagnostic 或中央服。

2026-07-10 Design Evolution 内容持久化初版：项目 / artifact 外部文件仍只发布 Manifest、relative path、hash 和摘要并按事实来源读取；LLM 生成的 `summary + evolution_text` 在本机 durable resource content 与中央 `snapshot_authorized/full_snapshot` 保存。初版曾保存每个不可变完整 revision 并按整链恢复；该无界正文链已在 2026-07-14 被有界快照实现替代。`upload_enabled` 控制中央持久化，`share_enabled` 只控制是否扩大 ACL。原始聊天、LLM 思维链和项目源文件正文继续禁止上传。

2026-07-14 Generated Content 有界存储修正：真实试用中同一 AIHOST 对象在约半小时 backfill 内形成 13 份累积完整 Markdown，证明“每个窗口合并态都永久保存全文”会随项目和窗口数产生无产品价值的文件膨胀。当前本机与中央统一为 `latest + previous + history.json`：只保留当前及上一份完整正文，history 最多 100 条且只含 revision、parent/base hash、proposal/source hash 与时间。新设备直接恢复 latest，不再列举和下载完整 revision 链。中央 Steward 新增 `noop`，已被 current canonical 吸收的 Proposal 不得因重新措辞增版；普通 completed / reject / member_only / noop Proposal 删除正文，最多 5000 条紧凑幂等回执集中到 `receipts.json`，queued / retryable / conflict 才保留独立文件。旧目录不迁移，试用数据清库后按新结构生成。

2026-07-08 使用端 Review 追加：recommend / inspect / check_access / get_context_pack 已收束为渐进式披露链路。插件侧 HTTP client 不再提供全量 `/resources/all`、`find_resource` 旁路；使用端只能从本机资源或当前用户可见团队资源继续 inspect / pack。已补充“猜 resource_id 不能加载隐藏团队资源”的回归测试。

2026-07-08 使用闭环第二轮追加：新增 `read_context_resource` / `ctx read-resource` / HTTP `/read-resource`，支持在单个可见 `resource_id` 内做 `summary`、`search`、`line_range`、`full_text` 渐进读取。同事资源只能走 Broker -> Owner Endpoint 的 resource-id scoped read-through；本机当前工作区资源会返回 guidance，提示 Agent 使用普通本地文件工具，不强行绕 shared-context。MCP tools/list 已暴露 `read_context_resource_tool`。

2026-07-08 使用闭环第三轮追加：当前工作区本机文件不再由 `get_context_pack` 或 `read_context_resource(search / line_range / full_text)` 读取正文；shared-context 只返回 `local_file_references` / `local_relative_path` / guidance，Agent 使用 Cursor / Codex / Claude Code 原生文件工具读取、搜索和编辑。远端同事资源、授权摘要、owner-side read-through 仍走 shared-context 授权链路。

2026-07-09 使用闭环第四轮追加：本地化判断从单一 `workspace_id` 扩展为三档。第一档，同设备资源通过 `owner_endpoint_id == local_device_id` 强判断本机资源；第二档，当前 workspace 资源继续直接本地化；第三档，公共项目资源通过项目记录、Git remote / SVN 指纹和 `relative_path` 探测当前 checkout，命中后返回 `local_file_references`，未命中再回退 read-through / snapshot。

2026-07-09 中央服项目语义追加：`projects/` 已从“公共项目专用目录”调整为“项目维度视图”。Central Steward LLM 判定资源服务某项目且工程层能识别 workspace / repo fingerprint 时，可创建 private project view 并写入 `indexes/search/by_project` 搜索薄索引；负责人显式确认后才升级为 public project，public project 才允许 official resource 和公共项目本地 checkout 优先命中。official resource 挂载当前已有 Broker / HTTP 内部 API 和权限校验，CLI / MCP 操作入口待补。

2026-07-09 中央搜索索引结构调整：高基数词项不再使用一词一文件的 `by_entity / by_term` 目录。稳定分类维度继续使用 `by_project / by_user / by_type / by_tag / by_intent / by_question_type` 薄索引；普通词项和实体线索收敛到 `indexes/search/lexical/terms` 与 `indexes/search/lexical/entities` 固定 shard。实体不再等于所有 term，只从标题、tag、intent、示例、路径显示和项目识别线索等高信号字段抽取；低信号英文词和纯数字会被过滤。

2026-07-08 权限 Review 追加：`ContextEvent -> PolicyGate` 已覆盖本机路由、上传、分享、索引、个人能力发现、artifact、read pack、read-through、撤回、公共项目视图、官方资源和维护任务。补齐项目负责人设置权限：已有项目只能团队管理员或现有项目负责人修改负责人列表；无团队管理员配置时，仅允许第一次 `create_if_missing` bootstrap。`set_project_maintainers` 语义改为替换负责人列表，不再合并旧负责人。

2026-07-08 缓存 Review 追加：当前缓存分为 extraction runtime cache、visible catalog cache、source fingerprint cache 和 authorized summary snapshot。Route 1 项目上下文资产治理应通过 ContextEffect 写 `runtime/*`、negative cache、route hint 和 `cache/hashes/source_fingerprints.json`；渐进式披露 `read_context_resource` 只更新资源 fingerprint，不缓存同事正文、命中片段、query 或长期 Context Pack。visible catalog cache 可在 Broker 不可用时支撑 inspect / summary 级降级；Broker 可达且确认目录为空或权限变化时，不使用 stale cache。当前实现符合“缓存目录 / 摘要 / hash，不缓存源文件正文”的设计边界。

## 2. 模块状态

| 模块 | 状态 | 当前实现 |
|---|---|---|
| Contracts | 已实现 | 统一承载 Manifest 数据结构、DTO serde、PolicyGate、路径、JSON 存储、HTTP 工具和通用配置。 |
| Local Sidecar / Plugin | 已实现 | 统一承载 identity、workspace、local resources、diagnostics、Owner Endpoint、Broker HTTP Client、Context Pack，并调用 `plugin/extraction`；Route 1 已按项目上下文资产治理落地。 |
| MCP 入口 | 已实现 | 独立在 `shared_context.mcp` 下，`shared-context-mcp`，服务名 `shared-context`，唯一显式触发 `@shared-context`。 |
| CLI | 已实现 | `ctx` / `shared-context`，覆盖注册、启用、索引、推荐、打包、发布、撤回、诊断、清理和服务启动。 |
| Resource Manifest | 已实现 | 保存 manifest、summary、hash、tags、intent、access、locator；不默认保存完整正文。 |
| Source Reader | 已实现 | 发现 rules / skills / agents / workflows，默认 private 或 workspace manifest。 |
| Team Broker / Central | 已实现 | 独立在 `shared_context.central` 下，支持 Sidecar 通过内网 HTTP Broker 发布、列出、撤回和 read-through；第一版不引入数据库。 |
| Central Views | 已实现 | 当前代码按 `overview / resources / projects / users / capabilities / timeline / indexes` 落盘。 |
| Owner-side Read-through | 已实现 | Broker 只通过 HTTP Owner Endpoint 按 `resource_id` 读取，检查 owner allowlist；不可达时走授权摘要快照。 |
| Resource Scoped Read | 已实现 | 使用端可通过 `read_context_resource` 在可见资源内做 summary / search / line_range / full_text；当前工作区本机文件返回原生文件工具指引，远端同事资源不暴露 locator，不提供远程路径读写。 |
| Source Fingerprint Cache | 已实现 | Route 1 项目上下文资产治理和 `read_context_resource` 会更新 `cache/hashes/source_fingerprints.json`，只保存 hash、mtime、size、access_status、操作和边界，不保存正文或 query。 |
| Snapshot Fallback | 已实现 | owner offline 时可按 `snapshot_policy` 返回授权摘要快照，不伪装为已读原文。 |
| Recommendation | 已实现 | 基于 title、summary、tags、intents、workspace 和权限排序；使用端有 visible catalog cache 加速团队目录查询，并在中央服不可用时支持 summary 级渐进披露降级。 |
| Context Pack | 已实现 | 返回 loaded、local_file_references、skipped、trimmed、usage、boundaries、must_not_claim、allowed_next_actions；当前工作区本机文件不读正文，`max_tokens` 会裁剪远端 / 授权摘要正文并说明原因。 |
| PolicyGate / Audit | 已实现 | setup、index、discover、recommend、request_access、read_pack、read_through、publish、revoke、manage_project_view、manage_official_resource 等入口经过策略判断并记录审计。 |
| Extraction Routing | Route 1 已实现 | Route 1 已走 `SourceCollector / MaterialBundle / ContextSignal / RouteRule / Ability / EffectApplier`；支持 `project_context_role`、uncertain/pending review hint、manifest-only 自动提交中央服。artifact、聊天、同事补充、进度等后续 route 仍冻结。 |
| Event / Route Registry | 已实现 | `EventDefinitionRegistry` 统一事件契约；`RouteRegistry` 负责具体 Route 装配；Dispatcher 只依赖通用 Route Protocol，新增 Route 不修改调度算法。 |
| Design Thinking Route | 已实现 | Observation Window、30 天窗口级 adoption/backfill/catch-up/incremental/reconcile、稳态 Hook inbox、可恢复任务、两阶段 LLM、产品 / 技术 / 美术持久对象准入、source / governed object 双重归属、本机 unbound candidate、checkpoint、negative cache、artifact hint 和正式 revision 均已实现。 |
| Agent History / Live Resolver | 已实现并显式降级 | Codex / Claude Code 历史使用原生 compaction / turn final 安全投影；稳态只读 Hook cursor 或已绑定 transcript offset 增量；Cursor workspaceStorage 无法可靠解码时返回 coverage/unavailable，并从启用后的 Hook 开始。Hook 原文仅在本机 inbox 按 14 天 cutoff 暂存。 |
| Generated Content Storage | 已实现 | 本机与中央均使用 latest/previous 完整快照和限长 compact history；中央直接授权读取，不依赖 owner endpoint；支持 owner-private 备份和 latest 跨设备恢复。 |
| Background Governance | 已实现 | 通用 Sidecar worker 周期执行 reconcile，并从通用 window activity runtime 产生长静默事实；Route 自身不创建 scheduler，高频事件合并为 pending task。 |
| Design Search | 已实现 | by_type / by_question_type / lexical 工程预筛 top K，中央 LLM 只看 compact candidate 和候选内有限 evolution 片段；LLM 不可用时明确降级工程排序。 |
| Identity | 已实现 | 支持手填、Agent 对话式 `agent_setup_flow` 和 Windows prompt fallback；user_id 会归一化和校验。 |
| 安装器 / Windows 脚本 | 已实现 | Python installer / `ctx mcp install --target all` 负责写入本机中央服配置并注册 Cursor / Codex / Claude Code；Windows `install_or_update.ps1` 默认启动 owner Sidecar，只有 central URL 指向本机时才启动后台中央 Broker。 |
| Plugin-side LLM | 已接入可选预处理 | 正式口径要求客户端 / 插件侧 LLM 与中央服 LLM 分离；插件侧 LLM 只处理本机授权材料，输出 summary / tags / intents / examples / `project_context_role` / evidence，失败不阻塞索引。 |
| Central Steward | 已实现 | 入库资源由 Central Steward LLM 输出 summary、tags、intents、view_route、duplicate_hint、risk_flags、confidence 和 maintenance_actions；工程层只做 schema 校验、权限边界、落盘和审计。 |

## 3. 用户决策落实

| 编号 | 用户决策 | 当前处理 |
|---|---|---|
| 1 | Team Broker 选内网 HTTP 服务；数据库先按本地文件方案 | 已新增 `shared-context-broker` / `ctx serve broker`；中央服按最终产品视图写本地 JSON 文件，不再是压缩单文件。 |
| 2 | 身份选手填，但在 Agent 中低心智交互填充 | MCP 在 `identity_required` / `setup_required` 时返回 `agent_setup_flow`，Agent 可在聊天中收集 user_id 后调用 `setup_workspace_tool`。 |
| 3 | Read-through 按 read-through + 授权快照 fallback | 已实现，测试覆盖 owner offline 的 `summary_snapshot`。 |
| 4 | 团队 git / svn 拉取后一键安装注册多端 MCP | `install_or_update.ps1 -Target all` 会写入 `~/.shared-context/config.json`、注册 Cursor / Codex / Claude Code，并默认启动 owner Sidecar；只在中央服地址指向本机时启动 Broker。 |
| 5 | 云文档方案未定，先不做 | 未实现云文档 resolver；文档标为冻结项。 |
| 6 | LLM 需要区分客户端和服务器 | 已明确插件侧 LLM 与 Central Steward LLM 不是同一个概念；插件侧 LLM 可选接入本机预处理，中央服 LLM 为必需治理能力。 |
| 7 | 进度 / 统计方案未定，先不做 | 已删除 progress 相关代码、CLI 和 MCP 入口。 |
| 8 | 产品表现层先保持 CLI + MCP，不做 UI | 未实现设置页，仅保留命令和 MCP。 |
| 9 | 公共项目是识别器、项目索引视图和 official resource 权限边界，不是项目文件缓存；独立路由预设配置待补 | 已实现负责人通过 Agent / MCP / CLI 显式建立公共项目视图；普通启用和普通发布不会自动创建公共项目。 |
| 10 | Route 1 目标是项目上下文资产治理，不按触发时机定义 | 新文档 `routes/route-1-project-context-assets.md` 已明确：`workspace_enabled` 只是触发事件之一；高置信项目上下文资产应自动提交 manifest-only 到中央服，由 Central Steward 分流，正文不上传。 |

## 4. 验证结果

```text
python -m pytest -q
200 passed

python -m compileall src
passed

rg 边界扫描：

```text
plugin / mcp -> central implementation: no matches
central -> plugin implementation: no matches
```
```

测试覆盖：

- setup 不需要单独确认；公共项目建立仍需要负责人显式确认。
- user_id 归一化与格式校验。
- Agent 对话式 `agent_setup_flow` 可完成 user_id 填写和 workspace 启用。
- `@shared-context 启用当前项目` 会被识别为 workspace setup，不会被路由成启动服务器、运行后端服务或普通推荐。
- 子目录 workspace 不被上层 Git / SVN 根吞掉。
- Route 1 已按项目上下文资产治理经过 SourceCollector、MaterialBundle、Detector、RouteRule、Ability、EffectApplier；`workspace_enabled` 只是触发事件之一。
- Route 1 会写入 `runtime/detectors.json`、`runtime/policies.json`、`runtime/abilities.json`、本机 route hints、pending/review hints 和必要的中央服 manifest-only 提交，不保存源文件正文。
- Manifest 和可见目录缓存不保存默认完整正文，list / inspect 不返回 `locator` 或 `text` 字段。
- 使用端支持 `read_context_resource` 渐进精读：summary、search、line_range、full_text。
- 本机当前工作区资源会提示 Agent 优先使用普通本地文件工具；同事资源只能通过 shared-context resource_id 精读或 Context Pack。
- Route 1 项目上下文资产治理和渐进式精读会写 source fingerprint cache，缓存中不包含源文件正文、同事命中片段或用户 query。
- `get_context_pack` 按可见资源和权限读取正文，并明确 skipped resource。
- `get_context_pack` 按 `max_tokens` 裁剪内容，并返回 trimmed_resources。
- Team Broker read-through 能跨 HTTP Owner Endpoint 读取 owner allowlist 资源。
- Team Broker read-through slice 能按 `resource_id` 搜索或读取行范围，不暴露 owner 机器 locator。
- Team Broker 发布资源后先写入 `resources / users / indexes / overview`、授权摘要快照和搜索索引；Central Steward LLM 默认通过维护队列异步治理，避免启用项目 / 发布资源被 LLM 串行阻塞。
- Central Steward LLM 分到 `projects` 的资源会进入项目维度索引；无公共项目但能识别 workspace / repo fingerprint 时创建 private project view；负责人显式提升为 public project 后，才允许 official resource 挂载，挂载要求 maintainer 权限；当前 CLI / MCP 管理入口待补。
- 中央搜索索引不再生成 `by_entity / by_term` token 文件风暴；`lexical/terms` 和 `lexical/entities` 使用固定 shard，且过滤 `and / before / bind / 8000` 等低信号词。
- Sidecar 可通过 HTTP Broker 完成 publish、list、pack 主链路。
- 安装器会从团队默认配置写入本机配置；Windows 一键安装脚本会默认启动 Broker 和 Sidecar；Sidecar 可不依赖环境变量接入 HTTP Broker。
- 中央服文件默认落在 `%USERPROFILE%\.shared-context\team-broker`，不是仓库目录；顶层结构为 overview / resources / projects / users / capabilities / timeline / indexes。
- Windows `start_services.bat` / `stop_services.bat` 已改为团队试用自动模式：central URL 指向本机时操作 Broker + Sidecar；普通成员机器只操作本机 Sidecar。`reset_all.bat` 也按 central URL 自动判断，非中央服机器只做本机重置和 MCP 清理，不停止或清理远端中央服。Broker 读取团队 central token 并默认监听内网地址；Sidecar 默认监听可被中央服回连的地址，但不复用 central token，保留本机 owner endpoint token。
- 服务健康检查在监听 `0.0.0.0` 时改用 loopback 探测，避免 Windows 上服务已启动却被误判为 `process_exited_or_port_not_listening`。
- HTTP Sidecar 需要 Bearer Token。
- HTTP owner read-through 只按 `resource_id` 读取。
- owner offline 时返回授权摘要快照 fallback。
- requester 不能通过路径构造 owner-side 读取。
- revoke 后资源不再推荐。
- MCP 工具描述只保留 `@shared-context`。
- MCP JSON-RPC initialize 版本读取包版本，tools/list 返回显式 inputSchema；FastMCP / Cursor 注册路径保留真实函数签名；20 个工具都有可操作描述和字段级 schema，避免工具参数退化为不透明 `kwargs`。
- Cursor / Codex / Claude Code MCP 安装配置可写入，Codex 配置写入幂等。
- publish 未显式确认时也会写入 Team Broker；默认先记录 `llm_deferred_to_maintenance` 并入队，后续由 Central Steward LLM 分流；LLM 缺失或非法时记录 pending，不进入项目 / 能力治理视图。
- Project View、Steward Action、Maintenance Job 具备文件落盘和 HTTP Broker 入口。
- 项目负责人可通过 `ctx project maintainers --project-id <id> --set gz1270` 配置，非法 user_id 会被拒绝。
- 项目负责人配置入口已收束权限：已有项目必须团队管理员或现有项目负责人才能修改。
- User Local Control 开关会阻断上传、路由和 owner-side read-through；`set_personal_permissions_tool` 支持 Agent 对话式查看、预览、确认写入本机个人权限，并明确不修改团队角色、项目负责人或中央服 ACL。
- visible catalog cache 使用 TTL、catalog_version、permission_version 和离线 stale fallback，不缓存同事正文；中央服在线确认权限变化时不使用旧缓存。
- 当前工作区本机文件进入 `local_file_references`，不进入 `loaded_resources`；shared-context 不替代 Agent 原生本地文件读取 / 搜索 / 编辑能力。
- 同设备资源和公共项目本地 checkout 资源会优先映射为 `local_file_references`；公共项目本地未命中时继续回退到 shared-context 授权读取链。
- private project view 不会触发公共项目本地 checkout 捷径；即使同 repo checkout 存在，也继续走 shared-context 授权读取链或摘要 fallback。
- 使用端不能通过猜 resource_id 绕过可见目录加载隐藏团队资源。
- MCP tools/list 包含 `read_context_resource_tool` 且具备显式 inputSchema。
- 服务生命周期和全量重测清理：`ctx service start/stop/status`、`ctx mcp uninstall`、`ctx dev reset --all --allow-central-reset --remove-mcp`；Windows bat 默认按中央服地址自动降级，避免成员机器误清中央服资源。

## 5. 已知边界与坑位

| 项 | 当前情况 | 后续选择 |
|---|---|---|
| HTTP 服务生命周期 | 已有 CLI / Windows 脚本级后台启动、状态查询、停止和全量清理；服务记录保存在本机 runtime。 | 当前先保持轻量脚本管理；后续如需常驻生产化，再做 Windows Service / 托盘 / 长连接 relay。 |
| Broker 存储 | 现在是最终产品视图下的本地 JSON 文件，适合第一版和内网小规模验证。 | 后续可迁移 SQLite / PostgreSQL / 现有内网服务；接口和测试应保持不变。 |
| HTTP 鉴权 | 当前是 Bearer Token，适合内网第一版。 | 后续可接入公司账号、设备证书或网关鉴权。 |
| 多人并发写 Registry | JSON 文件 + 原子写 + 重建索引适合低并发；高并发会变成瓶颈。 | 内网试用继续用文件；正式团队规模扩大时换数据库或队列化写入。 |
| owner 在线可达性 | 安装脚本会启动 owner Sidecar，并通过配置自动注册 endpoint；不可达时走授权摘要快照。 | 后续应做心跳、端口注册、反向通道或 broker 中继。 |
| resource scoped search | 当前 `read_context_resource(operation=search)` 是资源内大小写不敏感子串搜索，适合第一版低成本定位。 | 真实使用后再评估 regex、上下文行、按 section / symbol 定位、结果分页。 |
| local vs shared guidance | 当前工作区本机文件已返回 `local_file_references` / `use_local_file_tools`，shared-context 不读取正文。 | 真实 Agent 对话里观察是否会正确用本地文件工具读取引用路径，必要时再强化 MCP tool description。 |
| 公共项目本地探测 | 当前优先用 Git origin URL 生成 repo fingerprint；没有 Git remote 时退回本机路径，跨机器匹配能力会下降。 | 后续补 SVN URL、Git 多 remote 和项目别名规范。 |
| source fingerprint cache | 当前保存本机 Route 1 候选和 `read_context_resource` 的 hash / mtime / size / access_status。 | 后续可用于跳过未变化 source 的重抽取、提示 stale resource、做更细的 source fingerprint diff。 |
| LLM 处理 | Central Steward LLM 已改为中央服必需能力，但默认不阻塞 publish / setup；发布快路径写 manifest、授权摘要和搜索索引，随后入维护队列。缺 key、调用失败或 schema 非法时只保留 Manifest 并写 pending steward action，不做写死逻辑分类。插件侧 LLM 已可选接入本机预处理，失败降级。 | 需要继续 review prompt 字段、调用成本、日志脱敏、后台调度和重试任务。 |
| 治理端路由框架 | 分层框架已恢复；Route 1 已从 `workspace_enabled` 触发型实现改为项目上下文资产治理。 | artifact / 聊天 / 同事补充 / 进度暂不混入，每个 route 都应按治理目标单独定义。 |
| 中央服目录视图 | 已按 overview / resources / projects / users / capabilities / timeline / indexes 落盘。 | 需在真实多人试用后 review schema 粒度和迁移成本。 |
| 公共项目视图建立 | 已实现负责人在当前目录中通过 Agent / MCP / CLI 建立公共项目识别和项目索引视图。 | 还需讨论负责人身份来源、项目别名规范和历史资源吸收策略。 |
| 团队管理员来源 | 当前支持 `SHARED_CONTEXT_TEAM_ADMINS` 或中央服 `users/admins.json`；无配置时允许首次项目负责人 bootstrap。 | 内网试用后决定是否接入公司账号、固定管理员配置或部署侧控制台。 |
| Route 1 项目上下文资产治理 | 高置信项目上下文资产会写本机 manifest，并在本机权限允许时 manifest-only 自动提交中央服；不确定候选进入 pending/review；public project 和 official resource 仍需负责人确认。 | 后续重点是观察真实项目中的 `project_context_role` 准确率、插件侧 LLM 成本和 pending/review 噪音。 |
| Design Route 语义准入 | 上层 Object / 独立长期价值 / Binding 三层闸门、本地 Proposal、中央 canonical 合并、source / governed object 双重归属和本机 unbound candidate 已实现；分享稿、边缘动效、跨项目未绑定、跨 Agent 合并和中央拒收 unbound 均有测试。 | 进入真实试用后继续观察父对象分组和 Proposal merge 的漏判 / 误判；既有误产物不迁移，用户清库后按新规则重建。 |
| 云文档 | 未实现，避免在方案未定时做错路由。 | 等个人产出路由方案确认后再做 resolver。 |
| 进度 / 统计 | 未实现，避免混入不明确的人效或项目管理逻辑。 | 等统计口径明确后再单独设计。 |
| 设置页 UI | 未实现，当前保持 CLI + MCP。 | 等功能稳定后再做低心智设置页。 |

## 6. Review 结论

当前实现已具备两条正式 Route：`project_context_assets` 和 `design_thinking`。两者都通过 RouteRegistry 装配，Dispatcher 没有具体 Route 逻辑。Design Route 已完成非空 workspace 接管、跨 Agent 历史回补、上层对象与子 Artifact 分层、本地 Proposal、中央 canonical revision、正确对象归属、生成内容恢复和条件式使用端快速召回；进度、用户蒸馏、云文档和 UI 仍保持冻结，不在本次实现中扩张。

需要用户 / Reviewer 后续重点 review：

| Review 点 | 需要确认的问题 |
|---|---|
| Team Broker 部署 | 内网 HTTP + 本地文件视图已接入主链路；团队默认配置已替代成员手工配置 IP。仍需确认统一服务名 / DNS。 |
| user_id 规则 | 当前强制 `gz` + 4 位数字，例如 `gz1270`，是否需要接入账号来源校验。 |
| HTTP token 管理 | 第一版 token 分发、轮换和存放方式是否接受。 |
| LLM 双层配置 | 插件侧 LLM 默认读取 `CHAT_*`，可用 `SHARED_CONTEXT_PLUGIN_LLM_*` 覆盖；中央服 LLM 是必需治理能力，默认读取 `CHAT_API_KEY`，可用 `SHARED_CONTEXT_CENTRAL_LLM_*` 覆盖。需要确认两套 LLM 的 prompt、字段、成本和重试策略。 |
| 治理端抽取路由 | 第一阶段验收 Route 1 项目上下文资产治理；`workspace_enabled` 只是触发事件之一，旧触发型实现不保留兼容。 |
| Design Route 产品准入 | 已限制为产品 / 主要能力、系统 / 框架 / 跨模块约束和整体风格；局部功能归父对象，需在真实项目继续 Review 父子分组与中央 merge 准确率。 |
| 中央服目录 / 视图 | 已按 overview / resources / projects / users / capabilities / timeline / indexes 实现，需要 review schema 粒度。 |
| 项目维度 / 公共项目 | 已拆开：`projects` 表示项目维度，private project 可承接项目相关资源；负责人显式确认后才成为 public project。 |
| 云文档 / 进度统计 / UI | 这三类已冻结，需另开方案后再实现。 |
