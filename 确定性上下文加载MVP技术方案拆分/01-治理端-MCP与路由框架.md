# 治理端：MCP 与路由框架

> 来源：拆分前的 `../确定性上下文加载MVP技术方案.md` 对应章节  
> 说明：本文件保留原设计中的 MCP、工作区启用、抽取路由、客户端 LLM、聊天记录、安装和 CLI 边界，并按治理端实现顺序重新编排。

---

治理端负责回答：Agent 从哪里进入 shared-context，当前目录如何成为受控工作区，资源识别和抽取怎样从事件一路落到 Effect。它不是内容仓库，也不直接决定权限；它负责把所有动作收束为可审计、可路由、可执行的工具和事件。

## 1. Agent 入口：MCP 工具设计

### 1.1 工具列表

| MCP 工具名 | 作用 | 是否返回正文 |
|---|---|---:|
| `route_shared_context_command_tool` | 强触发路由入口 | 否 |
| `ensure_workspace_ready_tool` | 检查身份和工作区是否就绪 | 否 |
| `setup_workspace_tool` | 注册身份并启用当前工作区 | 否 |
| `set_personal_permissions_tool` | 在 Agent 聊天中查看、预览或更新本机个人权限开关；不改团队权限、项目负责人或中央 ACL | 否 |
| `run_context_trigger_tool` | 运行显式刷新或服务恢复补偿；观察型事件走通用事件入口 | 否 |
| `recommend_context_resources_tool` | 通用 Context Resource 与 Design Generated 的使用端搜索入口；根据自然语言任务调用中央服 `/resources/search` 推荐候选，并合并当前工作区本机候选；不召回 User Knowledge Card | 否 |
| `list_context_resources_tool` | 搜索式浏览入口；复用中央搜索和本地候选合并，不拉全量可见 manifest | 否 |
| `search_user_handbook_tool` | User Knowledge Card 浏览/诊断入口；当前 owner 合并本机 v5 与中央 v10 Handbook，其他 owner 只返回中央授权卡片；任一来源异常显式返回 partial | 否 |
| `consume_user_handbook_tool` | 具体人物问题的默认入口；完成授权搜索、exact revision 读取与四类 intent-specific 投影，只返回受证据约束的解释/动作/步骤/边界 | 是 |
| `read_user_handbook_card_tool` | 原样消费搜索返回的 `user_handbook_read_selector.v1`；分别读取 exact local 或 central revision/hash | 是 |
| `resolve_user_handbook_step_components_tool` | 原样消费 Handbook selector，只解析选中 Playbook 的一个步骤；组件正文继续独立鉴权 | 按组件授权返回 |
| `inspect_context_resource_tool` | 查看单个资源详情、适用场景和限制；中央候选必须原样回传搜索结果的 `exact_selector` | 否 |
| `check_context_access_tool` | 检查资源是否可读；中央候选缺 selector 或 selector stale 时 fail-closed | 否 |
| `read_context_resource_tool` | 按 `resource_id + exact_selector` 渐进读取 summary / search / line_range / full_text；同一 endpoint 的当前或其它已登记工作区文件返回原生文件工具指引和经授权本地路径，只有其它电脑的资源走 owner-side read-through 且不暴露远端 locator | 按资源位置返回 |
| `get_context_pack_tool` | 打包远端 / 授权摘要资源；每个中央 resource id 必须有 matching `exact_selectors[]`，当前工作区本机文件只返回 `local_file_references` | 按资源位置返回 |
| `request_context_access_tool` | 对不可读资源发起授权请求 | 否 |
| `submit_context_resource_tool` | 提交或发布资源 manifest；中央服先走发布快路径，是否进入项目 / 用户 / 能力视图由 Central Steward 维护队列治理 | 否 |
| `create_public_project_view_tool` | 负责人显式建立或提升当前 workspace 为 public project view | 否 |
| `set_project_maintainers_tool` | 设置 public project 负责人列表 | 否 |
| `set_project_members_tool` | 设置协作成员角色数据；不授予或撤销访问 | 否 |
| `set_project_access_tool` | 独立设置 team / restricted 项目访问策略；不改变 private/public 治理状态 | 否 |
| `revoke_context_resource_tool` | owner 撤回已发布资源 | 否 |
| `doctor_context_tool` | 诊断 Sidecar、Broker、权限、队列、版本 | 否 |

当前 JSON-RPC `tools/list` 返回的 `inputSchema.additionalProperties=false`。Agent 必须使用工具 schema 中声明的字段；不要使用旧示例中的 `intent`、`resource_types`、`include_sources` 等未注册字段。

`route_shared_context_command_tool` 对项目规则有两个闭合产品动作：

```text
“刷新当前项目规则”
  -> endpoint registration / ensure team-access project / sync scopes
  -> emit index_workspace
  -> 只有 project_context_assets 订阅并执行 Route 1
  -> command / receipt governance sync
  -> 返回 index / sync 结果，不运行 Design / User，不自动加载正文

“加载当前项目规则”
  -> 同一前置收敛与 Route 1 index
  -> command / receipt governance sync
  -> recommend_context_resources(scope=workspace, query=当前项目规则/规范/约束)
  -> 把结果中的 exact_selectors 原样交给 get_context_pack
  -> 返回 loaded / local_file_references / skipped
```

因此“刷新”不是全 Route maintenance，“加载”也不是只查旧缓存；它必须先让 Route 1 与中央 binding 收敛，再按 workspace 搜索和 pack。当前 workspace 文件正文仍由 Agent 原生文件工具读取。

不暴露的能力：

| 禁止工具 | 原因 |
|---|---|
| `remote_file_read_by_path` | 不能允许外部传任意路径读取 |
| `write_remote_file` | 不提供远程写文件能力 |
| `delete_remote_file` | 不提供远程删除能力 |
| `list_owner_directory` | 不泄露同事本机目录结构 |
| `extract_full_chat_history` | 不默认采集完整聊天 |

### 1.2 `recommend_context_resources_tool`

输入示例：

```json
{
  "workspace_path": "D:/aiapp/demo/weiguang/server",
  "query": "当前有没有做 demo 的工作流",
  "scope": "workspace",
  "limit": 5
}
```

输出示例：

```json
{
  "status": "ok",
  "resource_source": "central_search_index",
  "search_engine": "central_index",
  "does_not_return_raw_text": true,
  "query_plan": {
    "question_types": ["demo_workflow", "capability_search"],
    "terms": ["demo", "演示", "工作流"],
    "type_hints": ["workflow"]
  },
  "resources": [
    {
      "resource_id": "res_demo_workflow",
      "exact_selector": {
        "selector_version": "exact_resource_selector.v1",
        "plane": "generic",
        "resource_id": "res_demo_workflow",
        "manifest_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
        "content_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000"
      },
      "title": "Demo 制作工作流",
      "resource_type": "workflow",
      "owner_user_id": "gz1270",
      "space": "team",
      "access_status": "readable_now",
      "summary": "用于准备产品 demo、演示脚本和验收步骤。",
      "recommend_reason": "命中 demo + workflow，适合当前演示准备。",
      "source_display": "团队能力：Demo 制作工作流",
      "requires_user_confirmation": false,
      "allowed_next_actions": ["inspect_context_resource", "check_context_access", "get_context_pack"]
    }
  ]
}
```

约束：

- 通用 Context Resource 与 Design Generated 默认请求中央服 `/resources/search`，不拉全量可见 manifest 做主排序。
- User Knowledge Card 不得由 `recommend_context_resources_tool`、`list_context_resources_tool`、`/resources/get` 或 generic Generated fallback 召回；具体人物问题优先调用 `consume_user_handbook_tool`，候选浏览和诊断才先调用 `search_user_handbook_tool`，再用其 exact selector 调用 Handbook read / resolve 工具。
- `list_context_resources_tool` 也不能回退旧 `/resources/list`；它只是浏览语义的中央搜索包装。
- 不返回完整正文。
- 不返回未授权绝对路径。
- 不返回超过 limit 的大量候选。
- 每个候选必须有推荐原因和访问状态。
- 每个中央候选必须带闭合 `exact_resource_selector.v1`；Agent 后续不得自行重建、删字段或只传裸 ID。
- scope 必须显式，跨用户和团队资源必须经过权限过滤。
- MCP、Sidecar、Broker、Generic、Artifact、Design、Handbook 与渐进读取共用 `SEARCH_QUERY_MAX_CHARS=2000`、`SEARCH_QUERY_MAX_TERMS=24`；超限在进入任何搜索或读取实现前拒绝。
- durable audit / diagnostic 只保存 `query_hash`（`sha256:` + 64 位十六进制）、`query_length`、`term_count`，不保存 raw query、搜索词文本或命中片段。

`list_context_resources_tool` 可复用相同 schema，但定位是浏览和诊断，不应该在用户提出具体任务时替代 recommend。

### 1.3 `get_context_pack_tool`

输入示例：

```json
{
  "resource_ids": ["res_rule_global", "res_workflow_plan"],
  "exact_selectors": [
    {
      "selector_version": "exact_resource_selector.v1",
      "plane": "generic",
      "resource_id": "res_workflow_plan",
      "manifest_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
      "content_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000"
    }
  ],
  "task": "整理正式技术方案",
  "load_mode": "full_text",
  "scope": "workspace",
  "workspace_path": "D:/aiapp/demo/weiguang/server",
  "activation": "confirmed_by_user",
  "max_tokens": 6000
}
```

输出示例：

```json
{
  "status": "ok",
  "pack": "# Context Pack\n\n## 当前任务\n...\n\n## 本地文件引用\n...",
  "loaded_resources": [
    {
      "resource_id": "res_workflow_plan",
      "content_hash": "sha256:...",
      "loaded_mode": "full_text"
    }
  ],
  "local_file_references": [
    {
      "resource_id": "res_rule_global",
      "local_relative_path": "AGENTS.md",
      "reason": "current_workspace_file_use_agent_native_tools"
    }
  ],
  "skipped_resources": [
    {
      "resource_id": "res_gz1001_checklist",
      "reason": "owner_offline",
      "fallback": "summary_only"
    }
  ],
  "resource_boundaries": [
    {
      "scope": "share_or_teammate_resource",
      "rule": "必须继续通过 shared-context MCP 访问，不要自行读取 path_display。"
    }
  ]
}
```

约束：

- 当前工作区本机文件正文不由 shared-context 读取；Agent 应使用自身原生文件工具处理。
- share / 同事 / 未授权资源路径不能由 Agent 自行读取，必须继续走 shared-context 授权入口。
- 超出 token 上限时按优先级裁剪，并说明裁剪原因。
- 不可读资源不能伪装成已读，只能返回摘要、权限原因或申请方式。
- `exact_selectors[]` 只为中央资源提供；当前 workspace 普通本机文件不需要。缺失或 stale 的中央 selector 必须留在 `skipped_resources` 并说明 `exact_resource_selector_required / stale`，不能静默加载最新版本。

---

## 2. 工作区识别与启用

启用工作区不是默认上传项目内容，也不是把当前目录变成公共项目。

启用工作区的产品含义是：

```text
把当前 Agent 打开的目录纳入 shared-context 的本机可读、可索引、可路由范围。
```

启用后系统获得的是当前目录的操作边界和路由入口：

| 目的 | 说明 |
|---|---|
| 放开本机索引边界 | Local Sidecar 可以发现、索引当前目录内允许的 rules / skills / docs / artifact，但不替代 Agent 原生文件工具读取当前工作区正文。 |
| 建立本机索引 | 生成 title、summary、hash、relative path、repo fingerprint、resource_type、tags、intents。 |
| 发布工作区事实 | 写入单调 `enable_generation` 并把 `workspace_enabled` 持久发布到通用 event outbox；setup 不解析订阅、不运行或等待 Route。 |
| 服务当前 Agent | Agent 能在当前工作区拿到正确上下文。 |
| 产生中央服治理输入 | 只有差异化、可复用、需要共享发现或需要治理的内容，才进入 Team Broker 的 manifest / index / steward action。 |

工作区边界以当前 Agent 打开的目录为准。

| 情况 | 行为 |
|---|---|
| 当前目录就是项目目录 | 询问是否启用当前工作区 |
| 当前目录位于更大 Git/SVN 根内 | 提示上层存在，询问是否按当前目录单独启用 |
| 无 VCS 但有规则/技能资产 | 可作为个人或本地工作区启用 |
| 无明显项目特征 | 不主动打扰 |

Git/SVN 只作为辅助识别和指纹来源，不决定强制边界。不能因为 `D:/aiapp` 是 SVN 根，就把所有子项目合成一个工作区。

项目治理状态、角色和访问权限必须分开理解：

```text
projects/ 代表项目维度。
普通 workspace setup 在中央可用时确定性建立 project；初始 governance_state=private，但 access_principals 默认包含当前认证 team。
Central Steward 只能把资源归入已存在且 caller 有权的 project。
public project 是负责人显式确认后的治理状态。
private/public 不参与 discover/read 鉴权；访问由独立 access_principals 决定。
member_user_ids 是协作角色数据，不是 ACL。
```

公共项目提升是工作区启用后的显式动作，不是普通启用的副作用：

| 动作 | 触发人 | 行为 |
|---|---|---|
| 启用当前工作区 | 任意用户 | 创建本机 workspace，持久发布 `workspace_enabled` 后立即返回；独立事件 worker 再确保治理状态为 private、默认当前团队可访问的 project / scope，并按当前订阅运行 Route 和同步回执。 |

工作区启用接口的成功条件固定为：本机 Workspace fact 已提交，且对应 `workspace_enabled` 已进入 durable outbox。中央 endpoint、project scope、Route baseline、历史接管和治理同步都是后续消费者职责；任何消费者失败都不能回滚工作区，也不能延长 setup 请求。
| LLM 判定资源服务某项目 | Central Steward LLM | 只能在工程已建立且当前 principal 有权的 project 中分流资源，不能创建项目身份、成员或 ACL。 |
| 提升当前项目为公共项目 | 项目负责人 | 沿用当前 project，只把 `governance_state` 更新为 public，允许维护 official resource index、公共项目资源视图并启用公共任务 Route；不改变访问策略。 |
| 普通用户先启用但公共项目不存在 | 任意用户 | 使用 team-access private-governance project；团队成员可以发现和访问，公共项目专属治理能力不运行。 |
| 后续负责人建立公共项目视图 | 项目负责人 | Team Broker 可基于 repo fingerprint、relative path、hash 和 route hint 生成吸收建议，不直接把历史资源全部公开。 |
| 限制已启用项目访问 | 项目负责人 / 团队管理员 | 独立调用 project access control，把 `access_principals` 从 team 改为受限用户；不改 private/public，也不借成员列表隐式授权。 |

---

## 3. 识别与抽取路由框架

本节是治理端实现的主框架，用来解决三个问题：

```text
什么时候识别。
识别什么。
识别后走什么处理动作。
```

正式实现必须使用分层路由，不允许把“读材料、判断、写状态、发中央服”混在同一个组件里。

参考思想来自 AIMC2 局面态势与能力路由框架：

```text
不要让 Detector 直接执行 Ability。
不要让 LLM 直接写入权威状态。
不要让 LLM 做顶层 dispatcher。
先识别带证据的信号，再经由 RouteRule 生成计划，最后由 Ability 产出 Effect。
```

标准链路：

```mermaid
flowchart TD
    A["ContextEvent"] --> B["Input PolicyGate"]
    B --> C["EventRouter 固定选择 detectors"]
    C --> D["SourceCollector 收集 SourceRef"]
    D --> E["MaterialBundle 统一材料"]
    E --> F["ExtractionContext 临时只读快照"]
    F --> G["SignalDetector"]
    G --> H["ContextSignal + evidence"]
    H --> I["ExtractionRouteRule"]
    I --> J["ExtractionPlan"]
    J --> K["ExtractionAbility"]
    K --> L["ContextEffect"]
    L --> M["Output PolicyGate"]
    M --> N["EffectApplier 原子写入本地或中央状态"]
```

### 3.1 抽象映射

| 抽象 | 说明 |
|---|---|
| `ContextEvent` | 触发识别的事件，例如 workspace 启用、artifact 登记、手动扫描、任务完成、同事补充。 |
| `EventRouter` | 根据 event_type 固定选择 detector，不调用 LLM 做顶层分发。 |
| `SourceRef` / `SourceCollector` | 把路径、项目文件、个人资产、授权聊天窗口、同事补充等来源收集成统一来源引用。 |
| `MaterialBundle` | Detector 真正消费的材料集合，兼容项目规则、最终文档、个人资产、聊天窗口等输入。 |
| `ExtractionContext` | 单次事件处理里的只读事实快照，不落库，不保存长期状态。 |
| `SignalDetector` | 只负责识别“这里有一个值得处理的信号”。 |
| `ContextSignal.evidence` | 证据契约，供 RouteRule 和 Ability 消费。 |
| `ExtractionRouteRule` | 根据信号、材料类型、权限、风险、置信度生成处理计划。 |
| `ExtractionPlan` | 要执行的计划，例如建 manifest、写 route hint、生成摘要快照、更新索引。 |
| `ExtractionAbility` | 执行具体处理，输出 ContextEffect，不直接写库。 |
| `ContextEffect` | Route 的声明式副作用计划；只引用已验证事实和固定 payload，不携带 LLM 的隐式写入。 |
| `EffectApplier` | Route 本机写入的唯一执行者；按目标 store 使用 WAL / lock / atomic replace / processing-unit receipt，并在完整 receipt set 后推进 cursor。中央 Command / Proposal 由其各自状态机提交，不由本机 Effect 越权直写。 |

### 3.2 路由文档分层

本模块只描述识别与抽取的通用框架，不展开单条 route 的业务细节。每条 route 必须按“治理目标”定义，而不是按触发时机定义；触发事件只是 route 的入口之一。每条 route 单独维护一份文档，写清楚治理对象、触发事件、材料来源、detector、route rule、ability/effect、权限边界、落盘结构和验收点。

| Route | 独立文档 | 状态 |
|---|---|---|
| Route 1：项目上下文资产治理 | `routes/route-1-project-context-assets.md` | 已落地；旧 `workspace_enabled` 触发型语义不保留兼容 |
| 用户蒸馏 route | `routes/route-user-distillation.md` | 已实现；首次接管最近 30 天授权 owner 工作消息，具备 Owner 控制与 Handbook 闭环 |
| 产品 / 技术设计理念 route | `routes/route-design-thinking.md` | 已实现；复用公共 Conversation、Generated 与 Artifact 底座 |
| `public_project_work_progress` | `routes/route-progress-statistics.md` | 已按最终契约一次性装配并注册；内部批次不形成中间产品，不得演变成人效监控 |

新增 route 时必须遵守：

```text
先新增 route 文档。
先声明 route 要治理什么，再声明 event_type、material_type、detector、route rule、ability/effect。
每条 route 必须写清楚治理端事件、默认 hook、payload、SourceRef / Material、Detector、RouteRule、Ability / Effect 和本机状态。
每条 route 必须写清楚中央服是否沿用通用目录、是否新增视图切片、Central Steward LLM 治理对象、结构化字段和快速搜索索引。
确认权限和缓存边界后再实现代码。
不把多个 route 的特殊逻辑写回通用框架。
不把材料来源、中央服 LLM 维护流程或项目治理动作误定义为产品 Route。
```

Route 可以选择实现 `drain_due_work(identity, workspace, policies, execution_guard)`，让公共维护循环恢复已经准入且 retry_at 到期的 durable task。该接口由 `RouteRegistry.durable_work_routes()` 发现，不是 ContextEvent 订阅；公共 dispatcher 不伪造 `service_reconcile` / 长静默事件，不运行 history discovery、不写 event marker，并在 Window activity、policy、lease 与共享 300 秒 deadline 下执行。长 LLM Route 还可声明 `durable_minimum_start_seconds`；剩余窗口不足时 dispatcher 不启动该 Route，但继续尝试后续短 Route，并用持久公平游标保证下一轮优先回到被跳过项。当前 Design 与 User 实现，Route 1 不需要。新增 Route 若没有 durable retry stage，不应为了“统一”空实现计时轮询。

### 3.3 SourceRef 与 MaterialBundle

不同触发时机可以传入不同来源，但 detector 不应该为每种来源写一套逻辑。

统一做法：

```text
ContextEvent
  -> SourceCollector 收集 SourceRef
  -> 读取 / 解析 / hash / access check
  -> 生成 MaterialBundle
  -> Detector 按 material_type 消费材料
```

每条 route 必须在独立文档中声明自己的材料契约：

| 契约项 | 说明 |
|---|---|
| `event_type` | 触发该 route 的事件名。 |
| `source_types` | SourceCollector 允许收集的来源类型。 |
| `material_types` | MaterialBundle 中允许出现的材料类型。 |
| `detector_accepts` | 每个 detector 接受哪些 material_type。 |
| `read_boundary` | 允许读取的路径、权限和正文范围。 |
| `cache_boundary` | 允许写入的 runtime/cache 内容。 |

`SourceRef` 最小结构：

```json
{
  "source_type": "local_file",
  "uri": "D:/work/project/docs/plan.md",
  "source_display": "docs/plan.md",
  "owner_user_id": "gz1270",
  "access_status": "readable_now",
  "permission_hint": "",
  "metadata": {
    "workspace_id": "weiguang_server",
    "repo_fingerprint": "optional"
  }
}
```

`Material` 最小结构：

```json
{
  "material_id": "mat_001",
  "material_type": "route_specific_material",
  "source_ref": {
    "source_type": "local_file",
    "uri": "D:/work/project/docs/plan.md",
    "source_display": "docs/plan.md"
  },
  "text": "...",
  "content_hash": "sha256:...",
  "access_status": "readable_now",
  "created_at": "2026-07-07T20:00:00+08:00",
  "metadata": {
    "workspace_id": "weiguang_server",
    "event_type": "route_event_type"
  }
}
```

通用框架不规定具体 material_type。所有 material_type 都必须由各自 route 文档定义，不能在治理端模块里堆业务细节。

原则：

```text
Event 解决什么时候触发。
Material 解决不同输入来源兼容。
Detector 只消费统一材料，不关心材料来自初始化、路径传入还是任务完成。
RouteRule 根据 material_type、source、confidence、access_status 决定后续动作。
```

### 3.4 ExtractionContext

`ExtractionContext` 是一次事件处理里的临时参数包，不是要持久化的业务对象。

它只放本次识别需要的轻量事实：

| 字段 | 说明 |
|---|---|
| `workspace_path` | 当前项目路径 |
| `workspace_id` | 已启用 workspace ID |
| `project_id` | 已匹配或待建立的公共项目 ID |
| `git_remote` / `svn_url` | 项目指纹 |
| `identity` | 当前用户和设备 |
| `configured_roots` | 用户显式配置的个人资产目录 |
| `known_resources` | 已有本机 / 中央服 manifest 摘要 |
| `event` | 当前 `ContextEvent` |
| `materials` | 当前 `MaterialBundle` |
| `runtime_state` | detector / route / ability 运行态摘要 |

不放入 `ExtractionContext` 的内容：

```text
完整聊天记录。
大窗口语义聚类结果。
LLM 判断结果。
只服务单个 detector 的重型派生数据。
```

约束：

```text
ExtractionContext 不落库。
ExtractionContext 不保存长期状态。
ExtractionContext 不承载 LLM 判断结果。
Detector / RouteRule / Ability 通过它读取同一口径的事实，避免各自散落读取配置和路径。
```

### 3.5 ContextSignal

`SignalDetector` 的输出是 `ContextSignal`，不是 `Context Resource`。

最小结构：

```json
{
  "signal_key": "sig_001",
  "signal_type": "route_specific_signal",
  "confidence": 1.0,
  "material_id": "mat_001",
  "source_ref": {
    "source_type": "local_file",
    "source_display": "docs/plan.md"
  },
  "evidence": {
    "detector_key": "RouteSpecificDetector",
    "content_hash": "sha256:...",
    "access_status": "readable_now"
  }
}
```

Detector 注册表必须由 route 文档定义。通用框架只规定：Detector 输出的是带 evidence 的信号，不是最终资源，不允许直接写状态。

### 3.6 ExtractionRouteRule

RouteRule 负责把信号转成计划，不直接写文件。

RouteRule 在 route 文档中定义，通用框架只规定规则契约：

| 契约项 | 说明 |
|---|---|
| 匹配条件 | 基于 `ContextSignal`、`ExtractionContext`、material metadata、权限、风险和 runtime_state。 |
| 输出计划 | 生成 `ExtractionPlan`，声明 action、ability_key、payload 和 confidence。 |
| 写入边界 | 不直接写本机状态或中央服状态。 |
| LLM 边界 | LLM 不能决定顶层 dispatcher，也不能绕过 RouteRule 决定发布或权限。 |

RouteRule 可读取：

```text
ContextSignal
ExtractionContext
Material metadata
已有资源索引摘要
权限策略
风险等级
用户显式配置
runtime_state
```

RouteRule 不允许：

```text
读取任意未授权路径。
直接写本机状态或中央服状态。
让 LLM 决定是否发布共享资源。
```

### 3.7 ExtractionAbility 与 ContextEffect

Ability 执行计划，输出 Effect。

| Ability 类型 | 输入 | 输出 Effect |
|---|---|---|
| Manifest / Registry 类 | route signal + plan | `UpsertLocalResourceProjection` / `EnqueueArtifactRegistryCommand` / `EnqueueGeneratedRouteProposal` |
| Route hint 类 | route signal + plan | `AppendRouteHint` |
| 中央治理类 | 已固定的 command / proposal envelope | `EnqueueArtifactRegistryCommand` / `EnqueueGeneratedRouteProposal`；只入 durable outbox，不能直接改中央 head / grant / index |
| 缓存类 | 可重建摘要、feature 或 negative cache | `UpsertMaterialCache` / `UpsertSummaryCache` / `WriteNegativeCache` |
| runtime 类 | detector / route / ability 运行态变更 | `UpdateDetectorRuntime` / `UpdatePolicyRuntime` / `UpdateAbilityRuntime` |
| 日志类 | event、signal、plan、effect 摘要 | `AppendEventLog` |

Effect 由统一 `EffectApplier` 应用：

```text
Ability 不直接写文件。
EffectApplier 负责 schema / 权限复核、目标 store 事务、幂等 receipt 和审计。
跨 store 时每个目标先写 processing_unit receipt，公共 control DB 收齐后才推进 stage cursor。
搜索、读取、health 和 maintenance rebuild 不是 Route Effect，不得混入该提交链。
```

治理端可以产出中央治理类 Effect，但不在本机路由里执行 Central Steward LLM。中央服的分类、分流、去重和维护逻辑见 `02-中央服-目录资源与LLM治理.md`。

```text
Local Route / Ability
  -> EnqueueArtifactRegistryCommand / EnqueueGeneratedRouteProposal / AppendRouteHint
  -> Team Broker
  -> Central Steward LLM 在中央服侧治理
```

也就是说，本机治理端负责把材料、信号、计划和 Effect 交代清楚；中央服 LLM 负责服务器侧视图治理，二者不能混用权限边界。

---

## 4. 客户端 LLM 在路由框架中的边界

客户端 LLM / Client-side Extraction LLM 属于治理端路由框架。它运行在本机插件、Local Sidecar 或当前 Agent 可用模型侧，服务单次 `ContextEvent` 的本地识别、摘要、标签和证据整理。

它处理的是本机授权材料，不处理中央服已登记资源的全局分类。中央服资源治理仍由 `02-中央服-目录资源与LLM治理.md` 中的 Central Steward LLM 完成。

| 项 | 客户端 LLM 口径 |
|---|---|
| 运行位置 | Local Sidecar / Agent 插件进程 / 当前 Agent 可用模型 |
| 输入 | 当前 `ContextEvent` 的 `MaterialBundle`，且只能包含本机授权材料 |
| 输出 | `ContextSignal.evidence`、局部摘要、tags、intent、Ability 中间结果 |
| 典型用途 | 项目上下文资产治理时给 rule / skill / workflow / tooling 生成摘要、识别项目绑定证据、归一化资源类型 |
| 当前实现 | 已接入可选插件侧 LLM 预处理：优先复用已有 description，缺失时补 summary / tags / intents / examples / `project_context_role` / evidence；失败降级到确定性摘要。旧触发型实现不保留兼容。 |

客户端 LLM 可以参与：

```text
对本机 Material 做摘要。
从本机授权文本中抽取 tags、intents、examples 和 evidence。
辅助 Detector 生成 ContextSignal.evidence。
辅助 Ability 生成 manifest、route hint 或 steward hint 字段。
判断某个候选材料更像 project_rule / project_skill / project_workflow / project_tooling / uncertain_project_context。
```

客户端 LLM 不允许：

```text
读取未授权路径或同事机器内容。
决定本次事件应该跑哪些 detector / ability。
直接写本机状态、中央服 Registry 或 Team Broker 视图。
决定资源发布、公共项目建立或跨用户读取权限。
把 summary_only 伪装成 full_text。
长期保存完整聊天或完整项目原文。
调用或替代 Central Steward LLM。
```

如果某个 Detector / Ability 需要客户端 LLM，必须在对应 route 文档中声明 Prompt Context Contract：

| 项 | 说明 |
|---|---|
| `task` | 客户端 LLM 任务名和 schema 版本。 |
| `required_context` | 必须提供的数据，例如 Material 摘要、source metadata、workspace 指纹。 |
| `forbidden_context` | 禁止提供的数据，例如未授权路径、同事原文、完整私密聊天。 |
| `llm_decision_scope` | LLM 可以决定什么，例如 tags / intents / evidence draft。 |
| `engineering_decision_scope` | 工程必须提前决定什么，例如 event_type、detector、route rule、权限动作。 |
| `schema` | strict JSON / JSON Schema 输出。 |
| `post_validate` | 工程复核，失败则丢弃本次 LLM 输出并保留确定性结果。 |
| `fallback` | LLM 不可用、输出非法或 stale 时，route 继续使用确定性规则或写 pending hint。 |

客户端 LLM 和中央服 LLM 的配置完全分离。客户端只读取 `SHARED_CONTEXT_PLUGIN_LLM_*`，不读取其它命名空间或中央服配置：

```text
SHARED_CONTEXT_PLUGIN_LLM_ENABLED=auto     # auto 仅在 endpoint、model、key 全部可解析时启用
SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=
SHARED_CONTEXT_PLUGIN_LLM_MODEL=
SHARED_CONTEXT_PLUGIN_LLM_API_KEY=         # 可直接提供 key
SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV=     # 或填写保存 key 的环境变量名
SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS=8
```

`auto` 下配置不完整时关闭客户端 LLM，并继续使用对应 Route 的确定性结果；显式启用时配置不完整则启动失败并指出缺失项。两种情况都不尝试其它变量名。

## 5. 聊天记录策略

聊天材料统一进入 `conversation_governance.v7`，由 projection profile 注册 Route-owned history triage，不是每条 Route 自建 parser / scheduler：

| 来源 | 当前边界 |
|---|---|
| Native transcript Resolver | 只发现能用 workspace root、记录 cwd、repo fingerprint 或 Agent project binding 可靠归属的候选；每页最多 200 个，按 Route policy 限制 30 天 / 14 天窗口。 |
| Conversation Inbox | 通用 Hook 在事件节流前捕获 user、assistant final 和 compact summary；排除 reasoning、tool、patch 和过程播报，正文 14 天 retention。 |
| Route consumer | 每条 Route 有独立 adoption、projection profile、cursor、processing unit 和 outcome；共享 Source identity 不共享语义结论。 |

同一真实会话可能同时出现在 native history 和 Hook Inbox。公共 Runtime 必须先依据 `logical_conversation_identity_refs` 中可信的 opaque `native_transcript / session / window` ref，把这两种 surface 折叠成一个逻辑会话 cluster；source metadata 固定写入 `logical_conversation_cluster_ref`、`logical_conversation_cluster_basis`、`logical_conversation_cross_surface_verified` 与 `logical_conversation_cluster_alias_refs`。User projection / evidence 的 `cluster_id` 只取 opaque canonical cluster，并携带 `cluster_alias_refs`；“独立语境 / 两窗口”门槛只能按该 cluster 计数。可靠关联晚于 Evidence 时，公共 Runtime 产生 owner + workspace + Route 隔离的 durable repair，User Store 原子重映射 alias cluster、重算卡片门槛并幂等完成。这个去重只折叠同一会话的跨 surface 表示，不做全局 content dedupe：相同表达在两个独立任务中再次出现仍是两次真实观察。

缺少可信 actor、endpoint、speaker 或 workspace attribution 的记录不进入自动 User claim；读取失败不推进 cursor。Route 1 不读取聊天；Design 与 User 只消费各自授权窗口，不枚举全局聊天 corpus。原始聊天不会进入 ContextEvent、audit、diagnostic、Proposal 或中央服。

---

## 6. MCP 注册与安装更新

### 6.1 Codex

Codex 可通过 `config.toml` 配置本机 MCP 服务入口。正式实现中 MCP 应连接 Local Sidecar，而不是自己维护状态。

```toml
[mcp_servers.shared-context]
command = "shared-context-mcp"
args = []

[mcp_servers.shared-context.env]
SHARED_CONTEXT_HOME = "C:\\Users\\<user>\\.shared-context"
```

### 6.2 Cursor

Cursor 可在用户级 `~/.cursor/mcp.json` 中配置：

```json
{
  "mcpServers": {
    "shared-context": {
      "type": "stdio",
      "command": "shared-context-mcp",
      "args": []
    }
  }
}
```

### 6.3 为什么优先用户级 MCP

| 方式 | 适用 | 结论 |
|---|---|---|
| 用户级 MCP | 个人安装一次，多项目可用 | 推荐 |
| 项目级 MCP | 项目内固定工具，适合团队统一 | 可选 |
| 远程 HTTP MCP | 团队服务统一提供 | Team Broker 成熟后可用 |
| 插件内置 MCP | 产品成熟后分发 | 推荐最终形态之一 |

### 6.4 安装更新

| 操作 | 正式方案 |
|---|---|
| 安装 | Windows 安装脚本写入 Sidecar 和 Adapter/MCP 配置，并可后台启动中央 Broker 和本机 Sidecar；Python installer / `ctx mcp install` 只写配置和注册 MCP |
| 首次身份 | Agent 首次触发时提示，必要时弹 Windows 输入框 |
| 工作区启用 | 首次真实交互时询问，不在用户只是打开目录时打扰 |
| 更新 | 一键更新脚本或后台提示，展示当前版本和目标版本 |
| 清理 | 普通 reset 只清可重建派生状态，保留 Identity、Device、Workspace、LocalPolicies、配置、认证和业务工作区；disposable 中央清理需显式参数 |
| 诊断 | doctor 校验 Sidecar / Broker service、build、package 和完整 schema map；旧进程即使端口可连通也返回 `restart_required` |

---

## 7. CLI 命令边界

CLI 保留，但不作为日常上下文推荐入口。

| 命令 | 说明 |
|---|---|
| `ctx register` | 注册用户身份 |
| `ctx enable` | 启用当前工作区 |
| `ctx index` | 手动触发当前已启用 workspace 的 Route 1 索引刷新；不提供按路径直接登记 Artifact 的旧入口 |
| `ctx ready` | 检查 identity / workspace 是否就绪 |
| `ctx setup` | 注册身份、启用 workspace |
| `ctx shared-context` | 本地调试 shared-context 命令路由 |
| `ctx mcp install` | 注册 MCP 服务入口到 Codex / Cursor |
| `ctx mcp uninstall` | 移除 shared-context 自己写入的 MCP 注册 |
| `ctx service start/stop/status` | 后台启动、停止和查看中央 Broker / 本机 Sidecar |
| `ctx mcp status` | 检查 MCP 是否可用 |
| `ctx doctor` | 检查 Sidecar、Broker、路径、权限、队列、hash |
| `ctx inspect / check-access / read-resource --exact-selector <JSON\|@path>` | 调试搜索后的 exact 选择链；JSON 可直接传，`@path` 可从文件读取。中央资源不允许省略 selector。 |
| `ctx pack ... --exact-selector <JSON\|@path>` | 每个中央资源重复一次 selector；stale item 保留 skipped reason。 |
| `ctx config llm-budget unlimited` | 默认模式；继续记账和执行 deadline，但不按累计 calls / tokens 拒绝。 |
| `ctx config llm-budget limit ...` | 实时启用并设置 endpoint / workspace / explicit reserve 额度，无需删除预算代码或重启。 |
| `ctx dev reset` | 测试清理本机状态；带 `--all --remove-mcp` 时用于全量重测，不修改业务工作区 |

日常推荐和加载应由 Agent 通过 MCP 调用，而不是要求用户记住长命令。

---


