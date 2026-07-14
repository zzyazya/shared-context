# Route 1：项目上下文资产治理

> 事件契约说明：事件名、Native Hook 映射、payload、节流、实现状态和跨 Route 订阅统一以 `../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` 为准；本文件中的事件内容只说明 Route 1 收到事件后的业务行为。

> 所属框架：`确定性上下文加载MVP技术方案.md` 第 13 章
>
> 当前状态：已落地；本文按 2026-07-10 当前代码实现校准，`workspace_enabled` 只是直接事件之一
>
> 当前实现位置：`shared-context/src/shared_context/plugin/events.py`、`plugin/hook_adapter.py`、`plugin/extraction/`、`plugin/sidecar.py`

## 1. 路由目标

Route 1 不按 `workspace_enabled` 这类触发事件定义，而按产品目的定义：

```text
发现、索引、治理当前项目中会影响 Agent / 开发者理解、执行和协作方式的上下文资产。
```

它要回答的问题是：

```text
当前项目有哪些项目规则、项目 skill、项目 workflow、Agent 资产或项目定制工具。
这些资产如何服务当前项目、当前用户或跨项目能力沉淀。
哪些资产可以自动提交 manifest-only 到中央服。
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
| 项目相关观点 / 经验 | 默认否 | 成员对功能的看法、踩坑、review 结论如果体现设计推理，走产品 / 技术设计理念 Route；如果体现状态推进，走进度统计 Route。 |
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

当前 route hint 映射是：`project_rule / project_tooling / project_identity_hint -> project_view`；`project_skill / project_workflow / project_agent_asset / project_specific_adaptation -> capability_view`；其它角色进入 `user_view`。所有已确认资产都会额外写一条 `user_view` hint，用于保留 owner 贡献视角。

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

| source event | 事件事实 | 当前门槛 | Route 1 当前行为 |
|---|---|---|---|
| `explicit_refresh` | 用户或 Agent 明确请求刷新上下文。 | 默认不节流 | 重新收集 Route 1 候选并执行完整管线。 |
| `service_reconcile` | 本机服务启动、恢复或收到补偿请求。 | 3600 秒 / workspace | 对已启用 workspace 做低频补偿。 |
| `agent_window_long_silence_observed` | 某个 Agent 窗口已持续长时静默。 | 首次 600 秒；持续静默最多 3600 秒重复一次 / window | 作为低干扰补偿机会；Route 1 只监听通用事实，不参与窗口静默判断。 |
| `agent_user_input_observed` | 当前 workspace 出现一次新的用户交互。 | 1800 秒 / workspace / event | 作为补偿机会；事件不保存用户输入原文。 |
| `agent_document_candidate_changed` | 外部组件观察到一个 `.md` / `.mdc` 文档候选发生变化。 | 300 秒 / workspace / event | 当前仍重新收集整个 Route 1 候选集，并未只刷新该文件。 |
| `workspace_opened` | 一个已启用 workspace 被打开。 | 1800 秒 / workspace / event | 作为低频补偿，不替代 workspace setup。 |

`refresh_project_context_assets` 是 Route 1 内部 action，不是当前 `ContextEventDispatcher` 直接接受的外部 source event。派发源应先形成事实事件，Route 1 再决定是否映射到该 action。

当前通用事件目录还包含 `agent_session_started`、`agent_file_edit_observed`、`agent_turn_completed`、tool / shell / MCP / file-read 等事件。它们是否已经能被某个适配器派发，与 Route 1 是否应该订阅是两个独立问题；不能根据派发能力反推 Route 订阅。

### 5.4 非空 workspace 的接管语义

Route 1 监听 `workspace_enabled` 的主要原因，就是 workspace 在启用前可能已经存在完整的规则、skill、workflow 和 Agent 资产。它的首次执行是 baseline discovery，不是“等待启用后的第一条文件变化”。

Route 1 的历史来源仍然是 workspace 内的项目上下文资产文件，不因为接管而读取聊天历史。聊天历史属于用户蒸馏、设计演进或进度等其它治理对象。

当前实现已经做到：

```text
workspace_enabled 时遍历固定候选路径，发现启用前已有文件。
按 source hash / mtime / size 写 source fingerprint，重复刷新可幂等收敛。
后续 document changed、workspace opened 和 service reconcile 可以重新发现变化。
```

当前实现还没有完整做到：

```text
扫描开始前固定 source inventory revision 和 adoption boundary。
区分 baseline backfill、扫描期间 catch-up 和稳态 incremental。
用专门的可恢复任务记录部分扫描、失败来源和 coverage。
```

目标处理顺序是：

```text
workspace_enabled
  -> 记录 adoption_id / boundary 和候选来源快照
  -> 后台扫描启用前已经存在的候选资产
  -> 文件事件继续更新 live_high_watermark
  -> baseline 完成后追平边界之后的 hash 变化
  -> 进入按文件增量刷新，并由 service_reconcile 低频对账
```

在正式 catch-up 队列落地前，当前依靠全量候选重扫和后续 reconcile 最终收敛；文档和测试不能把这一降级描述成已经具备严格快照语义。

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

当前 `WorkspaceSourceCollector` 会在 workspace 内遍历目录，但只接收固定资产模式，最多 300 个候选：

```text
AGENTS.md / CLAUDE.md
.cursor/rules / .cursor/skills / .cursor/workflows
.codex/skills / .codex/workflows
.agents
.claude/commands / .claude/agents
.github/copilot-instructions.md
```

根 README 会被额外收集为 `project_identity_material`；普通 `docs/` 不会因为是 Markdown 就进入 Route 1。当前所有已接受事件共用同一个 collector，`agent_document_candidate_changed.relative_path` 暂未用于单文件增量收集。

材料读取边界：

```text
只读取当前已启用 workspace 边界内的 Route 1 候选文本资产。
按 LocalPolicies.allowed_text_extensions 过滤，默认单文件最多读取 32768 bytes。
剪枝 node_modules、.git、.svn、.shared-context、构建目录、虚拟环境和未允许的隐藏目录。
再由 PolicyGate.blocked_patterns 阻断 .env、*.local.* 等路径。
不读取普通 docs 全量目录作为 Route 1 输入。
不保存源文件正文到中央服。
```

## 7. Detector

Detector 只识别信号，不直接建 manifest、不直接发布、不写中央服。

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
    "content_hash": "sha256:...",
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
| `project_context_asset_to_local_manifest` | 任意 `project_context_asset_found` | 写本机 manifest、owner allowlist、source fingerprint 和审计事件。 |
| `project_context_to_user_view_hint` | 任意 `project_context_asset_found` | 总是额外写 `user_view` hint，保留 owner 贡献视角。 |
| `project_context_asset_to_central_manifest` | confidence >= 0.75、role 可发布且本机四个团队开关均允许 | 生成 `QueueCentralManifestPublish`，随后由 Sidecar 尝试 manifest-only 发布。 |
| `project_context_to_project_view_hint` | role 映射为 `project_view` | 额外写 project hint。 |
| `project_context_to_capability_hint` | role 映射为 `capability_view` | 额外写 capability hint。 |
| `project_identity_to_match_hint` | 项目身份材料 | `write_workspace_match_hint` |
| `uncertain_context_to_review_queue` | `project_context_uncertain` | 只写 pending review hint，不建 manifest、不发布。 |
| `risk_to_negative_cache` | 风险或不可读材料 | `write_negative_cache` |

发布计划必须通过权限策略：

```text
upload_enabled = true
share_enabled = true
team_broker_enabled = true
owner_read_through_enabled = true
signal.confidence >= 0.75
project_context_role 不是空值、project_identity_hint 或 uncertain_project_context
```

资源 owner 和路径边界在 SourceRef / MaterialBuilder 阶段已绑定当前 identity 和当前 workspace；`blocked_patterns` 在材料读取前由 PolicyGate 校验。

## 9. Ability 与 Effect

| Ability | 输出 Effect |
|---|---|
| `UpsertLocalResourceManifestAbility` | `UpsertLocalResourceManifest`、`AllowOwnerReadThrough`、`UpdateDetectorRuntime`、`UpdateAbilityRuntime`、`AppendEventLog`、`UpsertSourceFingerprintCache`。 |
| `PublishProjectContextManifestAbility` | `QueueCentralManifestPublish`、`UpdateAbilityRuntime`；effect 不含正文。 |
| `WriteRouteHintAbility` | `AppendRouteHint`、`UpdatePolicyRuntime`、`UpdateAbilityRuntime`；写 user / project / capability hint。 |
| `WriteWorkspaceMatchHintAbility` | `WriteWorkspaceMatchHint` 和 runtime / source fingerprint 更新。 |
| `WriteProjectContextReviewHintAbility` | `AppendReviewHint(status=pending_review)` 和 runtime 更新。 |
| `WriteNegativeCacheAbility` | `WriteNegativeCache`。 |

本机落盘：

| 路径 | 内容 |
|---|---|
| `resources.local.json` | 本机项目上下文资产 manifest。 |
| `owner-allowlist.json` | 允许按 `resource_id` owner-side read-through 的资源。 |
| `cache/hashes/source_fingerprints.json` | hash、mtime、size、access_status、操作边界。 |
| `cache/indexes/workspace-match-hints.json` | workspace / repo identity hint。 |
| `cache/negative_cache.json` | 不可读或疑似敏感材料的安全 evidence，不包含正文。 |
| `queue/route-hints/project_context_assets.jsonl` | user / project / capability route hint，不包含正文。 |
| `queue/review-hints/project_context_assets.jsonl` | uncertain candidate review hint，不包含正文。 |
| `queue/central-publish/project_context_assets.jsonl` | manifest-only 发布计划和去重记录，不包含正文。 |
| `runtime/detectors.json` / `runtime/policies.json` / `runtime/abilities.json` | 路由运行态。 |
| `runtime/context_events.json` | Hook 归一事件的 workspace/event 节流与执行摘要，不保存原文。 |
| `runtime/context_triggers.json` | explicit refresh / service reconcile 的节流与执行摘要。 |
| `runtime/hook-adapter-events.jsonl` | Hook adapter 诊断，只记录 payload keys、长度和执行摘要。 |
| `logs/extraction-events.jsonl` | 抽取审计事件。 |

中央服落盘：

| 路径 | 内容 |
|---|---|
| `team-broker/resources/{resource_id}.json` | manifest-only，不保存源文件正文。 |
| `team-broker/users/{user_id}.json` 或用户索引 | owner 贡献和用户视图。 |
| `team-broker/projects/{project_id}.json` | Central Steward 可创建 / 更新 private project view。 |
| `team-broker/capabilities/` | Central Steward 判断为团队能力后写入。 |
| `team-broker/indexes/search/by_project` | 项目维度资源切片。 |
| `team-broker/indexes/search/by_user` | 用户维度资源切片。 |
| `team-broker/indexes/search/by_tag` / `by_intent` / `by_type` / `lexical` | 中央搜索索引。 |
| `team-broker/timeline/steward_actions` | LLM 分流、风险、重复、维护建议。 |
| `team-broker/timeline/maintenance_jobs` | pending review / retry / official candidate 等维护任务。 |

## 10. 中央服关系

Route 1 的中央服目标是“提交可治理目录”，不是上传内容仓库。

| 场景 | 行为 |
|---|---|
| 高置信项目上下文资产 | 自动提交 manifest-only 到 Team Broker。 |
| 当前用户关闭团队共享 | 只留本机，不提交中央服，并写明 skipped reason。 |
| 不确定项目上下文 | 可留本机和 review hint，不自动成为团队资源。 |
| 项目 identity hint | 当前只写本机 `workspace-match-hints.json`；已发布资产的 manifest 会携带 workspace / repo fingerprint 元数据，但 identity hint 本身不单独发布。 |
| Central Steward 判定 `projects` | 可创建 / 更新 private project view，写 `indexes/by_project`。 |
| Central Steward 判定 `capabilities` | 写团队能力视图或维护候选。 |
| Central Steward 判定风险高 | 降权、阻断非摘要读取、进入维护任务。 |
| 项目负责人确认 | 才能提升 public project 或 official resource。 |

自动发布的当前实现还包含两层保护：Broker health 非 `ok` 时快速失败并保留本机结果；同一资源 hash 已成功自动发布时跳过重复发布。Central Steward 默认在中央服维护队列中异步治理，不阻塞本机 Route 1。

中央服 Manifest 必须脱敏：

```text
source.locator 不对非 owner 暴露。
中央服可以保存 relative_path、path_display、repo_fingerprint、hash、owner_endpoint_id。
读取正文必须通过 resource_id -> Broker -> owner Sidecar。
```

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
| `agent_window_long_silence_observed` | `refresh_project_context_assets` | `workspace_id`、`agent_name`、`window_id_hash`、`silence_seconds`、`threshold_seconds`、`silence_period_id_hash`、`repeat_index`、`active_operation_count=0`、`raw_text_included=false`。 |
| `agent_user_input_observed` | `refresh_project_context_assets` | `workspace_id`、`agent_name`、`input_length_bucket`、`attachment_count`、`raw_text_included=false`。 |
| `agent_document_candidate_changed` | `refresh_project_context_assets` | `workspace_id`、`relative_path`、`file_suffix`、`candidate_kind`、`raw_text_included=false`。 |
| `workspace_opened` | `refresh_project_context_assets` | `workspace_id`、`agent_name`、`workspace_root_count`、`raw_text_included=false`。 |

注意：`agent_document_candidate_changed` 当前也映射为 `refresh_project_context_assets`，尚未实现文档旧版所写的 `refresh_changed_context_candidates` 单文件增量 action。

派发源契约：

```text
MCP / CLI / HTTP 可以派发显式请求事件。
服务生命周期任务可以派发 reconcile 等机会事件。
独立窗口活动追踪器可以派发窗口长时静默事件。
Agent / IDE adapter 可以把原生 Hook 或其它回调归一化成 ContextEvent。
测试、迁移或未来消息总线也可以派发同名事件。
```

Route 1 不读取派发源的原始输入，只消费归一化后的安全 payload。派发源必须负责剥离 raw prompt、响应正文、编辑正文和不必要的设备标识；Route 1 仍要经过 PolicyGate 做最终边界判断。

治理端数据最小集：

```text
workspace_id / workspace_path
repo_fingerprint
actor_user_id / owner_user_id
source_relative_path / source_display
source_hash / mtime / size_bucket
candidate_kind / material_type
project_context_role
project_binding_evidence
access_status / risk_flags
route_intent
raw_text_included=false
```

接管状态目标最小集：

```text
adoption_id / adoption_boundary_at
source_inventory_revision
baseline_status / baseline_completed_at
live_high_watermark
catch_up_status
coverage: discovered / processed / unavailable / failed
```

这些字段属于通用 Route runtime，不进入中央 Manifest，也不改变 Route 1 的资产内容模型。

执行顺序固定为：

```text
ContextEvent
  -> ContextEventDispatcher 只调用显式订阅该事件的 Route
  -> ProjectContextAssetExtractionEngine.route_action_for 适配内部 route action
  -> PolicyGate 校验 workspace_index_enabled 和 workspace / identity
  -> WorkspaceSourceCollector 收集固定 Route 1 候选路径
  -> MaterialBuilder 读取授权文本并生成 hash / 摘要输入
  -> Detector 输出 asset / uncertain / workspace_material_risk / identity signals
  -> RouteRule 生成 local manifest、central manifest、route hint 或 review hint
  -> Ability 只产出 Effect
  -> EffectApplier 写本机状态并产出待发布 resource_id
  -> LocalSidecar 尝试 manifest-only HTTP 发布到 Team Broker
```

### 11.2 中央服契约

Route 1 不需要一套独立中央目录。它复用中央服通用结构：

```text
resources/{resource_id}.json
projects/{project_id}.json
users/{user_id}.json
capabilities/{capability_id}.json
indexes/search/docs/*.jsonl
indexes/search/by_project/*
indexes/search/by_user/*
indexes/search/by_type/*
indexes/search/by_tag/*
indexes/search/by_intent/*
indexes/search/lexical/*
timeline/steward_actions/*
timeline/maintenance_jobs/*
```

Central Steward LLM 需要治理，但只治理 manifest / route hint：

| 治理项 | LLM 可以做 | 工程必须做 |
|---|---|---|
| 视图分流 | 判断更像 `projects`、`users` 还是 `capabilities`。 | 校验 workspace / repo fingerprint，无法确认项目时降回 users。 |
| 摘要与标签 | 归一 summary、tags、intents、examples。 | 截断、schema 校验、敏感字段过滤。 |
| 风险与重复 | 提出 risk_flags、duplicate_hint、maintenance_actions。 | 不自动合并、不自动改权限、不自动 official。 |
| 推荐理由 | 生成 recommend_reason、applicability、anti_applicability。 | 只对权限过滤后的 compact candidate 生效。 |

中央服结构化字段必须能支持快速搜索：

```text
resource_id
resource_type
project_context_role
owner_user_id
workspace_id / project_id
repo_fingerprint
relative_path
summary
tags / intents / examples
project_binding_evidence
quality.confidence / review_state / last_verified_at
central_view_route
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
中央服不保存源正文：满足，只保存 manifest、摘要和索引。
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
| `AGENTS.md` | `project_rule`，本机 manifest + 中央服 manifest-only。 |
| `.cursor/rules/backend.mdc` | `project_rule`，本机 manifest + 中央服 manifest-only。 |
| `.cursor/skills/deploy-checklist/SKILL.md` | `project_skill` 或 `project_tooling`，本机 manifest + 中央服 manifest-only。 |
| `docs/release-note.md` | 默认不是 Route 1；如果用于进度恢复，可由进度统计 Route 显式处理。 |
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
如果插件侧 LLM 不可用或失败，降级到确定性摘要，不阻塞本机索引。
中央服收到的是预处理后的 manifest；Central Steward LLM 负责治理级校正、视图分流、去重、风险和维护任务。
```

插件侧 LLM 不能：

```text
决定是否发布到中央服。
修改 discover / read 权限。
创建 public project 或 official resource。
读取未授权路径、同事机器内容或聊天全量。
直接写本机或中央服状态。
替代 Central Steward LLM。
```

Central Steward LLM 只在中央服处理已经提交的 manifest / route hint / view slice。它负责：

```text
归一 summary、tags、intents。
分流 projects / users / capabilities。
识别重复、风险、冲突和维护任务。
生成推荐理由和适用边界。
```

## 14. 验收点

| 验收点 | 状态口径 |
|---|---|
| Route 1 不再按触发时机命名 | 已落地，代码以本文为准，旧触发型语义不保留兼容。 |
| `workspace_enabled` 只是触发事件之一 | 实现和文档引用不得再指向旧路由文件。 |
| 非空 workspace 接管 | 启用前已经存在的候选资产会被 baseline discovery 发现，不能只等待后续文件事件。 |
| 接管期间不丢变化 | baseline 扫描期间发生的文件变化最终由 catch-up 或 reconcile 处理；失败不能把来源误标为已完成。 |
| 不扫描所有 md | SourceCollector 必须只收候选，Detector 决定角色。 |
| 不上传正文 | 中央服只保存 manifest-only、summary、hash、relative path、owner endpoint。 |
| 高置信项目上下文资产自动提交中央服 | 已通过 `PublishProjectContextManifestAbility` + `QueueCentralManifestPublish` + Sidecar manifest-only publish 实现。 |
| 不确定候选不自动发布为团队资源 | 必须进入 pending/review hint。 |
| public project 和 official resource 仍需负责人确认 | 不能由 Route 1 自动完成。 |
| 事件 payload 不保存用户原文 | 各派发源只保留长度桶、字段名和安全标量；event runtime 不保存 prompt、响应或编辑正文。 |
| 事件按 workspace + event 节流 | 用户输入 1800 秒、候选文档变化 300 秒、workspace open 1800 秒。 |
| 本地缓存不保存正文 | source fingerprint、route hint、review hint、negative cache 和中央搜索结果缓存都只存安全字段。 |
| 团队搜索事实源唯一 | 使用端召回走 Team Broker `/resources/search`，不再依赖 visible catalog 或本地全量 manifest 遍历。 |
| 变化事件仍是候选集刷新 | `agent_document_candidate_changed` 当前尚未做到按 relative_path 单文件增量。 |
