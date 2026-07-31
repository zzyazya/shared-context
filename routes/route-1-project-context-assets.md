# Route 1：项目上下文资产治理

> 事件契约说明：事件名、Native Hook 映射、payload、节流、实现状态和跨 Route 订阅统一以 `../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` 为准；本文件中的事件内容只说明 Route 1 收到事件后的业务行为。

> 所属框架：`确定性上下文加载MVP技术方案.md` 第 13 章
>
> 当前状态：Route 1 已使用公共 Local / Central Artifact Registry 最终契约：完整 inventory、持久 source cursor、稳定全文件 digest、`lart + aview` / `cart + cview`、exact-version grant、durable Artifact Command、terminal receipt 与 change feed 均已落地
>
> 当前实现位置：`shared-context/src/shared_context/plugin/extraction/`、`plugin/artifact_registry/`、`central/artifact_registry.py`；事件事实层仍位于 `plugin/events.py` 与 `plugin/hook_adapter.py`

## 1. 路由目标

Route 1 不按 `workspace_enabled` 这类触发事件定义，而按产品目的定义：

```text
发现、索引、治理当前项目中会影响 Agent / 开发者理解、执行和协作方式的上下文资产。
```

它要回答的问题是：

```text
当前项目有哪些项目规则、项目 skill、项目 workflow、Agent 资产或项目定制工具。
这些资产如何服务当前项目、当前用户或跨项目能力沉淀。
哪些资产可以在全部策略通过、且当前 workspace 已有精确 governed project scope 后，生成 metadata-only、显式指向 project `aview` 的 `ArtifactRegistryCommand`。
哪些候选不确定，需要进入 pending / review，而不是被路径规则硬判。
```

它不负责：

```text
扫描所有 md 文件。
上传项目源文件或项目文档正文。
把普通项目文档、方案、PRD、会议纪要都当作项目上下文资产。
蒸馏用户通用方法论。
读取聊天历史。
判断任务进度或做人效统计。
自动创建 public project。
自动把资源变成 official resource。
```

## 2. 核心定义

项目上下文资产不是“项目目录里的所有资产”，而是：

```text
声明、约束、增强或适配 Agent / 开发者在当前项目中工作的上下文材料。
```

判断重点不是路径或文件格式，而是材料与项目的关系。

| 类型 | 是否 Route 1 主体 | 说明 |
|---|---:|---|
| 项目内生上下文 | 是 | 项目本身沉淀的规则、skill、workflow、Agent 资产。 |
| 项目适配上下文 | 是 | 某人为了当前项目定制的工具、流程、调试 checklist、部署 skill。 |
| 项目引用的个人方法 | 部分是 | Route 1 记录“当前项目引用或适配了某方法”；用户稳定方法本体归用户蒸馏 Route。 |
| 项目相关观点 / 经验 | 默认否 | 成员对功能的看法、踩坑、review 结论如果体现设计推理，走产品 / 技术设计理念 Route；如果体现 public project 的状态推进，走 `public_project_work_progress`。 |
| 普通业务文档 | 否 | 方案、PRD、需求、报告、设计文档默认不属于 Route 1；只有包含明确设计推理或项目上下文资产时才进入对应 Route。 |
| 完整项目源码 | 否 | 不属于 shared-context 资源治理目标。 |

## 3. 判定维度

Route 1 必须综合多维度判断，不允许只靠路径或后缀。

| 维度 | 高置信信号 | 风险 / 降级 |
|---|---|---|
| 资产意图 | 明确描述 Agent 规则、开发约束、项目 workflow、工具使用方式。 | 只是普通说明文档、日志、历史记录时降级。 |
| 项目绑定 | 文件位于已启用 workspace，内容引用项目模块、命令、部署、调试、架构或团队流程。 | 内容明显跨项目通用时标记为 personal / capability candidate，不强归项目。 |
| 使用对象 | 面向 Agent、开发者、项目协作者或项目维护者。 | 面向业务用户或最终读者时通常不是 Route 1。 |
| 可执行性 | 能指导 Agent 做选择、执行步骤、调用工具、遵守边界。 | 只是观点或长文材料时进入 artifact / supplement 候选。 |
| 权限边界 | 位于当前 workspace 或用户显式授权目录，且通过文本类型和敏感规则检查。 | 未授权、敏感、不可读、过大时写 negative cache 或 pending。 |
| 中央治理价值 | 能帮助团队发现项目规则、项目 skill、项目 workflow 或可复用能力。 | 仅服务当前本机临时操作时只留本地。 |

## 4. 资产角色

Route 1 输出必须给每个候选标注 `project_context_role`，避免把所有资源混成“项目资产”。

| role | 含义 | 示例 |
|---|---|---|
| `project_rule` | 项目级 Agent / 开发规则。 | `AGENTS.md`、`CLAUDE.md`、`.cursor/rules/global.mdc`。 |
| `project_skill` | 当前项目内可执行 skill。 | `.cursor/skills/deploy-check/SKILL.md`。 |
| `project_workflow` | 当前项目工作流。 | 发布流程、问题排查流程、方案评审 workflow。 |
| `project_agent_asset` | Agent / command / prompt 资产。 | `.agents/*`、`.claude/commands/*`。 |
| `project_tooling` | 为当前项目定制的工具说明或工具入口。 | 项目调试面板读取 skill、服务启动 checklist。 |
| `project_identity_hint` | 项目身份、repo fingerprint、README 摘要。 | 根 README、项目名、模块结构、repo 指纹。 |
| `project_specific_adaptation` | 用户能力针对当前项目的适配版本。 | “把某通用代码审查方法改成当前项目 checklist”。 |
| `project_reference_to_personal_capability` | 当前项目引用某个人能力，但能力本体不归项目。 | 文档中引用某人的方案拆解方法。 |
| `uncertain_project_context` | 可能相关但证据不足。 | 成员观点、长篇经验、路径像规则但内容像普通文章。 |

当前代码中的初始角色来自资源类型，插件侧 LLM 可在允许枚举内校正：

| 初始 resource type | 确定性角色 |
|---|---|
| rule / cursor rule | `project_rule` |
| skill | `project_skill` |
| workflow | `project_workflow` |
| agent / command | `project_agent_asset` |
| tooling | `project_tooling` |
| 无法确定 | `uncertain_project_context` |

当前 route hint 映射是：`project_rule / project_tooling / project_identity_hint -> project_view`；`project_skill / project_workflow / project_agent_asset / project_specific_adaptation -> capability_view`；其它角色进入 `user_view`。所有已确认资产都会额外写一条 `user_view` hint，用于保留 owner 贡献视角。这里的 `project_view / user_view / capability_view` 是 Central Steward 的目录投影建议，不是 Artifact Registry 的权限视图；Artifact 的 Route / Scope 语义与 ACL 由 `aview / cview` 承载。

## 5. 当前事件订阅与适配

Route 由产品目的定义，事件只是触发入口。

### 5.1 事件、派发源和 route action 的边界

三层不能混为一谈：

```text
事件：描述已经发生的事实或明确请求。
派发源：MCP、CLI、HTTP、Hook、服务任务或其它适配器，决定事件何时进入系统。
route action：Route 1 将多个事件适配成自己的内部处理动作。
```

Route 1 只按 `ContextEvent.action + payload` 判断是否接受和如何处理，不因为某个平台存在某个 Hook 就必须订阅对应事件。同一个事件也可以由多种派发源产生。

### 5.2 已接入的直接事件

直接事件保留原 action，不经过机会事件适配：

| source event | 事件语义 | route action | 当前行为 |
|---|---|---|---|
| `workspace_enabled` | 一个可能已经使用很久的 workspace 被用户纳入 shared-context 治理范围。 | `workspace_enabled` | 接管并收集启用前已经存在的项目上下文资产；不假设目录为空。 |
| `index_workspace` | 用户或系统明确要求重新索引当前 workspace。 | `index_workspace` | 重新收集并治理项目上下文资产。 |

### 5.3 已接入的机会事件

机会事件只说明“现在可以做一次低频补偿”，不等于项目上下文资产已经变化。当前代码把它们统一适配为内部 route action `refresh_project_context_assets`：

| source event | 事件事实 | 调度契约 | Route 1 当前行为 |
|---|---|---|---|
| `explicit_refresh` | 用户或 Agent 明确请求刷新上下文。 | 事件生产、payload 与节流只引用 07。 | 重新收集 Route 1 候选并执行完整管线。 |
| `service_reconcile` | 本机服务启动、恢复或收到补偿请求。 | 事件生产、payload 与节流只引用 07。 | 对已启用 workspace 做低频补偿。 |
| `agent_window_long_silence_observed` | 某个 Agent 窗口已持续长时静默。 | 事件生产、payload 与节流只引用 07。 | 作为低干扰补偿机会；Route 1 只监听通用事实，不参与窗口静默判断。 |
| `workspace_opened` | 一个已启用 workspace 被打开。 | 事件生产、payload 与节流只引用 07。 | 作为低频补偿，不替代 workspace setup。 |

`refresh_project_context_assets` 是 Route 1 内部 action，不是当前 `ContextEventDispatcher` 直接接受的外部 source event。派发源应先形成事实事件，Route 1 再决定是否映射到该 action。

Route 1 对所有会执行 workspace 扫描的 action 使用 `(route_scope, workspace_id, refresh_action)` durable SQLite lease。运行中的新机会只推进 dirty generation；当前 pass 完成后至少再补一轮。后台机会在一次维护周期内合并，避免多个静默窗口和紧随其后的 `service_reconcile` 重复扫描；`workspace_enabled`、`index_workspace` 和显式 forced refresh 不会被近期后台结果吞掉。

当前通用事件目录还包含 `agent_session_started`、`agent_file_edit_observed`、`agent_turn_completed`、tool / shell / MCP / file-read 等事件。它们是否已经能被某个适配器派发，与 Route 1 是否应该订阅是两个独立问题；不能根据派发能力反推 Route 订阅。

### 5.4 非空 workspace 的接管语义

Route 1 监听 `workspace_enabled` 的主要原因，就是 workspace 在启用前可能已经存在完整的规则、skill、workflow 和 Agent 资产。它的首次执行是 baseline discovery，不是“等待启用后的第一条文件变化”。

Route 1 的历史来源仍然是 workspace 内的项目上下文资产文件，不因为接管而读取聊天历史。聊天历史属于用户蒸馏、设计演进或进度等其它治理对象。

当前扫描把“能否可靠判断文件消失”与“本轮治理多少文件”严格分开：

```text
每次机会先完整枚举固定候选路径和根 README，得到排序后的 inventory 与 digest。
单次只从持久 source cursor 之后选择最多 300 项进入读取、分类和 Effect。
本轮成功后以 generation + previous cursor 做 CAS，再提交 next cursor。
后续 workspace opened、窗口长时静默、service reconcile 或显式刷新继续下一批；游标循环后开始新一轮，最终覆盖全部候选。
```

只有完整 inventory 才具有删除判定权。workspace root 不存在、root/stat/walk/README 枚举异常等会把本轮标为 `inventory_incomplete`；此时不判 missing、不提交 `unregister_binding`，也不推进 source cursor。对 Registry 中某个既有 binding 单独复核时，如果该文件只是暂时无法 stat，则记录 `uncertain`，不能把“不可确认”当成“已经删除”。

`workspace_enabled` 的第一轮会发现启用前已有资产；扫描期间或两轮之间发生的变化由后续完整 inventory 与 full digest 对账收敛。一次稳定读取同时计算全文件 SHA-256 与有界 LLM excerpt；Registry 保存 `bytes_hashed=file_size` 的版本证明，source fingerprint 只是可重建投影。

事件示例：

```json
{
  "action": "workspace_enabled",
  "actor_user_id": "gz1270",
  "source": "workspace_setup",
  "workspace_path": "D:/work/a1",
  "activation": "explicit_context",
  "payload": {}
}
```

## 6. SourceRef 与 Material

Route 1 可以从常见路径收集候选，但路径只是候选来源，不是最终判定。

| material_type | 候选来源 | 初始意图 |
|---|---|---|
| `project_rule_candidate` | `AGENTS.md`、`CLAUDE.md`、`.cursor/rules/*.mdc`、`.github/copilot-instructions.md` | 项目规则候选。 |
| `project_skill_candidate` | `.cursor/skills/**/SKILL.md`、`.codex/skills/**/SKILL.md` | 项目 skill 候选。 |
| `project_workflow_candidate` | `.cursor/workflows`、`.codex/workflows` | 项目 workflow 候选。 |
| `project_agent_asset_candidate` | `.agents`、`.claude/agents`、`.claude/commands` | 项目 Agent 资产候选。 |
| `project_tooling_candidate` | 数据模型已支持；当前 collector 不会扫描任意 debug / deploy 文档来生成它 | 现阶段通常由已有 rule / skill / workflow 候选经本机预处理判为 `project_tooling` role。 |
| `project_identity_material` | 根 README、repo fingerprint、workspace metadata | 项目身份 hint，不默认变成资源。 |

当前 `WorkspaceSourceCollector` 会完整遍历 workspace 的固定资产模式；完整 inventory 可以超过 300 项，每个治理批次最多处理 300 项：

```text
AGENTS.md / CLAUDE.md
.cursor/rules / .cursor/skills / .cursor/workflows
.codex/skills / .codex/workflows
.agents
.claude/commands / .claude/agents
.github/copilot-instructions.md
```

根 README 会被额外收集为 `project_identity_material`；普通 `docs/` 不会因为是 Markdown 就进入 Route 1。候选按稳定顺序分页，source cursor 只在完整 inventory 和本批处理成功后 CAS 提交；后续机会从下一项继续，走完整个 inventory 后再循环。当前所有已订阅事件共用同一个 collector；Route 1 不订阅 `agent_document_candidate_changed`，也没有由该事件驱动的单文件增量分支。

inventory 完整性规则固定为：

```text
root / walk / 目录读取 / 根 README stat 中任何影响枚举可靠性的异常 -> inventory_incomplete
inventory_incomplete -> 不做 missing / unregister，不提交 source cursor
完整 inventory 中复核某个既有 binding 时单文件 stat 失败 -> uncertain，不注销该 binding
```

材料读取边界：

```text
只读取当前已启用 workspace 边界内的 Route 1 候选文本资产。
按 LocalPolicies.allowed_text_extensions 过滤，默认单文件最多读取 32768 bytes。
剪枝 node_modules、.git、.svn、.shared-context、构建目录、虚拟环境和未允许的隐藏目录。
再由 PolicyGate.blocked_patterns 阻断 .env、*.local.* 等路径。
不读取普通 docs 全量目录作为 Route 1 输入。
不保存源文件正文到中央服。
```

### 6.1 公共 Local Artifact Registry

Route 1 的 collector / MaterialBuilder 决定“哪些固定项目资产值得读取和分类”，但不生成 Artifact identity。材料通过 PolicyGate 后形成 typed observation，调用公共 Registry：

```text
resolve_or_register(observation, full_source_version, route_claim)
  -> 在同一事务中解析或创建 lart base、source binding、完整版本与 Route claim
  -> ArtifactHandle(local_artifact_id, record_revision, binding_id, full_content_digest)
upsert_route_view(handle, ArtifactRouteView(route_scope, scope_ref, projection))
  -> 创建或更新独立 aview
rebuild_artifact_projection(local_artifact_id)
  -> 只重建无语义的 base 投影
```

`lart_*` 是 owner-private、无 Route 语义的本机 Artifact base：保存唯一随机 local artifact ID、source bindings、完整版本 digest 和生命周期。Local Artifact Registry 唯一 schema 为 `local_artifact_registry.v11`；每个 `ArtifactVersion` 必须包含由稳定文件身份生成的 `file_identity_key`。`aview_*` 以 `(local_artifact_id, route_scope, scope_ref)` 隔离 Route 的类型、摘要、索引字段、语义与 ACL；Route claim 只证明某 Route 正在治理该 base，不能代替 view 授权。`source_reader` 只做安全读取和完整 hash；WorkspaceSourceCollector、Artifact Inbox、Detector 和 LLM 都不能按 path / type 创建 ID。

Route 1 的本机 view 有两种互斥 authority：已有精确 Project scope 时使用 governed project view；尚无该 scope 时使用显式 workspace 本地 view。后者固定为 `artifact_view_authority=local_workspace_artifact_view.v1`、`scope_ref=local-workspace-view_*`，不是 GovernedScope，只允许创建它的 endpoint、owner 与当前 workspace 在本机发现和使用，绝不产生中央 Command、`cview` 或 grant。推荐候选必须把它表示为 `artifact_view_authority + local_workspace_view_ref`，并令 governed 字段 `artifact_scope_ref` 为空，不能把本地 ref 伪装成中央 scope。裸 `lart` 仍不可发现或读取；本地正文由选中的 `aview` 定位后交给 Agent 原生文件工具读取。

当精确 governed Project scope 可用时，Registry 在同一个 SQLite 事务中删除该 workspace 对应的 local-workspace view 并写入 project view；同一 workspace 不能先删后建或并存 local/governed 两种 authority，其它 workspace / Route sibling 不得被删除。本地 authority 不能进入中央 outbox；已有有效 project view 时，中央暂时不可用也不能降级覆盖成 local-workspace view。

base 身份不包含 `space / repo path / resource_type / Route / visibility / hash`。因此同一文件先被 Route 1 识别为 `project_workflow`、后来被 User Distillation 作为 `method_component_ref` 时，复用同一个 `lart` base 和 source binding，但分别创建 Route 1 与 User 的 `aview`；任何一个 view 都不能继承或扩大 sibling view 的 ACL。

版本读取必须得到 full digest、`bytes_hashed / file_size / mtime / stable_read_proof / file_identity_key`。现有最多 32768 bytes 仍可用于 LLM material 和摘要，但不能作为中央 mirror / noop / conflict 的完整版本证明；文件在 hash 期间变化时重试，不能提交混合版本。同一 binding 即使 full digest 未变，只要稳定文件身份或稳定读取元数据变化，也必须推进 `local_record_revision`，不能把文件替换误判为 no-op。

rename / copy 规则：

```text
唯一稳定 file-id 命中，且旧 locator 已真实消失 -> 原 lart / binding，record revision + 1，Route 1 只发 move_binding。
case-only rename 且新旧 spelling 经目录项与 same-file 复核 -> 原 lart / binding，record revision + 1。
旧 locator 仍真实存在 -> copy / hardlink，创建新 lart，即使 file-id 与 full hash 相同。
同一 locator、同 digest，但 file_identity_key 或稳定读取元数据变化 -> 原 lart 的新 record revision。
同一确认项目、不同 checkout、同 logical path、same full hash -> 中央 mirror 候选。
跨 repo move -> 默认新 Artifact + derived_from；无 portable scope 时换机只 missing + explicit rebind。
大小写敏感 repo 的两个真实路径不得因 lower-case 碰撞。
```

rename 不重新派生 canonical identity。首个 `publish_manifest` 尚无 completed receipt 时，后续 move / republish 必须复用该 `lart` 最早一条 durable publish command 的 `canonical_key`；存在 completed receipt 后则只使用已接受的 key。Route 1 的闭环固定为 `publish_manifest -> move_binding -> publish_manifest`：move 只更新 source binding，随后 republish 才用新 locator display 刷新 exact cview / grant / search。禁止按新路径制造第二个 `cart`。

Artifact Inbox 不是 Registry。它作为 Design `.md/.mdc` 观察队列；Route 1 collector 只扫描本节固定候选。Registry 不扫描文件、不决定候选后缀，只接收已经授权的 observation。运行时只有 `lart + aview` 这一套本机模型，不存在按 path/type 建 ID、单 Manifest 承载多个 Route 语义或 ACL 的旁路。

旧 `ctx artifact`、`discover-personal`、`LocalSourceReader.manifest_for_file` 与 `index_artifact` 已删除，不保留 alias / shim。`allowed_personal_asset_roots` 只授权 Registry Resolver 回读一个已经被真实引用的外部文件，不构成扫描入口；generic `submit_context_resource` 也拒绝任何 Artifact identity / projection。

旧 `source_type=local_file / owner_local_file` 不会被转换或正向适配成 Artifact；generic ingress 明确拒绝这两种投影，Sidecar 也没有 generic file 正文读取分支。真实文件读取只能从 Registry locator vault、exact Artifact view 与有效 grant 出发。

### 6.2 Artifact Registry Command、Receipt 与恢复

外部 Artifact 不能借用 Generated Proposal，也不能在一次 HTTP 返回后直接把本机记录标为 canonical bound。唯一中央写入入口是公共 `ArtifactRegistryCommand`：

```text
command_id / command_payload_hash
operation: publish_manifest | observe_version | move_binding | unregister_binding | revoke_canonical
         | grant_read_access | withdraw_read_access
local_artifact_id / local_binding_id / local_record_revision
artifact_view_id / route_scope / view_scope_ref
full_content_digest / file_size / stable_read_proof
base_canonical_resource_id? / base_canonical_record_revision? / base_full_content_digest?
base_canonical_view_id? / base_canonical_view_revision?
view manifest / portable scope / requested grant intent
authenticated principal / endpoint（transport 注入，不接受 body 自报）
```

Command 固定引用一个 `lart` base、一个由 `(route_scope, view_scope_ref)` 重算校验的 `aview` selector 和 exact source version。入队事务校验 local record revision / full digest / principal，并把不可变 payload hash 与 durable outbox 原子提交。中央接收后只暴露非终态 status：

正常入口在 Route 执行前固定完成：endpoint registration → 为当前 workspace 确定性创建或刷新默认当前团队可访问、`governance_state=private` 的 Project → scope snapshot sync。Route 1 只使用 Directory 返回并授权的 exact governed project scope，随后建立唯一 project `aview/cview`。这里的 private 只表示治理状态，不是 owner-only ACL；访问由独立 `access_principals` 决定，协作成员列表不参与鉴权。自动入口不会提升 public 或增加 official resource。

若中央未配置，Route 1 仍完成本机 `lart` base、source binding、version、Route claim、local-workspace `aview`、fingerprint 与 hint，结果为 `ready / local_only`。若中央已经配置但 endpoint、private Project、scope sync 或后置 governance sync 未闭合，本机 view 仍可用，但入口返回 `partial / team_degraded / retry_required`。缺 project scope 的 Route 结果显式写 `publication_status=project_scope_required`，不产生任何中央 Command 或以后会发布成 owner-private `cview` 的 outbox；正常前置恢复并同步精确 Project scope 后，同一事务把该 workspace 的本地 view 替换为对应 project view，再生成 Command。

`workspace_id`、workspace path、repo fingerprint 都只是 Project 服务的匹配输入或身份 hint，不能直接填充 governed `scope_ref / view_scope_ref`。由 `workspace_id` 确定性生成的 `local-workspace-view_*` 只能位于本机 view authority 与候选的 `local_workspace_view_ref`，不能冒充 governed scope 或进入 `artifact_scope_ref`。同一 endpoint 上，`workspace_id` 与 resolved workspace root 必须双向不可重绑；dismiss / re-enable 复用原绑定，显式把旧 ID 指向新 root 或把旧 root 改成新 ID 必须返回冲突，避免旧本地 view 被新目录继承。

中央 ingress 先按 `operation` 选择 closed command schema，再按 `route_scope` 选择 closed Manifest schema；嵌套 `content_index`、`route_claims` 与 initiating endpoint installation proof 也分别使用固定字段、类型和有界数组。未知字段、正文、raw chat、reasoning、locator、绝对路径或伪造 installation proof 在持久化前拒绝；校验失败不落 `artifact_commands` row、status 或 outbox receipt。

```text
queued | leased | retryable | review_required
```

这些状态只说明中央已接管任务，不能建立 canonical binding、推进本机 base/view 或授权 read-through。中央以一个 `cart_*` canonical base 保存无语义身份和 source bindings，并为每个 `(route_scope, governed_scope_ref)` 建立独立 `cview_*`。base、view、grant、search generation、change feed 和 receipt 原子提交后，才生成不可变 terminal receipt：

非终态不是一组装饰字段：提交时 `status_cursor=1 / attempt_count=0`，此后每次 queued→leased、leased→retryable、leased→review_required、review_required→leased 或任何 terminal transition 都原子推进 cursor；claim 才增加 attempt count。普通 worker 异常立即进入 retryable，按 30 秒起、最多 3600 秒的指数退避写 `retry_at`，不能只等待 lease 热回收。`review_required` 必须生成 durable `review_id / review_reason / review_deadline_at`，默认 7 天；accept/reject、submitter withdraw 与 maintainer/admin cancel 都携带最新 `expected_status_cursor` 做 CAS。accept 继续同一 command 前重新解析原 submitter endpoint 及该 operation 当前 scope；到期 review 由 status/list/claim/recover/resolve 任一入口收敛为不可变 rejected receipt，不能继续 accept 或永久悬挂。

产品入口固定为 authenticated HTTP `commands/status|list|receipt|withdraw|cancel` 与 `reviews/list|resolve`，公共 Client 同名封装，MCP 只暴露一个低心智 `manage_artifact_commands` 动作入口。所有 HTTP body 使用 closed schema；未知字段、缺字段、非法 decision/cursor 在状态变化前拒绝。status/list/review 只返回控制元数据，不返回 retained command payload；未终态 receipt 明确返回 `not_ready`。review 分页使用有界 scan cursor，无权候选不披露但也不会让 cursor 永远停在原地。

```text
command_id / command_payload_hash
terminal_status: completed | rejected | conflict | cancelled
action: create | touch | update | mirror | move | unregister_binding | revoke_canonical | no_commit
change_cursor / completed_at
completed base fields:
  canonical_resource_id / accepted_canonical_record_revision / accepted_full_content_digest
  source_binding_id / binding_revision / local_artifact_id / local_binding_id
  accepted_local_record_revision / binding_action
completed publish / observe fields:
  canonical_view_id / accepted_canonical_view_revision
  artifact_view_id / accepted_artifact_view_revision / route_scope / view_scope_ref
  read_grant_id / read_grant_revision / read_grant_scope_ref
non-completed fields:
  action=no_commit / reason / principal_subject / decided_by?
```

Receipt 是按 operation 闭合的中央不可变 JSON：`terminal_status` 是唯一终态字段，不接受 `status` alias；completed receipt 必须显式携带该 operation 的 `binding_action`，本机不能补默认值。中央 JSON 不写本机应用结论；Local Artifact Registry 在独立列保存 `local_projection_status / local_projection_reason`，读取时才把它们装饰到本地投影视图。

同 `command_id + payload hash` 必须返回同一 status / receipt；同 ID 不同 hash 直接冲突。只有 selector 仍指向当前 local revision 的 completed receipt 才推进 `cart/cview` binding、accepted base/view 和 sync 状态，不推进本机内容 `local_record_revision`；该 revision 只由本机 Artifact 内容、binding 或 lifecycle 变化推进。若 rev1 的 publish receipt 到达时本机已进入 rev2，该中央 receipt 仍以 terminal 事实完整落盘、command 闭合为 completed，但本机记录 `skipped_superseded / newer_local_record_revision_preserved`，绝不覆盖 rev2；之后的 move、republish 或 unregister 继续按 command sequence 收敛。status、terminal receipt 和 principal-scoped binding change feed 都必须分页持久化。`service_reconcile` 统一执行：重试本机 outbox、查询未终态 status、按 receipt / change feed 同步、在 Registry transaction 中 CAS 应用 canonical base binding、canonical view binding、accepted base/view、receipt-applied marker 和 sync cursor。

中央 Registry 唯一 schema 为 `central_artifact_registry.v13`，`artifact_commands` 的列集合必须精确匹配，不接受旧列、额外列、迁移读取或双写兼容。`move_binding` 命中已 `unregistered` 的 source binding 时必须把它复活为 `active` 并推进 binding revision；此前 exact binding revision 上的 cview/grant/search 投影自动失效，后续 `publish_manifest` 以新 revision 刷新，不允许 move 偷带旧授权继续可见。

恢复规则固定为：本机提交后未发送则重发同一 command；中央已提交但客户端未收到则按 command ID 取回同一 receipt；receipt 已应用但本机尚未清 outbox 时幂等收尾；worker lease 过期后只重放同一 command，不创建新 ID。中央 command processor 自身使用 WAL / commit journal，任何崩溃点都不得留下“cart 已变但 cview、binding、search、feed 或 receipt 未提交”的半状态。`revoke_canonical` 不是删除文件的默认动作，只允许 sole-owner private 或通过 maintainer 权限、无其它有效 binding 且 canonical record CAS 成功的显式请求。

`reset_local_state` 保留 Identity、Device、LocalPolicies 和已启用 Workspace，但会清理可重建的 Route runtime / Registry / event outbox。Sidecar 从仍 enabled 的 Workspace fact 恢复同一启用代次的 `workspace_enabled` 投递；setup 本身不检查 Route 1 baseline 或 canonical binding。Route 1 在收到事件或 `service_reconcile` 时自行判断 source baseline、local-workspace view 与 governed project scope 是否需要修复，再走同一 inventory / Command / sync 链。`reset_all` 是另一条干净重测语义：先利用 workspace registry 清理各工作区 MCP，再删除 `workspaces.json`，因此 Sidecar 重启后不会恢复任何旧项目；只有用户重新显式启用的 workspace 才从零进入 Route 1。两者都保留 Identity、Device、LocalPolicies、配置、凭据和业务文件。

完整 inventory 发现既有 source 已真实消失时，处理取决于它是否进入过中央发布链。只有 local-workspace view、且没有中央 Command / canonical binding 的资产，在同一个 SQLite 事务中标记 base/binding missing 并删除本地 view，不生成 `unregister_binding`。已经存在 governed view、Command 或 canonical binding 的资产才由 `ensure_missing_with_unregister` 原子提交 missing 与 unregister outbox。事务提交前失败则零变化；提交后投影可从 SQLite 真相重放，且不会重复 Command。

## 7. Detector

Detector 只识别信号，不直接建 manifest、不生成 Command、不写中央服。

| Detector | 输入材料 | 输出信号 | 说明 |
|---|---|---|---|
| `ProjectContextAssetDetector` | rule / skill / workflow / agent / tooling candidate | `project_context_asset_found`；不可读或命中敏感规则时输出 `workspace_material_risk_found` | 本机预处理 role 不是 `uncertain_project_context` 时生成资产信号；当前信号 confidence 为 1.0。 |
| `ProjectContextUncertaintyDetector` | 可读的 Route 1 候选 | `project_context_uncertain` | 只处理本机预处理 role 为 `uncertain_project_context` 的材料；当前 confidence 为 0.55。 |
| `ProjectIdentityHintDetector` | `project_identity_material` 或 workspace metadata | `project_identity_hint_found` | 有根 README 时 confidence 为 0.8，无 README 时仍生成 confidence 0.5 的 workspace hint；不创建 public project。 |

当前没有独立的 `ProjectContextRiskDetector`。路径越界 / 不可读由 `WorkspaceMaterialBuilder + PolicyGate` 处理；文本疑似密钥由 `contains_secret()` 标记；`ProjectContextAssetDetector` 将这些情况统一转成 `workspace_material_risk_found`。

`ProjectContextEventRouter` 当前只对三个内部 route action 返回上述 Detector：`workspace_enabled`、`index_workspace`、`refresh_project_context_assets`。

`ContextSignal` 示例：

```json
{
  "signal_type": "project_context_asset_found",
  "confidence": 1.0,
  "material_id": "mat_001",
  "evidence": {
    "detector_key": "ProjectContextAssetDetector",
    "material_excerpt_hash": "sha256:...",
    "artifact_version_digest": "sha256-full:...",
    "material_type": "project_skill_candidate",
    "source_display": ".cursor/skills/debug-panel/SKILL.md",
    "project_context_role": "project_tooling",
    "project_binding_evidence": ["mentions project service", "contains debugging workflow"],
    "access_status": "readable_now"
  }
}
```

## 8. RouteRule

| Rule | 匹配 | 输出计划 |
|---|---|---|
| `project_context_asset_to_local_manifest` | 任意 `project_context_asset_found` | Registry 原子 resolve/register base、binding、full source version 与 Route 1 claim；有精确 Project scope 时 upsert governed project `aview`，否则 upsert `local_workspace_artifact_view.v1` 本地 `aview`。发现资产本身不授予中央 read-through。 |
| `project_context_to_user_view_hint` | 任意 `project_context_asset_found` | 总是额外写 `user_view` hint，保留 owner 贡献视角。 |
| `project_context_asset_to_artifact_command` | confidence >= 0.75、role 可治理且 command 权限门槛全部通过 | 生成公共 `ArtifactRegistryCommand(operation=publish_manifest)`；随后只通过 status / terminal receipt 建立 canonical binding。 |
| `project_context_to_project_view_hint` | role 映射为 `project_view` | 额外写 project hint。 |
| `project_context_to_capability_hint` | role 映射为 `capability_view` | 额外写 capability hint。 |
| `project_identity_to_match_hint` | 项目身份材料 | `write_workspace_match_hint` |
| `uncertain_context_to_review_queue` | `project_context_uncertain` | 只写 pending review hint，不建正式 `aview`、不生成中央 command。 |
| `risk_to_negative_cache` | 风险或不可读材料 | `write_negative_cache` |

read-through 授权不是 RouteRule。Broker 先固定 `cart + canonical record revision + cview/revision + route_scope + governed_scope_ref + grant_scope_ref + aview/revision + source binding/revision + full digest + operation`，再为已认证 requester 签发短时一次性 capability。Owner Sidecar 验签、防重放并核对同一套 exact 本机 / 中央选择器后，才执行最小读取。`governed_scope_ref` 是 view 自身范围，`grant_scope_ref` 是本次授权范围，二者不能合并。发现、索引和发布阶段均不写 grant。

中央 command 必须通过权限策略：

```text
upload_enabled = true
share_enabled = true
team_broker_enabled = true
owner_read_through_enabled = true
signal.confidence >= 0.75
project_context_role 不是空值、project_identity_hint 或 uncertain_project_context
```

资源 owner / endpoint 必须由 transport `AuthenticatedPrincipal` 注入，workspace scope 与 ACL version 由 Governed Scope Directory 校验；SourceRef / MaterialBuilder 的 observation 不能自报 owner。`blocked_patterns` 在材料读取前由 PolicyGate 校验。

## 9. Ability 与 Effect

| Ability | 输出 Effect |
|---|---|
| `UpsertLocalResourceManifestAbility` | `ResolveProjectContextArtifact`：原子 `resolve_or_register(observation, version, claim)`；随后写 governed project `aview`，或在缺 scope 时写显式 local-workspace `aview`。Project scope 到达时在同一 Registry 事务完成本地 view → governed view 替换。 |
| `SubmitProjectContextArtifactCommandAbility` | `EnqueueArtifactRegistryCommand`、`UpdateAbilityRuntime`；固定 artifact record revision / full digest，effect 不含正文。 |
| `ApplyArtifactCommandReceiptAbility` | 原子应用 cart base binding、cview binding、accepted base/view 和 sync cursor；只消费公共 Artifact Registry 终态 receipt。 |
| `WriteRouteHintAbility` | `AppendRouteHint`、`UpdatePolicyRuntime`、`UpdateAbilityRuntime`；写 user / project / capability hint。 |
| `WriteWorkspaceMatchHintAbility` | `WriteWorkspaceMatchHint` 和 runtime / source fingerprint 更新。 |
| `WriteProjectContextReviewHintAbility` | `AppendReviewHint(status=pending_review)` 和 runtime 更新。 |
| `WriteNegativeCacheAbility` | `WriteNegativeCache`。 |

本机落盘：

| 路径 | 内容 |
|---|---|
| `registry/artifacts.db`：`artifact_records` / `artifact_bindings` / `artifact_route_claims` | schema `local_artifact_registry.v11`；保存 `lart` base、locator vault、必填 `file_identity_key`、full source version、lifecycle 与 Route 治理声明；SQLite WAL 是唯一 base 身份事实源。base 始终 owner-private，不承载 Route 摘要、类型或共享 ACL。 |
| `registry/artifacts.db`：`artifact_route_views` / `artifact_canonical_views` | `aview(route_scope, scope_ref)` 的语义、摘要、类型、authority、ACL 与 view revision。Route 1 的 `local-workspace-view_*` 只存在于本机且不绑定 `cview`；governed project view 才能通过终态 receipt 绑定中央 view。sibling views 相互隔离。 |
| `registry/artifacts.db`：`artifact_scope_grants` | exact base/view/version 的本机 read-through grant；只在 Owner 验证中央签发的一次性 capability 后写入，键含真实 requester principal、单次 operation、exact binding / version、scope 和 ACL version。开关关闭、缺失或 stale 均默认 deny。 |
| `resources.local.json` | 从 Registry 重建的无语义 `lart` base 投影；`resource_id=local_artifact_id` 且要求调用方显式选择 `aview`。Route 1 摘要、类型、索引和 ACL 不存于该投影。 |
| `cache/hashes/source_fingerprints.json` | 从 Registry version / binding 派生的可重建 hash、mtime、size、access_status 和操作边界。 |
| `cache/route1-extraction-cache.db` | 以 source identity + full digest + resource type/path + schema/prompt/model contract 为键保存完整 `LocalExtractionHints`、失败次数和 retry_at；SQLite WAL。未变化材料在 LLM 前 exact-hit。 |
| `cache/indexes/workspace-match-hints.json` | workspace / repo identity hint。 |
| `cache/negative_cache.json` | 不可读或疑似敏感材料的安全 evidence，不包含正文。 |
| `queue/route-hints/project_context_assets.jsonl` | user / project / capability route hint，不包含正文。 |
| `queue/review-hints/project_context_assets.jsonl` | uncertain candidate review hint，不包含正文。 |
| `registry/artifacts.db`：`artifact_commands` | 公共 Artifact Registry Command durable outbox；以单调 `command_sequence` 保证 publish / unregister 因果顺序，固定 record revision / full digest / canonical base 和 aview selector，不含正文。 |
| `registry/artifacts.db`：`artifact_command_receipts` / `registry_meta.sync_cursor` | `receipt_json` 原样保存中央不可变 terminal receipt；`local_projection_status / local_projection_reason` 分列保存 applied、skipped_superseded 或 not_applicable，本机装饰字段不写回中央 JSON。幂等重放返回同一 cursor，不是 cache。 |
| `runtime/detectors.json` / `runtime/policies.json` / `runtime/abilities.json` | 路由运行态。 |
| `runtime/context_events.json` | Hook 归一事件的 workspace/event 节流与执行摘要，不保存原文。 |
| `runtime/context_triggers.json` | explicit refresh / service reconcile 的节流与执行摘要。 |
| `runtime/route_opportunities.db` | 通用 Route opportunity lease、generation、dirty bit 和最近完成时间；Route 1 用它合并同 workspace 的后台扫描。 |
| `runtime/hook-adapter-events.jsonl` | Hook adapter 诊断，只记录 payload keys、长度和执行摘要。 |
| `logs/extraction-events.jsonl` | 抽取审计事件。 |

中央服落盘：

| 路径 | 内容 |
|---|---|
| `team-broker/artifact-registry/artifact-registry.db`：`canonical_artifacts` / `canonical_artifact_bindings` | `cart` base、完整版本和多个 endpoint source bindings；不保存源文件正文，也不双写 Generic Resource。 |
| 同库：`canonical_artifact_views` / `artifact_read_grants` / `artifact_read_grant_bindings` | `cview(route_scope, governed_scope_ref)` 的语义 Manifest、view revision、ACL 与 exact endpoint 安装证明。搜索、推荐和读取均以 exact view 为 selector。 |
| 同库：`artifact_commands` / `artifact_command_receipts` / `artifact_commit_journal` / `artifact_change_feed` | 非终态状态、不可变终态回执、事务 journal 与单调 change feed；这些控制事实不再生成重复 JSON 文件投影。 |
| 同库：`artifact_search_documents` / `artifact_search_partitions` / `artifact_search_postings` | cview 的稀疏搜索；document 最多 64 个有界发现词，posting 只保存一次 `token -> cview`，权限另存 `partition -> cview`。除标题、类型、Route、tag、intent、module / object key 等强字段外，producer / Steward 的 summary、examples、recommend reason、applicability、anti-applicability 与 risk signals 也进入 posting；description、正文和正文摘录不进入 posting。索引与发布、grant、更新和撤销处于同一 SQLite 事务。 |
| 同库：`artifact_steward_jobs` | 每个 `canonical_view_id + source_view_revision` 一条 durable Central LLM 任务；确定性 Artifact Command 先终态提交，LLM 失败只令任务 retryable。 |
| 同库：`artifact_steward_projections` | exact cview revision 的中央目录分类、归一摘要、标签、意图、适用边界、推荐理由、风险与重复提示；不修改原始 cview Manifest、identity 或 ACL。 |
| 同库：`artifact_steward_actions` | 分类、风险、重复与维护建议审计。 |

Artifact Plane 不再把同一 cview 复制到 `resources / projects / users / capabilities / timeline / indexes/search` 文件树。那些目录只属于 Generic Plane；没有 Generic Resource 时不创建。产品搜索通过 Broker 合并三个隔离平面，而不是依赖空目录表示功能存在。

## 10. 中央服关系

Route 1 的中央服目标是“提交可治理目录”，不是上传内容仓库。

| 场景 | 行为 |
|---|---|
| 高置信项目上下文资产 | 权限与准入通过后提交 metadata-only Artifact Command；只有 terminal receipt 建立 `cart` base binding 与 Route 1 `cview` binding。 |
| 尚无 workspace project scope | 建立仅创建 endpoint、owner 与当前 workspace 本机可用的 `local_workspace_artifact_view.v1` `aview`，但不发布、不建 `cview`、不留 owner-private Command；状态为 `project_scope_required`。精确 scope 到达后在同一 SQLite 事务将该 workspace 的 view 替换为对应 governed project view，不影响 sibling，再进入发布链。 |
| 当前用户关闭团队共享 | 只留本机，不提交中央服，并写明 skipped reason。 |
| 不确定项目上下文 | 可留本机和 review hint，不自动成为团队资源。 |
| 项目 identity hint | 当前只写本机 `workspace-match-hints.json`；已有中央 cview 可携带 workspace / repo fingerprint 元数据，但 identity hint 本身不单独生成中央 Command。 |
| Central Steward 判定 `projects` | 在 exact cview revision 的 `artifact_steward_projections.directory_class` 标记项目目录类；不改变 cview 的 ACL / visibility。 |
| Central Steward 判定 `capabilities` | 在同一 Artifact DB 中形成能力目录投影和维护候选；不复制成 Generic capability 文件。 |
| Central Steward 判定风险高 | 把风险写入 exact revision 治理投影和 action，供搜索降权、读取策略与维护入口消费。 |
| 项目负责人确认 | 才能提升 public project 或 official resource。 |

最终 Command 通道在 Broker health 非 `ok` 时保留本机 durable outbox，不丢任务；幂等键使用 `command_id + command_payload_hash`，payload 固定 full source digest、artifact record revision 和 canonical base，不能继续使用有界 material hash。Central Steward 默认在中央服维护队列中异步治理，不阻塞本机 Route 1。

中央服 `cview` Manifest 必须脱敏：

```text
source.locator、个人 root、盘符和用户名不进入中央。
cart base 保存 full content hash 和多个安全 source bindings；cview 保存策略允许的 logical relative path、repo/project scope、Route 语义和 ACL。
每个 source binding 独立记录 owner、endpoint、hash、binding revision 和 last_seen；每个 cview 独立记录 governed scope、ACL/grant 和 view revision。
读取正文必须通过 canonical_view_id -> Broker view ACL/version filter -> cart -> 在线 source binding -> owner Sidecar local Registry resolve；primary 离线时可在其它合法 mirror 间 failover，不暴露 locator。
```

一个 mirror owner 的 unshare / unregister 只撤销自己的 binding，不能撤销其他 owner 的 binding、sibling cview 或整个 cart。最后一个 binding 后是否全局 revoke 由项目 maintainer / 中央治理决定。任何 local / canonical 引用都不能绕过 exact view/version grant。

搜索与读取的有效性还依赖 exact backing，不只依赖 cview row 是否仍存在：最后一个能精确证明当前 cart revision、digest、cview revision、aview revision 与安装 ack 的 active source binding 消失后，该 cview 必须立即退出搜索并拒绝正文读取；历史 cart/cview/receipt 可以保留，但不能继续授权。若另一个 endpoint 仍有同 revision、同 digest 且已 acknowledged 的合法 mirror，搜索和读取继续可用。move 只更新 binding 并使旧 exact 投影失效；只有随后 republish 且新 installation directive 被 ack，搜索和读取才恢复。

## 11. 治理端与中央服落地口径

### 11.1 治理端契约

Route 1 的治理端输入不是“所有文件变化”，而是项目上下文资产候选。

当前实现接受的事件与 route action：

| source event | route action | 当前关键 payload |
|---|---|---|
| `workspace_enabled` | `workspace_enabled` | workspace_path 由 setup 后的 WorkspaceRecord 提供。 |
| `index_workspace` | `index_workspace` | workspace_path 由显式入口提供。 |
| `explicit_refresh` | `refresh_project_context_assets` | `workspace_id`、`activation=explicit_context`。 |
| `service_reconcile` | `refresh_project_context_assets` | `workspace_id`、`min_interval_seconds`、`forced`。 |
| `agent_window_long_silence_observed` | `refresh_project_context_assets` | payload、producer authority、fencing、静默阈值、重复间隔与生产 horizon 只引用 07；Route 1 不自行解释或构造窗口事实。 |
| `workspace_opened` | `refresh_project_context_assets` | `workspace_id`、`agent_name`、`workspace_root_count`、`raw_text_included=false`。 |

Route 1 明确不订阅 `agent_user_input_observed` 或 `agent_document_candidate_changed`：这些通用事件仍可被其它 Route 使用，但不能让 Route 1 在每次输入或文件编辑后重扫 workspace。新增或复制进来的候选文件由窗口长时静默、workspace opened、service reconcile 或显式刷新低频发现。

派发源契约：

```text
MCP / CLI / HTTP 可以派发显式请求事件。
服务生命周期任务可以派发 reconcile 等机会事件。
只有 07 规定的通用窗口活动追踪器持有 durable producer authority，可以派发窗口长时静默事件。
Agent / IDE adapter 可以把原生 Hook 或其它回调归一化成 ContextEvent。
其它派发源不能通过拼接 payload 伪造窗口长时静默事实。
```

Route 1 不读取派发源的原始输入，只消费归一化后的安全 payload。派发源必须负责剥离 raw prompt、响应正文、编辑正文和不必要的设备标识；Route 1 仍要经过 PolicyGate 做最终边界判断。

治理端数据最小集：

```text
workspace_id / workspace_path
repo_fingerprint
actor_principal_ref / authenticated owner endpoint ref
source_relative_path / source_display
full_source_digest / material_excerpt_hash / mtime / size_bucket
candidate_kind / material_type
project_context_role
project_binding_evidence
access_status / risk_flags
route_intent
raw_text_included=false
```

扫描状态最小集：

```text
workspace_id / root_id
inventory_digest / candidate_count / inventory_complete / inventory_error_codes
generation / cycle / last_source_display
last_batch_count / has_more_in_cycle / cursor_committed
coverage: discovered / processed / uncertain / unavailable / failed
```

这些字段属于 Route 1 本机运行态，不进入中央 `cview` Manifest，也不改变 Artifact base/view 身份。

执行顺序固定为：

```text
公共治理前置：endpoint registration
  -> team-access private-governance Project ensure/refresh
  -> exact governed scope snapshot sync
ContextEvent
  -> ContextEventDispatcher 只调用显式订阅该事件的 Route
  -> ProjectContextAssetExtractionEngine.route_action_for 适配内部 route action
  -> PolicyGate 校验 workspace_index_enabled 和 workspace / identity
  -> WorkspaceSourceCollector 收集固定 Route 1 候选路径
  -> MaterialBuilder 读取授权文本并生成 hash / 摘要输入
  -> Detector 输出 asset / uncertain / workspace_material_risk / identity signals
  -> RouteRule 生成 Route 1 view、route hint 或 review hint；只有 exact project scope 存在时才生成 ArtifactRegistryCommand
  -> Ability 只产出 Effect
  -> EffectApplier 原子解析 lart/binding/version/claim；缺 project scope 时写 local-workspace aview 与 project_scope_required，不产出 Command
  -> exact project scope 存在时，在同一 SQLite 事务把 local-workspace aview 替换为 project aview，并产出固定 ArtifactRegistryCommand
  -> 显式刷新 / 加载聚合本轮所有 coalesced pass 的精确 command ID，按 command_sequence 定向提交并轮询 status / terminal receipt / 对应 grant
  -> 同一 3 秒 absolute budget 约束同步锁、target / grant loop 与中央 HTTP；不扫描或等待无关 command
  -> 全部 command completed 且相关待处理 grant directive（如存在）成功应用才闭合；失败终态、missing、畸形 directive、grant retryable、同步错误或 deadline 均返回 partial/team_degraded/retry_required
  -> 后台 service_reconcile 继续通过完整 governance sync 消费 binding change feed；显式屏障不伪装成全量同步
```

### 11.2 中央服契约

Route 1 不需要一套独立中央目录。它复用中央服通用结构：

```text
artifact-registry/artifact-registry.db
  cart base / source bindings
  cview / grants / installation proofs
  commands / receipts / commit journal / change feed
  sparse search documents + independent permission partitions / postings
  Central Steward jobs / exact-revision projections / actions
```

这里的“复用”指复用中央控制面和 Broker 搜索入口，不是把 Artifact 再双写进 Generic Plane 文件目录。Artifact、Generic Resource、Generated Asset 各有自己的权威存储和索引，HTTP 聚合层只在权限过滤后合并结果。

公共 Artifact Registry 在中央控制面维护 cart base、endpoint source bindings、cview、identity conflicts 和 by-artifact-key 索引，不建立 Route 1 专用中央仓库。中央 identity/update 动作由工程 closed enum 决定：

```text
create | bind | touch | update | mirror | move | conflict
unregister_binding | revoke_canonical
```

same cart + same full hash 是 touch / mirror；same artifact + base record revision/hash 匹配 + new hash 是 update；stale base、locator collision 或不同 owner 不兼容版本进入 conflict，不能交给 LLM 静默覆盖。项目 cart identity 不含 owner，owner-private identity 必含 owner；portable scope 不确定时不自动跨设备归并。

Artifact Registry 的 `aview/cview` 与 Central Steward 的 `project_view/user_view/capability_view` 是两层不同概念：前者是强制选择的 Route/Scope 语义与授权边界，后者只是对已经授权 cview 的目录投影。Steward 分流不能改变 cart 身份、合并 sibling cview 或扩大 ACL。

Central Steward LLM 需要治理，但只治理已授权 cview Manifest / route hint：

| 治理项 | LLM 可以做 | 工程必须做 |
|---|---|---|
| 视图分流 | 判断更像 `projects`、`users` 还是 `capabilities`。 | 校验 workspace / repo fingerprint，无法确认项目时降回 users。 |
| 摘要与标签 | 归一 summary、tags、intents、examples。 | 截断、schema 校验、敏感字段过滤。 |
| 风险与重复 | 提出 risk_flags、duplicate_hint、maintenance_actions。 | 不自动合并、不自动改权限、不自动 official。 |
| 推荐理由 | 生成 recommend_reason、applicability、anti_applicability。 | 只对权限过滤后的 compact candidate 生效。 |

中央服结构化字段必须能支持快速搜索：

```text
canonical_resource_id / canonical_view_id
route_scope / governed_scope_ref / view_revision
resource_type（来自选定 cview）
project_context_role
owner_user_id
workspace_id / project_id
repo_fingerprint
safe binding display
summary
tags / intents / examples
project_binding_evidence
quality.confidence / review_state / last_verified_at
steward_projection_route
risk_flags
```

搜索定位必须至少支持：

| 搜索问题 | 索引路径 |
|---|---|
| 当前项目有哪些 Agent 规则 / skill / workflow？ | `by_project + by_type + project_context_role` |
| 某个用户贡献过哪些项目上下文能力？ | `by_user + by_type` |
| 有没有可复用的调试 / 部署 / demo 工作流？ | `by_intent + by_tag + lexical` |
| 某个资源是否过期或有风险？ | `quality + risk_flags + timeline` |

原则判断：

```text
结构化存储：满足，Route 1 不写自由文本大仓库。
快速搜索定位：满足，通过 compact search docs 和倒排索引定位。
中央服不保存源正文：满足，只保存 cview Manifest、摘要和索引。
LLM 不越权：满足，Central Steward 只处理已提交的轻量字段。
```

## 12. 示例

项目：

```text
a1/
  AGENTS.md
  .cursor/rules/backend.mdc
  .cursor/skills/deploy-checklist/SKILL.md
  docs/release-note.md
  docs/feature-opinion.md
```

Route 1 结果：

| 文件 | Route 1 判定 |
|---|---|
| `AGENTS.md` | `project_rule`，本机 Route 1 aview + 中央 cview metadata。 |
| `.cursor/rules/backend.mdc` | `project_rule`，本机 Route 1 aview + 中央 cview metadata。 |
| `.cursor/skills/deploy-checklist/SKILL.md` | `project_skill` 或 `project_tooling`，本机 Route 1 aview + 中央 cview metadata。 |
| `docs/release-note.md` | 默认不是 Route 1；如果用于 public project 进度恢复，可由 `public_project_work_progress` 显式处理。 |
| `docs/feature-opinion.md` | 默认不是 Route 1；如果包含设计推理，可由产品 / 技术设计理念 Route 显式处理。 |

## 13. LLM 边界

Route 1 可以使用确定性规则兜底，但不能把路径规则当作最终分类。插件侧 LLM 已允许作为本机预处理增强，用来减少中央服逐文件理解成本。

插件侧 LLM 只能辅助：

```text
本机材料摘要。
项目绑定证据提取。
project_context_role 建议。
tags / intents / examples 草稿。
uncertain / risk 理由草稿。
```

本机预处理策略：

```text
如果材料已有 description，直接复用，不调用 LLM。
如果没有 description 且插件侧 LLM 可用，生成 summary / tags / intents / examples / project_context_role / evidence。
稳定读取拿到 full digest 后、调用 LLM 前先查 exact extraction cache；内容或 extraction contract 未变化时直接复用完整 hints。
如果插件侧 LLM 不可用或失败，降级到确定性摘要，不阻塞本机索引；失败持久化 attempt_count / error / retry_at 并指数退避，本批首个 provider 故障立即熔断后续文件。显式 refresh 每次最多受控探测一次 provider，不会让 300 个候选逐个超时。
中央服收到的是预处理后的 cview Manifest；Central Steward LLM 负责治理级校正、目录投影分流、去重、风险和维护任务。
```

LLM 执行边界分为可开关额度与始终生效的稳定性边界：

```text
统一开关：默认 llm_budget.enabled=false，不限制累计调用/token，但仍登记完整账本。
Route 1 内层：累计最多 20 秒始终生效；启用限额时每个 pass 默认最多 8 次插件 LLM 调用。
共享外层：启用限额时所有本机 Route 共用 endpoint 每日 128 次、workspace 每日 48 次。
显式刷新预留：启用限额时 endpoint 16 次、workspace 8 次；后台任务不能消耗这部分预留。
事件时间：后台维护事件总 LLM 时间默认最多 300 秒，并按 workspace 持久化公平轮转；显式刷新总预算默认 900 秒。
workspace_enabled / workspace_opened：只做确定性扫描与缓存命中，不运行 LLM。
```

`ctx config llm-budget unlimited` 与 `ctx config llm-budget limit [额度参数]` 实时切换。启用限额时，内层额度不能绕过共享日账本；无论是否限额，单个 workspace 或 Route 都不能因为持续 dirty 而独占后台事件总时限。达到已启用额度或时间边界时保留 durable pending/cursor，等待下一次合法机会继续。

插件侧 LLM 不能：

```text
决定是否生成或提交 Artifact Registry Command。
修改 discover / read 权限。
创建 public project 或 official resource。
读取未授权路径、同事机器内容或聊天全量。
直接写本机或中央服状态。
替代 Central Steward LLM。
```

Central Steward LLM 只在中央服处理已经提交且授权通过的 cview Manifest / route hint / view slice。它负责：

```text
归一 summary、tags、intents。
分流 projects / users / capabilities。
识别重复、风险、冲突和维护任务。
生成推荐理由和适用边界。
```

## 14. 验收点

| 验收点 | 状态口径 |
|---|---|
| Route 1 按治理对象命名 | Route 只治理项目上下文资产，触发时机不改变其产品边界。 |
| `workspace_enabled` 只是触发事件之一 | 事件契约与订阅只引用 07 权威矩阵。 |
| 非空 workspace 接管 | 启用前已经存在的候选资产会被 baseline discovery 发现，不能只等待后续文件事件。 |
| reset 后低心智恢复 | 保留的 enabled Workspace 再次 setup 时，baseline 缺失或中央可用但 binding 仍 unbound 必须自动重扫并 sync；完成后后续 setup 才允许跳过。 |
| 完整 inventory 与批次分离 | 每次完整枚举固定候选，单次仅治理 cursor 后最多 300 项；后续机会继续分页并循环，最终覆盖全部候选。 |
| inventory 失败保守处理 | root/stat/walk/README 异常使本轮 incomplete；不判 missing、不发 unregister、不提交 cursor。单文件 stat 不确定只记 uncertain。 |
| 接管期间不丢变化 | 扫描期间发生的文件变化最终由后续完整 inventory 与 full digest 对账处理；失败不能把来源误标为已完成。 |
| 不扫描所有 md | SourceCollector 必须只收候选，Detector 决定角色。 |
| 不上传正文 | 中央服 cart/cview 只保存 view Manifest、summary、安全 logical path、full hash 和 ACL-filtered source bindings；绝对 locator / 项目正文不上中央。 |
| 高置信项目上下文资产中央写入 | 只走 `SubmitProjectContextArtifactCommandAbility` + `ArtifactRegistryCommand` + terminal receipt；queued / leased 不能标为 canonical bound。 |
| project scope 是 Route 1 中央发布前置条件 | 正常入口先自动 ensure 默认团队可访问、治理状态为 private 的 Project 并同步 exact governed scope；缺 scope 时保留 `lart` 并建立显式 local-workspace `aview`，状态为 `project_scope_required`，但绝不建 `cview` 或 Command。workspace 字符串不能冒充 governed scope。 |
| 无中央时仍可本地使用 | local view authority 固定为 `local_workspace_artifact_view.v1`，ref 固定为 `local-workspace-view_*`；候选分别返回 authority 与 `local_workspace_view_ref`，`artifact_scope_ref` 必须为空。裸 `lart` 仍不可发现/读取。 |
| local view 原子收敛 | 精确 Project scope 到达时，同一 SQLite 事务删除 local-workspace view 并建立 governed project view；缺源时本地 view 只在本机事务中闭合，不生成 unregister。 |
| 不确定候选不上中央 | 必须进入 pending/review hint，不生成 Artifact Command。 |
| public project 和 official resource 仍需负责人确认 | 不能由 Route 1 自动完成。 |
| 事件 payload 不保存用户原文 | 各派发源只保留长度桶、字段名和安全标量；event runtime 不保存 prompt、响应或编辑正文。 |
| 事件节流单一事实源 | 事件的阈值、去重 scope 和生产器全部由 07 验收；Route 1 文档和代码不维护私有数值。 |
| 本地缓存不保存正文 | source fingerprint、route hint、review hint、negative cache 和中央搜索结果缓存都只存安全字段。 |
| 团队搜索事实源唯一 | 使用端召回走 Team Broker `/resources/search`，不再依赖 visible catalog 或本地全量 manifest 遍历。 |
| 低打扰补偿 | Route 1 不监听每次用户输入或文档编辑；复制或新增候选由窗口长时静默、workspace opened、service reconcile 或显式刷新发现。 |
| 跨 Route 共用 base、隔离 views | Route 1、Design、User 无论先后或并发观察同一 source，最终复用一个 lart/cart base 与 source binding；每个 `(route_scope, scope_ref)` 拥有独立 aview/cview，语义与 ACL 不串线。 |
| identity 不随分类变化 | project role、primary type、visibility、space、内容版本变化均不改变 local / canonical identity。 |
| full digest | 前 32768 bytes 相同、尾部不同的大文件不能被判为 same version / mirror；hash 期间文件变化会重试。 |
| rename / copy | 唯一稳定 file-id 且旧 locator 消失、或严格复核的 case-only rename 保持 lart/binding 并升 revision；旧 locator 仍存在的 copy/hardlink 一律新建 lart；同 digest 但 file identity / 稳定读取元数据变化也升 revision。 |
| 多端读取 | 调用方先选择 exact cview/revision；grant 再解析到获授权 source binding 的 exact aview/revision。Broker 只在 view ACL、grant scope、版本和 digest 全部匹配的在线 binding 中 failover；多 view cart 未指定 selector 时 fail-closed。 |
| exact backing 生命周期 | 最后一个符合当前 revision/digest/view/ack 的 source binding 消失后，cview 立即退出搜索且正文读取 fail-closed；另一个 exact acknowledged mirror 仍在时保持可用。历史 cart/cview/receipt 保留不等于仍获授权。 |
| rename 中央收敛 | 首次 publish 未 receipt 时，move / republish 复用最早 durable publish 的 canonical key；已有 completed receipt 时使用 accepted key。顺序固定 publish → move → republish，不按新路径创建第二 cart；中央 move 可复活 unregistered binding，republish 刷新失效的 exact cview/grant/search。 |
| move 后恢复 | move 后旧 exact binding、grant 与 search 立即失效；只有 republish + 新 installation ack 完成后才恢复搜索/读取。 |
| 同机原生文件能力 | 资源 owner endpoint 与当前 Identity 的 `local_device_id` 相同，且 locator 能通过源 Workspace 登记或 `allowed_personal_asset_roots`、扩展名和屏蔽规则校验时，始终返回本机文件引用：当前工作区可带相对路径，其它已登记工作区带绝对路径。Codex / Cursor 等 Agent 使用原生搜索、读取、编辑；沙箱拒绝时增加 Agent 目录权限，不能为了绕过沙箱改走 owner-side read-through。 |
| aview/cview 同源融合 | 同一 endpoint 的 exact aview 与中央 cview 指向同一 canonical binding 时，推荐只保留本机 aview；吸收中央 summary、风险、推荐理由、canonical governance 与排名，但不暴露第二条中央读取 fallback。即使当前 Agent 打开的是另一个 workspace，也返回绝对路径并使用原生文件能力；沙箱拒绝时请求目录访问。 |
| Pack 去重与加载状态 | 同一 physical Artifact 的 aview/cview 同时输入时只处理一次。同一 endpoint 的本机业务文件不由 Pack 代读，返回 `local_file_references`、`load_status=local_read_required`；跨工作区引用必须包含授权校验后的 `local_absolute_path`。只有其它电脑的远端 exact cview 才通过 owner-side read-through，成功时返回 `remote_content_loaded=true / load_status=loaded_remote`；stale、撤权或无 backing 明确进入 skipped。 |
| Artifact command 状态与终态 | queued / leased / retryable / review_required 只有 status；闭合 terminal receipt 后才可能绑定 cart/cview。中央 receipt 使用 `terminal_status`，拒绝 status alias 和缺失的 completed `binding_action`；command id + 同 payload hash 幂等，不同 payload hash 冲突。 |
| Artifact receipt 同步 | 中央 immutable `receipt_json` 与本机 projection status/reason 分存。rev1 receipt 被当前 rev2 超越时仍 terminal 落盘并将 command 闭合，但本机记 `skipped_superseded` 且不覆盖 rev2；后续 unregister 仍按 command sequence 收敛。receipt 与 binding change feed 分页持久化，不能靠进程内返回值。 |
| 快速队列不受 LLM 阻塞 | Broker Fast Worker 默认每 1 秒、每批 100 提交 Command / terminal receipt / 初始搜索文档并入队 Steward，绝不调用 LLM；Sidecar 默认每 2 秒只同步 Artifact command、receipt、grant、feed、binding，不运行 Route 或 LLM。因此 Artifact 的确定性可用状态不等待 Central Steward。 |
| Artifact command 崩溃恢复 | 在本机 transaction 后未发送、中央 commit 后未返回、receipt 应用后未清 outbox、lease 过期等点注入故障；只重放同一 command，最终无重复 binding / version、无错误 base、无永久 running。 |
| missing / unregister 原子恢复 | 只有完整 inventory 能触发。已进入中央链的资产原子提交 missing 与 unregister outbox；纯 local-workspace view 则原子标记 missing 并删除本地 view，不生成 Command。事务前失败零变化，事务后派生投影可重放且不重复 command。 |
| read-through fail-closed | 发现与发布后 grant 表仍为空；只有三个本机开关仍开启，短时 capability 的签名、TTL、nonce、AuthenticatedPrincipal、operation、cart/cview/aview revision、source binding、view scope、grant scope、ACL version 与 digest 全部匹配时，Owner 才读取。读取前后完整文件 digest 任一不一致都丢弃正文并 deny。 |
| principal 不可伪造 | submit / observe / unregister / grant 的 owner 与 endpoint 只取 AuthenticatedPrincipal；body 自报、全局 token 或 stale scope ACL 均 fail-closed。 |
| 单一 writer | 所有 Route 只调用 Registry；base、view、command、receipt 和 grant 均没有第二套 writer。 |
| 共享 LLM 执行边界 | 默认不限累计调用/token；20 秒 Route pass、后台 300 秒事件时限和公平 cursor 始终生效。启用限额后再叠加 Route 1 每 pass 8 次、共享 128/48 日上限与显式 16/8 预留；workspace_enabled/opened 不运行 LLM。 |
| workspace 事件无 Route 参数 | `workspace_enabled` payload 不含 Route 开关；Route 1 是否执行只读 `LocalPolicies.workspace_index_enabled`。 |
