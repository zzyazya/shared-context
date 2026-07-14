# 中央服：目录、资源与 LLM 治理

> 来源：拆分前的 `../确定性上下文加载MVP技术方案.md` 对应章节  
> 说明：本文件保留原设计中的 Resource Manifest、Registry 目录、Owner-side read-through 和 Central Steward LLM 治理逻辑，并按中央服的数据治理路径重新编排。

---

中央服不是“把大家文件都收上来”的地方。外部源文件正文尽量留在 Git / SVN / workspace / owner 等事实来源；但经 Route 生成且没有独立事实源的正式资产，必须在现有上传权限允许时持久化完整正文和 revision，不能只留下本机 cache 或相对路径。

## 1. Context Resource 抽象

### 1.1 核心定义

```text
Context Resource = 可发现、可授权、可解析、可读取、可打包给 AI 的上下文资源。
```

外部事实型 Resource 不等于内容副本；生成型 Resource 的正式正文则是 Resource 自身的一部分。

```text
Resource Manifest 负责描述资源。
Resource Resolver 负责找到内容。
Content Reader 负责在授权后读取内容。
Context Pack 负责把内容交给 Agent。
```

### 1.2 Resource Manifest 数据结构

本方案中 `manifest` 是 `Resource Manifest` 的简称，不单独定义另一套 Manifest 结构。

```json
{
  "resource_id": "res_001",
  "resource_type": "personal_skill",
  "title": "方案对齐工作流",
  "description": "从产品愿景到方案文档，再到技术方案和任务书的对齐流程。",
  "owner_user_id": "gz1270",
  "space": "personal",
  "workspace_id": null,
  "visibility": "private | project | team",
  "source": {
    "source_type": "owner_local_file",
    "locator": "owner-local-resource-locator",
    "path_display": "个人 agent 资产：plan workflow",
    "repo_fingerprint": null,
    "relative_path": null,
    "owner_endpoint_id": "device_gz1270_pc",
    "last_known_hash": "sha256:...",
    "last_seen_at": "2026-07-07T10:00:00+08:00"
  },
  "content_strategy": {
    "mode": "source_read | owner_read_through | snapshot_authorized | reference_only",
    "snapshot_policy": "none | summary_only | approved_excerpt | full_snapshot",
    "max_bytes": 32768,
    "allowed_load_modes": ["summary", "full_text"]
  },
  "access": {
    "discover": ["user:gz1270"],
    "read": ["user:gz1270"],
    "publish_state": "private | shared | revoked",
    "permission_hint": "需要作者授权"
  },
  "content_index": {
    "summary": "适用于把模糊想法收敛成方案、技术路线和任务书。",
    "tags": ["product-plan", "tech-plan", "workflow"],
    "intents": ["方案整理", "任务拆解", "技术对齐"],
    "examples": ["帮我把这个想法整理成技术方案"]
  },
  "quality": {
    "confidence": 0.84,
    "review_state": "auto | user_confirmed | deprecated",
    "last_verified_at": "2026-07-07T10:00:00+08:00"
  }
}
```

### 1.3 关键字段解释

| 字段 | 说明 |
|---|---|
| `resource_id` | 外部访问的唯一 ID，read-through 只能按 ID 读取 |
| `resource_type` | rule / skill / workflow / artifact / methodology / progress_signal 等 |
| `space` | personal / workspace / project / team / external |
| `source.locator` | 内部定位符，不直接暴露为可读路径 |
| `source.path_display` | 给用户看的来源说明，不是读取授权 |
| `content_strategy.mode` | 内容读取策略 |
| `access.discover` | 谁能发现该 Resource Manifest |
| `access.read` | 谁能读取正文 |
| `content_index` | 用于搜索、推荐和重排的轻量信息 |
| `quality.review_state` | 是否经过用户或 owner 确认 |

内容策略口径：

| mode | 适用对象 | 读取事实源 |
|---|---|---|
| `source_read` | 当前工作区、Git / SVN 或其它可直接解析的外部文件 | repo fingerprint + relative path 或原生文件工具。 |
| `owner_read_through` | 只存在 owner 设备的外部文件 | Broker 按 resource_id 转发到 owner Sidecar。 |
| `snapshot_authorized` | 授权摘要 / 精选片段，以及没有外部事实源的正式生成资产 | 中央持久化 snapshot；生成资产可以是 `full_snapshot`。 |
| `reference_only` | 只允许发现和查看摘要的资源 | 不提供正文。 |

---

## 2. 共享仓库与 Registry 存储边界

### 2.1 基本原则

共享仓库不应该变成“所有人的本地文件副本仓库”，也不应该变成“每个项目公共文件的二次正文仓库”。

正式定位是：

```text
Differentiated Context Registry
  + Team-owned Cross-project Capability Repository
  + Access / Audit / Central Search Index
```

它服务三个产品目标：

| 目标 | 说明 |
|---|---|
| 上传时好归类 | 资源进入中央服时，能快速判断是项目视图、用户视图还是团队能力视图。 |
| 使用时好召回 | Agent 请求上下文时，不需要扫全库，只查相关索引和小切片。 |
| LLM 好处理 | Central Steward LLM 只处理项目、人、能力、route hint 和 steward action 等小片段，不直接面对混乱全量目录。 |

关键约束：

```text
项目 / 个人源文件不在中央服目录里。
中央服保存 Manifest、视图、索引、审计、steward action 和必要摘要。
LLM 生成且无外部事实源的正式 Route 资产，保存完整正文、latest pointer 和不可变 revision。
原始聊天、LLM 思维链和完整文件 diff 不进入中央服。
```

### 2.2 中央服目录视图

中央服建议按总事实层和查询视图层理解：

```text
总事实层：标准 Resource Manifest / Audit / Steward Action
查询视图层：按项目、按人、按能力、按时间组织的小切片
```

一级目录建议：

```text
team-broker/
  overview/
  resources/
  projects/
  users/
  capabilities/
  timeline/
  indexes/
  audit.jsonl
```

| 目录 | 产品问题 | 保存内容 |
|---|---|---|
| `overview/` | 中央服整体有哪些项目、用户、能力和近期治理动作。 | 面向人和 LLM 的轻量总览。 |
| `resources/` | 哪些差异化上下文已经成为正式 Resource。 | 标准 Resource Manifest；不保存项目源文件正文，但 `resources/generated/` 可保存已授权的正式生成资产正文和 revision。 |
| `projects/` | 项目 a1 有哪些规则、skill、经验、设计思考和路由。 | 项目维度视图，当前包含 private / public project identity、repo fingerprint、负责人和 official resource id；独立 route config 结构待补，项目资源切片主要在 `indexes/search/by_project`。 |
| `users/` | 用户 A 有哪些能力、artifact、方法论、项目贡献。 | 用户维度视图，不保存用户本机全文。 |
| `capabilities/` | 有哪些跨项目可复用能力。 | 团队能力、按类型组织的能力索引。 |
| `timeline/` | 最近新增、变更、维护任务和不确定分流记录是什么。 | steward action、risk hint、维护任务和按时间分片的变更视图。 |
| `indexes/` | 系统快速召回需要哪些倒排索引和 compact search docs。 | `search/docs/*.jsonl`、by_project、by_user、by_tag、by_intent、by_type、by_question_type；倒排索引只存 ID 或薄候选，不重复完整 manifest。 |

生成型资源复用 `resources/`，不新增中央顶层目录：

```text
resources/{resource_id}.json
resources/generated/{resource_id}/latest.md
resources/generated/{resource_id}/revisions/{revision}-{content_hash}.md
timeline/resource_revisions/{resource_id}/{revision}.json
```

当前正式代码只实现 Manifest 和 authorized summary；`full_snapshot` 仍然退化为 summary。以上完整生成正文、不可变 revision、latest pointer 和中央直接读取属于 Design Evolution Route 的待实现改造。

### 2.2.1 使用端搜索目录结构

正式搜索闭环见 `08-中央搜索与使用端召回闭环.md`。中央服目录结构不能只服务“看起来分类清楚”，还必须直接服务使用端搜索。

正式结构分三层：

```text
事实层：resources / projects / users / capabilities / timeline / audit
视图层：项目、人、能力的可读切片
搜索层：compact search docs + 倒排索引 + /resources/search
```

推荐搜索目录：

```text
indexes/
  search/
    current.json
    generations/
      {catalog_version}-{permission_version}/
        version.json
        docs/
        by_project/
        by_user/
        by_type/
        by_tag/
        by_intent/
        by_question_type/
        by_design_object/
        lexical/
          terms/
          entities/
          stats.json
        aliases.json
        stats.json
```

关键原则：

| 原则 | 说明 |
|---|---|
| 完整 manifest 只在 `resources/` | 搜索索引不重复保存完整 manifest，避免某个 tag / intent JSON 无限膨胀。 |
| search doc 一行一个资源 | `docs/*.jsonl` 保存 compact search doc，可分片重建。 |
| 倒排索引只保存 ID | by_project / by_user / by_type / by_tag / by_intent / by_question_type 存 resource_id、score hint 和版本。 |
| 使用端主路径是 `/resources/search` | 正式实现不提供 `/resources/list` 作为搜索或诊断入口；轻量版本探针使用 `/resources/search-meta`。 |
| 权限先于 rerank | 不可发现资源不能进入候选集，也不能进入 LLM rerank。 |
| generation 原子切换 | 后台构建和校验完整 generation 后才替换 `current.json`；使用端不会读到 clear/rebuild 的中间状态。 |
| 候选优先 hydrate | 每个搜索请求先读倒排和已加载 compact snapshot，再按 resource_id 读取有界 Manifest；不能逐请求 `list_resources()` 或扫描全部 docs。 |

Compact search doc 字段：

| 字段 | 用途 |
|---|---|
| `resource_id`、`title`、`resource_type` | 候选展示和类型召回。 |
| `view_route`、`project_ids`、`owner_user_id` | 项目、人、能力视图召回。 |
| `summary_short`、`tags`、`intents`、`examples` | 自然语言搜索和 rerank。 |
| `entities`、`question_types` | 支持“工程规范”“某人看法”“设计原因”“能力搜索”等真实问题入口。 |
| `discover_principals`、`read_principals` | 搜索前权限过滤和 access_status 计算。 |
| `quality`、`risk_flags`、`updated_at` | 排序、降权和新鲜度。 |

### 2.3 存储分层

| 存储内容 | 是否存原文 | 说明 |
|---|---:|---|
| 个人确定性能力 manifest | 否 | 用户自己的 rule / skill / agent / workflow，默认 private |
| 用户最终方案 artifact manifest | 否 | 只存 locator、hash、summary、access |
| 作者确认过的摘要快照 | 是，摘要 | 不可访问时可展示低风险摘要，必须由作者确认 |
| 作者确认过的精选片段 | 可选 | 必须明确授权，带版本和来源 |
| 团队跨项目通用能力 | 是 | 团队仓库是事实来源 |
| 用户方法论卡 | 否，默认 manifest + summary | 从多样本蒸馏；当前路线冻结，后续由本机策略控制 |
| Design Evolution Note | 是，完整生成正文 | 它没有可回源的项目文件；保存最新正文和每个正式 revision，不保存原始聊天或思维链 |
| 项目公共 rules / skills / docs | 否 | 项目仓库是事实来源，不重复复制；public project 只保存项目身份和索引 |
| 完整聊天记录 | 否 | 不进入 Registry |
| 本地文件绝对路径 | 不公开 | 只存在 owner 本机内部映射 |
| Embedding 向量 | 可存 | 必须和权限过滤绑定 |

最终方案 Artifact 只来源于 Agent Hook / transcript 中可验证的 `.md/.mdc` 创建或修改操作，不通过中央服或本机全局扫描发现。批量分类器先识别父对象：只有产品 / 主要能力、系统 / 框架 / 跨模块约束和整体视觉系统采用独立 `resource_type=design_artifact`；具体路由、组件、动效等写入父对象 `artifact_members`。独立 Artifact 与 canonical `design_evolution` 通过 `by_design_object` 关联，child member 通过 `by_artifact_member` 回到父对象和相对路径；中央不复制 Artifact 原文。

Design Proposal 的 related canonical 候选必须先由工程层按现有权限维度隔离，再交给中央 LLM：项目共享对象只和同项目共享对象归并；个人 / 私有对象只在同 owner 内归并。名称、领域和 scope 相似不能绕过 ACL，也不新增新的授权状态。

Design Route 的中央写入口不兼容旧的本地 Note 直发：客户端只能提交 `design_change_proposal.v1`，`central_canonical_revision` 只能由中央 Proposal worker 通过 Registry 内部接口写入。旧 one-pass payload、仅含 `artifact_refs` 的 member fallback 和旧 generated revision 直发请求直接拒绝，不设置迁移分支。

### 2.4 项目公共内容处理原则

| 场景 | 处理方式 |
|---|---|
| 当前用户正在某项目中开发 | 当前 Agent 直接用原生文件工具读取本地 checkout；Local Sidecar 只生成 manifest、summary、hash、relative path 等索引治理信息 |
| 项目 rules 是所有开发者必须拉取的内容 | 不写入团队 Registry |
| 用户未拉取项目却要参考该项目经验 | 创建跨项目引用或团队确认摘要 |
| 项目经验被抽象为通用 checklist | 作为团队跨项目能力进入团队仓库 |
| 某同事写了个人方案文档 | 作为该用户 artifact manifest 登记，不复制整个项目文档 |

### 2.5 路由示例文档

具体 route 不在中央服模块展开。中央服模块只保留目录、Manifest、权限、缓存和通用路由框架需要依赖的存储边界；每条 route 的触发、材料、detector、route rule、ability/effect 和验收点写入独立文档。

| Route | 独立文档 | 状态 |
|---|---|---|
| Route 1：项目上下文资产治理 | `routes/route-1-project-context-assets.md` | 已落地；中央服接收 manifest-only 和 route hint，不接收源文件正文 |
| 用户蒸馏 route | `routes/route-user-distillation.md` | 已有方案；默认不读全量聊天，不保存 raw prompt |
| 产品 / 技术设计理念 route | `routes/route-design-thinking.md` | 已落地；本地提交有界 Proposal，中央跨窗口 / Agent 维护 canonical Note，不接收原始聊天或项目源文档正文 |
| 进度统计 route | `routes/route-progress-statistics.md` | 已有方案；默认本机保存，共享需确认，不能做人效监控 |

中央服对四条 Route 的落盘口径：

| Route | 中央服结构 | LLM 治理对象 | 快速搜索索引 |
|---|---|---|---|
| `project_context_assets` | `resources/` + project / user / capability view；不新增独立仓库。 | 项目上下文 manifest、project_context_role、route hint。 | `by_project`、`by_type`、`by_tag`、`by_intent`、`lexical`。 |
| `user_distillation` | `users/{user_id}/method_lens/`，确认可复用后进入 `capabilities/methods/`。 | 用户确认共享的方法卡摘要，不含聊天原文。 | `by_user`、`by_type/user_method_card`、`by_tag`、`by_intent`。 |
| `design_thinking` | `proposals/design-thinking/` + canonical `resources/{resource_id}.json` + `resources/generated/{resource_id}/` 完整正文 / revisions；project / user / capability 只作为视图。 | 本地 Proposal、当前 canonical Note、compact artifact members；跨窗口 / Agent 合并，不读取原始聊天。 | `by_project`、`by_user`、`by_type/design_evolution`、`by_question_type`、`by_design_object`、`by_artifact_member`、`lexical/entities`。 |
| `progress_statistics` | `projects/{project_id}/progress/current.json`、snapshots、items、blockers、risks。 | 用户确认共享的 progress snapshot 和 compact items。 | `by_project`、`by_status`、`by_type/progress_snapshot`、`lexical`。 |

Central Steward LLM 是中央服治理流程，不是 Route。它消费各 Route 产出的 manifest、summary、tags、route hint、quality signal，以及工程层按候选和片段上限提供的已授权生成内容，负责视图分流、风险、去重和维护建议；它不直接读取项目源文件、用户私有外部正文或聊天原文。

### 2.6 Resource Manifest 示例

```json
{
  "resource_id": "res_gz1001_product_review_checklist",
  "resource_type": "skill",
  "title": "张三的产品评审 Checklist",
  "description": "用于需求评审时检查目标、边界、异常态和验收口径。",
  "owner_user_id": "gz1001",
  "space": "personal",
  "workspace_id": null,
  "visibility": "project",
  "source": {
    "source_type": "owner_local_file",
    "locator": "owner-local-resource-locator",
    "path_display": "个人能力文件：产品评审 Checklist",
    "repo_fingerprint": null,
    "relative_path": null,
    "owner_endpoint_id": "device_gz1001_pc",
    "last_known_hash": "sha256:abc",
    "last_seen_at": "2026-07-07T10:00:00+08:00"
  },
  "content_strategy": {
    "mode": "owner_read_through",
    "snapshot_policy": "summary_only",
    "max_bytes": 32768,
    "allowed_load_modes": ["summary", "full_text"]
  },
  "access": {
    "discover": ["project:weiguang"],
    "read": ["project:weiguang"],
    "publish_state": "shared",
    "permission_hint": "需要作者在线或授权摘要快照"
  },
  "content_index": {
    "summary": "用于需求评审时检查目标、边界、异常态和验收口径。",
    "tags": ["product-review", "checklist"],
    "intents": ["需求评审", "方案澄清", "验收标准"],
    "examples": ["帮我检查这个需求方案的边界和验收口径"]
  },
  "quality": {
    "confidence": 0.86,
    "review_state": "user_confirmed",
    "last_verified_at": "2026-07-07T10:00:00+08:00"
  }
}
```

注意：

- `path_display` 只是展示说明，不是可读取路径。
- 调用方不能传任意路径让作者插件读取。
- 真正读取必须通过 `resource_id`，由作者本机 Sidecar 映射到本地 allowlist。

### 2.7 为什么不持续上传

如果资源本来就在 Git / SVN / 云文档 / 作者本机，系统不应该因为每次修改都上传一份副本。

这一原则不适用于 `design_evolution` 等正式生成资产：它们没有另一个可靠事实源，用户清理 cache 或换设备后无法重新得到完全相同的 LLM 输出。因此每次正式 revision 必须持久化完整生成正文；这不是复制项目文件，而是在保存系统自己生成的资源。

正确策略：

```text
平时只维护 manifest、hash、summary、tags、access_status。
真正需要加载时再 source_read / owner_read_through / snapshot_authorized。
读取后将本次 hash、来源、时间写入审计。

正式生成资产：先写完整不可变 revision，再更新 latest Manifest 和 compact search doc。
```

这样可以避免：

| 问题 | 避免方式 |
|---|---|
| 用户修改文件后系统不断上传 | 不上传原文，只更新 hash 或等待使用时读取 |
| 中心仓库副本过期 | 内容从事实来源读取 |
| 个人文件被默认集中保存 | 只保存索引和授权摘要 |
| token 和存储成本失控 | 只有使用时才读取和打包 |

---

## 3. Owner-side Read-through 设计

### 3.1 能力边界

B 用户不能直接读取 A 用户电脑文件。

只能通过：

```text
B Agent
  -> B Local Sidecar
  -> Team Broker 鉴权和转发
  -> A Local Sidecar 按 resource_id 只读读取 allowlist 资源
  -> 返回内容 / 摘要 / 拒绝原因
```

### 3.2 时序

```mermaid
sequenceDiagram
    participant B as B 用户 Agent
    participant BM as B 本机 Sidecar
    participant S as Team Broker
    participant AM as A 本机 Sidecar
    participant FS as A 本机事实来源

    B->>BM: get_context_pack(res_a_skill)
    BM->>S: 请求读取 res_a_skill
    S->>S: 校验 B 是否有权限
    S->>AM: read_resource_content(resource_id, nonce)
    AM->>AM: 校验 owner allowlist 和文件边界
    AM->>FS: 只读读取已登记资源
    FS-->>AM: content + hash
    AM-->>S: content / summary / denied + audit
    S-->>BM: Context Pack payload
    BM-->>B: MCP 工具结果进入对话
```

### 3.3 Owner Sidecar 允许的工具

| 工具 | 说明 |
|---|---|
| `describe_resource(resource_id)` | 返回标题、摘要、hash、大小、更新时间 |
| `read_resource_content(resource_id, load_mode)` | 读取已登记资源内容 |
| `read_resource_slice(resource_id, operation, query, start_line, line_count)` | 只在已登记资源内做摘要、搜索或行范围读取 |
| `get_resource_hash(resource_id)` | 返回当前 hash，用于新鲜度校验 |

不允许：

| 禁止能力 | 原因 |
|---|---|
| 按任意路径读取 | 会变成远程文件浏览器 |
| 写文件、改文件、删文件 | 不是本产品目标 |
| 列目录 | 容易泄露作者本机结构 |
| 执行命令 | 权限风险过高 |
| 读取未登记资源 | 绕过授权 |
| 返回完整聊天记录 | 风险高且不必要 |

### 3.4 安全约束

| 约束 | 要求 |
|---|---|
| 资源 ID 而非路径 | 外部请求只能传 `resource_id` |
| 本机 allowlist | `resource_id` 必须映射到 owner 本机已授权资源 |
| 路径归一化 | 解析后必须落在启用项目或个人授权目录内 |
| 禁止路径穿越 | 拒绝 `../`、软链接逃逸、网络盘未授权位置 |
| 文件类型白名单 | 只允许 md、mdc、txt、json、yaml 等文本资源 |
| 大小限制 | 默认单文件限制大小，超出走摘要或分块 |
| 敏感信息扫描 | 命中密钥、token、账号等风险时拒绝或脱敏 |
| 只读进程权限 | Sidecar 不提供写能力 |
| 审计日志 | 记录谁在何时读取哪个资源、hash 是什么 |
| owner 开关 | owner 可随时关闭 read-through |
| 授权过期 | 长期授权必须有过期或重新确认机制 |

### 3.5 可用性边界

| 风险 | 处理 |
|---|---|
| owner 电脑不在线 | 返回 `owner_offline`，使用摘要或发起请求 |
| owner 关闭插件 | 返回 `owner_unavailable` |
| 文件已删除或移动 | 返回 `missing`，提示 owner 维护 |
| 文件已变更 | 返回新 hash，并在 Context Pack 标明版本 |
| 当前用户无权限 | 返回 `forbidden` 或 `needs_permission` |
| 内容与当前项目版本不一致 | 降权展示，提示确认适用范围 |

---

## 4. Central Steward LLM 治理逻辑

Central Steward LLM 是中央服智能仓库管理员。它只运行在 Team Broker / Central Server 侧，处理中央服已经接收到的 Resource Manifest、route hint、项目 / 用户 / 能力视图小切片和授权摘要；客户端本机材料的识别与摘要属于 `01-治理端-MCP与路由框架.md` 中的客户端 LLM。

中央服 LLM 不应成为逐文件正文摘要器。客户端应尽量在本机授权边界内先完成 summary、tags、intents、examples、`project_context_role` 和 evidence 预处理；中央服收到这些 manifest 字段后，只做治理级校正、视图分流、重复识别、风险判断、推荐理由和维护任务。

### 4.1 定位与边界

Central Steward LLM 可以参与：

```text
基于客户端预处理字段做治理级摘要校正。
tags / intents / examples 归一。
项目 / 用户 / 能力视图分流。
重复能力识别、风险提示、冲突提示。
团队能力沉淀建议。
使用端 top K compact candidates rerank 和 recommend_reason。
对难解析问题可后续补 `search_query_plan` 辅助；当前 query plan 由工程确定性规则承担。
定时维护中的归类、过期、合并、废弃建议。
```

Central Steward LLM 不允许：

```text
做客户端顶层 dispatcher，决定本机事件应该跑哪些 detector / ability。
读取未授权本机正文。
直接发布 Context Resource。
直接决定 discover / read / publish / revoke 权限。
扫描完整 resources 目录或某个大 JSON 做全库搜索。
读取资源正文参与推荐重排。
绕过工程层 schema 校验、权限边界、落盘和审计。
确认公共项目身份；公共项目必须由项目负责人显式确认。
```

工程层必须保留确定性职责：

| 工程层职责 | Central Steward LLM 职责 |
|---|---|
| event_type、detector 注册表、route rule、ability 选择 | 不参与客户端顶层分发。 |
| resource_id、hash、owner、workspace、project、权限、状态机 | 摘要、标签、意图、语义分类、推荐理由。 |
| 文件锁、原子写、审计日志、tombstone、EffectApplier | 维护建议、合并建议、废弃建议。 |
| PolicyGate 判断 discover / read / publish / revoke | 判断资源是否值得推荐、是否疑似重复或存在风险。 |
| project maintainer 确认公共项目身份 | 输出 project_match_hint，不直接确认公共项目。 |
| `/resources/search` 的权限过滤、倒排召回、top K 截断 | 对 top K compact candidates 做语义重排和推荐理由。 |

### 4.2 当前实现的治理流程

当前代码中，资源发布进入中央服后，默认走“发布快路径”，不在用户启用项目或资源发布请求里同步等待 Central Steward LLM。发布接口只做工程去重、manifest 写入、授权摘要快照、搜索索引和维护任务入队；Central Steward LLM 通过中央维护队列异步治理。只有诊断或专门测试场景显式设置 `SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH=1` 时，才允许发布接口同步执行分类。

```text
publish_resource / upsert_resource
  -> 写入 actor 用户视图
  -> 工程去重：resource_id / owner_asset_key / project_asset_key / hash
  -> 写 Resource Manifest、authorized summary snapshot、asset key index
  -> rebuild_indexes / rebuild_overview
  -> 若需要语义治理：标记 central_steward_status=pending
  -> 工程层写入临时 central_view_route：明显 workflow/skill 先进 capabilities，规则/规范/项目适配先进 projects，不明确资源进 users
  -> 写 timeline/steward_actions: llm_deferred_to_maintenance
  -> 写 timeline/maintenance_jobs: central_steward_retry_classification
  -> 立即返回发布结果
  -> 后台维护触发 run_central_maintenance
  -> 工程层优先处理明显可直分资源，必要时批量调用 Central Steward LLM
  -> central_steward_json("classify_resources_batch", steward_batch_payload)
  -> 对每个 decision 逐条 validate_steward_decision(raw_decision)
  -> 低置信度 / schema 非法继续 pending，等待后续重试
  -> 高置信度时应用 summary / tags / intents / examples / view_route / confidence / 推荐理由 / 适用边界
  -> 写 Resource Manifest
  -> 同步 capabilities 视图和 authorized summary snapshot
  -> rebuild_indexes / rebuild_overview
```

其中 `steward_batch_payload` 只包含安全元数据和轻量候选，不包含文件正文。中央服 LLM 的输入必须有明确预算：

| 输入片段 | 内容 |
|---|---|
| `resources[]` | 每个待治理资源的 resource_id、resource_type、title、description、owner、space、visibility、workspace_id。 |
| `source` | source_type、relative_path、path_display、repo_fingerprint、metadata；不提供远端绝对路径读取能力。 |
| `content_index` | 本机预处理后的 summary、tags、intents、最多 3 个 examples。 |
| `source.metadata.local_preprocess` | 插件侧 LLM 或确定性预处理状态、`project_context_role`、项目绑定证据和安全边界说明。 |
| `quality` | confidence、review_state、last_verified_at 等质量字段。 |
| `access` | discover、read、publish_state；用于上下文判断，不由 LLM 改权限。 |
| `matched_project` | 工程层已经匹配到的项目视图摘要。 |
| `known_projects` | 当前中央服项目视图摘要。 |
| `related_resources` | 按项目、用户、类型、标签、意图和文本重叠筛出的 ultra-compact 相关候选；默认只取强相关少量候选，不能固定塞 50 条厚 catalog entry。 |
| `resource_type_guidelines` | rule、skill、workflow、artifact、methodology、context_note 等类型的分流准则。 |
| `view_route_guidelines` | `projects`、`users`、`capabilities` 的判定准则。 |
| `engineering_boundaries` | allowed_view_routes、公共项目需要负责人确认、不可读源文件正文、低置信度阈值、风险提示不改权限等硬边界。 |

批量治理原则：

| 原则 | 说明 |
|---|---|
| 不读全文 | Central Steward 只看 manifest 和客户端预处理字段；正文读取只发生在用户明确 read / pack 且权限通过之后。 |
| 不重复塞上下文 | 同一批资源共享 related candidates、project hints 和治理规则，不为每个资源重复携带同一批相关资源。 |
| 小候选 | related candidates 使用 ultra-compact entry：resource_id、title、resource_type、view_route、summary_short、tags、intents、quality、risk_flags。 |
| 工程先缩小 | 候选由工程倒排索引和相似度先筛，LLM 不扫描 resources 目录和大 JSON。 |
| 明显直分 | workflow / skill / 标题或意图明显是工作流、方法论、demo、MVP、研究、学习、拆解的资源可由工程优先建议 capabilities；LLM 负责治理级校正。 |
| 批量逐条落盘 | LLM 可以一次输出多个 decision，但每条 decision 必须独立 schema 校验、工程纠偏、权限边界校验和审计落盘；一条失败不拖累整批。 |
| 目录不空等 LLM | `central_steward_status=pending` 只表示中央治理未完成，不表示资源不可被发现；工程临时视图必须先让 `projects/`、`capabilities/` 和搜索索引可用。 |

单资源兼容输出仍是 JSON 对象；批量输出使用 `decisions[]`：

```json
{
  "schema_version": "central_steward.v2",
  "decisions": [
    {
      "resource_id": "res_xxx",
      "schema_version": "central_steward.v2",
      "summary": "string",
      "tags": ["string"],
      "intents": ["string"],
      "examples": ["string"],
      "view_route": "projects|users|capabilities",
      "reason": "string",
      "recommend_reason": "string",
      "applicability": ["string"],
      "anti_applicability": ["string"],
      "risk_flags": ["string"],
      "confidence": 0.82,
      "maintenance_actions": [
        {
          "action_type": "review|merge|deprecate|refresh|promote|split|owner_confirm",
          "reason": "string",
          "priority": "low|normal|high"
        }
      ],
      "duplicate_hint": {
        "resource_ids": ["string"],
        "confidence": 0.7,
        "reason": "string"
      }
    }
  ]
}
```

单资源 decision 允许字段为：

```json
{
  "schema_version": "central_steward.v2",
  "summary": "string",
  "tags": ["string"],
  "intents": ["string"],
  "examples": ["string"],
  "view_route": "projects|users|capabilities",
  "reason": "string",
  "recommend_reason": "string",
  "applicability": ["string"],
  "anti_applicability": ["string"],
  "risk_flags": ["string"],
  "confidence": 0.82,
  "maintenance_actions": [
    {
      "action_type": "review|merge|deprecate|refresh|promote|split|owner_confirm",
      "reason": "string",
      "priority": "low|normal|high"
    }
  ],
  "duplicate_hint": {
    "resource_ids": ["string"],
    "confidence": 0.7,
    "reason": "string"
  }
}
```

Central Steward LLM 的环境变量：

| 变量 | 说明 |
|---|---|
| `SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT` | Chat Completions 兼容服务地址。可填基础地址，例如 `https://xxx/api`；程序会自动请求 `https://xxx/api/chat/completions`。也可直接填完整的 `.../chat/completions`。 |
| `SHARED_CONTEXT_CENTRAL_LLM_MODEL` | 中央服 LLM 使用的模型名，默认读取 `CHAT_MODEL`，再默认到 `gpt-5.5`。 |
| `SHARED_CONTEXT_CENTRAL_LLM_API_KEY` | 直接提供中央服 LLM key，优先级最高。 |
| `SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV` | 指定从哪个环境变量读取 key，默认是 `CHAT_API_KEY`。 |
| `SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH` | 默认 `0`。发布 / 启用项目不等待 Central Steward LLM；设置为 `1` 仅用于诊断或同步分类测试。 |
| `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE` | 默认 `3`。一次 Central Steward LLM 批量治理的 pending 资源上限；只批量传 manifest 摘要、标签、意图和轻量相关候选，不传正文。 |
| `CHAT_ENDPOINT` / `CHAT_MODEL` / `CHAT_API_KEY` | 兼容旧配置；没有 `SHARED_CONTEXT_CENTRAL_LLM_*` 时会回退读取。 |

诊断命令：

```powershell
ctx doctor --check-llm
```

`--check-llm` 会真实调用一次 Central Steward LLM。没有 key 时不会发请求，只会显示 `api_key_missing`；有 key 时会返回 `connection.status=ok` 或具体失败原因。

维护队列执行命令：

```powershell
ctx maintenance run --limit 20
```

该命令会请求中央服处理 `timeline/maintenance_jobs` 中的 queued / retryable 任务：pending 重试会重新进入 Central Steward 分类；merge proposal、official resource candidate 和高风险复核只会物化为 steward action 或 proposal，不会自动合并资源、废弃资源或加入官方资源集。

维护队列必须先处理 `central_steward_retry_classification`，再处理 merge / risk / owner_confirm / promote / refresh 等二级治理建议。原因是分类重试直接决定 `projects`、`users`、`capabilities` 这些使用端视图是否完整；如果先处理二级建议，用户启用项目后可能已经上传了资源，但 `capabilities/` 仍长期为空或不完整。分类重试任务按资源去重，同一 `resource_id` 只保留一个活动重试任务；资源已 classified 后，历史重复 retry job 标记为 completed / superseded。多个 pending retry 应尽量批量治理，批量大小受 `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE` 和 payload 预算控制；超时或超预算时自动拆批，最终可以退回单资源治理。

如果 Central Steward LLM 暂时不可用、超时、低置信或返回非法 schema，资源仍保持 `central_steward_status=pending`，但 `central_view_route` 使用工程临时视图，不再写成旧的 pending 专用视图。这样启用项目后用户能立刻看到能力和项目视图；LLM 后续成功时再把临时视图升级为治理后的最终视图。

### 4.3 工程层校验与应用

Central Steward LLM 的输出不会直接落盘，必须先经过工程层校验：

| 校验项 | 当前行为 |
|---|---|
| JSON 对象 | 非对象或无法解析时进入 pending。 |
| `summary` | 必填，空值进入 pending。 |
| `reason` | 必填，空值进入 pending。 |
| `view_route` | 必须是 `projects`、`users`、`capabilities`。 |
| `confidence` | 必须是 number，并被限制在 `0.1` 到 `0.95`。 |
| 低置信度 | 低于 `0.45` 不自动应用，进入 `llm_low_confidence` pending。 |
| `tags` / `intents` / `examples` / `risk_flags` / 适用边界 | 统一去重、截断并限制数量。 |
| `maintenance_actions` | 转成结构化 action，限制 action_type 和 priority。 |
| `duplicate_hint` | 必须有 resource_ids、reason 和可用 confidence；resource_ids 必须来自现有资源，否则过滤。 |

通过校验后，工程层应用这些结果：

| LLM 输出 | 工程层应用 |
|---|---|
| `summary` | 覆盖 `resource.content_index.summary`。 |
| `tags` | 覆盖 `resource.content_index.tags`。 |
| `intents` | 覆盖 `resource.content_index.intents`。 |
| `examples` | 如果模型输出非空 examples，则覆盖 `resource.content_index.examples`。 |
| `confidence` | 写入 `resource.quality.confidence`。 |
| `view_route=projects` | 写入项目视图；若能从 workspace_id / repo_fingerprint 建立项目身份，可自动创建 private project view。 |
| `view_route=capabilities` | 将资源视为团队能力，写入 capabilities 视图。 |
| `view_route=users` | 保留在用户视图，不进入项目或团队能力视图。 |
| `recommend_reason` | 写入 `central_recommend_reason`，使用端推荐理由优先采用它。 |
| `applicability` / `anti_applicability` | 写入资源 metadata，并进入 compact search doc / 推荐候选 payload。 |
| `risk_flags` | 写 steward action 和 `central_steward_risk_review` 维护任务；使用端推荐会降权并按风险要求确认，高风险资源会阻断非摘要读取和 snapshot 兜底，不直接改权限。 |
| `duplicate_hint` | 过滤不存在资源后写 steward action，并生成带 alias / supersedes / tombstone candidate 的 `central_steward_merge_proposal` 维护任务；不自动合并资源。 |
| `maintenance_actions` | 结构化写 steward action，并生成 `central_steward_action_*` 维护任务。 |

如果模型请求 `projects`，但工程层无法建立项目身份，`route_guard` 会把资源降回 `users` 视图，并追加风险标记：

```text
project_identity_required_for_project_view
```

这保证了 Central Steward LLM 不能凭语义想象创建项目事实。

### 4.4 落盘结果

一次成功治理会产生这些中央服结果：

| 结果 | 说明 |
|---|---|
| Resource Manifest | 更新 summary、tags、intents、confidence、central_view_route、central_view_reason。 |
| Resource Metadata | 更新 schema_version、central_recommend_reason、central_applicability、central_anti_applicability、central_risk_flags。 |
| `timeline/steward_actions` | 写入 `llm_classification` 和 `rerank`，必要时写 `route_guard`、`capability_promotion`、`risk_hint`、`duplicate_hint`、`maintenance_action`。 |
| `timeline/maintenance_jobs` | 写入风险复核、重复合并 proposal、官方资源候选、结构化维护动作和 pending 重试任务。 |
| `capabilities/` | 仅当 `central_view_route=capabilities` 时同步能力记录。 |
| `resources/authorized_summaries` | 如果 snapshot policy 允许，并且 summary 存在，写授权摘要快照。 |
| `indexes/search/docs/*.jsonl` | 写 compact search doc，一行一个资源，可分片重建。 |
| `indexes/search/by_project` | 当资源匹配项目视图、workspace_id 或 official resource 时重建。 |
| `indexes/search/by_user` | 按 owner_user_id 重建。 |
| `indexes/search/by_tag` / `by_intent` / `by_type` | 按 LLM 归一后的 tags、intents、resource_type 重建薄索引。 |
| `indexes/search/by_question_type` | 面向真实问题的稳定入口，例如项目规范、demo 工作流、某人看法、设计原因、领域能力。 |
| `indexes/search/lexical/terms` | 机器读取的词项倒排索引，固定 shard 上限；普通词项不再一词一文件。 |
| `indexes/search/lexical/entities` | 机器读取的实体 / 资产线索倒排索引，只收高信号字段；实体不等于所有 term。 |
| `indexes/search/version.json` | 写 search schema、catalog_version、permission_version、分片信息和资源计数。 |
| `overview/` | 重建中央服项目、用户、能力和资源总览。 |

LLM 不可用、输出非法或置信度低于自动应用阈值时，资源不会被错误归类：

```text
central_steward_status = pending
central_view_route = 工程临时视图：projects | users | capabilities
review_state = central_steward_pending
timeline/steward_actions 写 retryable action
timeline/maintenance_jobs 写 central_steward_retry_classification
```

这意味着中央服选择“治理状态 pending，但使用端视图不空等 LLM”。工程临时视图只负责让资源可被正确索引和发现；LLM 后续成功后再升级 summary、tags、intents、推荐理由、风险和维护建议。

### 4.5 当前能力评估

结论：当前 Central Steward LLM 已从“基础分类器”升级为“带工程护栏、风险读取策略和维护执行入口的中央治理器”。它现在更适合承担 P0-A / P0-B 的中央服基础治理：分类、分流、标签归一、使用示例、推荐理由、适用边界、风险提示、重复提示、维护建议、推荐降权、读取风险阻断、维护队列、非破坏性维护执行和审计留痕。要达到长期自治治理，还需要继续补更完整的 schema 分层、后台调度和可撤销的治理变更模型。

已经做得比较稳的部分：

| 能力 | 现状 |
|---|---|
| 权限边界 | LLM 不读取原文、不改权限；discover / read / publish / revoke 仍由 PolicyGate 控制。 |
| 视图分流 | 支持 `projects`、`users`、`capabilities` 三类中央视图。 |
| 项目边界 | `projects` 不等于 public project；公共项目仍需负责人确认。 |
| 失败保护 | 缺 key、调用失败、schema 非法、低置信度时资源 pending，不做错误分类。 |
| 审计 | 每次分类、重排、风险、重复、维护建议都会写 steward action。 |
| 索引联动 | 成功分类后会重建 `indexes/search/docs/*.jsonl`、`by_project`、`by_user`、`by_tag`、`by_intent`、`by_type`、`by_question_type`、`lexical/terms`、`lexical/entities`、`version.json` 和 overview。 |
| Schema 强校验 | 引入 JSON Schema 子集校验，覆盖 required、type、enum、number range、minItems、minLength 和嵌套 items。 |
| 推荐与读取风险策略 | 支持 examples、central_recommend_reason、applicability、anti_applicability；风险资源会降权、候选 payload 要求确认，高风险资源阻断非摘要读取和 snapshot fallback。 |
| 重复保护 | duplicate_hint 只能保留现有资源 ID，不让模型凭空引用不存在资源，并生成带 alias / supersedes / tombstone candidate 的 merge proposal 维护任务。 |
| 维护队列与执行入口 | risk_flags、duplicate_hint、maintenance_actions 和 pending 重试都会写入 `timeline/maintenance_jobs`；`run_central_maintenance` / `ctx maintenance run` 可处理 pending 重试和非破坏性 proposal。 |
| 官方资源候选 | 高置信、低风险、公共项目内的项目资源会进入 official resource candidate 队列，仍需项目负责人确认后才成为官方资源。 |
| 候选选择 | 不再只取最近资源，而是按项目、用户、类型、标签、意图和文本重叠筛选相关资源。 |

还不够好的部分：

| 短板 | 影响 |
|---|---|
| Schema 仍是内置子集 | 已有 JSON Schema 子集校验，但还不是外部标准 `jsonschema` 运行时，也还没把 classify / dedupe / maintenance / rerank 拆成独立 schema 文件。 |
| 风险策略仍偏保守 | 已阻断高风险非摘要读取和 snapshot fallback，但还没有 owner 重新确认工作流、风险解除记录和按风险类型的细粒度读取授权。 |
| merge proposal 还未真正应用 | 已生成 alias、supersedes、tombstone candidate proposal，但还没有可撤销的 merge/apply API。 |
| 维护执行器仍是非破坏性 | 已能处理 pending 重试和 proposal 物化，但 deprecate、split、promote 等仍只写 proposal/action，不直接改权威资源状态。 |
| 官方资源治理仍需确认流 | 已有 official resource candidate，但还没有项目负责人 inbox、批量确认和冲突解决 UI。 |
| pending 缺后台调度 | 已有 retry job、MCP/CLI 触发和维护执行入口，但还没有定时后台调度。 |

### 4.6 下一步优化方向

优先级建议：

1. 将内置 JSON Schema 子集迁移为独立 schema 文件，并按 `classify_resource`、`dedupe_resource`、`maintenance_plan`、`recommend_rerank` 分拆。
2. 增加 owner 重新确认工作流：风险解除、重新授权 snapshot、重新验证资源 freshness。
3. 增加 merge proposal apply / rollback API：支持 alias、supersedes、tombstone、保留原因和撤销审计。
4. 扩展维护任务执行器：对 deprecate、split、promote 增加可确认的状态迁移，而不跳过项目负责人。
5. 增加项目负责人 inbox / official resource candidate 批量确认和冲突处理。
6. 增加后台调度：LLM 恢复、schema 更新或资源补充后自动调用维护执行入口。
7. 增加更多 Central Steward LLM golden tests：覆盖独立 schema、风险解除、proposal apply / rollback、负责人确认流。


