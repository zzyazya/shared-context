# shared-context 实现 Review

> 日期：2026-07-08  
> 工程目录：`D:\aiapp\main\governance\agents\共享上下文能力推荐插件\shared-context`  
> 当前版本：v1.0.0  
> Review 口径：按 2026-07-08 用户确认的产品决策更新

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

2026-07-08 使用端 Review 追加：recommend / inspect / check_access / get_context_pack 已收束为渐进式披露链路。插件侧 HTTP client 不再提供全量 `/resources/all`、`find_resource` 旁路；使用端只能从本机资源或当前用户可见团队资源继续 inspect / pack。已补充“猜 resource_id 不能加载隐藏团队资源”的回归测试。

2026-07-08 使用闭环第二轮追加：新增 `read_context_resource` / `ctx read-resource` / HTTP `/read-resource`，支持在单个可见 `resource_id` 内做 `summary`、`search`、`line_range`、`full_text` 渐进读取。同事资源只能走 Broker -> Owner Endpoint 的 resource-id scoped read-through；本机当前工作区资源会返回 guidance，提示 Agent 使用普通本地文件工具，不强行绕 shared-context。MCP tools/list 已暴露 `read_context_resource_tool`。

2026-07-08 使用闭环第三轮追加：当前工作区本机文件不再由 `get_context_pack` 或 `read_context_resource(search / line_range / full_text)` 读取正文；shared-context 只返回 `local_file_references` / `local_relative_path` / guidance，Agent 使用 Cursor / Codex / Claude Code 原生文件工具读取、搜索和编辑。远端同事资源、授权摘要、owner-side read-through 仍走 shared-context 授权链路。

2026-07-09 使用闭环第四轮追加：本地化判断从单一 `workspace_id` 扩展为三档。第一档，同设备资源通过 `owner_endpoint_id == local_device_id` 强判断本机资源；第二档，当前 workspace 资源继续直接本地化；第三档，公共项目资源通过项目记录、Git remote / SVN 指纹和 `relative_path` 探测当前 checkout，命中后返回 `local_file_references`，未命中再回退 read-through / snapshot。

2026-07-09 中央服项目语义追加：`projects/` 已从“公共项目专用目录”调整为“项目维度视图”。Central Steward LLM 判定资源服务某项目且工程层能识别 workspace / repo fingerprint 时，可创建 private project view 并写入 `indexes/search/by_project` 搜索薄索引；负责人显式确认后才升级为 public project，public project 才允许 official resource 和公共项目本地 checkout 优先命中。official resource 挂载当前已有 Broker / HTTP 内部 API 和权限校验，CLI / MCP 操作入口待补。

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
79 passed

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
- MCP JSON-RPC initialize 版本读取包版本，tools/list 返回显式 inputSchema；FastMCP / Cursor 注册路径保留真实函数签名；17 个工具都有可操作描述和字段级 schema，避免工具参数退化为不透明 `kwargs`。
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
| 云文档 | 未实现，避免在方案未定时做错路由。 | 等个人产出路由方案确认后再做 resolver。 |
| 进度 / 统计 | 未实现，避免混入不明确的人效或项目管理逻辑。 | 等统计口径明确后再单独设计。 |
| 设置页 UI | 未实现，当前保持 CLI + MCP。 | 等功能稳定后再做低心智设置页。 |

## 6. Review 结论

当前实现满足“共享上下文与能力推荐”的不少安全链路：可登记、可推荐、可授权读取、可打包、可审计、可撤回。Route 1 产品验收只以项目上下文资产治理文档为准，旧 `workspace_enabled` 触发型语义不再保留。

但治理端仍不是完整多 route 平台。下一步应基于已落地的 Route 1 观察真实项目效果，再决定 artifact / 聊天 / 同事补充 / 进度等 route 是否进入实现。

需要用户 / Reviewer 后续重点 review：

| Review 点 | 需要确认的问题 |
|---|---|
| Team Broker 部署 | 内网 HTTP + 本地文件视图已接入主链路；团队默认配置已替代成员手工配置 IP。仍需确认统一服务名 / DNS。 |
| user_id 规则 | 当前强制 `gz` + 4 位数字，例如 `gz1270`，是否需要接入账号来源校验。 |
| HTTP token 管理 | 第一版 token 分发、轮换和存放方式是否接受。 |
| LLM 双层配置 | 插件侧 LLM 默认读取 `CHAT_*`，可用 `SHARED_CONTEXT_PLUGIN_LLM_*` 覆盖；中央服 LLM 是必需治理能力，默认读取 `CHAT_API_KEY`，可用 `SHARED_CONTEXT_CENTRAL_LLM_*` 覆盖。需要确认两套 LLM 的 prompt、字段、成本和重试策略。 |
| 治理端抽取路由 | 第一阶段验收 Route 1 项目上下文资产治理；`workspace_enabled` 只是触发事件之一，旧触发型实现不保留兼容。 |
| 中央服目录 / 视图 | 已按 overview / resources / projects / users / capabilities / timeline / indexes 实现，需要 review schema 粒度。 |
| 项目维度 / 公共项目 | 已拆开：`projects` 表示项目维度，private project 可承接项目相关资源；负责人显式确认后才成为 public project。 |
| 云文档 / 进度统计 / UI | 这三类已冻结，需另开方案后再实现。 |
