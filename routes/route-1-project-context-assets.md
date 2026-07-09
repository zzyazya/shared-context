# Route 1：项目上下文资产治理

> 所属框架：`确定性上下文加载MVP技术方案.md` 第 13 章  
> 当前状态：已按本文落地；`workspace_enabled` 只是触发事件之一，旧触发型语义不保留兼容  
> 目标实现目录：`shared-context/src/shared_context/plugin/extraction/`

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
| 项目引用的个人能力 | 部分是 | Route 1 记录“项目引用或适配了某能力”，个人能力本体归 personal capability route。 |
| 项目相关观点 / 经验 | 默认否 | 成员对功能的看法、踩坑、review 结论应走 teammate supplement 或 artifact route，除非被明确整理为项目规则/上下文资产。 |
| 普通业务文档 | 否 | 方案、PRD、需求、报告、设计文档默认归 artifact route。 |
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

## 5. 触发事件

Route 由产品目的定义，事件只是触发入口。

| 事件 | 是否触发 Route 1 | 说明 |
|---|---:|---|
| `workspace_enabled` | 是 | 首次启用后扫描当前项目上下文资产。 |
| `index_workspace` | 是 | 用户或 Agent 显式刷新项目上下文资产。 |
| `refresh_project_context_assets` | 是 | 通用触发层映射过来的刷新事件，可来自显式刷新、服务恢复补偿或 idle tick。 |
| 用户说“加载/刷新当前项目规则” | 是 | MCP command router 应映射到 Route 1 refresh。 |
| `service_reconcile` 通用触发 | 是 | Sidecar 启动或恢复后低频映射为 `refresh_project_context_assets`。 |
| `idle_tick` 通用触发 | 是 | 外部确认窗口空闲达到阈值后低频映射为 `refresh_project_context_assets`。 |
| 文件变更 watcher | 未来可选 | 只监听 Route 1 允许的资产路径和 hash，不扫全项目。 |
| public project 创建 / 提升 | 可触发再治理 | 重新把已有 Route 1 资产挂到 public project 视图候选。 |
| `artifact_registered` | 否 | 走 artifact route。 |
| `teammate_supplement_added` | 否 | 走同事补充 route。 |
| `chat_window_selected` | 否 | 走聊天窗口 route。 |
| install / update | 否 | 安装只准备 MCP 和服务，不扫描业务项目。 |

事件示例：

```json
{
  "action": "workspace_enabled",
  "actor_user_id": "gz1270",
  "workspace_path": "D:/work/a1",
  "payload": {
    "route_scope": "project_context_assets",
    "trigger": "workspace_enabled"
  }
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
| `project_tooling_candidate` | 明确命名为 debug / deploy / start / check / tool 的项目上下文材料 | 项目定制工具候选。 |
| `project_identity_material` | 根 README、repo fingerprint、workspace metadata | 项目身份 hint，不默认变成资源。 |

材料读取边界：

```text
只读取当前 workspace 边界内或用户显式授权目录内的文本资产。
不读取 node_modules、.git、.svn、.shared-context、.env、*.local.*。
不读取普通 docs 全量目录作为 Route 1 输入。
不保存源文件正文到中央服。
```

## 7. Detector

Detector 只识别信号，不直接建 manifest、不直接发布、不写中央服。

| Detector | 输入材料 | 输出信号 | 说明 |
|---|---|---|---|
| `ProjectContextAssetDetector` | rule / skill / workflow / agent / tooling candidate | `project_context_asset_found` | 判定材料是否属于项目上下文资产，并输出 evidence。 |
| `ProjectContextUncertaintyDetector` | 所有候选 | `project_context_uncertain` | 识别路径像资产但语义不清、观点类、经验类或疑似 artifact 的材料。 |
| `ProjectIdentityHintDetector` | `project_identity_material` | `project_identity_hint_found` | 生成项目身份和 repo fingerprint hint，不创建 public project。 |
| `ProjectContextRiskDetector` | 所有候选 | `project_context_risk_found` | 识别敏感、过大、不可读、疑似密钥或越界材料。 |

`ContextSignal` 示例：

```json
{
  "signal_type": "project_context_asset_found",
  "confidence": 0.86,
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
| `project_context_asset_to_local_manifest` | 高置信项目上下文资产 | `upsert_local_resource_manifest` |
| `project_context_asset_to_central_manifest` | 高置信且策略允许团队共享 | `publish_manifest_to_team_broker` |
| `project_context_to_project_view_hint` | 资源强绑定当前项目 | `write_project_view_route_hint` |
| `project_context_to_user_view_hint` | 资源体现 owner 的项目贡献或适配能力 | `write_user_view_route_hint` |
| `project_context_to_capability_hint` | 资源具有跨项目复用潜力 | `write_capability_view_route_hint` |
| `project_identity_to_match_hint` | 项目身份材料 | `write_workspace_match_hint` |
| `uncertain_context_to_review_queue` | 不确定项目上下文 | `write_review_hint`，不自动发布为团队资源 |
| `risk_to_negative_cache` | 风险或不可读材料 | `write_negative_cache` |

发布计划必须通过权限策略：

```text
upload_enabled = true
share_enabled = true
team_broker_enabled = true
owner_read_through_enabled = true
资源 owner 是当前用户
资源不在 blocked_patterns 中
```

## 9. Ability 与 Effect

| Ability | 输出 Effect |
|---|---|
| `UpsertProjectContextManifestAbility` | `UpsertLocalResourceManifest`、`AllowOwnerReadThrough`、source fingerprint、event log。 |
| `PublishProjectContextManifestAbility` | `PublishManifestToTeamBroker`，只提交 manifest / summary / tags / hash / relative_path / owner_endpoint_id。 |
| `WriteProjectContextRouteHintAbility` | `AppendRouteHint`，写 project / user / capability / uncertain hints。 |
| `WriteProjectIdentityHintAbility` | `WriteWorkspaceMatchHint`。 |
| `WriteProjectContextReviewHintAbility` | `AppendReviewHint` 或 `AppendRouteHint(status=pending_review)`。 |
| `WriteNegativeCacheAbility` | `WriteNegativeCache`。 |

本机落盘：

| 路径 | 内容 |
|---|---|
| `resources.local.json` | 本机项目上下文资产 manifest。 |
| `owner-allowlist.json` | 允许按 `resource_id` owner-side read-through 的资源。 |
| `cache/hashes/source_fingerprints.json` | hash、mtime、size、access_status、操作边界。 |
| `cache/indexes/workspace-match-hints.json` | workspace / repo identity hint。 |
| `queue/route-hints/project_context_assets.jsonl` | project / user / capability / uncertain route hint，不包含正文。 |
| `runtime/detectors.json` / `runtime/policies.json` / `runtime/abilities.json` | 路由运行态。 |
| `logs/extraction-events.jsonl` | 抽取审计事件。 |

中央服落盘：

| 路径 | 内容 |
|---|---|
| `team-broker/resources/{resource_id}.json` | manifest-only，不保存源文件正文。 |
| `team-broker/users/{user_id}.json` 或用户索引 | owner 贡献和用户视图。 |
| `team-broker/projects/{project_id}.json` | Central Steward 可创建 / 更新 private project view。 |
| `team-broker/capabilities/` | Central Steward 判断为团队能力后写入。 |
| `team-broker/indexes/by_project` | 项目维度资源切片。 |
| `team-broker/indexes/by_user` | 用户维度资源切片。 |
| `team-broker/indexes/by_tag` / `by_intent` / `by_type` | 检索索引。 |
| `team-broker/timeline/steward_actions` | LLM 分流、风险、重复、维护建议。 |
| `team-broker/timeline/maintenance_jobs` | pending review / retry / official candidate 等维护任务。 |

## 10. 中央服关系

Route 1 的中央服目标是“提交可治理目录”，不是上传内容仓库。

| 场景 | 行为 |
|---|---|
| 高置信项目上下文资产 | 自动提交 manifest-only 到 Team Broker。 |
| 当前用户关闭团队共享 | 只留本机，不提交中央服，并写明 skipped reason。 |
| 不确定项目上下文 | 可留本机和 review hint，不自动成为团队资源。 |
| 项目 identity hint | 提交为 workspace / repo fingerprint 线索，不能自动创建 public project。 |
| Central Steward 判定 `projects` | 可创建 / 更新 private project view，写 `indexes/by_project`。 |
| Central Steward 判定 `capabilities` | 写团队能力视图或维护候选。 |
| Central Steward 判定风险高 | 降权、阻断非摘要读取、进入维护任务。 |
| 项目负责人确认 | 才能提升 public project 或 official resource。 |

中央服 Manifest 必须脱敏：

```text
source.locator 不对非 owner 暴露。
中央服可以保存 relative_path、path_display、repo_fingerprint、hash、owner_endpoint_id。
读取正文必须通过 resource_id -> Broker -> owner Sidecar。
```

## 11. 示例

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
| `docs/release-note.md` | 默认不是 Route 1，归 artifact / docs route 候选。 |
| `docs/feature-opinion.md` | 默认不是 Route 1，归 teammate supplement 或 artifact route；除非用户明确登记。 |

## 12. LLM 边界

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

## 13. 验收点

| 验收点 | 状态口径 |
|---|---|
| Route 1 不再按触发时机命名 | 已落地，代码以本文为准，旧触发型语义不保留兼容。 |
| `workspace_enabled` 只是触发事件之一 | 实现和文档引用不得再指向旧路由文件。 |
| 不扫描所有 md | SourceCollector 必须只收候选，Detector 决定角色。 |
| 不上传正文 | 中央服只保存 manifest-only、summary、hash、relative path、owner endpoint。 |
| 高置信项目上下文资产自动提交中央服 | 已通过 `PublishProjectContextManifestAbility` + `QueueCentralManifestPublish` + Sidecar manifest-only publish 实现。 |
| 不确定候选不自动发布为团队资源 | 必须进入 pending/review hint。 |
| public project 和 official resource 仍需负责人确认 | 不能由 Route 1 自动完成。 |
| 本地缓存不保存正文 | source fingerprint、route hint、visible catalog 仍只存安全字段。 |
