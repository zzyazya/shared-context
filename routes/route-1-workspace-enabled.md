# Route 1：workspace_enabled 首次启用工作区

> 所属框架：`确定性上下文加载MVP技术方案.md` 第 13 章  
> 当前状态：已实现  
> 实现目录：`shared-context/src/shared_context/plugin/extraction/`

## 1. 路由目标

`workspace_enabled` 路由用于用户首次在 Agent 中启用当前工作区时，把当前 Agent 打开的目录纳入 shared-context 的本机可读、可索引、可路由范围。

它解决的问题是：

```text
当前打开的目录能不能被本机 shared-context 管理。
目录里有哪些 rule / skill / workflow / agent asset。
这些资产应该先落成本机 manifest，还是只形成 route hint。
哪些信息可以作为后续公共项目、用户视图、能力视图的分流依据。
```

它不负责：

```text
自动创建公共项目。
默认上传整个项目文件。
读取聊天历史。
登记 artifact。
蒸馏用户方法论。
判断任务进度。
做后台 file watcher。
```

## 2. 触发入口

| 入口 | 说明 |
|---|---|
| `@shared-context 帮我加载当前项目规则` | Agent 低心智入口。 |
| `setup_workspace_tool` | MCP 在拿到 `gz####` user_id 后完成启用。 |
| `ctx setup --workspace-path .` | CLI fallback。 |
| `ctx index --workspace-path .` | 已启用后刷新 route 1 索引。 |

事件结构：

```json
{
  "action": "workspace_enabled",
  "actor_user_id": "gz1270",
  "workspace_path": "D:/work/a1",
  "payload": {
    "route_scope": "workspace_enabled_route1"
  }
}
```

## 3. 标准链路

```mermaid
flowchart TD
    A["ContextEvent: workspace_enabled"] --> B["Input PolicyGate"]
    B --> C["WorkspaceSourceCollector"]
    C --> D["WorkspaceMaterialBuilder"]
    D --> E["ExtractionContext"]
    E --> F["WorkspaceContextDetector / WorkspaceIdentityHintDetector"]
    F --> G["ContextSignal + evidence"]
    G --> H["WorkspaceRouteRuleSet"]
    H --> I["ExtractionPlan"]
    I --> J["ExtractionAbility"]
    J --> K["ContextEffect"]
    K --> L["EffectApplier"]
```

## 4. SourceRef 与 Material

Route 1 只收集当前 workspace 边界内的允许资产。

| material_type | 来源 | Detector |
|---|---|---|
| `workspace_rule` | `AGENTS.md`、`CLAUDE.md`、`.cursor/rules/*.mdc`、`.github/copilot-instructions.md` | `WorkspaceContextDetector` |
| `workspace_skill` | `.cursor/skills`、`.codex/skills` | `WorkspaceContextDetector` |
| `workspace_workflow` | `.cursor/workflows`、`.codex/workflows` | `WorkspaceContextDetector` |
| `workspace_agent_asset` | `.agents`、`.claude/agents`、`.claude/commands` | `WorkspaceContextDetector` |
| `workspace_readme_hint` | 根 README 或极少量项目说明 | `WorkspaceIdentityHintDetector` |

`SourceRef` 示例：

```json
{
  "source_type": "local_file",
  "uri": "D:/work/a1/.cursor/rules/backend.mdc",
  "source_display": ".cursor/rules/backend.mdc",
  "owner_user_id": "gz1270",
  "access_status": "readable_now",
  "metadata": {
    "workspace_id": "ws_a1",
    "workspace_route": "workspace_enabled_route1"
  }
}
```

`Material` 示例：

```json
{
  "material_id": "mat_001",
  "material_type": "workspace_rule",
  "content_hash": "sha256:...",
  "text": "...",
  "access_status": "readable_now",
  "metadata": {
    "resource_type": "cursor_rule",
    "event_type": "workspace_enabled"
  }
}
```

## 5. Detector

| Detector | 输入材料 | 输出信号 | 说明 |
|---|---|---|---|
| `WorkspaceContextDetector` | `workspace_rule`、`workspace_skill`、`workspace_workflow`、`workspace_agent_asset` | `workspace_context_found` / `workspace_material_risk_found` | 识别可索引的工作区上下文资产，输出证据，不直接写 manifest。 |
| `WorkspaceIdentityHintDetector` | `workspace_readme_hint`、workspace fingerprint、相对路径结构 | `workspace_identity_hint_found` | 生成 workspace match hint，不创建公共项目。 |

`ContextSignal` 示例：

```json
{
  "signal_type": "workspace_context_found",
  "detector_key": "WorkspaceContextDetector",
  "confidence": 1.0,
  "evidence": {
    "content_hash": "sha256:...",
    "material_type": "workspace_rule",
    "resource_type": "cursor_rule",
    "source_display": ".cursor/rules/backend.mdc",
    "access_status": "readable_now"
  },
  "metadata": {
    "route_hint": "project_view"
  }
}
```

## 6. RouteRule

| Rule | 匹配 | 输出计划 |
|---|---|---|
| `workspace_context_to_local_manifest` | `workspace_context_found` 且位于当前 workspace 内 | `upsert_local_resource_manifest` |
| `workspace_context_to_user_view_hint` | 普通 workspace 资产，需要服务当前用户 | `write_user_view_route_hint` |
| `workspace_context_to_project_view_hint` | 资源更像项目规则 / 项目 skill | `write_project_view_route_hint` |
| `workspace_context_to_capability_view_hint` | 资源更像跨项目可复用 skill / workflow | `write_capability_view_route_hint` |
| `workspace_identity_to_match_hint` | workspace fingerprint / README hint / 目录特征 | `write_workspace_match_hint` |
| `risk_to_negative_cache` | 不可访问、敏感风险或低价值材料 | `write_negative_cache` |

RouteRule 只生成计划，不读取任意未授权路径，不直接写状态。

## 7. Ability 与 Effect

| Ability | 输入 | 输出 Effect |
|---|---|---|
| `UpsertLocalResourceManifestAbility` | workspace context signal | `UpsertLocalResourceManifest`、`AllowOwnerReadThrough`、runtime update、event log |
| `WriteRouteHintAbility` | workspace context signal + route plan | `AppendRouteHint`、runtime update |
| `WriteWorkspaceMatchHintAbility` | workspace identity signal | `WriteWorkspaceMatchHint`、runtime update |
| `WriteNegativeCacheAbility` | risk signal | `WriteNegativeCache`、runtime update |

本机落盘路径：

| 路径 | 内容 |
|---|---|
| `resources.local.json` | 本机 Resource Manifest。 |
| `runtime/detectors.json` | detector cursor、hash、last_scan 信息。 |
| `runtime/policies.json` | route rule 执行和 bucket 信息。 |
| `runtime/abilities.json` | ability 去重窗口和最近输出。 |
| `queue/route-hints/workspace_enabled.jsonl` | 本机 route hint，不包含源文件正文。 |
| `cache/negative_cache.json` | 风险、低价值或不可访问项。 |
| `logs/extraction-events.jsonl` | route 1 抽取审计日志。 |

## 8. 中央服关系

Route 1 自身只做本机启用和本机索引。

| 场景 | 行为 |
|---|---|
| 普通用户启用目录 | 只建立本机 workspace、本机 manifest、本机 route hint。 |
| 资源未发布 | 中央服不接收该资源。 |
| 用户显式发布资源 | Team Broker 接收 Resource Manifest，由 Central Steward 分流到 `users / projects / capabilities` 视图。 |
| 当前 workspace 已是公共项目 | 发布后可进入对应项目视图。 |
| 当前 workspace 不是公共项目 | Route 1 本机阶段不创建项目；发布进入中央服后，Central Steward LLM 若判定 `view_route=projects` 且能识别 workspace / repo fingerprint，可创建或更新 private project view，但不会自动升级为 public project。 |
| 项目负责人显式提升公共项目 | 走公共项目管理入口，不由 route 1 自动完成。 |

## 9. 示例：用户 A 启用项目 a1

项目 a1：

```text
a1/
  AGENTS.md
  .cursor/rules/backend.mdc
  .cursor/skills/deploy-checklist/SKILL.md
  docs/release-note.md
```

用户 A 普通启用 a1 后：

| 位置 | 结果 |
|---|---|
| A 本机 | 保存 workspace 记录、源文件读取边界、本机 manifest、本机 summary / hash / index。 |
| `resources.local.json` | 保存本机 manifest，不默认上传项目公共文件。 |
| `queue/route-hints/workspace_enabled.jsonl` | 保存用户视图、项目视图、能力视图的分流提示，不保存正文。 |
| `team-broker/projects/{project_id}.json` | 发布后若 Central Steward 判定项目相关，可创建 / 更新 private project view；负责人确认后才成为 public project。 |
| `team-broker/users/gz1001.json` | 发布后形成用户维度视图。 |
| `team-broker/capabilities/{resource_id}.json` | 发布后可由 Central Steward 分流为团队能力视图。 |
| `team-broker/indexes/by_project/*.json` | 当前项目维度的资源切片。 |

当前中央服第一版采用平铺 JSON 文件视图：`projects/{project_id}.json` 保存项目身份、repo fingerprint、负责人和 official resource id；资源按 `indexes/by_project / by_user / by_tag / by_intent / by_type` 切片。后续如需要更适合人工浏览的 `projects/{project_id}/resources_by_type/*.json` 结构，可在不改变接口的前提下演进。

这套结构服务的核心查询是：

| 产品问题 | 对应目录 |
|---|---|
| 当前有哪些公共项目？ | `overview/projects.json`、`projects/{project_id}.json` |
| 项目 a1 有哪些规则 / skill？ | `indexes/by_project/{project_id}.json`，再按 `resource_type`、tags、intents 过滤。 |
| 用户 A 有哪些能力？ | `indexes/by_user/gz1001.json`，再按 `resource_type`、tags、intents 过滤。 |
| 用户 A 在项目 a1 贡献了什么？ | `indexes/by_user/gz1001.json` 与 `indexes/by_project/{project_id}.json` 交叉过滤。 |
| LLM 要整理项目 a1 | 喂 `projects/{project_id}.json`、`indexes/by_project/{project_id}.json` 和必要的 overview slice。 |
| LLM 要整理用户 A | 喂 `users/gz1001.json`、`indexes/by_user/gz1001.json` 和必要的 overview slice。 |

## 10. LLM 边界

第一阶段 route 1 当前使用确定性规则，不调用插件侧 LLM。

后续如启用插件侧 LLM，只能辅助：

```text
本机 Material 摘要。
本机授权文本 tags / intent 抽取。
ContextSignal.evidence 补充。
resource_type 归一化。
route_hint 建议。
```

插件侧 LLM 不能：

```text
决定 event 应该跑哪些 detector。
直接写本机状态或中央服状态。
决定资源发布、公共项目建立或跨用户读取权限。
读取未授权路径、同事机器内容或全量聊天。
```

## 11. 当前验收点

| 验收点 | 状态 |
|---|---|
| `workspace_enabled` 经过 `ContextEvent -> SourceCollector -> MaterialBundle -> Detector -> RouteRule -> Ability -> EffectApplier` | 已实现 |
| 当前目录作为 workspace 边界，不自动提升到 Git / SVN 根 | 已实现 |
| 写入 runtime / route hints / negative cache / event log | 已实现 |
| 本机 route hint 不保存源文件正文 | 已实现 |
| 公共项目建立必须由负责人显式触发 | 已实现 |
| route 1 不读取聊天、不处理 artifact、不做任务判断、不做用户蒸馏 | 已实现 |
