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

本方案中 `manifest` 是 `ContextResourceManifest` 的简称。它是显式判别联合，外部 Artifact 与 Route 生成资产不能共用 locator / snapshot 字段：

```text
ContextResourceManifest
  = ArtifactResourceManifest(manifest_kind=external_artifact)
  | GeneratedRouteAssetManifest(manifest_kind=generated_route_asset)
```

下面先给出外部 Artifact 示例：

```json
{
  "manifest_kind": "external_artifact",
  "resource_id": "cr_7f3a...",
  "identity_kind": "canonical_resource",
  "resource_type": "personal_skill",
  "title": "方案对齐工作流",
  "description": "从产品愿景到方案文档，再到技术方案和任务书的对齐流程。",
  "owner_user_id": "gz1270",
  "space": "personal",
  "governed_scope_ref": "scope:user:gz1270",
  "visibility": "private | project | team",
  "source_binding_refs": [
    {
      "canonical_source_binding_id": "csb_91c2...",
      "source_kind": "owner_local_file",
      "owner_user_id": "gz1270",
      "endpoint_id": "device_gz1270_pc",
      "full_content_digest": "sha256:...",
      "file_size": 12450,
      "last_seen_at": "2026-07-07T10:00:00+08:00",
      "grant_refs": ["grant_owner_gz1270"]
    }
  ],
  "source_display": "个人 Agent 资产：plan workflow",
  "content_strategy": {
    "mode": "source_read | owner_read_through | snapshot_authorized | reference_only",
    "snapshot_policy": "none | summary_only | approved_excerpt | full_snapshot",
    "max_bytes": 32768,
    "allowed_load_modes": ["summary", "full_text"]
  },
  "access": {
    "grant_refs": ["grant_owner_gz1270"],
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
| `resource_id` | 中央 Registry 随机分配的 canonical ID；不由路径、类型、owner、项目或内容 hash 派生 |
| `resource_type` | rule / skill / workflow / artifact / methodology / progress_signal 等 |
| `space` | personal / workspace / project / team / external |
| `governed_scope_ref` | 资源真正归属的用户、项目或团队治理范围；不是发现它的 workspace |
| `source_binding_refs` | 可回源的 canonical binding；每个 binding 独立保存 owner、endpoint、完整 digest、grant 和 last_seen |
| `source_display` | 给用户看的来源说明，不是 locator、身份或读取授权 |
| `content_strategy.mode` | 内容读取策略 |
| `access.grant_refs` | discover / read / read-through 等权限的事实引用；搜索中的 principal 列表只是派生投影 |
| `content_index` | 用于搜索、推荐和重排的轻量信息 |
| `quality.review_state` | 是否经过用户或 owner 确认 |

绝对路径、相对路径、repo locator 和 binding lookup key 只存在于对应设备的 Local Artifact Registry locator vault。中央服只保存 opaque source binding 和可验证版本事实，不能靠中央 Manifest 里的路径重新定位文件。

`GeneratedRouteAssetManifest` 不含文件 locator、source binding、空 path 或 snapshot policy；它保存 `route_scope / resource_type / governed_scope_ref / revision_ref / allowed_load_modes`，正文只能从 Generated Route Asset Repository 的 named head 或 exact revision 读取。

外部 Artifact 内容策略口径：

| mode | 适用对象 | 读取事实源 |
|---|---|---|
| `source_read` | 当前工作区、Git / SVN 或其它可直接解析的外部文件 | repo fingerprint + relative path 或原生文件工具。 |
| `owner_read_through` | 只存在 owner 设备的外部文件 | Broker 消费搜索返回的 canonical resource id + exact Artifact selector，复核当前 grant 后选择 exact source binding，再转发到 owner Sidecar。 |
| `snapshot_authorized` | 外部 Artifact 的授权摘要 / 精选片段 | 中央持久化明确授权的 snapshot；不能用它承载 Route 生成资产正文。 |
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
外部事实资产保存 canonical Manifest、source binding、grant、视图、索引、审计和必要摘要。
LLM 生成且无外部事实源的正式 Route 资产，保存完整不可变 revision、revision metadata 和权限 named heads。
原始聊天、LLM 思维链和完整文件 diff 不进入中央服。
```

### 2.2 中央服目录视图

中央服先按三套权威数据面理解，而不是把所有资源塞进一棵目录或一个数据库：

```text
Generic Plane：通用 Context Resource Manifest、项目/用户/能力视图、Generic Steward 与 central_search.v9
Artifact Plane：artifact-registry/artifact-registry.db；central_artifact_registry.v13 的 cart/cview/grant/command/search/steward
Generated Plane：Generated commit control + resources/generated 的不可变正文/revision/head/catalog/feed/proposal；Design 搜索为 generated_route_search.v9
```

User Knowledge Card 的正文和 canonical 控制属于 Generated Plane，但产品召回只走独立 Handbook v11；它不是第四套权威资产库。Broker 仅在响应层聚合 Generic、Artifact、Design Generated 三类 `/resources/search` 候选，不能在存储层双写成同一资源。

Generic Plane 再按总事实层和查询视图层理解：

```text
总事实层：标准 Resource Manifest / Audit / Steward Action
查询视图层：按项目、按人、按能力、按时间组织的小切片
```

Generic Plane 的一级目录：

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
| `indexes/` | 系统快速召回需要哪些倒排索引和 compact search docs。 | `search/current.json` 指向 `central_search.v9` immutable generation；generation 内保存 compact docs、`acl_search.sqlite3` 稀疏 postings、独立 discover-ACL partition 关系、`user_inspect.sqlite3` 与闭合 query hints。索引只存 ID 或薄候选，不重复完整 manifest；隐藏资源不能占候选预算或进入 hit count。 |

这些业务目录全部按真实写入懒创建。`ContextPaths.ensure()` 只保证 team root，不预建 `resources / projects / capabilities / overview / indexes/search / timeline`；目录不存在只表示该 Generic / Generated 数据面还没有对应数据，不表示中央搜索或 LLM 被删。Artifact、User Control、endpoint、scope 等启动即需的 SQLite / authority 文件仍可存在。

普通 workspace 不是等 LLM 识别后才有项目身份。Sidecar endpoint 登记成功后调用项目服务，确定性创建或刷新 `governance_state=private`、`access_principals=[team:<authenticated_team>]` 的 ProjectRecord，并投影 project governed scope；精确重复请求是语义 no-op，不刷新 `updated_at`、不重建 Generic generation。private/public 仅为治理状态，成员为协作角色，二者都不承担访问权限。该入口不能提升 public、修改受限 ACL 或挂 official resource，LLM 也不能执行这些治理动作。

生成型资源复用 `resources/`，不新增中央顶层目录：

```text
resources/generated/{canonical_resource_id}/manifest.json
resources/generated/{canonical_resource_id}/revisions/{revision}-{content_hash}.md
resources/generated/{canonical_resource_id}/revisions/{revision}.json
resources/generated/{canonical_resource_id}/revision-access/{revision}.json
resources/generated/{canonical_resource_id}/heads.json
timeline/resource_revisions/{canonical_resource_id}/{revision}.json
```

生成正文统一为 UTF-8 Markdown。`heads.json` 只保存 `latest_owner`、`latest_owner_confirmed` 和按 grant 分区的 `latest_shared` 到 exact revision/hash 的映射；不存在通用 `latest` 文件、魔法 revision 或摘要冒充全文的读取分支。

### 2.2.1 使用端搜索目录结构

正式搜索闭环见 `08-中央搜索与使用端召回闭环.md`。中央服目录结构不能只服务“看起来分类清楚”，还必须直接服务使用端搜索。

正式结构分三层：

```text
事实层：resources / projects / users / capabilities / timeline / audit
视图层：项目、人、能力的可读切片
搜索层：通用 Resource Registry compact docs + 倒排索引
       Design Generated route generation + Artifact Registry view search
       User Collaboration Handbook global postings generation + /user-handbook/search
```

实际搜索目录分平面：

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
        lexical/
          terms/
          entities/
          stats.json
  generated-route-search/
    design_thinking/
      current.json
      generations/
        {generation_id}/
          generation.json
          postings.sqlite3
          docs/
            {canonical_resource_id}.json
  user-handbook/
    state.json
    generations/
      {generation_id}/
        postings.sqlite3

artifact-registry/artifact-registry.db
  canonical_artifact_views
  artifact_search_documents
  artifact_search_partitions
  artifact_search_postings
```

关键原则：

| 原则 | 说明 |
|---|---|
| 事实源与索引隔离 | 通用 Manifest、Generated Manifest/revision、Artifact cview 与 User Card 各自回到所属事实源；任何索引都不是权限真相。 |
| 通用 search doc 一行一个资源 | `indexes/search/.../docs/*.jsonl` 保存 generic compact search doc；同 generation 的 `acl_search.sqlite3` 将 project / user / type / tag / intent / question / lexical signals 每个 resource 只存一次，discover ACL 另存 `partition -> resource`，查询时联接。 |
| Generated generation 自包含 | 每个 Design generation 同时保存 per-canonical compact doc 与 immutable `postings.sqlite3`；term、contributor 与 permission partition 分表，新增 scope/access-principal 不复制整套 term；`current.json` 原子指向完整 generation，不向 generic `indexes/search` 双写。只保留 active generation 与最近两个旧 generation；Windows 占用导致的删除失败留待下一次提交重试。 |
| 所有 query 入口有统一硬边界 | MCP、Sidecar、Broker、Generic、Artifact、Generated、Handbook 与渐进读取统一接受最多 2000 字符、24 个工作词；超限在搜索 / 读取前拒绝。durable audit / diagnostic 只保存 `query_hash`（`sha256:` + 64 位十六进制）、`query_length`、`term_count`，不保存 raw query。 |
| Generated 搜索有硬上界且 scope 精确 | `generated_route_search.v9` 只进入调用者当前获权的 owner / exact scope / access-principal partitions；中央 workspace / project 查询只访问 `required_governed_scope_refs` 对应的 `scope:{ref}:acl:{version}:lifecycle:{epoch}` partitions，不从全局 shared 粗召回跨项目候选。全请求最多扫描 256 个 candidate，scanned / total hint / `truncated` 只按当前授权分区计算，旧 ACL/lifecycle 候选不占窗口；随后逐项校验 exact Manifest、head、grant、revision/hash。 |
| 聚合契约不混淆计数或故障 | `/resources/search` 用 `source_statistics.generic / artifact / generated` 分别报告 status、reason、retryable、budget、scanned、truncated 与 index kind；generic budget=240，Artifact/Generated=256，只有 Generated 增加 total hint；顶层 `truncated` 为三者 OR。任一面不可用时顶层为 `partial + partial_reasons`，健康面结果仍返回；`/resources/search-meta` 同样逐面报告，partial 响应不缓存。 |
| User Handbook 独立且有界 | `user_collaboration_handbook_index.v11` 只有全局 immutable postings generation 与 state pointer，不存在 per-owner JSON、旧 reader 或兼容 fallback。每个 `latest_owner / latest_owner_confirmed / active latest_shared` 当前 exact revision 独立形成一个 `hdoc`，历史 revision 不索引但仍可 exact-read；term posting 每个 document 只存一次，权限另存 `partition -> document`。owner 私有查询进入 `owner:<owner>`，共享查询进入当前获权且编码 `scope_ref + acl_version + lifecycle_epoch` 的 `shared-owner-scope` / `shared-scope` partitions。每请求最多 256 candidates，scanned / total hint / `truncated` 只按当前授权分区计算；返回前逐项复核当前 canonical head、revision/hash、grant 与 scope。坏或超大单 revision 只隔离并计数，正文仍位于 Generated revision。本机 `local_user_handbook_index.v6` 是 Sidecar 直查的独立 owner-only 平面，document 固定 scope refs 并在指定 scope 时 exact 过滤，不经过中央 HTTP；中央分支不可用时融合结果为 partial，并标记本机候选的新鲜度未核验。 |
| 通用资源与 Design 主路径是 `/resources/search` | 正式实现不提供 `/resources/list` 作为搜索或诊断入口；轻量版本探针使用 `/resources/search-meta`。User Knowledge Card 不进入该索引，只能经 Handbook 专用 search/read/resolve。 |
| 权限先于 rerank | 不可发现资源不能进入候选集，也不能进入 LLM rerank。 |
| generation 原子切换 | 通用与 Generated 各自在后台构建并校验完整 generation 后才替换自己的 `current.json`；使用端不会读到 clear/rebuild 的中间状态。 |
| 候选优先 hydrate | 每个搜索分支先从自己的有界 index 召回 id，再定点读取 compact doc / cview / Manifest；不能逐请求 `list_resources()`、扫描 Generated catalog 或扫描全部 docs。 |
| 搜索请求只读 | search、search-meta、users inspect 只读取当前 pointer / postings / compact docs；单面 index 缺失时该面返回 `index_unavailable`，聚合响应显式 partial，不能在请求内遍历 authority 或调用 rebuild。启动与 Broker maintenance 负责构建、完整性校验和原子切换。 |
| producer evidence 不被治理覆盖 | Generic Resource 在 Central Steward 首次改写 `content_index` 前，把 producer 提交的有界 summary / tags / intents / examples 固定到 `central_source_content_index`；`central_search.v9` 同时索引 producer evidence 与治理后字段，既不丢最初可发现性，也不保存正文。 |

统一稀疏倒排契约为：每个 document 最多 64 个词，每个字段最多 16 个词；中文只保留完整短词与 2/3/4-gram，不保存单字，不生成任意 5～8 字子串；英文只保留完整 token。标题、类型/Route、tag、intent、问题类型和 module/object key 等强字段按 round-robin 合并；摘要、例子、适用说明和正文摘录只用于候选复核、展示与二次排序，不展开成 posting。

唯一 schema 版本是：Generic `central_search.v9`、Design Generated `generated_route_search.v9`、Artifact Registry `central_artifact_registry.v13`、User Handbook `user_collaboration_handbook_index.v11`、本机 Handbook `local_user_handbook_index.v6`。任何其它 pointer、generation、Artifact DB 或 Handbook schema 都直接 fail-fast / reset，不存在兼容 reader。

Generic generation 的 catalog version 只由真实可搜索字段构成，Project 的 `updated_at` 不参与版本；相同 workspace 的重复 ensure 是语义 no-op，不写 Project、不重建索引。每次成功发布后立即 best-effort 保留 active + 最近两个 generation，Windows 慢 reader 占用文件时允许本次删除失败、下轮维护重试。中央 maintenance 轮询只有在实际处理 job、重建索引或发生错误时写审计；`processed=0 + index=current/empty` 不落审计，避免每两秒刷一条空记录。

`/resources/search` 的每个 Generic、Artifact 与 Design Generated 候选都携带 `exact_resource_selector.v1`。selector 分别固定 Manifest/content digest、cart+cview+record/view revision+scope+digest、canonical revision+scope/grant+digest；inspect / access check / read / pack 必须原样回传。裸中央 resource id、字段不闭合或 stale selector 一律 fail-closed，不能自动前进到最新版本或其它 grant。

User Handbook 候选另使用闭合 `user_handbook_read_selector.v1`，不能冒充 Generic selector；中央 shape 固定 canonical id/revision/hash/scope/grant。本机 shape 只存在 Sidecar owner-only index，固定 local id/revision/hash。Design member 与 Generated exact read 的中央输出分别使用 `design_member_read.v1`、`canonical_generated_exact_read_response.v1`，失败或 availability 响应不得夹带正文。

Governed Scope Directory 也不能让本机与中央共用同一物理目录：中央 authority 固定在 `team_root/governed-scopes`，Sidecar replica 固定在 `local_root/runtime/governance-sync/governed-scope-replica`。project / team 等共享 scope 只接受当前 principal 的完整分页中央 snapshot，并固定 `source_catalog_revision` 原子替换；已认证且不可重绑的 Identity 可在本机确定性建立同 owner 的 `owner_private_professional` fallback，但不能扩大成员 / ACL，中央登记后由 snapshot 收敛。Route / workspace / LLM 不能反向写中央 scope。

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
| 用户最终方案 artifact manifest | 否 | 只存 canonical source binding、完整 digest、summary 和 grant；locator 留在本机 vault |
| 作者确认过的摘要快照 | 是，摘要 | 不可访问时可展示低风险摘要，必须由作者确认 |
| 作者确认过的精选片段 | 可选 | 必须明确授权，带版本和来源 |
| 团队跨项目通用能力 | 是 | 团队仓库是事实来源 |
| User Knowledge Card | 是，完整生成正文 | 它没有可回源的独立事实源；每个正式 revision 保存全文，owner / confirmed / shared 由 named heads 分开表达，不保存原始聊天或思维链 |
| Design Evolution Note | 是，完整生成正文 | 它没有可回源的独立事实源；保存每个正式 revision，并按 grant 解析 named head，不保存原始聊天或思维链 |
| 项目公共 rules / skills / docs | 否 | 项目仓库是事实来源，不重复复制；public project 只保存项目身份和索引 |
| 完整聊天记录 | 否 | 不进入 Registry |
| 本地文件绝对路径 | 不公开 | 只存在 owner 本机内部映射 |
| Embedding 向量 | 可存 | 必须和权限过滤绑定 |

最终方案 Artifact 只来源于 Agent Hook / transcript 中可验证的 `.md/.mdc` 创建或修改操作，不通过中央服或本机全局扫描发现。批量分类器先识别父对象：只有产品 / 主要能力、系统 / 框架 / 跨模块约束和整体视觉系统采用独立 `resource_type=design_artifact`；具体路由、组件、动效等写入父对象 `artifact_members`。独立 Artifact cview 与 canonical `design_evolution` compact doc 都携带稳定 governed scope、design domain/object key、名称/别名和 module/member terms，由各自有界索引共同召回后按对象字段合并；不存在 `by_design_object` / `by_artifact_member` 物理目录。child member 保存 stable Artifact ref + full version digest，路径只能作为 binding display。中央不复制 Artifact 原文。

Design Proposal 的 related canonical 候选必须先由工程层按现有权限维度隔离，再交给中央 LLM：项目共享对象只和同项目共享对象归并；个人 / 私有对象只在同 owner 内归并。名称、领域和 scope 相似不能绕过 ACL，也不新增新的授权状态。

Design Route 的中央写入口统一使用公共 Generated Change Proposal envelope，并在 Route payload 中携带对象证据、完整 local revision 和 canonical base。`central_canonical_revision` 只能由 Generated Route Asset Core 的 Proposal worker 通过 Registry 内部提交产生，客户端不能直写 canonical revision。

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
| Route 1：项目上下文资产治理 | `routes/route-1-project-context-assets.md` | 已落地；中央服只接收 metadata-only Artifact Command / cview Manifest，不接收源文件正文，也不双写 Generic Resource |
| 用户蒸馏 route | `routes/route-user-distillation.md` | 已实现；首次接管最近 30 天授权 owner 工作表达，具备 schema 14 / Admission v5、Owner Control 与 Handbook 闭环 |
| 产品 / 技术设计理念 route | `routes/route-design-thinking.md` | 已落地；本地提交有界 Proposal，中央跨窗口 / Agent 维护 canonical Note，不接收原始聊天或项目源文档正文 |
| 公共项目工作进度 route | `routes/route-progress-statistics.md` | 已按最终契约完整实现并注册；默认显式提交，持续后台贡献需本人按项目授权，不能做人效监控 |

中央服对四条 Route 的落盘口径：

| Route | 中央服结构 | LLM 治理对象 | 快速搜索索引 |
|---|---|---|---|
| `project_context_assets` | 外部文件只写 `artifact-registry/artifact-registry.db` 的 cart/source binding 与独立 Route 1 cview；不双写 Generic `resources/projects/users/capabilities/timeline/indexes/search`。 | exact cview revision 的 Artifact Steward projection；不改 identity、digest 或 ACL。 | Artifact SQLite sparse postings + independent permission partitions；Broker 搜索层聚合，不进入 Generic `central_search.v9`。 |
| `user_distillation` | canonical `resources/generated/{canonical_resource_id}/manifest.json` + 同目录的完整 revisions、revision-access 与 named heads；`indexes/user-handbook/state.json` 指向 v5 全局 immutable postings generation，SQLite 内按当前可见 exact revision 分 document。 | User Knowledge Card、owner confirm / share command 和 compact evidence；不含聊天原文。Review durable receipt 只保存 selector/hash。 | Handbook 通过 owner / versioned shared-owner-scope / shared-scope ACL partitions 按 card type、work domain、term、problem、question、component role 有界召回并逐项复核当前授权；不写入通用 `/resources/search`。owner mutation 物理清除整个 Handbook generation；delete / delete_evidence 只有清除成功后才完成中央 purge。 |
| `design_thinking` | canonical `resources/generated/{canonical_resource_id}/manifest.json` + 同目录的完整 revisions、revision-access 与 named heads；外部 Artifact 仍在 Artifact Plane。 | 公共 envelope 内的 Design Proposal、canonical Note 和 compact artifact members；跨窗口 / Agent 合并，不读取原始聊天。 | `generated_route_search.v9` 的独立 `indexes/generated-route-search/design_thinking/` generation：per-canonical docs + sparse term/contributor postings + independent owner/versioned exact scope/access-principal partitions，固定 256 candidate budget；外部 Artifact 使用自身 cview search index。 |
| `public_project_work_progress` | 专用 Progress Control Store 是 Catalog、Contribution、Verification、Participation、Feature current view 与 exact Note pointer 的唯一结构化权威；Work Package Note 使用 canonical Generated revisions，不写第二套 JSON 投影。 | 前台 Catalog Command、后台 Catalog Proposal、Work Package Contribution、Verification Attestation、canonical Note 和 compact rollup。 | 独立 `indexes/public-project-work-progress/` immutable generation：先按 exact project scope / ACL / role 过滤，再按 project、feature、work package、owner、status、dependency、freshness 与 lexical 有界召回；不写 Generic search，也不加入 `/resources/search`。 |

Generated 主搜索 route 采用显式 allowlist，当前只有 `design_thinking`。`user_distillation` 的 commit、单卡 control 和多卡 batch 不生成 `indexes/generated-route-search/user_distillation` 或空 pointer；其 catalog/feed 是同步事实，Handbook v11 全局 per-visible-revision sparse postings generation 才是产品召回层。

Central Steward LLM 是中央服治理流程，不是 Route。它消费各 Route 产出的 manifest、summary、tags、route hint、quality signal，以及工程层按候选和片段上限提供的已授权生成内容，负责视图分流、风险、去重和维护建议；它不直接读取项目源文件、用户私有外部正文或聊天原文。

### 2.6 Resource Manifest 示例

```json
{
  "resource_id": "cr_63bd...",
  "identity_kind": "canonical_resource",
  "resource_type": "skill",
  "title": "张三的产品评审 Checklist",
  "description": "用于需求评审时检查目标、边界、异常态和验收口径。",
  "owner_user_id": "gz1001",
  "space": "personal",
  "governed_scope_ref": "scope:user:gz1001",
  "visibility": "project",
  "source_binding_refs": [
    {
      "canonical_source_binding_id": "csb_4aa1...",
      "source_kind": "owner_local_file",
      "owner_user_id": "gz1001",
      "endpoint_id": "device_gz1001_pc",
      "full_content_digest": "sha256:abc...",
      "file_size": 8192,
      "last_seen_at": "2026-07-07T10:00:00+08:00",
      "grant_refs": ["grant_weiguang_reviewers"]
    }
  ],
  "source_display": "个人能力文件：产品评审 Checklist",
  "content_strategy": {
    "mode": "owner_read_through",
    "snapshot_policy": "summary_only",
    "max_bytes": 32768,
    "allowed_load_modes": ["summary", "full_text"]
  },
  "access": {
    "grant_refs": ["grant_weiguang_reviewers"],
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

- `source_display` 只是展示说明，不是可读取路径。
- 调用方不能传任意路径让作者插件读取。
- 真正读取必须通过 canonical `resource_id` 和已授权 grant；Broker 选择 caller 可读、版本匹配且在线的 canonical source binding，作者 Sidecar 再通过本机 binding receipt 映射到 Local Artifact Registry。
- canonical identity 由 Registry 随机分配，不能从 path、resource type、hash、owner key 或 project key 计算。

### 2.7 为什么不持续上传

如果资源本来就在 Git / SVN / 云文档 / 作者本机，系统不应该因为每次修改都上传一份副本。

这一原则不适用于 `design_evolution` 等正式生成资产：它们没有另一个可靠事实源，用户清理 cache 或换设备后无法重新得到完全相同的 LLM 输出。因此每次正式 revision 必须持久化完整生成正文；这不是复制项目文件，而是在保存系统自己生成的资源。

正确策略：

```text
外部事实资产平时只维护 Manifest、source binding、完整 digest、summary、tags 和 grant 状态。
真正需要加载时再 source_read / owner_read_through / snapshot_authorized。
读取后将本次完整 digest、source binding、grant 和时间写入审计。

正式生成资产：Central Commit Coordinator 原子提交不可变正文、revision metadata、timeline、named heads、Manifest、route catalog/feed 和终态 receipt；只有 indexed route 追加 search generation，当前 User 不追加。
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
  -> Team Broker 认证 principal、校验 grant，并选择 caller 可读且版本匹配的 canonical source binding
  -> A Local Sidecar 校验 binding receipt 和本机 Artifact grant，只读解析 locator vault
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

    B->>BM: get_context_pack(canonical_resource_id + exact_selector)
    BM->>S: 原样转发 canonical resource + exact Artifact selector
    S->>S: 认证 B，复核 selector / grant，解析 exact source version
    S->>AM: read_bound_artifact(source_binding_id, expected_full_digest, nonce)
    AM->>AM: 校验 binding receipt、Artifact grant 和文件边界
    AM->>FS: 只读读取已登记资源
    FS-->>AM: content + full_content_digest
    AM-->>S: content / summary / denied + audit
    S-->>BM: Context Pack payload
    BM-->>B: MCP 工具结果进入对话
```

### 3.3 Owner Sidecar 允许的工具

| 工具 | 说明 |
|---|---|
| `describe_bound_artifact(source_binding_id, expected_full_digest)` | 返回已绑定 Artifact 的标题、完整 digest、大小和更新时间 |
| `read_bound_artifact(source_binding_id, expected_full_digest, load_mode, nonce)` | 读取 Broker 已选择且 grant 允许的 exact source version |
| `read_bound_artifact_slice(source_binding_id, expected_full_digest, operation, query, start_line, line_count, nonce)` | 只在同一 exact source version 内做摘要、搜索或行范围读取 |
| `get_bound_artifact_version(source_binding_id)` | 返回当前完整 digest，用于版本匹配；不返回 locator |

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
| canonical 资源而非路径 | 外部调用只传 canonical `resource_id` + 搜索返回的闭合 exact Artifact selector；source binding 由 Broker 按 principal、selector、当前 grant 和版本选择，裸 ID 不可读 |
| binding 与 grant | Sidecar 只接受 Broker 注入的 `source_binding_id + expected_full_digest + nonce`，并要求本机 binding receipt 和 Artifact grant 同时有效 |
| 路径归一化 | 解析后必须落在启用项目或个人授权目录内 |
| 禁止路径穿越 | 拒绝 `../`、软链接逃逸、网络盘未授权位置 |
| 允许的文件类型 | 只允许 md、mdc、txt、json、yaml 等文本资源 |
| 大小限制 | 默认单文件限制大小，超出走摘要或分块 |
| 敏感信息扫描 | 命中密钥、token、账号等风险时拒绝或脱敏 |
| 只读进程权限 | Sidecar 不提供写能力 |
| 审计日志 | 记录谁在何时读取哪个资源、hash 是什么 |
| owner 撤销 | owner 可撤销对应 grant 或 source binding；撤销单个 mirror 不会删除 canonical resource |
| canonical 撤销 | 只接受显式 `revoke_canonical` control command；sole-owner private，或当前 maintainer + 无其它有效 binding + canonical record CAS 全部通过时才执行。文件 missing / unregister 不得自动升级为 canonical 撤销。 |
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

### 4.2 正式治理流程

中央写入先按资产事实类型分流；外部事实资产和生成资产共享认证、ACL、审计与 Commit Coordinator，但使用不同命令、身份和版本协议。Central Steward LLM 不在 ingress 内同步执行，也不参与身份、binding、grant 或 revision 提交。

外部事实资产：

```text
submit_artifact_command(ArtifactRegistryCommand)
  -> transport 注入 AuthenticatedPrincipal，校验 command id / payload hash
  -> 校验 local_artifact_id、artifact_record_revision、stable_read_proof 和 full_content_digest
  -> 已有 canonical binding 时校验 base_canonical_resource_id、base_canonical_record_revision 和 base_full_content_digest
  -> 校验 portable_scope_ref、scope proof 和 grant intent
  -> 创建非终态 ArtifactCommandStatus
  -> Registry 随机分配或 CAS 命中 canonical resource；建立独立 canonical source binding
  -> Artifact Registry 同一 SQLite/WAL 事务提交 canonical record、source binding、cview/grant、search documents/partitions/postings 和终态 ArtifactCommandReceipt
  -> 客户端按 receipt 应用 local_artifact_id <-> canonical_resource_id binding
```

生成资产：

```text
submit_generated_proposal(公共 envelope + Route payload)
  -> transport 注入 AuthenticatedPrincipal，校验 proposal id / payload hash
  -> 校验 local_resource_id / local_revision / local_content_hash，以及 base_canonical_resource_id / base_canonical_revision / base_canonical_content_hash
  -> GeneratedRouteStrategy 完成 Route 专属 Object / Value / Binding Gate 与候选决策
  -> 创建非终态 ProposalStatus
  -> create_revision 时，Central Commit Coordinator 原子提交完整 Markdown revision、revision metadata、timeline、named heads、Manifest、route catalog/feed 和终态 GeneratedProposalReceipt
  -> 仅 route_scope 在 indexed-route allowlist 时，同一事务追加 search generation；当前只有 design_thinking
  -> bind_existing / noop / rejected 时，原子提交对应 binding 或无提交结论与终态 GeneratedProposalReceipt，不制造空 revision
  -> 客户端按 receipt 应用 local identity <-> canonical identity binding 和 accepted canonical base
```

两条入口都不使用 path、resource type、hash、owner key 或 project key 派生 canonical identity；也不以“请求已入队”冒充中央持久化成功。`ArtifactCommandStatus` 可处于 submitted / queued / leased / retryable / review_required，`ProposalStatus` 只可处于 submitted / queued / leased / retryable；二者都不能原地改名为 receipt。中央 owner-day quota 通过 `phase=retryable + last_error=quota_deferred:*` 表达，关闭限额后 maintenance 立即释放 retry time，不再使用额度专用 phase。只有一次性写入的不可变终态 receipt 能证明结果；Generated Proposal 的 `review_required` 是终态无提交 receipt，后续解决必须产生新命令或新 Proposal。

提交完成后，异步 Central Steward 只治理可重建的语义投影：

```text
committed resource
  -> 标记 central_steward_status=pending，并写有界 maintenance job
  -> 工程规则先生成可用的 compact search / project / user / capability 初始投影
  -> Broker LLM Worker 在全局有界并发池中批量构建 steward_batch_payload
  -> central_steward_json("classify_resources_batch", steward_batch_payload)
  -> 对 decisions[] 逐条 validate_steward_decision
  -> schema 非法或低置信度继续 pending；不回滚已提交资源
  -> 合法 decision 更新 summary、tags、intents、examples、view_route、quality 和维护建议
  -> 原子发布新的 search / overview / authorized-summary 投影 generation
```

上面这条是 Generic Plane 的 Steward 流程。中央调度物理拆成两个独立 Worker：Fast Worker 只提交 Artifact Command、terminal receipt、初始搜索文档并写 `artifact_steward_jobs`，绝不调用 LLM；LLM Worker 让 Generic Steward、Artifact Steward 与 Generated Design / User Proposal 共用一个全局有界并发池。Generated Proposal 只跨 owner/project ACL partition 并行，同一 partition 内串行语义判断，避免重复 LLM 和基于旧 canonical head 决策。Artifact 任务与投影仍只位于 `artifact-registry/artifact-registry.db`；LLM 失败保持 durable retryable，不回滚 cview。Generated canonical 决策由各自 Route Strategy 执行，也不借 Generic `projects/capabilities` 文件投影冒充完成。

Generated 的两条 canonical 任务也不能互相复用 prompt：Design 使用 `design_canonical_decision.v1`，User 使用 `user_knowledge_canonical_maintenance.v3`。两者都先按 principal、scope / owner 和 ACL 收窄候选，再 exact hydrate 当前 target；`evolve / supersede` 只允许完整候选正文。LLM 决策必须携带它实际观察到的 target revision/hash，commit 前除 Proposal base CAS 外再做 observed-target CAS；target 已并发推进时 durable retry，不把旧正文 merge 到新 head。User 最多提供两个完整候选，其余只给有界 excerpt。

其中 `steward_batch_payload` 只包含安全元数据和轻量候选，不包含文件正文。中央服 LLM 的输入必须有明确预算：

| 输入片段 | 内容 |
|---|---|
| `resources[]` | 每个待治理资源的 canonical resource_id、resource_type、title、description、owner、space、visibility、governed_scope_ref。 |
| `source_bindings` | binding id、source kind、owner、endpoint、完整 digest、大小和 last_seen；不提供 locator、相对路径或绝对路径。 |
| `content_index` | 本机预处理后的 summary、tags、intents、最多 3 个 examples。 |
| `route_claims` | 插件侧 LLM 或确定性预处理状态、`project_context_role`、governed object binding 证据和安全边界说明。 |
| `quality` | confidence、review_state、last_verified_at 等质量字段。 |
| `access` | 已验证 grant 的有界摘要和 publish_state；用于上下文判断，不由 LLM 改权限。 |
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

Central Steward 只有一个输出 schema；即使本批只有一个资源，也必须放入 `decisions[]`：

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

Central Steward LLM 的环境变量：

| 变量 | 说明 |
|---|---|
| `SHARED_CONTEXT_CENTRAL_LLM_ENABLED` | `auto \| 0 \| 1`。`auto` 仅在 endpoint、model 和 key 全部可解析时启用。 |
| `SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT` | Chat Completions 服务地址。可填基础地址，例如 `https://xxx/api`；程序会自动请求 `https://xxx/api/chat/completions`。也可直接填完整的 `.../chat/completions`。 |
| `SHARED_CONTEXT_CENTRAL_LLM_MODEL` | 中央服 LLM 使用的模型名；启用时必填。 |
| `SHARED_CONTEXT_CENTRAL_LLM_API_KEY` | 直接提供中央服 LLM key。 |
| `SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV` | 可选：填写保存 key 的环境变量名。 |
| `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE` | 默认 `3`。一次 Central Steward LLM 批量治理的 pending 资源上限；只批量传 manifest 摘要、标签、意图和轻量相关候选，不传正文。 |

这些变量是中央 Steward 的唯一配置来源。`auto` 下配置不完整时关闭 LLM 治理并保留确定性初始投影和 pending maintenance job；显式启用时配置不完整则启动失败并列出缺失项，不尝试其它变量名。

诊断命令：

```powershell
ctx doctor --check-llm
```

`ctx doctor` 先从 Broker `/health` 校验 service/build contract、包版本和完整 schema map，包含 Generic / Artifact / Generated / Handbook、User inspect、User canonical、exact selector、Design member 与 Generated exact-read 响应；旧进程即使端口可访问也提示重启，不继续调用其 doctor。默认检查由真实 Broker 进程加载的中央 LLM 配置；`--check-llm` 才由该 Broker 发起一次最长 15 秒的真实调用。没有 key 时不会发请求，只显示 `api_key_missing`；有 key 时返回 `connection.status=ok` 或具体失败原因。Sidecar 不直接导入中央 LLM 模块执行这项检查。

维护队列只由 Broker 内部 LLM Worker 执行。它处理 `timeline/maintenance_jobs` 中的 queued / retryable 任务：pending 重试会重新进入 Central Steward 分类；merge proposal、official resource candidate 和高风险复核只会物化为 steward action 或 proposal，不会自动合并资源、废弃资源或加入官方资源集。外部 MCP / CLI 不提供冒充中央 worker 的维护入口。

Generic maintenance job 的唯一 schema 是 `central_maintenance_job.v2`，必填 `attempt_count / retry_after_epoch`；旧 job 直接要求 reset，不做兼容读取。失败从 30 秒开始指数退避并封顶 3600 秒，worker poll 只领取已到期 job。LLM 调用期间不持 Registry 全局锁；返回后在锁内重新读取 Resource 与 matched Project，并按调用前完整 token 做 CAS。资源更新时旧结果丢弃且新版本保持 retryable，资源撤回时任务闭合，旧 LLM 决策不能把资源写回 active/shared。

维护队列必须先处理 `central_steward_retry_classification`，再处理 merge / risk / owner_confirm / promote / refresh 等二级治理建议。原因是分类重试直接决定 `projects`、`users`、`capabilities` 这些使用端视图是否完整；如果先处理二级建议，用户启用项目后可能已经上传了资源，但 `capabilities/` 仍长期为空或不完整。分类重试任务按资源去重，同一 `resource_id` 只保留一个活动重试任务；资源已 classified 后，历史重复 retry job 标记为 completed / superseded。多个 pending retry 应尽量批量治理，批量大小受 `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE` 和 payload 预算控制；超时或超预算时自动拆批，最终可以退回单资源治理。

如果 Central Steward LLM 暂时不可用、超时、低置信或返回非法 schema，资源仍保持 `central_steward_status=pending`，`central_view_route` 使用工程确定性初始视图。这样启用项目后用户能立刻看到能力和项目视图；LLM 后续成功时再把初始视图升级为治理后的最终视图。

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
| `view_route=projects` | 只有 Governed Scope Directory 已验证项目 scope 时才写项目视图；workspace、repo fingerprint 或语义相似只能提供 source evidence，不能创建项目身份。 |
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

### 4.4 通用 Resource Registry 的落盘结果

一次成功治理会产生这些中央服结果：

| 结果 | 说明 |
|---|---|
| Resource Manifest | 更新 summary、tags、intents、confidence、central_view_route、central_view_reason。 |
| Resource Metadata | 更新 schema_version、central_recommend_reason、central_applicability、central_anti_applicability、central_risk_flags。 |
| `timeline/steward_actions` | 写入 `llm_classification` 和 `rerank`，必要时写 `route_guard`、`capability_promotion`、`risk_hint`、`duplicate_hint`、`maintenance_action`。 |
| `timeline/maintenance_jobs` | 写入风险复核、重复合并 proposal、官方资源候选、结构化维护动作和 pending 重试任务。 |
| `capabilities/` | 仅当 `central_view_route=capabilities` 时同步能力记录。 |
| `resources/authorized_summaries` | 如果 snapshot policy 允许，并且 summary 存在，写授权摘要快照。 |
| `indexes/search/generations/{catalog_version}-{permission_version}/docs/*.jsonl` | `central_search.v9` compact search doc，一行一个资源；同 generation 还包含 sparse posting + independent ACL partition 的 `acl_search.sqlite3`、`user_inspect.sqlite3` 与 query hints。 |
| generation 内 `by_project` | 当资源具有已验证 project governed scope 或 official project binding 时重建。 |
| generation 内 `by_user` | 按 owner_user_id 重建。 |
| generation 内 `by_tag` / `by_intent` / `by_type` | 按 LLM 归一后的 tags、intents、resource_type 重建薄索引。 |
| generation 内 `by_question_type` | 通用 Resource Registry 面向真实问题的稳定入口，例如项目规范、demo 工作流和领域能力；User Knowledge 与 Generated Design 不借此索引旁路各自入口。 |
| generation 内 `lexical/terms` | 机器读取的词项倒排索引，固定 shard 上限；普通词项不再一词一文件。 |
| generation 内 `lexical/entities` | 机器读取的实体 / 资产线索倒排索引，只收高信号字段；实体不等于所有 term。 |
| generation 内 `version.json` + `indexes/search/current.json` | version 写 schema、catalog / permission version、分片和资源数；current 只在 generation 完整校验和 digest 通过后原子切换。 |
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
| 索引联动 | 通用 Resource 成功分类后会构建完整 `central_search.v9` immutable generation（compact docs、每 resource 一份 project/user/type/tag/intent/question/lexical sparse postings、独立 ACL partitions、user inspect、query hints 与 version），校验后切换 `current.json` 并重建 overview；这不表示 Artifact、Generated Design 或 User Handbook 写入同一索引。 |
| Schema 强校验 | 引入 JSON Schema 子集校验，覆盖 required、type、enum、number range、minItems、minLength 和嵌套 items。 |
| 推荐与读取风险策略 | 支持 examples、central_recommend_reason、applicability、anti_applicability；风险资源会降权、候选 payload 要求确认，高风险资源阻断非摘要读取和 snapshot fallback。 |
| 重复保护 | duplicate_hint 只能保留现有资源 ID，不让模型凭空引用不存在资源，并生成带 alias / supersedes / tombstone candidate 的 merge proposal 维护任务。 |
| 内部维护执行 | risk_flags、duplicate_hint、maintenance_actions 和 pending 重试都会写入 `timeline/maintenance_jobs`；Broker 内部 LLM Worker 持续处理，不暴露外部调用者冒充中央 worker 的入口。 |
| 后台维护与健康状态 | Broker Fast Worker 默认 1 秒 / 100 项，只处理无 LLM 的 Artifact 确定性提交；LLM Worker 默认 2 秒 / 32 项 / 全局并发 8，同时处理 Generic、Generated 与 Artifact Steward。`/health.background_maintenance` 分别报告 `fast` 和 `llm`，任一分支 retryable / quota-deferred 时保留 `partial + partial_reasons`。Generic health 只读 O(1) maintained generation hint，不 `list_resources()`、不扫描 authority、不重建索引。 |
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
| 后台调度仍是单 Broker 实例 | 已有相互独立的 Fast / LLM Worker、全局有界 LLM 并发与 durable retry，但尚未扩展为跨 Broker 的分布式调度、优先级队列和运维 UI。 |

### 4.6 下一步优化方向

优先级建议：

1. 将内置 JSON Schema 子集迁移为独立 schema 文件，并按 `classify_resource`、`dedupe_resource`、`maintenance_plan`、`recommend_rerank` 分拆。
2. 增加 owner 重新确认工作流：风险解除、重新授权 snapshot、重新验证资源 freshness。
3. 增加 merge proposal apply / rollback API：支持 alias、supersedes、tombstone、保留原因和撤销审计。
4. 扩展维护任务执行器：对 deprecate、split、promote 增加可确认的状态迁移，而不跳过项目负责人。
5. 增加项目负责人 inbox / official resource candidate 批量确认和冲突处理。
6. 将现有单实例后台 worker 扩展为可观测的多 worker 调度：保留 lease、partial health 和幂等边界，增加优先级与运维指标。
7. 增加更多 Central Steward LLM golden tests：覆盖独立 schema、风险解除、proposal apply / rollback、负责人确认流。


