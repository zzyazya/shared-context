# 设计演进上下文 Route

> route_scope：`design_thinking`
> 当前状态：完整实现；Conversation Runtime、Generated Repository / Proposal Engine、Artifact Registry、共享 LLM 预算和 Governed Scope Directory 均由装配根强制注入
> 实现位置：Design Route 本机语义位于 `shared_context/plugin/design_thinking/`；本机 Generated Repository / Proposal Outbox 位于 `shared_context/plugin/generated_assets/`；中央唯一 `DesignGeneratedRouteStrategy` 位于 `shared_context/central/design_strategy.py`，Repository / Proposal Engine 与 Commit Coordinator 位于 `shared_context/central/generated_assets.py`、`shared_context/central/commit_coordinator.py`。中央不 import plugin；其它公共能力按本节落地清单收口
> 核心口径：治理端低心智、低感知、后台异步、最终收敛；使用端依靠中央服预构建文件视图和索引快速返回。工程层按窗口完成时间边界、原生摘要/turn 归一、增量、幂等和检索；Route 先识别有长期维护价值的产品、技术或美术设计对象，再由 AI 对已收窄材料维护自然语言设计演进摘要。
> 事件契约：事件名、payload、节流、实现状态和订阅矩阵统一以 `../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` 为准。

---

## 1. 路由目标

本 Route 同时治理两种互相关联的对象。第一种是**持久设计对象**在 Agent 协作过程中的形成、调整和演进。第二种是围绕一次问题、体验优化或新功能形成的**工作意图与程序交接**。前者回答长期设计事实，后者回答当前工作要解决什么、已经确定什么、程序接下来如何接手。

持久设计对象只覆盖三类：

| 设计域 | 本 Route 治理什么 |
|---|---|
| 产品设计 | 产品定位或主要产品能力的用户价值、边界、交互与功能形态如何形成。 |
| 技术设计 | 系统、框架、跨模块能力、稳定协议、数据模型与架构边界如何迭代。 |
| 美术设计 | 能约束多个页面、功能或资产的整体视觉风格、表现原则与参考方向如何确定。 |

“讨论中出现了选择、修改、否定或确认”不是入库理由。分享稿的案例顺序、一次性汇报的叙事结构、普通文档编辑和开发执行过程，即使能够被准确总结，也不属于本 Route。这里必须区分：

```text
抽取得准确
  != 值得作为 Design Evolution Note 长期治理
```

它需要让使用端能够回答：

```text
当前 aaa 方案是怎么样的？
当前 aaa 方案为什么这么设计？
当前 aaa 方案中的 bbb 模块为什么要改动？
```

因此，本 Route 需要持续维护两类核心内容：

```text
当前摘要：这个方案现在是什么样。
演进描述：这个方案如何变化、为什么变化、哪些模块发生过有意义的调整。
```

产品原则：

| 原则 | 口径 |
|---|---|
| 低心智 | 用户不需要每次主动登记、选择材料或填写结构化字段。 |
| 低感知 | 普通本机观察和摘要治理在后台异步完成，不阻塞 Agent，不频繁询问用户。 |
| 治理最终收敛 | 治理端不承诺实时处理；事件只积累候选，后台可以按空闲、容量和维护周期慢慢处理。 |
| 使用端快速且准确 | 工程索引先缩小候选，中央服 LLM 再对小候选做语义筛选、抓取和判断；不等待治理任务，也不把整个 Registry 交给 LLM。 |
| AI 优先 | 能由本机 AI 判断的设计活动、主题归属、变化原因和模块影响，不交给用户手工维护。 |
| 窗口来源、冻结切片 | 聊天窗口 / source 是发现身份；长静默只冻结该窗口本次可读的 `cursor_from..high_watermark`，实际 processing unit 仍可在 slice 内有界分块。切片不等于设计对象，也不决定跨窗口演进顺序；`conversation_slice_available=false` 时只记录 no-op / coverage，不退回工作区扫描。 |
| 有界回补 | workspace 首次接管只收集 adoption boundary 之前滚动最近 30 天的聊天；更早历史不进入当前 Route 的自动治理。 |
| 增量处理 | 每次只处理上一个归一化游标之后的新窗口材料和同期文件变化，不重复分析整个会话。 |
| 内容自然表达 | 不强制把设计过程拆成大量工程字段；核心内容使用可读、可搜索的自然语言摘要。 |
| 本机先行 | 原始聊天和材料只在本机授权范围内读取；在现有上传权限允许时，中央服持久化完整正式生成 Note 和 revision，但不接收原始聊天、思维链或项目源文件正文。 |
| 上层对象准入 | 独立资源只覆盖产品 / 主要能力、技术系统 / 框架 / 跨模块约束和整体美术风格；边缘功能、局部模块和单个动效默认只是父对象证据。 |
| 检索价值与半衰期 | “能够被准确总结”不等于值得长期治理；开发完成后很少再影响设计或被查询的局部功能不得独立入库。 |
| 来源与对象分离 | 聊天属于某个 workspace，只证明材料从哪里被观察到，不证明被讨论的设计对象属于该 workspace。 |

显式请求仍然是高置信入口，例如：

```text
@shared-context 总结一下当前方案
@shared-context 记录这次方案调整
@shared-context 为什么刚才把 bbb 模块改了
```

但显式请求不是唯一入口。

---

## 2. 核心对象

### 2.1 Persistent Design Object

`Persistent Design Object` 是本 Route 的准入对象。它必须脱离某一次聊天、某一份文档或某次交付任务后仍然有明确身份，并会影响后续产品、代码、接口、资产或风格维护。

目标内部元数据可以保持轻量：

```text
design_domain: product | technology | art
object_kind: product | feature | system | framework | module | protocol | data_model | visual_style | asset_system
object_level: product | capability | system | framework | cross_cutting_contract
object_key
canonical_name
aliases
parent_object_key
standalone_value: high | insufficient
governed_scope_type: project | owner_private_professional
governed_scope_id
binding_status: bound | unbound | rejected
binding_evidence_refs
```

这些字段只用于后台准入、对象匹配、归属、检索和审计，不要求出现在用户阅读的 Note 正文中，也不把设计过程改造成强工程 schema。

同一产品允许同时存在不同层级的正式对象，但每层必须回答不同问题，并通过 `parent_object_key` 形成对象图：

```text
Shared Context Product                 # 产品价值、用户闭环和能力边界
  -> Shared Context Architecture       # 治理端—中央—使用端整体实现
       -> Shared Context Team Broker   # 中央服子系统职责和稳定接口
```

共享产品名、共同引用一份高层 Artifact 或共同出现若干模块名，不构成 duplicate；同 Scope、同层级、同未来问题且没有独有职责的近义对象才必须归并。Note 当前摘要先写本对象独有职责和不覆盖的边界，不重复展开整套父级/子级组件清单。

一个候选必须同时通过以下判断，才可能形成正式中央对象：

1. 有明确、稳定、长期存在的设计对象，而不是“这次要产出的一份东西”。
2. 材料能描述该对象现在如何设计，而不只是任务做了什么。
3. 存在真实约束、取舍、否定方向、变化原因或边界演进。
4. 它是可以独立询问、独立维护的上层对象，而不是某个父系统内部的一次局部实现。
5. 该信息具有足够长的使用半衰期或足够高的维护影响，并能合理回答“当前 X 怎么设计 / 为什么这么设计 / X 中 Y 为什么改动”之一。

其中 X 必须是产品、主要产品能力、技术系统 / 框架 / 跨模块约束或整体美术风格。文档、分享稿、汇报、案例编排、普通代码实现、单个页面 / 路由 / 组件 / 动效不是默认的 X。面向开发者的 Codex / Cursor / Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流同样不属于 Design Route；它们应由项目资产 / 能力 Route 治理。只有材料明确证明该对象本身是交付给最终用户的产品能力时，才重新按产品设计判断，不能因为它用于开发当前项目就绑定为该项目的产品设计。

这里同时判断长期影响、查询价值和信息半衰期，不按文件长度或讨论热度判断。一个很少被询问但会约束多个模块、出错代价高的底层协议仍可通过；一个只影响单个槽位动画、已经开发完成且不会继续约束上层体验的局部功能必须拒绝。热门的一次性分享稿也不会因此成为设计对象。

### 2.1.1 父对象与子证据

一个 Artifact 或聊天变化能够回答局部问题，不代表它有资格成为独立中央资源。Route 必须先判断它能否归入已有或候选父对象：

```text
AIMC2 局面态势与能力路由框架          <- 独立 Persistent Design Object
  ├─ 卡滞介入方案.md                  <- child artifact evidence
  ├─ 路由 3 方案.md                   <- child artifact evidence
  ├─ 路由 11 方案.md                  <- child artifact evidence
  └─ 勘探 / 通灵讨论引导方案.md       <- child artifact evidence
```

子证据的处理规则：

1. 默认不生成独立 `design_artifact` 或 `design_evolution` Resource。
2. 保存稳定 Artifact ref、完整版本 digest、标题、局部检索词和父对象 identity。当前方案在中央以独立成员 cview + `artifact_design_memberships` 关系挂到父对象；生成 Design Evolution revision 继续保存当时不可变的 `artifact_members` 快照。相对路径只属于当前 binding 的展示信息。
3. 只有它改变父对象的定位、边界、跨模块契约或长期演进时，才允许更新父对象 Note。
4. 普通开发、维护、样式微调和已经收束的边缘功能写 negative cache，不进入中央长期目录。
5. 使用端通过父对象搜索结果定位成员：成员与调用端在同一 endpoint 时交给 Agent 原生文件工具，位于其它电脑时才使用该成员自己的 exact selector 进行 owner-side read-through。远端 `max_read_bytes` 只限制单次返回；`search` 扫描整份授权成员文件，`line_range` 可寻址任意行，`full_text` 必须固定同一 selector/hash 沿 `next_start_line` 连续分页。任何 `content_complete=false` 的单页都不能被描述为成员原文结束或完整内容。

当前方案对象必须保持“一个对象一个主要搜索结果”，不能为了让子方案可检索而把每个子文件都做成独立搜索文档：

```text
顶层 design_artifact cview
  -> 唯一 Artifact search document
  -> design_artifact_members[]（中央按关系动态聚合）
       -> 每个成员拥有自己的 cview / digest / exact selector

Design Evolution Note
  -> 独立 Generated 搜索结果
  -> artifact_members[]（该 canonical revision 的不可变证据快照）
```

父 `design_artifact` cview 只描述父源文件自身。新增、更新或撤回子成员不能反向改写父 aview/cview revision，也不能让父读取授权失效；中央只在同一 governed scope、相同父对象 key、相同 visibility / ACL version / lifecycle epoch 下建立唯一无歧义关系。找不到唯一父对象时成员保持未挂接，不能靠路径或相似度猜测。

子成员不建立独立 `artifact_search_documents`。其标题、摘要、文档角色、生命周期、模块词和安全相对路径只作为强字段并入父搜索文档；搜索命中子方案时返回父对象及当前可读成员列表。成员只有在当前 exact cview / cart revision / digest 对应的读取 grant 已安装并确认后才能进入该列表；grant 撤回、binding 失效或资源撤销时，同一中央事务刷新父索引并移除成员字段。

该对象图是 `central_artifact_registry.v13` 的唯一结构。Demo 阶段不提供 v12 迁移或兼容读取；已有中央 Artifact 数据必须通过 `reset all` 清空后重新登记。

`feature / module / protocol / data_model / asset_system` 仍可作为内容分类和检索标签，但不再天然具有独立资源资格。它们只有在材料证明其本身就是主要产品能力、跨模块边界或高影响稳定契约时，才能获得 `standalone_value=high`；否则必须给出 `parent_object_key` 或拒绝。

对象归属必须有独立证据，例如：

```text
已有 Design Note / resource identity。
明确的产品、project、系统或模块标识。
与已识别 repo / project 绑定的 artifact、模块路径或协议定义。
能够闭合到同一对象的显式名称、别名和已有资源关系。
```

当前 workspace、聊天主题相似或“看起来像这个项目”不能单独作为归属证据。新产品、跨项目对象或暂时无法确定归属的对象进入本机 `unbound_design_candidate`，等待后续证据，不错误挂到当前 workspace。

`session cwd`、repo fingerprint、历史窗口和讨论稿保存路径都属于来源证据。一个方向可能在 A 项目的选题或 `plan/` 中被孵化，随后成为独立产品或迁移到 B；这些线索不能自动成为对象归属。材料明确出现“通用能力”“任何项目均可使用”“不要求具体项目”“不属于当前项目”时，该反向语义优先于来源位置，当前 scope 必须判为 `cross_scope + unbound`。工程校验层不接受 repo fingerprint 作为新对象的 binding basis；LLM 仍误报 bound 时，本机强制降级为 unbound，不运行 Note Maintenance、不上传中央。

`design_domain / object_kind` 使用闭集映射：product 只接受 product / feature，technology 只接受 system / framework / module / protocol / data_model，art 只接受 visual_style / asset_system。模型返回跨域组合时，该对象由工程层直接 rejected；新对象绑定到非当前、非 owner-private 且没有 existing Note 的 Scope 时直接降级为 unbound。Admission 不再要求模型额外输出一个与对象明细重复的顶层 decision；每个对象的 bound / unbound / rejected 就是唯一事实。模型选择 exact pending candidate 时，本机既有 `design_domain / object_kind / object_level / standalone_value / parent_object_key / object_key / canonical_name` 是权威身份；新证据只补充归属、描述和别名，不能因模型改写名称或粗分类而分叉候选或整批重试。以上确定性准入结果都不进入 provider retry，也不会因同一语义错误反复运行数天。

本机已有对象不再按存储顺序截前 12 条。每次 Admission 先用当前材料对 `object_key / canonical_name / aliases` 做有界语义 Top-K，再交给 LLM；同批并行 Admission 还会按 Scope、domain、kind 和对象语义桶划分冲突 wave。前一 wave 创建 Note 后，后一 wave 会重新读取本机对象并做保守同义匹配，修复轻微 key 漂移，避免两个窗口同时把同一对象各创建一次。Product、Architecture、Subsystem 因层级或 kind 不同不会被该逻辑错误合并。

### 2.2 Observation Window

聊天窗口只作为短期观察范围，不直接成为 Context Resource。

用户打开或恢复一个 Agent 聊天窗口时，本机建立 `ObservationWindow`：

```text
window_id_hash
session_id_hash
workspace_id
agent_name
window_episode_id
activity_generation
silence_period_id_hash
inbox_ref_id
frozen_cursor_high_watermark
opened_at
last_activity_at
last_checkpoint_at
last_processed_cursor
pending_since
background_status
related_artifact_hints
```

它只服务以下工程问题：

```text
当前窗口从什么时候开始观察。
上次处理到了哪条消息。
用户最近什么时候活动。
是否存在尚未治理的增量，当前处于 pending、running 还是 retryable。
哪些文件变化与当前时间窗口可能相关。
```

Observation Window 属于本机 runtime，不进入中央服，不作为团队资源推荐。

窗口恢复活跃时，只归还该窗口尚未提交的 Projection；已经冻结的 slice、已经提交的 Note revision 和 receipt 保留。相同 `window_id_hash + activity_generation + frozen_cursor_high_watermark` 幂等复用，cursor 没增长时不得新建 Projection 或调用 LLM。其他窗口是否活跃不影响本窗口的 authority。

### 2.3 Design Evolution Note

真正长期维护和推荐的是 `Design Evolution Note`。

一个 Note 对应一个已经完成对象识别和归属绑定的持久产品、技术或美术设计对象，必要时可聚焦该对象的一个稳定设计侧面。一个聊天窗口可以产生多个 Note；同一个 Note 也可以跨窗口、跨会话继续更新。

内容保持简单：

```markdown
# <设计主题>

## 当前摘要

描述这个方案现在是什么样，当前有效的方向、主要组成和边界是什么。

## 演进过程

描述方案如何从早期想法发展到当前状态；发生过哪些有意义的变化；
为什么发生变化；哪些模块被增加、删除、拆分、合并或调整；
哪些旧方向被否定或替代；当前还有哪些未确定内容。
```

这里记录的是语义变化，不是机械文件 diff。例如应记录：

```text
分类、Proposal 提交和中央治理均在后台异步完成，避免 LLM 阻塞 Agent 或 workspace 启用。
```

而不是：

```text
第 37 行增加字段，第 52 行删除函数。
```

最终工程模型明确分成本机资产、canonical 资产和各自的 revision，不能再用一组混合身份、混合 revision 字段同时表示两条时间线：

```text
LocalGeneratedDesignAsset
  local_resource_id
  route_scope = design_thinking
  resource_type = design_evolution
  governed object identity / binding evidence
  canonical_resource_id? / canonical_binding_status
  accepted_canonical_revision? / accepted_canonical_content_hash?
  created_at / updated_at

LocalGeneratedDesignRevision
  local_resource_id
  local_revision / parent_local_revision
  summary / evolution_text / local_content_hash
  source_episode_refs / source_refs / artifact_refs / last_processed_cursor_hash
  based_on_canonical_resource_id?
  based_on_canonical_revision? / based_on_canonical_content_hash?

CanonicalGeneratedDesignAsset
  canonical_resource_id
  governed_scope_type / governed_scope_id
  design_domain / design_object_key
  ACL partition / maintainer grants / named heads

CanonicalGeneratedDesignRevision
  canonical_resource_id
  canonical_revision / parent_canonical_revision
  immutable summary / evolution_text / canonical_content_hash
  accepted_proposal_ids / governance_run_id / publish records
```

其中 `summary` 和 `evolution_text` 是主要产品内容；对象、归属和来源字段只服务准入、增量处理、幂等、关联、检索和同步。`source_workspace_ids` 只记录材料从哪里被观察到，不能替代 `governed_scope_id`。本机 ID 永不在 receipt 后改名；本机 revision 不参与中央排序；canonical ID 与 canonical revision 只能由中央终态 receipt 建立。

`summary + evolution_text` 是 LLM 生成后经 Route 校验提交的新资产，不是可随时丢弃的 cache，也不存在一个可以通过 `relative_path` 重新读取的外部事实源。每个正式 revision 必须保存当时的完整生成正文；不能只保存最新摘要、diff 或本机 locator。

### 2.3.1 Window Projection 与本机对象收敛

窗口材料先由公共 Runtime 固定为不可变 Projection；Route 2 不再增加第二套独立 Delta 表：

```text
governance_slice_id / processing_unit_id / projection_digest
origin_window_id_hash / work_episode_ref / logical_cluster_ref
source_ref_id / source_generation / cursor_from / cursor_to
lease_token / activity_generation / frozen high-watermark
durable Admission stage / processing status / Effect receipt
```

Admission 结果先写入 processing stage，失败或窗口重活跃后可以从该阶段继续。正式对象按验证后的 scope / object identity / matched local resource 领取 keyed lease；在 lease 内重新读取最新 Note head 和当前来源集合，让 Note Maintenance 基于最新正文生成下一份完整 Note，再以 `expected_parent_revision + expected_parent_content_hash` 追加 revision，并提交 Manifest、Proposal、Effect receipt 与 Conversation cursor。不同对象可以并发，同一对象必须串行；CAS 冲突不得覆盖现有 head，只能重新领取后基于新 head 治理。任务领取时间和窗口时间只作证据，不直接决定方案先后。

### 2.4 Design Change Proposal

本地插件先把窗口材料固定为不可变 Projection，在对象级 lease 内对照已匹配的最新本机 Note。每个准入对象都会给出有证据的增量或明确标记无变化。重述现状和未采纳的建议可直接完成该段处理，新增的取舍依据可以单独补充到演进记录。有增量时以 CAS 提交 revision，再生成有界的 `Design Change Proposal`：

```text
proposal_id
source_workspace_ids
source_agent_names
governed_scope_type / governed_scope_id
design_domain / object_level
object_key / canonical_name / aliases
parent_object_key
change_summary
change_rationale
current_state_delta
evolution_delta
artifact_members[]: stable artifact_ref + full_version_digest + title + role + binding_display
source_refs[]: opaque source id + cursor range + timestamp
confidence
```

Proposal 是中央治理输入，不是可推荐的 Context Resource。它只包含本机 LLM 从授权材料中提取的紧凑语义变化和证据引用，不包含原始聊天、思维链、完整文件正文、patch 或绝对路径。

Proposal 是独立的 Generated Proposal envelope，不是可搜索的 Context Resource，也不是生成资产 revision。公共 envelope 与 Design payload 分开：

中央 ingress 在写入 pending/status 前完成 closed-schema 校验：Proposal envelope、`route_payload`、`design_object`、Manifest、`revision_ref` 与每个 `artifact_member` 都使用固定字段白名单，不接受透传扩展字段。未知字段以及任意深度出现的 `raw_chat / reasoning / prompt / response / locator / absolute_path / patch` 直接拒绝；字符串、数组、深度、成员数、单字段与整体 payload 均有上限。校验失败不创建 Proposal status、pending row 或可重放任务。

```text
Generated Proposal envelope
  proposal_id / proposal_payload_hash
  route_scope = design_thinking
  local_resource_id / local_revision / local_content_hash
  base_canonical_resource_id / base_canonical_revision / base_canonical_content_hash
  authenticated owner / endpoint principal（由服务端注入）
  requested visibility / created_at

Design payload
  governed_scope_type / governed_scope_id
  design_domain / object_level / object_key / canonical_name / aliases
  parent_object_key
  change_summary / change_rationale
  current_state_delta / evolution_delta
  compact artifact_members / safe source coverage
```

`artifact_members[]` 的最终元素固定为 `artifact_ref(identity_kind, artifact_id, artifact_view_id) + full_version_digest + governed_scope_ref + title + document_role + module_terms + binding_display`。`artifact_view_id` 必须是该 `lart` 在 `design_thinking + governed_scope_ref` 下的 exact aview；`binding_display` 可以包含经过脱敏的相对路径，但路径和 digest 都不是 Artifact identity。canonical base 只存在于公共 envelope 的 `base_canonical_*` 字段，Design payload 不重复定义 base。

本机 local revision 与中央 canonical revision 是两条时间线。两台设备都可以有 `local_revision=1`；Proposal 必须声明自己基于哪个 canonical revision / hash，中央 receipt 再返回实际接受的 canonical revision。不得把 local revision、local parent hash 或 Proposal queued 时间写成 central revision / centrally persisted。

同一台设备上的不同窗口和 Codex / Cursor / Claude Code 先进入同一 Sidecar。Sidecar 可以按稳定 scope + object identity 合并明显重复的 pending proposal，减少中央请求，但不能在本机把不确定对象静默合并。Cursor 历史不可安全读取时，只处理启用后的 Hook 增量，不影响其它 Agent 的历史 proposal。

Proposal outbox 必须固定当时的完整安全 payload、local revision、canonical base 和 content hash；重试读取这一份不可变 Proposal，不能只保存 `local_resource_id` 后再读取当时最新正文，否则离线期间的新 local revision 会静默替换旧 Proposal。

### 2.5 Design Checkpoint

检查点是一次增量处理记录，不单独作为推荐资源。

```text
checkpoint_id
window_id_hash
workspace_id
trigger_reason
input_cursor_from / input_cursor_to
input_hash
affected_local_resource_refs
artifact_ref_hashes
status
created_at
```

检查点用于防止重复处理、失败重试和审计。长期可只保留必要的 hash、游标和摘要，不长期保存原始聊天副本。

### 2.6 AI-native Work Intent 与程序交接

策划与 AI 的对话可以在没有策划文档的情况下形成完整方案。Demo、截图、代码和运行结果提供行为证据，策划与 AI 的对话提供问题、目标、取舍和边界证据。系统必须把两类证据绑定到同一个工作意图版本，不能只根据 Demo 反推最终需求，也不能把 AI 的原因判断自动写成正式事实。

`Work Intent` 是任务级对象。它可以关联一个或多个 `Persistent Design Object`，也可以独立存在。它具有自己的版本、状态、来源、权限和交接关系。成熟的工作意图可以推动 Design Note 产生新的正式 revision，单次 Bug 分析和一次性可行性验证可以在工作意图中结束。

工作意图按问题形态选择专用结构：

| 类型 | 必须回答的问题 | 主要结构 |
|---|---|---|
| `bug_diagnosis` | 发生了什么，可能为什么发生，下一步验证什么 | 复现条件、实际 / 期望、影响范围、已尝试排查、AI 假设、假设依据、置信度、验证动作 |
| `experience_optimization` | 当前哪里不好，优化什么，怎样知道变好了 | 当前基线、用户困难、目标行为、保留内容、禁止变化、Demo 观察、可观察验收信号、未决取舍 |
| `new_feature_design` | 为什么做、玩家怎样使用、规则如何运行、程序做到什么算完成 | 用户问题、目标体验、主流程、状态与规则、异常分支、表现、内容、技术边界、Demo 对照、验收条件、阶段范围 |
| `feasibility_validation` | 想法是否可行，验证过什么，剩下什么风险 | 目标假设、验证 Demo、观察结果、限制条件、风险、建议实验、进入正式设计的条件 |

每个结构化字段都要携带证据状态。`confirmed` 表示策划明确确认，`demo_observed` 表示 Demo 已观察到，`ai_hypothesis` 表示 AI 推测，`open_question` 表示仍需决定，`inferred` 表示从对话中归纳但尚未明确确认。缺失信息形成有界 gap，不用占位话术补齐。

工作意图抽取分四步完成：

1. 从完整窗口识别问题类型，可以同时存在 Bug 分析、体验优化和可行性验证。
2. 先形成最小意图，提取问题、目标、已经确定的内容和最大未决问题。
3. 按问题类型补齐体验、规则、表现、技术和验收等结构，不要求策划一次性填写完整方案。
4. 在用户表达“交给程序”“让程序先验证”“准备进入实现”等自然语言意图后，固定当前版本并生成程序交接快照。

程序交接快照保存以下最小内容：

- 本次要解决的问题和目标结果。
- 已确认的方案内容。
- Demo 已经证明的行为，以及仍待确认的 Demo 行为。
- AI 假设、依据、置信度和建议验证动作。
- 程序现在应先做的动作。
- 程序可以自行决定的实现细节。
- 会阻止实现的未决问题。
- 可执行的验收例子。

用户不需要拖拽 Demo、复制文档或手工填写附件。当前 Agent 窗口已经引用的 Demo、截图、代码和 Artifact 由工程层根据来源 provenance 绑定到当前版本，并保存 exact artifact revision。无法确认材料归属时只保留待确认引用，不把当前工作目录或文件名当成需求证据。

中央服保存经过权限处理的工作意图、交接快照、版本差异、来源安全引用和 Artifact exact selector。原始聊天继续遵循来源端保留与权限规则。程序侧 AI 先读取最小交接 Brief，再按需读取精确证据和 Demo。接收对象可以是指定程序、程序组或项目角色。通知属于交接快照提交后的异步动作，不能阻塞意图抽取和版本保存。

交接生命周期为：

```text
intent_candidate
  -> intent_structured
  -> ready_for_handoff
  -> handed_off
  -> accepted / needs_clarification / in_progress / closed
```

`ready_for_handoff` 只表示当前内容足够让接收方开始正确的下一步，不表示方案全部确定。Bug 可以以“先复现和验证原因”交接，体验优化可以以“先评估目标行为和实现代价”交接，新功能可以在规则或表现仍有未决项时以“方案评估”交接。

工作意图不进入 User Distillation。User Distillation 负责可跨任务复用的个人术语、判断、方法和协作约定。Work Intent 负责当前问题的任务事实、方案内容、Demo 证据和程序协作。

#### 首版实现

- 由当前会话的 Agent 抽取结构化草稿。服务按工作类型校验栏目，要求每条 AI 假设包含依据和验证动作。草稿只保存在本机。
- 发起者明确要求交接后，Agent 提交草稿版本和收件人。团队显示名在有项目访问权的成员中精确匹配，重名时请发起者明确对象。系统将交接版本放入持久队列，中央服确认后进入接收人的收件箱。
- 程序可在自己的 AI 窗口查看传入交接，再读取对应快照。中央服按当前项目权限复核，每个附件沿用 Artifact 自身的授权。当前会话已经使用且已登记的 Demo 可按工作区路径自动绑定到中央精确版本，绑定失败时提示对应材料。
- 主动通知、按组或项目角色派发、交接版本差异视图和旧聊天回放属于后续方案。发起交接目前使用显式 MCP 命令，重试走现有 Sidecar 维护周期。

---

## 3. 低感知触发机制

### 3.1 事件订阅来源

事件名、Native Hook 映射、payload、节流、实现状态和精确订阅矩阵统一维护在：

```text
确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md
```

本文件不再复制事件表，只定义 DesignThinkingRoute 收到已登记事件后的行为：

| 事件类别 | Route 内部行为 |
|---|---|
| `workspace_enabled` 接管事实 | 固定接管边界，枚举不同 Agent 中与 workspace 确定关联的既有设计讨论和已有设计材料，建立后台 backfill / catch-up 任务。 |
| 会话 / workspace 生命周期事实 | 建立或恢复 Observation Window，绑定 workspace，把未消费增量加入后台候选。 |
| 用户输入 / Agent 响应 / turn 结束事实 | 更新活动 marker 和增量游标引用，不在事件处理线程运行完整 LLM。 |
| 文档候选变化事实 | 在事件节流前把 Agent 实际创建、修改或删除的 `.md/.mdc` 先写入本机 Artifact Inbox；事件只负责唤醒治理，治理时再判断它是否是持久设计 Artifact。 |
| 长时静默事实 | 只固定事件所指窗口的不可变 governance slice，并提高该 slice 的后台机会；不扫描 sibling window，不形成实时 SLA。 |
| 服务恢复事实 | 恢复 pending / retryable 后台治理任务。 |
| 显式刷新事实 | 提高当前窗口后台候选优先级；普通使用端查询不走治理链路。 |

事件生产器不需要知道 `design_thinking`。是否属于设计活动、属于哪个主题、是否需要更新 Note，全部由本 Route 判断。

### 3.2 后台治理候选入队

以下事实只负责把窗口增量标记为 pending，或调整后台候选优先级：

| 事实 | 默认口径 |
|---|---|
| workspace 首次接管 | 先登记接入前来源清单和 boundary，再分片回补；事件线程不读取完整历史或运行治理 LLM。 |
| 窗口产生新交互 | 更新活动时间、消息游标和 pending marker，不运行完整治理。 |
| 语义转折信号 | AI 或用户出现完成、接受、否定、修改、回退、换方向等表达时，提高候选价值。 |
| 产物变化 | 先按 workspace 内安全相对路径写入本机 Artifact Inbox，再合并调度；不得因为 `agent_document_candidate_changed` 被节流而丢失第二份文档。 |
| 生命周期变化 | 聊天压缩、窗口关闭、会话结束时把剩余增量放入队列。 |
| 长时静默 | 只让签名窗口的冻结 slice 进入可领取状态；同一 high-watermark 幂等，不形成处理时限。 |
| 服务维护 | `service_reconcile` 或维护任务扫描并恢复 pending / retryable 窗口。 |
| 显式治理请求 | 提高优先级，但不把普通使用端问答变成同步治理任务。 |

“AI 说方案完成”“用户说嗯，就这样”“改一下”都只能影响后台候选，不由关键字直接写成最终事实。真正治理时再结合尚未消费的增量上下文交给本机 AI 判断。

### 3.3 Sidecar 后台队列

本 Route 不要求精确计时器，也不要求在某个时间窗口内完成。Local Sidecar 只需要维护可恢复的轻量后台队列：

```text
Agent / Hook 事件
  -> HookCollector 先幂等写入当前窗口安全增量（若 Hook 提供正文）
  -> 更新 Observation Window、opaque inbox ref 和 last seen cursor
  -> 合并为一条 pending governance task
  -> 立即返回，不调用治理 LLM

常驻 Sidecar worker
  -> 空队列默认每 300 秒检查窗口活动、同步和恢复状态；durable retry 按最早 next_due_at 精确唤醒，timer tick 本身不是 Route 事件
  -> 只消费 07 定义并由授权 producer 产生的窗口长时静默事实；阈值、重复策略、episode payload、authority 与 fencing 全部只引用 07
  -> service_reconcile 的生产与节流只引用 07，不因 maintenance tick 强制绕过
  -> 长时静默与 service_reconcile 只做 adoption、history reconcile、Artifact 治理、Proposal sync 和 pending task 建立，不 claim Conversation projection、不调用 Design Conversation LLM
  -> 公共 durable dispatcher 按持久 workspace / Route 公平游标和 origin window 选择已经落盘且到期的 pending / retryable task；一个窗口活跃不阻止 sibling window
  -> Design 获得 240 秒 durable 时间片且剩余执行窗口不少于 125 秒时启动；已有 due projection 必须先完成 Admission / Note，不得先领取新的 history triage 或 Artifact batch
  -> Route 内每次实际 provider 请求前再次要求“完整配置超时 + 5 秒提交余量”；Artifact 治理消耗时间后余量不足时保留 projection 为 pending，不扣调用次数、不制造 Timeout 或失败退避
  -> explicit_refresh 是唯一允许在事件 Route 内直接 claim 和处理 Conversation projection 的入口
  -> 成功后推进 cursor；失败则保留为 retryable
```

队列需要保证：

```text
同一窗口相同 generation / high-watermark 的高频事件合并，不产生任务风暴；不同窗口不能合并成一次 workspace dispatch。
事件被节流不等于正文丢失；正文 capture 先于事件节流，消费仍按 cursor 幂等。
事件被节流也不等于 Artifact 丢失；`.md/.mdc` 路径 capture 同样先于事件节流，并按 workspace + relative path + 当前 hash 幂等。
后台处理慢或 LLM 暂时不可用时不影响 Agent。
Design 单次治理 LLM 请求默认最多 120 秒，可由 `SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS` 调整；Route 声明 240 秒 durable 时间片和 125 秒最小启动 runway。历史窗口筛选每批最多 12 个窗口，同轮最多并发两批；没有 ready projection 时，独立的历史筛选和 Artifact 分类可以重叠，任一阶段解锁 projection 后由下一次或本轮仍有完整 runway 的深化阶段优先消费。进入深化后，最多 4 个 processing unit 并发完成并持久化 Admission stage。对象聚合按已验证的 governed object identity / matched resource 获取 keyed lease：异对象可并发，同一对象在重新读取最新 head 后串行维护并用 parent revision/hash CAS；不能只靠单批 wave 或窗口领取顺序防冲突。Design 与 User 两条声明并发安全的 durable Route 可以同时等待 provider，但所有本机 provider 共用 endpoint 级 4 槽上限；所有 Effect、revision、Proposal 和 Conversation cursor commit 仍回到各自主控路径按各自 lease / CAS 提交。共享后台剩余不足时不调用 provider，已完成阶段不会重跑；Route 仍不能覆盖共享后台 300 秒总预算。history triage provider 首次失败按 30 秒开始指数退避，最长 15 分钟，不再把偶发失败固定冻结 15 分钟。

Design 每次 durable drain 最多 claim 4 个 conversation projection，并为整批维持可心跳 lease。Admission 可并发；Note 只对身份互不冲突的对象并发，Effect 串行。失败只 defer 对应 processing unit，已经完成 Admission 或 Note provider 的其它项仍可独立提交；未开始的尾部任务不提前领取，因此慢 LLM 不会留下无主的 `running` lease 等待过期。
共享额度默认关闭，即 `llm_budget.enabled=false / unlimited`；charge 与 receipt 仍登记。启用后所有本机 Route 共用 endpoint 每日 128 次、workspace 每日 48 次硬上限，其中显式刷新分别预留 16/8 次。后台维护事件 300 秒总时限、workspace 持久化公平轮转和显式刷新 900 秒总时限始终生效。
Sidecar 重启后仍能发现未完成任务。
workspace 启用和 Hook 请求线程都不直接执行 LLM；显式刷新、长时静默和低频 service reconcile 才提供后台消费机会。
一次维护事件在有界批次内连续消费；处于指数退避期的 retryable 任务等待后续维护机会。
当前聊天增量和显式治理请求优先于历史 backfill。
首次 30 天回补先走窗口级 triage，不直接把每个 cursor 分片送入 Admission。
重试中的旧历史任务降低优先级并退避，不能反复占满处理批次。
有当前可运行 backlog 且窗口仍允许后台治理时，Sidecar 每轮休息 2 秒继续排空；未来 durable retry 按 Route 返回的最早 `next_due_at_epoch` 唤醒，只有空队列、窗口重新活跃或 liveness unknown 才恢复 300 秒低频周期。
历史处理顺序不构成时效承诺，但在有界范围内最终能够收敛。
```

逻辑上分为三条处理通道：

| 通道 | 内容 | 优先级 |
|---|---|---:|
| 当前增量 | adoption 后的新 turn、compact、session end 和用户显式治理请求 | 最高 |
| 窗口快速治理 | 一次批量读取最多 12 个窗口的原生摘要、首部 / 最新少量 user + final 和 artifact hints，只判断 relevant / rejected / uncertain | 中 |
| 历史候选深化 | 第一轮判断后仍需续接的低置信候选和失败重试 | 最低 |

周期 worker 的检查间隔只属于部署和资源配置，不成为 Route 产品语义，也不产生 timer tick 事件。

### 3.4 Hook 降级边界

不同 Agent 对聊天内容、窗口 id、transcript path 和消息游标的开放程度不同，需要适配层提供能力矩阵：

```text
优先：Agent Hook 直接提供当前 turn 的 user / assistant final，由通用 HookCollector 写本机 inbox。
其次：Hook 提供稳定 session/window id、当前 transcript locator 和 cursor，由 SourceCollector 只读取该 transcript 的增量。
再次：当前 Agent 在合适的生命周期节点调用 MCP，提交结构化的当前窗口增量摘要。
无法获得正文：只保留事件和 artifact hint，不生成“已理解完整设计过程”的结论。
```

Hook 默认 fail-open，任何观察或摘要失败都不能影响用户继续使用 Agent。

---

## 4. 落入现有治理端路由框架

本 Route 使用现有主链路：

```text
ContextEvent
  -> SourceCollector
  -> MaterialBundle
  -> Detector
  -> RouteRule
  -> Ability
  -> ContextEffect
  -> EffectApplier
```

不修改 Route 1 的具体实现；新增并行的 `DesignThinkingRouteEngine`，通过装配根注册到 `RouteRegistry`，不修改 `ContextEventDispatcher` 算法。

### 4.1 SourceCollector

当前提供以下 SourceRef：

| SourceRef | 内容 |
|---|---|
| `workspace_history_snapshot` | 多个 Agent Resolver 返回的、与 workspace 确定关联且位于 `[adoption boundary - 30 天, adoption boundary]` 内的窗口级 SourceRef 和归一化 cursor range。 |
| `chat_window_delta` | 从 `last_processed_cursor` 到当前游标的本机聊天增量。 |
| `hook_window_inbox` | adoption 完成后由 HookCollector 写入的当前窗口增量；正文只在本机临时 inbox，事件只携带 opaque ref 和 high watermark。 |
| `existing_design_note` | 当前 workspace 下可能相关的已有 Design Evolution Note。 |
| `artifact_change_ref` | 同期文件变化的路径引用、hash、时间和可选差异摘要。 |

SourceCollector 不直接把任意聊天目录或原始聊天交给 LLM，也不把原始聊天上传中央服。公共 Runtime 在首次接管和到期的低频 discovery 中，通过已授权的 Agent 专用 Resolver 分页枚举与 workspace 确定关联、且位于固定 30 天回补窗口内的既有历史；Resolver 只为具体 cursor range 生成有界安全投影。

### 4.1.1 非空 workspace 与跨 Agent 历史

设计演进不能把 workspace 启用时刻当作绝对起点，但也不能无限回放项目全部历史。为了覆盖三到四周前仍有价值的真实测试和设计讨论，当前产品取舍调整为滚动最近 30 天；更早聊天仍不进入当前 Route 的自动历史治理，也不能静默扩大。

接管协议：

```text
公共 Runtime 在创建 adoption 记录的 SQLite 事务中写 adoption_boundary_at
  -> history_window_start_at = adoption_boundary_at - 30 days
  -> Cursor / Codex / Claude Code 等 Resolver 枚举 source inventory
  -> 使用记录的 workspace root、cwd、repo fingerprint、Agent project binding 等证据绑定
  -> 按消息 / turn 真实时间戳排除 history_window_start_at 之前的记录
  -> 为窗口/source 建立稳定身份，按 cursor 生成原生摘要 + 归一化 turn 的安全投影
  -> 为每个窗口投影固定 bootstrap_end_cursor
  -> 先让所有近期窗口获得一次治理机会，再处理剩余候选
  -> 同时让新 Hook 继续推进 live_high_watermark
  -> backfill 完成后处理 catch-up range
  -> 追平后进入普通 conversation delta
```

绑定和去重规则：

```text
仅主题相似不能证明聊天属于当前 workspace。
同一 transcript 被多个 Agent 索引或多个 workspace 引用时，按 opaque source id + cursor range + content hash 去重。
Codex 同一消息的 `event_msg` / `response_item` 双重表示必须在 Resolver 层去重。
同一可信 transcript / session / window 的多个 native rollout、compact 快照和 Hook 表示先归并为一个 logical cluster。Codex 冷 inventory 对 exact session 候选先做轻量 preflight，只完整解析最大 / 最新两个代表；无可靠 identity 的文件不折叠。代表与 Hook 再选一个主快照进入 triage / Projection，不重复调用 LLM。
同一设计主题的历史和实时证据更新同一个稳定 resource_id。
时间戳缺失的历史默认不进入 30 天自动回补，不能用文件 mtime 猜测并扩大范围。
30 天只限制聊天原文接管，不删除已经形成的 Design Evolution Note、正式 revision 或中央持久化内容。
Resolver 不可用或只能读部分历史时保存 coverage，不生成“已还原完整过程”的表述。
```

这一过程默认后台进行，不要求用户逐个选择聊天，也不阻塞工作区启用。

### 4.1.2 Agent 原生摘要与 cursor 分片安全投影

聊天窗口 / source 是历史发现、workspace 绑定和去重的稳定身份，但不是一次 LLM 调用必须吞下的处理单元。公共 Runtime 按单调 cursor 生成 processing unit，默认每个分片最多 40 条安全消息、24000 字符；超长窗口形成多个顺序分片，每个分片独立持有 task lease、Effect receipt 和 cursor commit。Resolver 在每个分片内尽量复用 Agent 已经形成的原生结构：

| Codex 原生记录 | Design Route 用法 |
|---|---|
| `compacted.payload.message` | 作为 Handoff Summary 检查点；帮助识别当前状态和变化候选，但不直接视为已确认设计事实。 |
| `task_started` | 建立 turn 边界，并以其真实时间戳判断是否位于 30 天窗口。 |
| `task_complete.last_agent_message` | 作为该 turn 的最终回答；替代多条 assistant 过程播报。 |
| `turn_aborted` | 保留近期用户输入，不生成 assistant final，不把未完成回答写成设计事实。 |
| `function_call` / `function_call_output` / reasoning / token / patch / tool event | 不进入设计治理材料。 |
| `AGENTS.md instructions` / `environment_context` / `system-reminder` / 中断标记正文 | 属于 Agent 运行时注入，不作为用户方案讨论；整条强签名消息从安全投影排除。`turn_aborted` 仍作为边界保留它之前真实的用户输入。 |

Codex 分片投影只包含其 cursor range 内的：

```text
最近 30 天内生成的原生 Handoff Summary
+ 最近 30 天 turn 的用户输入
+ task_complete.last_agent_message
+ 与窗口同期的安全 artifact hint
```

没有原生摘要的分片，使用归一化的 `用户输入 + turn 最终回答`。Codex 历史必须具有当前原生 turn 边界；缺少 turn 边界的记录直接跳过并依靠启用后的 Hook 增量。Claude Code 使用相同的 30 天时间边界和安全文本规则；Cursor 仍无法安全解码时返回 coverage/unavailable。

原生摘要是为 Agent 接续生成的压缩上下文，可能省略被否定方向或具体原因，因此只能作为高召回治理材料。LLM 仍需结合已有 Note、近期 turn 和 artifact hint 判断；信息不足时保留低置信候选，不向更早原文静默扩窗。

在首次 30 天接管中，原生摘要不再只是普通 Projection 里的一条附加消息，而是独立的窗口筛选阶段：

```text
native summaries
+ first 6 user / final / summary
+ latest 8 user / final / summary
+ artifact hints
  -> 多窗口批量 triage
  -> relevant / uncertain：开放该 binding 的深度 Projection
  -> rejected：直接提交到本次 window high watermark，不调用 Admission / Note Maintenance
```

triage 预览只保留上述安全小视图、role 计数、opaque source ref 和 cursor，不保存完整 transcript。预筛单位是 logical cluster 的当前主快照，不是磁盘上的每个 rollout 文件。窗口后续出现新内容时，曾 rejected 的主 binding 只对新增 tail 重做 triage；一旦判为 relevant，后续增量进入正常 cursor 治理。`uncertain` 按 relevant 处理，宁可多做一次深化，也不能因摘要压缩造成不可恢复的误拒绝。若当前 Agent 正在追加主 transcript，Runtime 最多刷新该 source 一次；仍变化时只延后该 source 并写 coverage / retry，稳定来源继续治理，不能让整个 Route 或 `workspace_enabled` 事件失败。

Admission 与 Note Maintenance 是两个真实的持久阶段，而不是同一函数内的临时变量。`design-admission.v1` 固定到 processing unit 和 projection digest；时间片不足、进程重启或 Note provider 暂不可启动时，下轮直接读取该阶段继续，不再次收费、不再次判断准入。Projection 完成、失效、retention 到期或 source generation 被替换时同步清空阶段正文。

### 4.1.3 Adoption 与稳态增量必须分离

历史 discovery 是有界、持久游标驱动的周期能力，不在每次普通 reconcile 中运行：

```text
首个 reconcile
  -> 每个 discovery page 最多枚举 200 个历史候选
  -> 固定 source inventory cursor / bootstrap_end_cursor
  -> 首个 page 后关闭 bootstrap，已入队候选进入 backfill / catch-up
  -> 如果 inventory 未穷尽，持久 cursor 在一小时后继续下一页
  -> 如果 inventory 已穷尽，下一次 discovery 在 24 小时后到期

两次到期 discovery 之间
  -> 只刷新已绑定 transcript delta
  -> HookCollector 捕获当前窗口的新 user / assistant / summary
  -> ArtifactCollector 捕获 Agent 实际创建、修改或删除的 .md/.mdc 相对路径
  -> 写本机 hook_window_inbox，并返回 opaque inbox_ref_id + high_watermark
  -> Route 只读取 last_processed_cursor 之后的记录

到期 discovery
  -> 再次通过授权 Resolver 枚举 Agent catalog 的有界 page
  -> 发现新 transcript 或补齐上次未穷尽的 durable cursor
```

Hook 负责“发现并推进增量”，不是让每次触发都重新处理整个聊天。即使事件因节流被合并，HookCollector 仍可先幂等写入当前窗口 inbox；后续任一 turn end、静默或 service reconcile 都只消费尚未处理的 cursor range。Codex / Claude Code 的 `Stop` 降级读取也只从前一个 Hook 建立的 transcript byte offset 读到当前文件尾，不重新投影整个会话；Cursor 没有可用历史 surface 时只使用启用后的 Hook 正文。

### 4.1.4 Agent 产物溯源与 Artifact Inbox

真实方案文档不通过全 workspace 扫描发现。正式发现口径是 Agent 产物溯源：

```text
Agent 实际文件操作
  -> 只提取 patch / tool / Hook 中的文件路径和 change_kind
  -> resolve 后确认仍位于已启用 workspace 内
  -> 只接受 .md/.mdc
  -> 先写本机 Artifact Inbox
  -> 后台读取当前文件、计算 hash 并做设计 Artifact 判定
  -> 复用或创建 lart base/source binding，并写 Design aview
```

各 Agent 覆盖口径：

| Agent | 历史路径来源 | 稳态路径来源 |
|---|---|---|
| Codex | 只解析 transcript 中 `apply_patch` 的 `Add File / Update File / Delete File` 头部；正文和 patch 不进入 Artifact Inbox。 | `Stop` transcript byte delta 与直接文件 Hook；推进 offset 前同时提取安全路径。 |
| Claude Code | 已绑定历史中的 `Write/Edit/MultiEdit` tool input、`modified_files`。 | `PostToolUse`、`TaskCompleted`、`SubagentStop` 等 Hook 提供的 `file_path/modified_files`。 |
| Cursor | 无可安全解码历史时明确 coverage=unavailable，不扫描项目补齐。 | `afterFileEdit` 提供的实际文件路径。 |

Artifact Inbox 至少保存：

```text
workspace_id
agent / window / session opaque id
relative_path
change_kind: created | modified | deleted | unknown
observed_at
current full source digest / mtime / size 或 tombstone
provenance: cursor_hook | claude_tool | codex_transcript
coverage
```

约束：

```text
Inbox 不保存 patch 正文或项目文件正文。
同一 Artifact binding 按 current full digest 幂等；真实文件删除写 base/binding tombstone 并走 unregister，不上传旧正文。
Hook capture 必须发生在 workspace event throttle 之前。
路径越界、后缀不符、无法验证来源时拒绝；不得回退为全项目扫描。
历史能力不足时保留 coverage，不能声称已覆盖启用前文档。
```

Artifact Inbox 和 conversation inbox 是两条独立输入：前者记录“Agent 真正改了哪些设计文件”，后者记录“用户和 AI 为什么这样讨论”。二者在治理时通过时间、窗口和设计对象关联，但不能互相代替。

Artifact Inbox 是 Design Route 的 `.md/.mdc` 观察队列，不是身份 Registry。Artifact 分类通过后，typed observation 必须交给公共 `Local Artifact Registry`：`resolve_or_register(observation, version, claim)` 原子解析或创建 owner-private `lart` base、source binding、完整版本与 Design claim；随后 `upsert_route_view` 创建 Design 自己的 `aview(route_scope=design_thinking, scope_ref)`。设计语义、摘要、类型与 ACL 都属于该 aview。

同一文件如果也被 Route 1 或 User Distillation 治理，只复用 lart base 和 source binding；每条 Route 各自拥有隔离的 aview。Design 不能读取 sibling view 的私有语义，也不能用项目共享 Design view 扩大 User owner-private view 的 ACL。`source_reader`、Artifact Inbox 和 LLM 均不得按 path + resource_type 各自生成资源 ID。

Design Note 写入本机 generic catalog 的 `ResourceManifest(source_type=generated_route_asset, identity_kind=local_generated_asset)` 只是检索 / 读取投影，不是另一份资产真相。Sidecar `submit_context_resource/revoke_context_resource` 与 Team Broker generic ingress 必须拒绝该投影；中央写入只能使用 Generated Proposal，分享、撤回和删除只能使用生成资产 Owner Control。

稳态正文获取优先级：

| Agent | 当前聊天正文来源 |
|---|---|
| Codex | Hook 提供可验证的当前 transcript ref 时可读取该文件增量；Hook 直接提供 user / final 时也写通用 inbox。禁止重新枚举全部 session 目录。 |
| Claude Code | 与 Codex 相同；优先当前 transcript ref / Hook 增量，并复用 compact / turn final。禁止每次重新扫描全部 project history。 |
| Cursor | 历史 `state.vscdb` 不可安全解码时跳过历史；从 workspace 启用后的 `beforeSubmitPrompt` 与 `afterAgentResponse` / 可提供最终回答的 `stop` 开始写当前窗口 inbox。 |

通用事件仍然不能携带 prompt / response 原文。HookCollector 在事件进入 Dispatcher 前把正文写入本机有界 inbox，事件只增加：

```text
inbox_ref_id
inbox_high_watermark
inbox_capture_status: captured | duplicate | no_supported_text | unavailable
raw_text_included=false
```

本机 inbox 约束：

```text
只保存 user、assistant final 和 Agent 原生 compact summary。
不保存 reasoning、tool call / result、命令、patch 或过程播报。
按 workspace + agent + window + turn + role + content hash 幂等；同一 Hook 重放不产生重复消息。
正文不进入 runtime event、audit、diagnostic 或中央服。
正文采用 14 天 retention cutoff：活跃窗口至多每日机会式清理一次，后台 silence / service reconcile 对当前 workspace 做保留期清理；清理不调用 LLM，也不改变 high watermark 的单调性。
每条 Route 按自己的 last_processed_cursor 消费，不因事件触发次数重复读取；已清理区间记录 pruned_through_cursor / retained_from_cursor，不能伪装成仍有完整 coverage。
```

每次治理前仍执行与历史相同的安全投影：精确重复去除、同 turn 多个 assistant 片段只保留 final、原生 summary 作为候选线索、与设计无关的窗口增量由 LLM 写 negative cache。Hook 并不绕过这些规则。

### 4.1.5 公共 Conversation Governance Runtime

跨 Agent Resolver、Source Catalog、安全 projection、adoption / backfill / catch-up、cursor、Route-neutral 窗口 preview、Route-owned triage、Route 阶段、任务 lease 和崩溃恢复统一进入公共 Conversation Runtime（控制库 schema 为 `conversation_governance.v8`）；Design Route 只注册 `design_evolution` 预筛语义和自己的 consumer policy：

```text
route_scope = design_thinking
consumer_partition = workspace
lookback_days = 30
projection_profile = design_conversation_v1
batch policy = 保持当前 Design 治理行为
priority / retry / timeout = Design 现有策略
```

以下内容绝不抽入公共层：Design 事件优先级、`related_artifact_hints`、Artifact Inbox / DesignArtifactIndexer、Design SourceCollector / Material、Object / Value / Binding Gate、Design LLM、candidate / negative cache、Effect 和中央发布策略。

公共身份拆为稳定 `source_ref_id`、`source_generation`、按 profile/range 生成的 `projection_ref_id`、Route 独立 `consumer_binding_id` 和冻结窗口 cursor 边界的 `governance_slice_id`。30 天查询参数、projection version 和 adoption boundary 不能进入原生聊天身份；同一聊天供 User Distillation 使用 30 天投影时仍是同一个 source，但两个 Route 的 cursor、processed outcome 和 negative cache 完全隔离。

公共身份拆为 `source_ref_id / source_generation / projection_ref_id / consumer_binding_id`；locator 只进入受保护的 Source Catalog vault，consumer 状态只存 opaque ref。任务使用 lease + expiry reclaim，`processing_unit_id + WAL + Effect receipt` 保证副作用、processed outcome、cursor 和 task 的幂等提交。

当前公共 Runtime 持续保证：30 天 Design 历史边界、每页 200 个候选、当前页 commit 后在同一 window slice 内自动续页、24 小时稳态 discovery、14 天 Inbox retention、最多 40 条/24000 字符的 processing unit、当前增量优先、同一 worker pass 可消费首个 backfill、失败不推进 cursor、backfill 期间 catch-up、跨 Agent 去重和清理后 coverage gap。自动续页只复用已绑定 Source 和冻结 high-watermark，不重新 discovery、不伪造事件、不等待 reconcile；源快照瞬态异常只 defer 后续页，不回滚已完成的 Design Effect。Design Route 不扫描全 workspace；没有可信 Agent 文件操作 provenance 的旧设计文档不会被猜测为 Artifact。

### 4.2 MaterialBuilder

生成：

```text
conversation_delta_material
existing_design_note_material
artifact_change_material
```

本机 AI 的输入可以是：

```text
已有 Note 的当前摘要和演进描述
+ 尚未处理的窗口安全投影（原生摘要、用户输入、turn 最终回答）
+ 同期文件变化的语义摘要或引用
+ source binding：窗口、历史 cwd、workspace、repo fingerprint 等材料来源线索
+ governed object binding：产品 / project identity、已有 resource、artifact、模块路径、协议或风格资产线索
```

MaterialBuilder 必须把“材料来自哪里”和“材料讨论的对象属于哪里”分开提供。workspace / transcript 绑定成功只说明 Source 可在当前权限下读取，不能预填 `governed_scope_id`。

Admission Pass 还必须显式给出 `scope_relation` 与 `binding_basis`：新对象只能通过 `explicit_scope_statement`、`governed_artifact` 或 `stable_module_identity` 绑定当前 scope；已有 Note 只能通过 `existing_note` 延续原 scope。source range 可以定位“材料中明确陈述归属”的证据，但 source range 本身不等于归属。

### 4.3 Detector

Detector 不需要输出大量固定的设计工程字段，但必须按顺序执行三个语义闸门：

```text
Object Gate：是否存在产品、功能、技术系统 / 模块或美术风格这一持久设计对象？
Design Value Gate：是否存在会影响后续维护的当前设计、约束、取舍、否定方向或变化原因？
Binding Gate：该对象能否凭独立证据绑定到已有 product / project / resource identity？
```

只有 Object Gate 和 Design Value Gate 通过后，才允许生成 Note 内容；只有 Binding Gate 同时通过后，才允许创建或更新正式资源。判断顺序不能退化为“这段话是否包含方案变化”，因为一次性内容生产同样会包含大量选择和修改。

治理端按两阶段运行：

```text
阶段 A：Admission Pass
  输入窗口级安全材料、compact 对象候选和 binding evidence。
  只输出 design_domain、object identity、持久性理由、设计价值、归属证据、置信度和拒绝原因。
  不生成正式 Note 全文。

阶段 B：Note Maintenance Pass
  只对三道闸门均通过的对象运行。
  读取该对象的已有 Note 和本次相关证据，更新“当前摘要 + 演进过程”。
```

两个阶段可以由后台任务分开调用 LLM；治理端不要求实时，因此优先保证准入正确和输入聚焦。工程层仍负责限制候选对象数量、校验输出和执行状态转换，不能把全量项目或中央 Registry 交给 Admission Pass。

Detector 还必须执行未来使用问题测试：

```text
未来用户是否可能把 X 当作一个需要继续维护的设计对象，询问：
1. 当前 X 是怎么设计的？
2. X 为什么这么设计？
3. X 中的 Y 为什么改动？

如果 X 只是分享稿、汇报、文档或一次性交付物，则不通过。
```

建议输出：

```json
{
  "decision": "formal_note_candidate",
  "confidence": 0.86,
  "notes": [
    {
      "design_domain": "technology",
      "object_kind": "system",
      "object_key": "shared-context/design-governance",
      "canonical_name": "shared-context 设计治理系统",
      "governed_scope_id": "project_xxx",
      "binding_status": "bound",
      "binding_evidence_refs": [],
      "subject": "shared-context 的设计治理与中央持久化",
      "matched_resource_id": "resource_xxx",
      "summary": "当前方案……",
      "evolution_text": "最初……随后因为……改为……",
      "artifact_refs": [],
      "evidence_ranges": [],
      "confidence": 0.88
    }
  ]
}
```

`decision` 至少区分：

```text
formal_note_candidate：对象、设计价值和归属均明确。
unbound_design_candidate：对象和设计价值明确，但归属证据不足。
rejected：没有持久对象，或只是一次性内容生产 / 普通执行过程。
```

`unbound_design_candidate` 只保存本机轻量候选：设计域、对象名称 / 别名提示、为什么可能具有长期价值、尚缺什么归属证据、opaque source refs、置信度和时间；不伪装成正式 Note，也不进入中央搜索。后续增量提供独立 binding evidence 时重新执行 Admission Pass，通过后才进入 Note Maintenance Pass。Design Route 的 rejected / negative cache 只阻止本 Route 重复分析，不妨碍未来由用户蒸馏或其它 Route 治理同一材料中的不同对象。

多个合格对象可以产生多个 Note 更新候选，不要求工程层理解具体设计内容。主题相似度只能帮助匹配候选对象，不能单独把对象绑定到当前 workspace 或已有 Note。

### 4.4 RouteRule

RouteRule 保持简单：

| 条件 | 当前行为 |
|---|---|
| 没有持久设计对象 | 标记 rejected，写检查点和 negative cache，不创建资源。 |
| 有持久对象但没有新的设计价值 | 写检查点和 negative cache，不更新 Note。 |
| 只是汇报、分享稿、文案、案例组织、普通文档编辑、个人方法或一次性任务过程 | 标记 rejected；即使总结内容准确也不发布到 Design Evolution；其它 Route 可独立判断自己的治理对象。 |
| 对象和设计价值明确，但对象归属不明 | 写本机 `unbound_design_candidate`，等待后续材料补证，不挂当前 workspace、不上传。 |
| 对象、归属和已有 Note 均明确 | 更新摘要、演进描述、artifact refs 和 revision。 |
| 对象与归属明确，但没有已有 Note | 创建新的 Design Evolution Note。 |
| 低置信但可能相关 | 只保留本机候选或等待后续增量，不询问用户、不发布。 |
| 策略允许且内容发生有效变化 | 追加本机不可变完整 local revision，并把固定正文、canonical base 与 Design payload 组成的 Proposal 加入公共 durable outbox。 |

显式请求可以提高处理优先级，但不能绕过持久对象、设计价值和对象归属闸门。不要求 RouteRule 编码设计内容，也不需要为每种“决策、分叉、取舍”建立独立状态机。

### 4.5 Ability 与 Effect

当前 Ability：

```text
UpdateObservationWindowAbility
WriteDesignCheckpointAbility
UpsertDesignEvolutionNoteAbility
LinkDesignArtifactRefsAbility
QueueDesignProposalAbility
WriteDesignNegativeCacheAbility
WriteUnboundDesignCandidateAbility
RejectNonPersistentDesignCandidateAbility
```

当前 Effect：

```text
UpdateObservationWindowRuntime
AppendDesignCheckpoint
UpsertLocalGeneratedAssetManifest
AppendLocalGeneratedRevisionAndProposalOutbox
ApplyGeneratedProposalReceipt
AppendEventLog
WriteNegativeCache
```

工程层负责幂等、版本、权限和写入；LLM 不能直接修改本机文件或中央 Registry。

### 4.6 本机状态

当前落盘如下；Design Evolution Note 正文属于正式生成资产，必须进入 durable resource content 区，不能放在 `cache`：

| 路径 | 内容 |
|---|---|
| `runtime/conversation-governance/source-catalog.vault` | source identity、generation、受保护 locator、owner / endpoint attribution 和 coverage；Route 只能拿 opaque ref。 |
| `runtime/conversation-governance/control.db` | `conversation_governance.v8`；consumer binding、adoption、Route-neutral window preview、Route-owned triage、不可变窗口切片、stage cursor、Route stage、task lease、processing unit、logical cluster alias / repair 和 Effect receipt；使用 WAL / transaction。 |
| `runtime/routes/design-thinking/state.db` | Design checkpoint、processed outcome、negative / unbound candidate 和受影响 local resource ref；不含聊天正文。 |
| `registry/artifacts.db`：`artifact_records` / `artifact_bindings` | owner-private `lart` base、locator vault、完整版本和 lifecycle；不承载 Design 语义或共享 ACL。 |
| `registry/artifacts.db`：`artifact_route_views` / `artifact_canonical_views` | Design `aview` 的语义、摘要、类型、ACL、view revision，以及 terminal receipt 建立的 `cview` binding；与 Route 1 / User sibling views 隔离。 |
| `queue/conversation-inbox/{inbox_ref_id}.jsonl` | Hook 捕获的当前窗口 user / assistant final / compact summary；仅本机，执行 14 天 retention cutoff，不进入中央服。 |
| `resources/generated/design_thinking/{local_resource_id}/revisions/{local_revision}-{content_hash}.md` | 每个本机正式 local revision 的不可变完整 `summary + evolution_text`；不是 cache。 |
| `resources/generated/design_thinking/{local_resource_id}/heads.json` | 本机 `latest_local / latest_local_confirmed` exact revision / hash 指针；不复制正文，也不等同于中央 canonical heads。 |
| `resources/generated/design_thinking/{local_resource_id}/canonical-link.json` | 可空的 canonical resource / accepted revision / hash 和 binding 状态；中央 receipt 后原子更新。 |
| `cache/design-thinking/index.json` | 可重建的本机 compact 索引，不保存唯一正文。 |
| `queue/route-hints/design_thinking.jsonl` | 待中央服治理的 `GeneratedRouteAssetManifest` / search hint，不包含聊天原文。 |
| `queue/generated-proposals/design_thinking/{proposal_id}-{proposal_payload_hash}.json` | 固定 local revision 正文引用、canonical base、Design payload、lease / retry；重试不读取后来写入的 local head。 |
| `logs/design-thinking-events.jsonl` | Route 审计，不保存原始聊天全文。 |
| `resources.local.json` | 生成资产仍保存可重建的 `GeneratedRouteAssetManifest` 投影；外部 Artifact 在这里仅投影无语义 lart base，Design Artifact 的检索与授权信息以 `artifact_route_views` 为准。 |

---

## 5. 现有个人权限映射

本 Route 不增加新的用户个人权限字段，不新增 `design_observation_enabled` 或 `design_share_enabled`。

直接使用现有 `LocalPolicies`：

| 行为 | 使用的现有权限 |
|---|---|
| 自动接收 Agent Hook | `hook_observation_enabled` |
| 执行本机 Route | `route_enabled` |
| 读取当前 workspace 相关材料 | `workspace_index_enabled` |
| 读取和关联 artifact | `artifact_index_enabled` |
| 私有同步完整生成正文到中央服 | `upload_enabled + team_broker_enabled`；中央 visibility 保持 `private` |
| 将已持久化 Note 分享给项目 / 团队 | `share_enabled` + 现有 AccessPolicy / 项目权限 |
| 读取 Design Note 正文 | 读取中央授权 snapshot 或本人本机 durable content；不依赖 owner read-through |
| 关联外部文件的 owner read-through / fallback | 继续使用 `owner_read_through_enabled` / `snapshot_fallback_enabled` |

权限行为：

```text
自动观察：需要 route_enabled + hook_observation_enabled。
显式请求：即使 hook_observation_enabled=false，仍可在 route_enabled 允许时处理用户明确提供的当前上下文。
读取 artifact：继续受 workspace_index_enabled / artifact_index_enabled 限制。
中央私有备份：受 upload_enabled + team_broker_enabled 限制；不要求 share_enabled，不扩大其他人的 discover / read 权限。
对项目或团队分享：在中央持久化之后，继续受 share_enabled 和现有资源 ACL 限制。
upload_enabled=false：Note 只保存在本机 durable resources，状态必须是 local_only，不能声称已支持跨设备恢复。
```

`distill_enabled` 继续只用于用户蒸馏 Route，不复用到设计演进 Route。

PolicyGate 可以新增 Route 动作名，但只能映射到以上现有权限，不能借此增加新的个人开关。

---

## 6. 中央服改造

### 6.1 中央服职责

中央服不监听聊天、不运行窗口定时器、不读取未授权聊天原文。它接收本机 Route 已完成跨窗口对象收敛、校验并在现有上传权限下允许持久化的 `Design Change Proposal`；中央服 LLM 负责把不同 owner endpoint 提交的同对象 proposal 治理为统一 Design Evolution Note。单 endpoint 内的窗口竞争和 lost update 必须已经由本机 Projection processing stage + 对象 lease + Note revision CAS 解决。

中央服只接收 `bound` 且通过本机基础 Object / Binding Gate 的 proposal。`unbound_design_candidate` 和 `rejected` 结果留在本机；中央可以在合法 scope 内归并对象 identity，但不能依靠主题相似度猜测项目归属，也不能先错误入库再等待 Steward 修正。

中央服负责：

```text
按 governed scope + 上层 object identity 查找中央 canonical object。
判断 proposal 是父对象更新、子 Artifact 证据、无长期价值细节还是冲突候选。
跨设备和 owner endpoint 合并兼容变化；同 endpoint 的跨窗口 / Codex / Cursor / Claude Code 变化由本机先聚合。
保存统一对象由授权 named head 解析出的当前设计摘要，以及全部正式 revision 的完整演进正文。
为每个 canonical Note 保存所有正式 revision 的不可变完整正文、timeline 和 named heads；不生成任何 current / backup 正文副本或旧式内容视图。
处理 base revision、parent revision、content hash、乱序、重放和冲突。
建立 project / user / type / tag / intent 索引。
关联相似或冲突的设计 Note。
支持使用端查询当前方案和变化原因。
在现有权限下直接提供中央生成内容的 summary / search / line_range / full_text，不依赖 owner 设备在线。
```

本地插件 LLM 与中央服 LLM 的职责边界：

| 层级 | 可以看到什么 | 负责什么 | 不能做什么 |
|---|---|---|---|
| 本地插件 LLM | 当前用户授权的聊天安全投影、Agent final、Artifact 文件正文 | 去噪、识别候选父对象、提取变化与原因、形成 Proposal | 不能把一个本地窗口结论直接宣布为跨 Agent canonical state |
| 中央服 LLM | 当前 canonical Note、权限过滤后的同 scope proposals、compact Artifact members | 对象归并、兼容变化合并、父子关系、supersede / conflict、生成新 revision | 不能读取原始聊天、项目文件正文或改变权限 |
| 工程层 | identity、scope、ACL、hash、revision、时间和状态 | 幂等、顺序、冲突保护、原子落盘、索引、审计 | 不能用关键词猜设计事实 |

这些工程职责由公共 `Generated Route Asset Repository + Generated Proposal Engine` 承担，Design Route 只注册 `DesignGeneratedRouteStrategy`：校验 bound / domain / object level，构建同权限分区的 top K canonical candidates，运行 Design 专用 canonical decision，生成 Design Note 正文、Manifest 和搜索投影。中央装配根必须向 Strategy 注入 `CentralDesignCanonicalDecider`，不能退回 `current is None` 的确定性 new/evolve。公共引擎不能硬编码 Design 字段；Design 策略也不能直接写 revision、head、receipt 或 search generation。

Decider 在调用中央 LLM 前再次用 Proposal 的 ACL partition 获取允许候选，并通过 Generated Repository 对 exact revision 做读取鉴权。当前 canonical 正文完整提供；同对象候选最多提供少量完整正文，其余候选只有有界片段并标记 `content_complete=false`。`evolve / supersede` 只能选择输入列表中 `content_complete=true` 的 target，`duplicate` 只能 bind 输入候选；`new / conflict` 不得携带 target。决策必须回显工程实际读取的 `observed_target_revision/hash`。LLM 只能输出受控的决策、完整合并正文、可归一字段、搜索投影、stale-base action 和原因，工程层保留 identity、scope、ACL、revision/hash 与证据集合的最终控制权。

缺少中央 LLM key、调用失败、非法 JSON、越界 target 或不完整 merge 都不能走确定性 fallback；公共 Proposal worker 将原 Proposal 标为 retryable，保留 lease / payload hash / base，稍后以同一 Proposal 重试。这样不会阻塞 Agent 当前交互，但也不会把未经过中央治理的本地结论伪装成 canonical revision。

Proposal submit 只返回 `proposal_submitted`。客户端通过 terminal receipt / route-scoped sync 获得 `canonical_resource_id / accepted_canonical_revision / accepted_canonical_content_hash / binding_action`，之后才把 accepted base 写入 `canonical-link.json`。queued、running 或 retryable 均不能标记 `centrally_persisted`。

中央候选归并必须先经过既有 ACL 的确定性隔离，不能让 LLM 决定权限边界：项目共享 Proposal 只能看到和归并同一项目的共享 canonical Note；用户私有 Proposal 只能看到和归并同 owner 的私有 canonical Note。即使 scope、领域和对象名称相同，也不能跨越这两个权限维度互相作为 related candidate。

Proposal 的 owner / endpoint 必须来自 HTTP / Broker 验证后的 `AuthenticatedPrincipal`，不能信任请求 body 中自报的 `Identity`。全局 Bearer token 只证明“调用者知道服务 token”时，不足以支持跨设备 owner 归并；公共 transport 必须把 principal 注入 Engine，并校验 payload owner、endpoint registration 与 ACL partition 一致。

中央治理在后台运行，不阻塞 Agent。使用端只读取最近一次已经提交并建索引的 canonical revision；pending proposal 只用于展示“可能有尚未治理变化”的新鲜度提示，不能同步触发治理。

### 6.2 持续演进型资源语义

现有中央 Registry 更偏向文件资产。对于文件资产：

```text
同一 asset identity + 不同 hash
  -> 可能代表冲突、镜像差异或待确认更新
```

Design Change Proposal 到统一 Design Evolution Note 的内容变化是正常演进：

```text
同一 canonical resource_id + proposal base revision 匹配 + 新 content_hash
  -> 先持久化该 revision 的完整正文
  -> 记录 revision timeline 和 parent hash
  -> 再按 Design policy 更新允许的 named head、Manifest 和搜索文件
  -> 不进入普通文件冲突逻辑
```

因此中央服需要按资源类型区分 upsert 语义：

| resource_type | 更新语义 |
|---|---|
| 项目规则、skill、workflow 等文件资产 | 保持现有 asset identity / mirror / conflict 逻辑。 |
| `design_evolution` | 按稳定 canonical resource ID 和 canonical revision 更新，hash 变化视为正常演进。 |

设计 Note 的稳定 canonical resource ID 应由真实 `governed_scope_id`、`design_domain`、上层 `design_object_key`、权限维度和必要的稳定设计侧面生成。已经按现有 ACL 共享到项目的 canonical object 使用项目共享 identity，不包含 owner；个人 / 私有对象保留 owner identity，不能因为位于同一项目就被别人的 Proposal 合并。canonical ID 不能由当前聊天窗口、Agent 名、source workspace、主题相似度或某次文件 hash 直接生成。

项目 canonical Note 是 governed scope 的多 maintainer 对象，不是首个提交者的 owner-only branch。维护者集合和写权限来自项目 / 产品 scope grant：任一当前 maintainer 的 Proposal 都以同一个 canonical base 做 CAS，revision provenance 分别记录实际 principal。项目对象只推进对应 `latest_shared[scope_grant_id]`；`latest_owner / latest_owner_confirmed` 只存在于 owner-private canonical，不能用首个 owner head 代表项目当前状态。移除某个 maintainer 只撤销其后续写入和 source binding，不改变其它 maintainer 已合法提交的 revision 或项目 head。

这里必须明确：

```text
source_workspace_id：材料在哪里被观察到。
governed_scope_id：设计对象真正属于哪个 product / project。
```

两者可以不同。只有 workspace binding 成功不能生成 `governed_scope_id`；跨项目讨论、新产品讨论或归属证据不足时，Route 必须先留本机未绑定候选。

需要保证：

```text
同 proposal_id 或同 source range + Artifact full version digest：幂等 no-op。
proposal 已被 current canonical 完整吸收：必须返回 noop，不能因为 LLM 重新措辞生成 revision。
base revision 匹配且变化兼容：中央 CAS 生成更高 canonical revision，写不可变全文，再原子更新允许的 head。
proposal 基于旧 revision 但与当前变化兼容：在当前 revision 上 rebase 后生成新 revision。
proposal 明确替代旧方向：保留旧结论进入 evolution，再更新 current summary。
同对象变化互相冲突：记录 conflict candidate，不静默覆盖 canonical state。
子功能未改变父对象边界：只合并 artifact member 或拒绝，不生成 Note revision。
```

中央并发处理同时守两道 compare-and-swap：Proposal 声明的 canonical base 防止客户端分支漂移，决策携带的 `observed_target_revision/hash` 防止 LLM 读取 target 后另一请求又推进 head。任一道失败都使当前决策 stale 并 durable retry，不能把基于旧 target 正文生成的 merged content 直接 rebase 到新 head。冲突进入可查询、可解决的 review branch，worker 崩溃后的 running lease 必须可回收。

项目共享 canonical 与 owner-private canonical 属于不同权限 partition，普通 Proposal 不能跨 partition 互相作为候选。`share_enabled=false -> true` 不是改变 Proposal ACL 后静默换 identity，而是显式 publish/promotion 操作：Design 策略在目标 partition 受控执行 `new / evolve / duplicate(bind_existing)` 并记录 provenance，不产生额外的别名绑定状态。unshare 只停止该 principal 后续共享与当前 source binding，不自动删除其他 maintainer 的项目 canonical。User Knowledge Card 不复用这套 identity promotion，只移动自己的 shared head。

### 6.3 Generated Route Asset Manifest 判别契约

生成资产不携带文件 locator、空路径占位或文件 snapshot 策略，也不进入外部 Artifact reader。资源目录使用显式判别联合：

```text
ContextResourceManifest
  = ArtifactResourceManifest(manifest_kind=external_artifact, resource_id=aview_* | cview_*)
  | GeneratedRouteAssetManifest(manifest_kind=generated_route_asset)

GeneratedRouteAssetManifest
  manifest_kind = generated_route_asset
  identity_kind = local_generated_asset | canonical_generated_asset
  route_scope = design_thinking
  resource_type = design_evolution
  resource_ref = {local_resource_id} | {canonical_resource_id}
  title / description / compact summary / tags / intents
  governed_scope_type / governed_scope_id
  design_domain / design_object_key / binding_evidence_hashes
  source_workspace_ids / source_episode_refs / source_refs / last_checkpoint_hash
  artifact_refs[]
  artifact_members[] = {
    artifact_ref: {identity_kind, artifact_id, artifact_view_id},
    full_version_digest,
    governed_scope_ref,
    title,
    document_role,
    module_terms,
    binding_display
  }
  revision_ref = {local_revision, local_content_hash}
               | {requested_head, resolved_canonical_revision, canonical_content_hash}
  allowed_load_modes = [summary, search, line_range, full_text]
```

`ArtifactResourceManifest` 始终是一个已解析的 Route/Scope view 投影：同时携带 `artifact_view_id | canonical_view_id` 与 `local_artifact_id | canonical_artifact_resource_id` base ref。`lart/cart` base 本身不作为具有 Design 语义的 Manifest，也不能在多个 active views 中隐式选择权限。

`binding_display` 只能保存策略允许的相对路径显示；rename 后由 Artifact binding 更新，不能参与成员 identity。生成正文只从 Generated Route Asset Repository 的 exact revision 读取；它没有文件 locator，也不经过 owner file read-through。

本机读取使用 `local_resource_id + exact_local_revision + operation`。中央读取使用 `canonical_resource_id + requested_head | exact_canonical_revision + operation`；Broker 先按 caller、operation、scope grant 和该 revision publish record 解析成具体 revision，再返回 `resolved_head / resolved_revision / content_hash`。中央服不保存本机未绑定候选、LLM 思维链、原始聊天或完整文件 diff。

### 6.4 使用隔离的中央数据面

不新增 `design_decisions`、`design_principles` 等业务目录，也不把 Design 数据双写进 Generic Plane。中央 Broker 聚合三个隔离数据面：

```text
Generic Plane：通用 Resource 与其目录投影
Artifact Plane：Artifact SQLite 中的 cart / cview / grant / search / steward
Generated Plane：commit-control SQLite + 不可变 revision、Manifest、catalog 与 search generation 对象
```

通过独立价值闸门的上层真实方案 Artifact 与 Design Evolution Note 可以是并列 Resource；父对象内部的局部文档只作为 `artifact_members`，不把每份项目文档都提升成中央 Resource，也不把项目文件正文放入 `resources/generated/`：

```text
design_artifact
  = Agent 实际创建或修改的 .md/.mdc
  = 只有描述上层产品能力、系统 / 框架 / 跨模块边界时才是独立当前方案 Resource
  = 本机复用 lart base/source binding，并创建 Design aview
  = 中央复用 cart base/source binding，并创建 Design cview
  = cview 只存 Design Manifest / summary / full version digest / 安全 binding display / ACL

artifact_member
  = 父对象内部的具体模块、路由、组件或动效文档
  = 以 stable Artifact base ref + full version digest 保存到父对象薄成员索引，不成为可独立推荐 Resource
  = 使用端命中局部问题时返回父对象 + 已授权 Design cview selector；相对路径只作为当前 binding display

design_evolution
  = Route 根据聊天维护的生成资产
  = 设计原因和演进过程的事实来源
  = 中央保存每个正式完整 revision 与 named heads
```

`design_artifact` 必须通过公共 Local Artifact Registry 获得随机、opaque 且不随路径 / 类型 / 内容变化的 `lart` base identity。repo fingerprint、relative path 和 full hash 分别属于 binding/source version；`design_artifact` 语义与 ACL 属于 Design aview。有明确 move / file-id / VCS rename proof 时重命名保持 base identity，旧路径仍存在的 copy 即使 hash 相同也创建新 base，不得仅按标题或 hash 猜测。

Design aview/cview Manifest 的检索字段至少包括：

```text
design_domain
object_kind
design_object_key
canonical_name / object_aliases
module_terms
document_role: current_spec | subsystem_spec | implementation_plan | decision_record | unknown
lifecycle_state: current | candidate | superseded | unknown
agent_observed_at
agent_provenance
 coverage
```

中央 `cart` 是无语义 base，`cview(route_scope=design_thinking, governed_scope_ref)` 才是搜索、推荐和读取 selector。工程索引只发布 caller 有权 discover 的 exact cview/revision；外部 Artifact 正文读取还必须由 active grant 固定 source endpoint 的 exact aview/revision、source binding/revision、canonical record revision、full digest、operation 与 grant scope。view 的 `governed_scope_ref` 和授权的 `grant_scope_ref` 分开校验。一个 cart 存在多个 active cview 时，直接用 cart 请求语义资源必须 fail-closed，不能任意选择一个 view，也不能把 Route 1 / User sibling view 的字段或权限带入 Design。

只有本机 AI 判断为具有独立长期价值的上层产品、技术或美术设计产物的文档才发布为 `design_artifact`。局部模块方案进入父对象 `artifact_members`；普通 README、汇报、分享稿、执行记录、临时笔记、开发 skill / 守门 Agent / 测试工具 / 个人工作流和已完成的边缘功能留在本机 negative cache。此判定不新增权限，也不把 Artifact 自动提升为 official resource。

Artifact LLM 只输出唯一分类结论 `artifact_disposition = standalone_resource | parent_member | reject`；`is_design_artifact` 仅可由工程内部从 disposition 派生，不能要求模型同时维护两个可能冲突的结论。批量返回中的某个 observation 缺失、引用错误或未通过业务 validator 时，仅该文档留在 Inbox 重试；同批已合法文档继续完成，不能整批回滚或一起重试，也不再为非法项额外调用一次 repair LLM。

插件侧 Design 调用与中央 Design 查询 / canonical 决策统一使用 Chat Completions Structured Outputs：`response_format.type=json_schema`、`strict=true`，每个 task 使用稳定静态 schema，不在 prompt 中重复维护一份伪 schema，也不回退到 `json_object`。严格 schema 负责闭合字段、必填项、对象 / 数组类型和固定枚举；工程 validator 继续负责 observation / projection / artifact / candidate 的 exact ID、完整覆盖、跨字段组合、权限、正文大小和 canonical CAS。provider refusal、token 截断或结构化输出缺失分别显式失败；业务 validator 不通过时只重试所属 processing unit，不让 LLM 猜补授权事实。

落盘口径：

| 位置 | 内容 |
|---|---|
| `artifact-registry.db`：`canonical_artifacts` / `canonical_artifact_bindings` | 外部 Artifact 的 cart base、完整版本与 endpoint source bindings；不保存文件正文，也不直接作为 Design 搜索结果。 |
| `artifact-registry.db`：`canonical_artifact_views` / grants | 外部 Design Artifact 的 cview Manifest、view revision 与 ACL；grant 另存授权 scope，并固定可回源 endpoint 的 aview/revision。搜索、推荐和读取必须选择 exact view。 |
| `artifact-registry.db`：`artifact_design_memberships` | 当前 Design Artifact 的父子对象关系；成员由同 scope + exact `parent_object_key` + 相同权限版本确定性挂接。关系变化只刷新父搜索投影，不改变父文件的 aview/cview revision。 |
| `artifact-registry.db`：`artifact_search_documents` / `artifact_search_partitions` / `artifact_search_postings` | 与 cview 发布、grant 变化、更新、撤销同一事务维护的稀疏 token index；posting 每个 token/cview 只存一次，owner/scope 权限另存 partition 关系。query 最多 24 个 term，按 caller 当前 partitions 联接召回 view id，空查询与 term 查询都固定最多 exact 检查 256 个 candidate，返回 `truncated`。 |
| `artifact-registry.db`：`artifact_steward_jobs` / `artifact_steward_projections` / `artifact_steward_actions` | 外部 Design Artifact cview 的 Central LLM 异步治理。投影固定到 exact view revision，归一目录、摘要、标签、适用边界、风险、重复和维护建议；不修改 Artifact identity、ACL 或原始 Manifest，也不双写 Generic Resource。 |
| `resources/generated/{canonical_resource_id}/manifest.json` | Design Evolution Note 的 `GeneratedRouteAssetManifest`：显式 generated 判别类型、canonical ref、head refs 和 current compact metadata；不含外部文件 locator；不存在根级 Manifest 兼容读取。 |
| `proposals/design_thinking/pending/{proposal_id}-{proposal_payload_hash}.json` | queued / leased / retryable Proposal 的完整安全 envelope；冲突进入独立 review 区。 |
| `proposals/design_thinking/receipts/{shard}/{proposal_id}.json` | 持久终态幂等回执；含 proposal hash、engine action、Design route decision、accepted canonical revision / hash 和 binding action。 |
| `resources/generated/{canonical_resource_id}/revisions/{canonical_revision}-{content_hash}.md` | 每个正式 canonical revision 的不可变完整 `summary + evolution_text`。 |
| `resources/generated/{canonical_resource_id}/revisions/{canonical_revision}.json` | parent canonical revision/base hash、Proposal ids、governance run、review / publish metadata。 |
| `resources/generated/{canonical_resource_id}/revision-access/{canonical_revision}.json` | 该 exact revision 自身的 owner、confirmation、publication scope/grant 和 lifecycle 授权事实。 |
| `resources/generated/{canonical_resource_id}/heads.json` | owner-private 资源可有 `latest_owner / latest_owner_confirmed`；项目 canonical 只保存 `latest_shared{scope_grant_id -> revision/hash}`，由任一有效 maintainer 通过 CAS 推进。 |
| `timeline/resource_revisions/{canonical_resource_id}/{canonical_revision}.json` | 可审计的 canonical revision timeline；不保存原始聊天。 |
| `transactions/generated-commits/{commit_id}.json` | Central Commit Coordinator journal：proposal hash、base、staged blobs、目标 head / Manifest / search generation、commit state 和 recovery decision。 |
| `catalog/generated/design_thinking.json` | Design Generated canonical catalog 与单调 high watermark；只服务同步和 generation 构建，不在搜索请求中逐项扫描。 |
| `indexes/generated-route-search/design_thinking/current.json` | 当前不可变 search generation 指针、schema、document count、catalog high watermark 与固定 candidate budget。 |
| `indexes/generated-route-search/design_thinking/generations/{generation}/generation.json` | generation 完成标记、base generation 与文档数。 |
| `indexes/generated-route-search/design_thinking/generations/{generation}/docs/{canonical_resource_id}.json` | 每个 Design Evolution Note 的 compact search doc，带 exact revision/hash 和对象、模块、问题类型等安全字段。 |
| `indexes/generated-route-search/design_thinking/generations/{generation}/postings.sqlite3` | `generated_route_search.v9` immutable sparse postings；每个 document 最多 64 个强关联词，summary / evolution excerpt 不进入 posting；term/contributor 与 permission partition 分表，新增 scope/access-principal 不复制整套词元。中央共享分区固定为 `scope:<governed_scope_ref>:acl:<version>:lifecycle:<epoch>`，owner-private 与无中央 Scope Directory 时的 access-principal 分区保持各自闭合语义，固定最多扫描 256 个 candidate。项目查询只能进入调用者当前获权且版本一致的 scope partition；隐藏或旧 ACL/lifecycle 候选不占预算、total hint 或截断统计，召回后仍复核 Manifest/head/grant/revision/hash。 |

公共 Generated Repository 保存全部正式 revision 的不可变全文，并通过 named heads 定位当前视图；不写 current / backup 正文副本或 metadata-only history。Broker / HTTP / Client / Sidecar 的 `summary / search / line_range / full_text` 都必须先解析 `head | exact_revision` 并返回 `resolved_revision / resolved_head / content_hash`，不能让历史 summary 偷用当前 Manifest summary。

新设备恢复走 `list_generated_route_assets(route_scope=design_thinking, resource_type=design_evolution, governed_scope_ref, cursor)` 分页目录并同步 terminal receipts、bindings 和 heads；owner 由 `AuthenticatedPrincipal` 推导。不再通过“方案 设计”等自然语言搜索及固定 limit 猜资源清单。默认只安装每个资源解析后的可读 exact revision；任一历史正式 revision 仍可按需从中央读取完整正文。

Generated 搜索索引采用 generation 发布：后台在新 generation 中完成 compact docs 与 `postings.sqlite3`，校验完成后随 canonical commit 原子切换 `indexes/generated-route-search/design_thinking/current.json`。使用端始终读取一个完整 generation，不能在 `clear + rebuild` 的中间状态看到空索引或半套索引。只保留 active generation 与最近两个旧 generation；Windows 正在读取的旧文件删除失败时留待后续提交重试。通用 Context Resource 的 `indexes/search/*` 是另一套索引，Design Generated 不向其中双写。

#### Central Commit Coordinator

revision、timeline、head、Manifest、search generation 和 terminal receipt 不能靠多文件顺序写伪装成原子提交。公共 Central Commit Coordinator 使用唯一 `commit_id` 和 durable journal：

```text
1. 在 canonical resource / ACL partition 锁内校验 principal、Proposal hash 和 canonical base，并记录 active search generation base；Coordinator 对 generation pointer 更新串行化。
2. 写不可变 revision 正文、revision metadata 和完整 search generation 到 staging，并校验 content hash / generation digest。
3. journal 持久化 prepared：记录所有 staged object、旧/新 head、Manifest、search generation 和 receipt payload。
4. 在中央 control DB 的同一个 WAL transaction 中提交 revision metadata、timeline、named head、GeneratedRouteAssetManifest、active search generation pointer CAS、terminal receipt 和 journal=committed；generation base 已变化时只重建 / 合并 search projection，不重跑 Design LLM 或改 Proposal decision。
5. transaction 成功后再清理 staging；正文 blob 即使提前存在也不可见，任何 reader 只跟随 committed control record。
```

启动必须先恢复 journal 再开放 Proposal ingress：`prepared` 且没有 committed control record 的事务要么按相同 Proposal hash 继续提交，要么丢弃 staging；已有 committed control record 的事务只补清理并重放同一 terminal receipt，绝不重复调用 Design LLM、创建新 revision 或再次推进 head。任一步故障都不能出现 head / Manifest / search generation 指向不同 revision；同 proposal id + 同 hash 始终返回同一结果，不同 hash fail-fast conflict。

只有被项目负责人按现有机制提升的资源才进入 `official_resource_ids`。普通设计演进 Note 不自动成为团队规范或项目官方事实。

### 6.5 使用端工程召回与中央 LLM 判断

治理端可以慢，但每次治理成功后必须同步生成轻量搜索文件。使用端的“快”不等于完全工程化：纯关键词和固定评分可能找不准设计原因、模块变化和语义相近的方案。

正式口径是：

```text
工程层负责把全服务器缩小成安全、紧凑的小候选集。
中央服 LLM 负责在小候选内理解用户问题、筛选、排序和判断。
必要时，LLM 可以通过受控工具继续抓取候选资源的局部演进片段。
任何阶段都不能把整个 resources / projects / users / indexes 目录交给 LLM。
```

每个 `design_evolution` 和 `design_artifact` 资源都生成 compact search doc。Artifact 文档增加 `artifact_ref/full_version_digest/document_role/lifecycle_state/binding_display`，但不包含原文或本机绝对路径；`binding_display` 不参与 identity：

```json
{
  "canonical_resource_id": "resource_xxx",
  "project_ids": ["project_xxx"],
  "owner_user_id": "gz1270",
  "resource_type": "design_evolution",
  "route_scope": "design_thinking",
  "subject": "aaa 方案",
  "summary": "当前方案摘要",
  "evolution_excerpt": "形成当前方案的主要变化和原因",
  "module_terms": ["bbb"],
  "tags": [],
  "intents": [],
  "question_types": [
    "current_solution",
    "design_rationale",
    "module_change_reason"
  ],
  "canonical_revision": 4,
  "updated_at": ""
}
```

第一阶段由工程搜索完成有界缩小：

```text
用户问题
  -> 确定性 QueryPlan 提取 project / subject / module / question_type / lexical terms
  -> Artifact 分支从自己的 view index 取得有界 cview id
  -> Generated 分支从当前 generation 的 owner-private/shared + exact governed-scope term postings 取得 canonical id
  -> 两个分支都执行固定 candidate scan budget；超限显式返回 truncated
  -> 按 candidate id 定点读取 cview 或 Generated compact doc
  -> 回到 Manifest / head / grant 做 exact ACL、revision、hash 和状态复核
  -> 确定性打分并截断为 top K
```

Generated postings 最多接收 24 个查询 term，每个 generation 固定 256 个 candidate scan budget；空 query 也只能从 partition 的有界 browse candidates 取候选。响应回显 `candidate_scan_budget / candidate_scanned / candidate_total_hint / truncated`。compact doc 只能按 postings 返回的 canonical id 定点 hydrate；禁止每个 `/resources/search` 请求调用 `list_resources()`、遍历 route catalog 或扫描全部 docs。每个中央候选还必须返回 `exact_resource_selector.v1`，固定 `plane + canonical_resource_id + canonical_revision + content_digest + scope_ref + grant_id`；后续 inspect / read / pack 原样传递，selector 已过期时重新搜索，不能静默读取新 head。

问题类型的资源优先级：

| question_type | 第一优先 | 第二优先 |
|---|---|---|
| `current_solution` | `design_artifact` 且 `lifecycle_state=current/unknown` | `design_evolution` 当前摘要 |
| `design_rationale` | `design_evolution` | 同对象 `design_artifact` |
| `module_change_reason` | 模块命中的 `design_evolution` | 同对象或同模块 `design_artifact` |

Artifact cview 把 `governed scope + design_domain + design_object_key + canonical name / aliases + 当前成员强关联词` 写入自己的 search projection，因此查询具体子方案仍能召回当前方案父对象。Generated Design Evolution 只索引自身对象 identity、摘要边界和对象专属 `module_terms`，不再继承 `artifact_members` 的全部标题和模块词；成员仍随 exact revision 作为 related resources 披露。这样同一份高层 Artifact 被多个 Note 引用时，不会让每个 Product / Architecture / Subsystem Note 都匹配整份文档词表。

Sidecar 聚合本机与中央结果后，再按 `governed scope + design_object_key` 折叠展示：已排序第一项保持主结果，保证 `current_solution` 仍优先 current spec、`design_rationale` 仍优先 Evolution；同对象的本机 Evolution、中央 Evolution 和 current spec 进入 `related_design_resources`，各自保留 exact selector，不再平铺成几个看似竞争的方案。

第二阶段是条件式中央 LLM，而不是每个设计问题都同步调用。方案类问题不先运行面向异构资源的通用 rerank：

```text
query + query_plan + top K compact candidates
  -> 若对象名 / alias / artifact member 精确命中且第一名优势明确，直接返回工程结果
  -> 若候选接近、对象宽泛、存在冲突或问题要求原因判断，再调用 Design 专用 LLM
  -> 判断哪些候选真正回答当前问题
  -> 过滤语义相似但实际无关的资源
  -> 对候选重新排序
  -> 生成推荐理由
  -> 必要时请求候选内局部抓取
```

通用 rerank 与 Design 专用判断不能串行重复调用。精确 `current_solution` 查询必须走快速路径，不能为了形式上的“AI 判断”固定增加一次 8 秒调用。`design_rationale / module_change_reason`、宽泛查询、低置信或近比分候选仍由 LLM 判断。Design 专用 LLM 超时或不可用时，回退到已经按 exact view、resource type、scope 与 lexical 命中排好的工程候选，并明确标记语义判断未完成；不能因此把不相关 Skill 提到 Design Note 前面。

这与 Agent 使用文件工具的方式一致：LLM 可以反复搜索、读取和判断，但每次读取都通过工程工具限定范围，而不是一次性加载整个服务器。

设计演进查询当前提供三个中央内部工具：

| 工具 | 输入边界 | 返回 |
|---|---|---|
| `search_compact_candidates` | 用户身份、query、workspace、scope | 权限过滤后的 top K compact candidates。 |
| `get_candidate_summaries` | 已进入候选集的 resource_id | 当前摘要、revision、updated_at 和适用边界。 |
| `search_candidate_evolution` | 候选 resource_id、模块词或原因词、片段上限 | `evolution_text` 中的少量命中片段及上下文。 |

工具边界：

```text
只能读取已经通过 discover 权限和 scope 过滤的 resource_id。
不能接受任意服务器文件路径。
不能列出整个目录。
不能读取原始聊天。
每轮候选数量、片段长度和抓取轮数必须有上限。
```

中央搜索缓存按 `identity / permission version + normalized question type + normalized object terms + top K candidate digest` 建键。无关资源发布导致 catalog generation 更新时，只要实际 top K 候选内容未变，就不能使同一语义查询缓存失效；候选 revision、权限或风险变化必须失效。多进程写缓存使用进程唯一临时文件和原子 replace，不能竞争固定 `.tmp`。

当前实现需要维持两条延迟预算：精确对象 / member 的当前方案发现走工程快速路径；必须语义判断的模糊或原因类查询只把最多 8 个 compact candidates 和受控片段交给中央 LLM。治理端 Artifact 分类则先做一批候选的父对象分组，再在同一次批量 LLM 调用中分类，不能把“batch size=8”实现成 8 次串行请求；单项坏结果不得阻塞同批合法结果。

当前 Route 已提供候选内的受控 `evolution_text` 片段抓取。对于“为什么这样设计”“bbb 模块为什么改动”这类问题，仅靠 360 字以内的 `summary_short` 不足时，中央 LLM 先选出少量 Note，再由工程工具返回相关演进片段完成判断。

具体成员的消费按父对象类型分开，不能混用：

- 当前 `design_artifact` 搜索结果动态返回最多 20 个 `design_artifact_members`。每个成员已经携带自己的 Artifact `exact_resource_selector.v1` 和 `allowed_read_operations`。若当前 endpoint 也持有与 selector 完全一致的本地 aview，Sidecar 额外附加 `local_artifact_view_id + preferred_read(local_agent_file_tools_preferred)`，使用端先 inspect/read 该 aview 取得授权本机路径并使用 Agent 原生文件能力；否则把成员 cview + selector 原样交给 `read_context_resource_tool`。两种情况都不使用父 selector，也不调用 Generated member resolver。
- Generated `design_evolution` 返回的是该 canonical revision 固定的 `artifact_members` 快照。只有这种不可变父 Note 才把父 Generated selector + 所选 `canonical_view_id` 交给 `resolve_design_artifact_member_tool`，并使用闭合 `design_member_read.v1`。

两条路径都不能通过父正文或相对路径猜测子内容。撤权、owner offline、stale revision/digest 或 echo 篡改必须 fail-closed，失败 envelope 不夹带正文。Owner 侧发现中央已经授权的 selector 与本机安装投影暂时不一致时，中央统一返回 `status=stale + reason=artifact_source_version_synchronizing + retry_after_seconds`；这不是无权限。使用端保留已取得的索引摘要，等待后重新搜索并且只用新搜索返回的 selector 重试，绝不静默前进版本，也不向普通用户暴露内部 capability/binding 错误。

时间字段同样必须明确：`source_observed_at` 是治理端观察该源版本的时间，`central_indexed_at` 是中央登记/刷新搜索投影的时间；两者都不是可信的源文件最后修改时间。`canonical_record_revision / canonical_view_revision` 表示 Artifact 中央登记版本，也不能被解释为 V1→V2 的设计演进历史。真正回答“怎么逐步迭代”的来源只能是匹配对象的 Design Evolution Note 或其它明确变更证据。

父 Note 自身的中央正文读取使用 `canonical_generated_exact_read_response.v1`。成功响应只能包含固定字段并逐项回显 canonical id、exact revision/hash、scope/grant 和 operation；多余字段、错误 echo 或 denied 响应中的 content 一律拒绝。两份读取契约都进入 Broker / Sidecar health schema map，旧进程不能只因端口可连通而被当成 ready。

速度来自工程预筛后 LLM 输入很小，而不是排除 LLM。LLM 超时或不可用时可以降级为工程候选和摘要结果，但必须明确语义判断未完成，不能把降级结果包装成同等准确。

中央服搜索返回的是“最近一次已完成治理并建立索引的状态”。如果后台仍有未处理增量，使用端应展示 `updated_at` / revision 和可能陈旧的边界，不能为了追求最新而同步等待治理端跑完。

### 6.6 中央服 LLM 的两类任务

中央服 LLM 使用同一中央能力配置，但任务边界分为两类：

| 任务 | 作用 | 输入 |
|---|---|---|
| Proposal / canonical 维护治理 | 父对象归并、兼容变化合并、子证据吸收、冲突和过期治理 | 待治理 Proposal + 当前 canonical revision + 工程筛选的同 scope related candidates。 |
| 使用端搜索 | query 理解、候选筛选、rerank、局部演进片段判断 | query + top K compact candidates + 受控候选片段。 |

在 Proposal / canonical 维护任务中，Central Steward 只治理本机生成的结构化 Proposal、紧凑变化摘要和中央当前 canonical Note：

```text
确认 proposal 是否属于已有上层对象或应创建新的上层对象。
将局部功能降为 artifact member，或在没有父对象价值时拒绝。
把不同窗口 / Agent / endpoint 的兼容变化合并进同一个 canonical revision。
识别相似、冲突、过期或被替代的方向。
生成 related_resource_ids、conflict_hint、superseded_hint 和新 revision。
归一 summary、evolution、tags、intents，增强“为什么这样设计”“某模块为什么改动”的搜索召回。
```

当前工程契约是 `design_canonical_decision.v1`：输出 `decision / target_candidate_id / merged_content / normalized / search_projection / stale_base_action / reason`。target 必须来自工程输入；`evolve / supersede` 的 `merged_content` 是将被不可变提交的完整 Markdown，不接受只返回 patch、局部摘要或“以后再合并”的中间状态。生成 revision 前，公共 Repository 仍会按 Proposal 声明的 base 与当前 named head 执行 CAS；语义 rebase 只有在 LLM 已读取当前 exact revision 并明确输出 `stale_base_action=rebase` 时才允许。

它不能：

```text
读取原始聊天。
把 AI 或用户一句话直接认定为项目官方决策。
决定权限。
绕过项目负责人机制提升 official resource。
把普通设计过程自动转成团队规范。
因为多个 proposal 来自同一 workspace 就把不同对象强行合并。
因为一个局部模块有完整方案文档就自动创建独立中央资源。
```

---

## 7. 使用端召回闭环

本 Route 是否成立，最终以 Agent 能否快速、稳定地回答真实问题为准。

使用端和治理端必须解耦：

```text
治理端：后台异步积累和更新 Design Evolution Note，可以慢，不阻塞用户。
使用端：工程索引快速缩小候选，中央服 LLM 对候选做语义筛选、受控抓取和判断。
```

用户询问当前方案时，不应先触发一次设计治理再等待结果。系统基于最近一次已索引的 revision 搜索，由中央 LLM 在工程候选内判断，并明确 `updated_at`；后台尚未治理的聊天增量不伪装成已经进入当前方案。

### 7.1 “当前 aaa 方案是怎么样的？”

召回路径：

```text
query 中识别主题 aaa
  -> 命中 question_type=current_solution
  -> Artifact view index 与 Design Generated postings 各自召回有界候选
  -> 工程层按 exact scope、subject、tags、intents、document_role、lifecycle_state 和权限筛出 top K
  -> 用稳定 design object fields 合并同对象 Artifact 与 Note，不做全库补扫
  -> 中央 LLM 过滤无关候选，优先选择真实 Artifact
  -> 当前 checkout 存在时返回 local_file_reference，由 Agent 原生文件工具读取实际 MD；否则只返回带更新时间的中央摘要
```

回答必须包括：

```text
当前有效方案摘要。
最后更新时间或新鲜度。
主要关联 artifact 引用。
如果存在多个相近方案，明确区分而不是擅自合并。
```

### 7.2 “当前 aaa 方案为什么这么设计？”

召回路径：

```text
先定位 aaa 对当前 caller 可读的 resolved Design Evolution head
  -> 命中 question_type=design_rationale
  -> 工程召回 top K compact candidates
  -> 中央 LLM 选择少量相关 Note
  -> 工程工具返回候选内 evolution_text 相关片段
  -> 中央 LLM 判断关键变化、原因、旧方向和当前结论
  -> 必要时加载相关 Note 或 artifact 摘要
```

回答必须区分：

```text
当前结论是什么。
促成当前结论的主要原因是什么。
此前有哪些重要方向被调整或替代。
哪些内容仍然不确定。
```

### 7.3 “当前 aaa 方案中的 bbb 模块为什么要改动？”

召回路径：

```text
定位 aaa 的 Design Evolution Note
  -> 命中 question_type=module_change_reason
  -> 工程层用 bbb 在 summary / entities / tags / intents 中缩小候选
  -> 中央 LLM 选择相关 Note 并请求 search_candidate_evolution
  -> 工程工具只返回候选内包含 bbb 的相关演进片段
  -> 中央 LLM 结合片段判断改动原因
  -> 关联同期 artifact_refs 和必要的项目文件引用
```

为了支持该问题，本机 AI 在更新 `evolution_text` 时应保留明确的模块名、变化动作和原因，例如：

```text
bbb 模块原本同时负责同步发布和 LLM 分类。由于分类调用会阻塞发布链路，后续将 bbb 拆为快速发布和异步治理两部分。
```

不能只生成“对架构进行了优化”这种无法定位模块和原因的空泛摘要。

### 7.4 使用端工具关系

继续复用现有使用端工具：

| 工具 | 用途 |
|---|---|
| `recommend_context_resources` | 按方案名、模块名和问题意图召回真实 Design Artifact 与 Design Evolution Note。 |
| `inspect_context_resource` | 查看 subject、summary、更新时间、Artifact 相对路径、关联对象和适用边界。 |
| `read_context_resource(summary)` | 获取当前方案摘要。 |
| `read_context_resource(search)` | 在 evolution_text 中定位模块、变化和原因。 |
| `read_context_resource(full_text)` | 读取完整的“当前摘要 + 演进过程”。 |
| `get_context_pack` | 将相关设计 Note 与其他上下文资源一起提供给 Agent。 |

当前用户本机生成的 Design Evolution Note 属于 shared-context 生成资产，不等同于业务工作区源文件。未同步时由本机 durable local revision 返回；中央持久化后由中央授权 revision 返回。新设备先通过 route-scoped catalog 同步 canonical binding 与可读 heads，安装解析后的 exact revision，后续 Proposal 显式引用该 canonical base。关联的业务文件仍按现有规则返回 `local_file_references`，由 Agent 使用原生文件工具读取。

---

## 8. 失败与降级

| 情况 | 处理 |
|---|---|
| 没有可读取的聊天增量 | 只更新事件运行态，不生成设计结论。 |
| 接入前历史部分不可读 | 记录 Resolver coverage 和 unavailable reason；允许基于可读证据渐进更新，但不得声称已还原完整演进。 |
| 本机 LLM 不可用 | 检查点进入可重试状态，不阻塞 Agent，不使用硬编码关键字生成设计事实。 |
| 历史早于 30 天 | 不进入自动 source inventory；不因此删除已有 Note 或中央 revision。 |
| 历史时间戳缺失 | coverage 记录排除原因，不使用文件 mtime 猜测并扩大回补范围。 |
| 原生摘要存在 | 作为窗口压缩检查点参与判断，不直接声称摘要内容已经人工确认。 |
| 增量不属于设计活动 | 写 negative cache 和游标，避免重复分析。 |
| 没有持久设计对象 | 标记 rejected 并写 negative cache；不能因为出现选择、修改或确认就生成 Note。 |
| 只有已完成的边缘功能或局部实现 | 如果不能证明改变上层对象边界，归入父对象薄证据或写 negative cache，不生成独立 Resource。 |
| 一次性内容生产被识别为设计讨论 | 以分享稿、汇报、文案、案例组织、普通文档编辑等反例规则拒绝，不发布。 |
| 有设计价值但对象归属置信度低 | 暂存本机 `unbound_design_candidate`，等待后续增量自动修正，不打扰用户、不上传。 |
| 聊天 workspace 与设计对象不一致 | 保留 source workspace 作为来源证据；只按独立 product / project / artifact 证据绑定 governed object，禁止自动挂当前 workspace。 |
| 只能凭主题相似匹配已有项目或 Note | 不建立归属；主题相似只用于候选排序，结果留本机等待证据。 |
| 没有最终文档 | 仍可根据聊天增量维护 Note；artifact 不是必需条件。 |
| 有文件变化但没有设计语义 | 只记录 artifact hint，不自动声称方案发生变化。 |
| Agent 修改了普通 README、分享稿或临时记录 | Artifact 分类器拒绝并写本机 negative cache，不生成 `design_artifact`。 |
| 聊天或文档讨论开发 skill、变更守门 Agent、代码审查 / 测试工具或个人开发流程 | 默认不进入 Design Route；由项目资产 / 能力 Route 处理。只有明确面向最终用户的产品能力证据才允许重新判断。 |
| Artifact 批量结果中只有一个 observation 缺失、引用错误或业务校验非法 | 只 retry 该 observation，不再额外调用 repair LLM；同批合法项照常生成 member、negative cache 或 Resource。 |
| Artifact 文件真实删除 | 本机在一个 Registry 事务中把 lart/base binding 标记 missing 并持久化 `ArtifactRegistryCommand(operation=unregister_binding)`；中央不可用时保留同一 command retry。只撤当前 source binding，不能 revoke 其它 owner / endpoint 的 cart。sole-owner private 或 maintainer 明确 revoke 仍需独立权限 + canonical record CAS + 无其它有效 binding 校验。 |
| 文件仍存在但重新判定为非 Design | 只 detach `design_thinking` claim、删除 Design aview 并停用父对象 member；lart base/source binding 与 Route 1、User 等 sibling views 保留，不发 unregister、不改变它们的 lifecycle 或 ACL。 |
| Artifact 分类 LLM 不可用 | Artifact Inbox 保留 retryable 并指数退避，不推进为正式 Design aview/cview；确定性信号只用于收窄输入，不能替代 LLM 作设计语义结论。 |
| task lease 超时 | 公共 scheduler 回收 lease 并重放同一 `processing_unit_id`；不得产生重复 revision 或永久 `running`。 |
| Effect 已执行但 cursor / task 尚未提交时崩溃 | WAL 与 Effect receipt 识别已完成副作用并幂等收尾；不得重复写资源，也不得跳过未提交区间。 |
| batch 中单个 projection / schema 非法 | 只隔离该 processing unit 并记录 retry / reject；同批其它合法项继续完成。 |
| Source Catalog vault 暂不可读 | 记录 coverage / source_unavailable，不推进对应 cursor，也不把 locator 复制到 Route 状态绕过。 |
| 中央服不可用 | 本机 Proposal 写入 durable queue 等待重试；已经提交的 canonical revision 仍可读取，不能由本机候选静默覆盖中央统一状态。 |
| 中央 Provider、超时、非法模型输出或生成正文文本质量异常 | Proposal 始终保持 retryable 并执行有上限指数退避；不因尝试次数达到阈值转成永久 failed。确定性的 Proposal schema、权限和身份错误才终态失败。 |
| 本机或中央生成正文包含不可逆乱码、非法控制字符或 surrogate | 公共文本质量门在 revision / Proposal / Decision / 搜索写入前拒绝；坏的本机或 Proposal 输入不落盘，坏的中央模型输出保留 Proposal 重试。 |
| 用户关闭上传 | Note 只留本机 durable resources，标记 `local_only`，明确无法保证换电脑后恢复。 |
| 用户只关闭分享 | `upload_enabled=true` 时正式 revision 仍以 owner-private publish record 持久化并只推进 `latest_owner`；`latest_shared` 不推进，其他用户不可发现或读取。 |
| 用户清理 cache | 只删除可重建索引，不得删除本机正式 revisions、local head 或 canonical binding；中央已接受的 revision 可按 catalog + exact revision 重新安装。 |
| 用户换电脑 | 先通过 route-scoped 分页 catalog 同步可见 canonical resources、terminal receipts、bindings 和 heads，再安装当前可读 exact revision；后续 local Proposal 显式引用该 canonical revision / hash。 |

---

## 9. 当前实现

| 状态 | 当前结果 |
|---|---|
| 已实现 | Conversation Governance Runtime 统一稳定 source identity、locator vault、attribution、事务控制面、task lease、processing unit / Effect receipt 和 batch scheduler；Design 只注册自己的 consumer policy 与 processor。 |
| 已实现 | Generated Route Asset Repository + Proposal Engine 提供 local / canonical 双时间线、processing-unit 幂等、不可变全文 revision、named heads、durable outbox / status / terminal receipt、review、grant control、分页 catalog / change feed 和 revision-access 授权。 |
| 已实现 | Central Commit Coordinator 已完成：staging、durable prepared journal、SQLite WAL committed control、原子可见性、启动 recovery、head / search CAS、完整 search generation 和故障注入；Generated Manifest 使用显式判别联合。 |
| 已实现 | Local Artifact Registry 使用 owner-private `lart` base + Route/Scope `aview`；中央使用 `cart` base + `cview`。Design 语义与 ACL 只在 Design view，sibling Route views 不串线；Artifact Inbox 只负责观察。 |
| 已实现 | Observation Window、稳定窗口/会话 id、不可变 window governance slice、增量游标和可恢复的 window-aware 后台治理队列；sibling window 活跃不再形成 workspace blocker。 |
| 已实现 | workspace 接管协调：Codex / Claude Code Resolver、Cursor coverage 降级、adoption boundary、分片 backfill、live high watermark、catch-up 和 coverage。 |
| 已实现 | 30 天固定历史窗口：Design consumer 以公共 Runtime 创建 adoption 的事务时间计算 `history_window_start_at`，按消息 / turn 时间戳过滤；event.created_at 不充当精确事务边界。 |
| 已实现 | Codex 窗口安全投影：`compacted.message`、`task_started`、`task_complete.last_agent_message`、`turn_aborted`，并去除双记录、reasoning、工具、执行过程和强签名运行时注入消息。 |
| 已实现 | 调度隔离：当前增量 / 显式请求高于历史 backfill，历史 LLM 重试降权并指数退避。 |
| 已实现 | Design 单次 LLM 默认最多 120 秒，Route durable 时间片为 240 秒、最小启动窗口 125 秒；ready projection 优先于新 history triage / Artifact batch。Admission 并发并持久化 processing stage；本机按 governed object identity / matched resource 获取 keyed lease、重新读取最新 head、维护完整 Note 并以 parent revision/hash CAS，异对象并发、同对象串行。所有声明并发安全的 durable Route 在同一波最多占用 endpoint Provider 槽数，当前 4 槽下三条长 Route 可同波启动并按公平顺序获得 `2/1/1`，不再让第三条等待前两条耗完整个时间片；总 Provider 并发仍固定不超过 4。后台事件仍受 300 秒总时限与 workspace / Route 公平轮转；可靠 active 只 fence 同窗口 projection，匿名 unknown 才对 workspace fail-closed。共享 endpoint / workspace 次数预算保留但默认不限额，可由 CLI 实时启用。 |
| 已实现 | 首个 reconcile 处理至多 200 个历史候选后关闭 bootstrap；当前页提交后立即沿同一 frozen window slice 续接 durable cursor，filtered / deduplicated 页也继续前进，不再等待一小时 reconcile。slice 穷尽后按 24 小时周期低频 discovery 新 transcript；两次 discovery 之间只刷新已绑定 transcript delta 和 Hook inbox。 |
| 已实现 | window/source 是发现身份；processing unit 按 cursor 默认最多 40 条安全消息、24000 字符，独立 lease / receipt / cursor commit。 |
| 已实现 | 首次历史先以原生摘要、首尾少量 turn 和 artifact hints 做多窗口 triage；明确无关窗口直接提交 triage cursor，relevant / uncertain 才开放深度 Projection。 |
| 已实现 | Admission 作为 `design-admission.v1` Route stage 持久化；Note 阶段窗口不足或重启不会重复 Admission，所有 terminal / superseded / retention 路径清理 stage payload。 |
| 已实现 | 通用 HookCollector 在节流前幂等捕获 user / assistant final / compact summary；Cursor 从启用后开始形成当前窗口来源。 |
| 已实现 | Hook inbox 使用单调 cursor、turn/content hash 去重和 14 天 retention cutoff；当前窗口按日机会式清理，后台 reconcile 清理 workspace，清理后的 coverage 显式记录 cursor gap。 |
| 已实现 | DesignThinkingRoute 接入现有 ContextEvent / Source / Material / Detector / Rule / Ability / Effect 框架。 |
| 已实现 | 本机 AI 从不可变窗口 Projection 提取并持久化 Admission，在对象级 lease 内基于最新 Note 形成下一 revision 和 Design Change Proposal；支持一个窗口多个主题，LLM 失败不推进游标，不能把未提交的单窗口结论直接宣布为本机对象 head 或中央 canonical state。 |
| 已实现 | Design Proposal 使用公共 envelope 固定携带 canonical base；中央 Engine 按输入 base 执行 CAS、rebase、review/conflict、terminal receipt 和 canonical binding。 |
| 已实现 | Generated Route Asset 在本机 revision、中央 Proposal ingress 和中央 Decision commit 前统一执行文本质量门；Provider / 非法输出 / 中央生成乱码持续 retryable，确定性输入错误才 terminal。 |
| 已实现 | 中央最终正文 hash 等于当前 write head 时复用现有 exact revision，同时原子刷新 binding receipt、Manifest、catalog / feed 和搜索投影，不制造相同正文 revision。 |
| 已实现 | 顶层 `converged` 同时要求 Artifact 与 Generated Proposal 闭合；pending、terminal failed 或缺少 Generated 收敛事实都会暴露为非收敛。 |
| 已实现 | Design Generated 每个 immutable generation 同时发布 per-canonical compact docs 与 term/contributor/permission 分表的 `postings.sqlite3`，`current.json` 原子切换；当前 schema 为 `generated_route_search.v9`，中央 scope key 编码 ACL version 与 lifecycle epoch，固定 candidate budget 为 256，隐藏或旧授权候选不占预算或统计，授权分区超限时显式 `truncated`；generation 保留上限为 3。 |
| 已实现 | 精确对象 / Artifact member 查询走工程快速路径；歧义、宽泛和原因类问题才调用中央 LLM。 |
| 已实现 | 候选内受控 evolution 片段抓取，支持准确回答设计原因和模块改动原因。 |
| 已实现 | 关联同期 artifact hint，要求 LLM 保留模块名、变化动作和原因。 |
| 已实现 | Agent 产物溯源：Cursor/Claude Hook、Codex/Claude transcript tool header，`.md/.mdc` 路径在事件节流前写 Artifact Inbox；不扫描 workspace。 |
| 已实现 | Artifact 批量分类、父对象分组、negative cache、Design view detach、真实文件 missing + unregister 原子事务和命令重试均已落地；不上传文件正文、patch 或绝对路径，不把重分类误作 source 删除。 |
| 已实现 | 只有上层 `design_artifact` 成为独立 Resource；局部文档作为父对象 `artifact_members`，当前方案可经稳定 Artifact ref 回到父对象，再解析当前授权 binding display。 |
| 已实现 | Design Generated search schema v8、原子 generation pointer、稀疏 term posting 与独立 ACL partition、versioned governed-scope partition 和候选 ID 定点 hydrate；使用端不逐请求扫描 route catalog、全部 Manifest 或全部 search docs。Artifact cview 使用独立的有界 search index。 |
| 已实现 | 中央搜索支持按项目、用户、主题、模块和原因召回。 |
| 已实现 | Product / Architecture / Subsystem 层级及 `parent_object_key` 从本机 Note 贯通 Proposal、canonical Manifest 和 Generated compact doc；中央不因共同产品名前缀或共同 Artifact 错合并。 |
| 已实现 | Generated Evolution 不继承成员 Artifact 全量检索词；使用端按设计对象折叠 current spec、本机 Evolution 与中央 Evolution，并保留每项 exact selector。 |
| 已实现 | Central Steward 在同 scope 内归并跨 endpoint Proposal，维护一个 canonical Note；同 endpoint 的跨窗口 / Agent 材料已由本机对象聚合收敛。Proposal-base CAS 与 observed-target revision/hash CAS 同时保护并发，冲突不静默覆盖。 |
| 已实现 | `design_member_read.v1` 与 `canonical_generated_exact_read_response.v1` 闭合读取响应；availability / denied / stale 不夹带正文，selector echo 不一致 fail-closed。 |
| 已实现 | `Persistent Design Object` 独立价值闸门：只允许产品 / 主要能力、系统 / 框架 / 跨模块约束和整体风格成为中央对象。 |
| 已实现 | Detector 按 Object Gate -> Design Value Gate -> Binding Gate 运行，显式请求也不能绕过。 |
| 已实现 | LLM 治理拆为轻量 Admission Pass 和通过后的 Note Maintenance Pass，拒绝项与未绑定项不生成完整 Note。 |
| 已实现 | source workspace binding 与 governed object binding 分离；canonical resource_id 基于 governed scope + domain + 上层 object key，owner 只参与 ACL 与来源，不制造同项目重复对象。 |
| 已实现 | 本机 `unbound_design_candidate` 按稳定对象身份积累、后续重判、默认 30 天过期并可转正；未绑定候选不进入 Manifest、中央队列或搜索。 |
| 已实现 | 中央服只接受 `binding_status=bound` 且具有设计域、对象 identity、governed scope、binding evidence hash 与 source workspace 的正式 Note；Generated search schema v8 的 compact doc 使用统一 64 terms/document、16 terms/field 稀疏词元预算，只把对象字段、Artifact 角色和 lifecycle 等强关联字段写入一级 posting，ACL/lifecycle governed-scope partition 独立存储并在查询时联接。 |

---

## 10. 验收点

| 验收点 | 口径 |
|---|---|
| 低心智 | 普通设计过程不要求用户主动登记或填写字段。 |
| 低感知 | 后台异步观察和摘要不阻塞 Agent，不在低置信时频繁询问。 |
| 治理最终收敛 | 治理端不承诺实时完成；高频事件可以合并，后台按容量慢慢处理并支持失败重试。 |
| 使用端速度与准确性 | 精确对象 / member 查询工程快速返回；歧义、宽泛和原因类问题才由中央 LLM 筛选与受控抓取；不等待后台治理，不扫描全库。 |
| LLM 输入受控 | 中央 LLM 只接收权限过滤后的 compact candidates 和少量候选内演进片段。 |
| 窗口来源、分片处理 | window/source 是发现与绑定身份；静默冻结 exact cursor 上界，processing unit 可在 slice 内按 cursor 有界分块。工程 chunk 不制造新 episode，一个窗口仍允许识别多个主题。 |
| sibling window 不互相暂停 | A 活跃、B 静默时 B 的 Projection 正常推进；A 的新活动只归还 A 未提交 lease，不取消 B 或已提交 Note revision。 |
| 同对象跨窗口无丢更新 | 两个窗口命中同一对象时通过完整语义 identity / matched resource 进入同一 keyed lease；每次维护都重新读取最新 head，并以 parent revision/hash CAS 追加，冲突时重新治理而不是覆盖。 |
| 30 天有界回补 | 只自动收集 adoption boundary 之前滚动最近 30 天且具有可靠时间戳的聊天；更早历史不进入自动治理。 |
| 执行噪声隔离 | reasoning、工具调用 / 输出、token、patch、assistant 过程播报以及 AGENTS/environment/system-reminder/中断标记不进入治理 LLM；Codex 双记录在 Resolver 去重。 |
| 增量处理 | 每次只处理未消费的窗口安全投影和同期 artifact hint。 |
| Artifact 不因节流丢失 | 两次高频 Hook 修改不同 `.md/.mdc` 时，即使第二个路由事件被节流，两条路径也都已经写入 Artifact Inbox。 |
| Artifact 来源真实 | 只接受 Agent 编辑 Hook、修改工具或 transcript patch/tool header；普通 workspace 文件变化提示不能进入 Artifact Inbox。 |
| Artifact 单一分类结论 | LLM 只输出 `artifact_disposition`，工程派生内部布尔值；单项业务校验失败只重试该文档，不会拖累同批合法文档或产生第二次 repair 调用。 |
| 当前方案事实源优先 | `current_solution` 优先返回上层 `design_artifact`；命中 child member 时返回父对象与该相对路径，`design_evolution` 只作为摘要和原因补充。 |
| 中央搜索不读全库 | Artifact view index 与 Generated postings 先在固定 candidate budget 内召回 resource/view id，再定点 hydrate compact doc 并逐个复核 exact Manifest/cview、revision、hash 和 grant；响应明确报告 `truncated`。 |
| 非空 workspace 接管 | 启用前最近 30 天的跨 Agent 设计历史能被授权 Resolver 回补，不从当前尾游标开始，也不无限回放全部历史。 |
| 回补与实时合流 | backfill 期间产生的新聊天最终由 catch-up 消费，历史与实时形成同一 canonical object 的 Proposal；Object Gate、Proposal dedupe 和 semantic noop 保证只有有效设计变化增版，不能用删除正式历史正文掩盖窗口级增版风暴。 |
| 当前增量不被阻塞 | 当前聊天和显式治理任务优先于 backfill；旧历史重试不能持续占满批次。 |
| 启用后无需人工轮询 | `workspace_enabled` 建立 adoption 并登记 pending；窗口长时静默和受节流的 `service_reconcile` 继续发现、排队与维护，公共 durable dispatcher 在后续同次或下次维护机会公平消费；显式刷新可直接处理，不承诺秒级完成。 |
| 自动事件不旁路公平调度 | adoption 枚举出的 backfill 在同一维护 pass 已有不少于 125 秒安全启动窗口时可由公共 durable dispatcher 消费，否则保留为 pending；长时静默和 `service_reconcile` 本身不得直接 claim Conversation projection。 |
| 长调用逐次复核 | Route 获得时间片不代表后续所有 LLM 都可启动；每个 provider 请求前重新复核完整配置超时和 5 秒 effect / receipt 提交余量，不足时产生独立的 `llm_start_window_insufficient` continuation，不 charge、不 claim Conversation projection、不写失败退避，并由公平游标留到后续维护机会。 |
| 触发不等于全量重读 | 任意 user / response / turn / silence / reconcile 事件只消费 `last_processed_cursor..high_watermark`，不重新操作整个聊天。 |
| 当前聊天同样归一 | Hook 重放不新增 cursor；只保留 user、compact summary、assistant final，执行过程、工具输出与相邻重复不进入治理 LLM。 |
| 本机正文有界 | Hook inbox 采用 14 天 retention cutoff，清理不复用 cursor；被清理的前缀通过 coverage gap 明示。 |
| Cursor 稳态可治理 | Cursor 历史不可读时明确跳过；启用后的 user 与 assistant final 通过 Hook inbox 形成可恢复的当前窗口增量。 |
| 周期 discovery 有界 | 首个 reconcile 最多发现 200 个候选并关闭 bootstrap；已绑定来源在每页 commit 后沿同一 slice 自动续接，穷尽后 24 小时再 discovery 新来源。两次到期 discovery 之间不枚举 Agent catalog。 |
| 历史覆盖可见 | Agent 不支持历史读取或来源缺失时返回 coverage，不伪装成完整设计过程。 |
| 不做强内容结构 | 核心产物只有可读的当前摘要和设计演进描述。 |
| 上层对象准入 | 只有产品 / 主要能力、技术系统 / 框架 / 跨模块约束、整体美术风格能形成独立 Note；材料中仅有“做了选择”或“某个小功能长期存在”不算通过。 |
| 产品正例 | 产品或功能的定位、用户价值、隐私边界和交互形态发生有原因的演进时，可以形成 Note。 |
| 技术正例 | 系统框架、模块边界、协议或数据模型因约束发生迭代时，可以形成 Note。 |
| 美术正例 | 产品视觉风格、表现原则或资产体系经过参考、取舍与收敛时，可以形成 Note。 |
| 一次性内容反例 | “Vibecoding 技术分享的叙事框架与案例组织”即使总结准确，也因对象是一次性分享稿而不得生成 Design Evolution Note。 |
| 边缘功能反例 | “AINPC 道具获得视觉表现体系”若只描述 ItemMcFly、槽位动画和图标加载，不改变上层道具体验原则，不得生成独立 Note。 |
| 父子归并 | 卡滞介入、路由 3、路由 11 等局部方案默认作为 AIMC2 上层对象的 artifact members；具体查询仍能定位相对路径。 |
| 未来使用问题测试 | 正式 Note 必须合理服务“当前 X 怎么设计 / 为什么这么设计 / X 中 Y 为什么改动”至少一个问题，且 X 是持久设计对象。 |
| 来源与对象归属分离 | 在 `weiguang` workspace 中讨论其它产品，只能证明来源属于该 workspace；没有独立 binding evidence 时不得把对象挂到 `weiguang`。 |
| 孵化位置不等于归属 | 在 `weiguang/plan` 形成的通用产品讨论稿仍可属于独立产品；明确“任何项目可用 / 不属于当前项目”时必须 unbound。 |
| Binding 工程兜底 | 新对象不能用 repo fingerprint 建立归属；缺少合法 `scope_relation + binding_basis` 的 LLM bound 输出在本机降级为 unbound，不进入中央。 |
| 未绑定候选不上中央 | 新产品、跨项目对象或归属不明的有效设计只进入本机 `unbound_design_candidate`，补齐证据后才转正式 Note。 |
| 两级治理 | 本地 Admission 未通过时不生成 Proposal；通过后本地只提交有界变化，中央按 canonical object 生成正式 Note revision。 |
| 跨 Agent 统一 | 同一方案在 Codex、Cursor、Claude Code 和不同 endpoint 的兼容变化最终进入同一 canonical resource_id；冲突进入候选而非覆盖。 |
| 生成内容可恢复 | 每个正式 canonical Note revision 的完整 `summary + evolution_text` 在现有上传权限允许时持久化到中央；清 cache 或换设备后分页同步 catalog 并安装当前可读 head，历史 revision 可按需完整读取。 |
| 不保存原始聊天到中央 | 中央保存完整 LLM 生成 Note，但不保存原始聊天、思维链或完整文件 diff。 |
| 正式历史完整 | 每个新 canonical revision 保存不可变完整正文；当前视图只能由 named head 解析到 exact revision，不创建 current / backup 正文副本。 |
| 无变化不增版 | Proposal 已被 current canonical 吸收时返回 noop；终态 Proposal 正文按 retention 删除，但分片幂等 receipt 必须持续支持设备 binding / sync。 |
| 双时间线 | 两台设备的 local revision 编号互不排序；Proposal 明确携带 canonical base，只有终态 receipt 才绑定 accepted canonical revision。 |
| Manifest 类型可判别 | 生成资产只使用 `manifest_kind=generated_route_asset` 和 local/canonical identity kind；正文直接按 Generated revision 读取，不借外部文件模型表达。 |
| Artifact member 身份稳定 | member 始终保存 stable Artifact ref + full version digest；rename 只更新 binding display，不能因路径或分类变化制造新 member identity。 |
| Artifact view 权限隔离 | 同一文件可共享 lart/cart base 与 source binding，但 Design、Route 1、User 各自拥有 aview/cview；搜索、推荐和读取必须选择已授权 cview，多 view cart 未指定 selector 时 fail-closed。 |
| 项目 canonical 多 maintainer | 项目对象没有首个提交者 owner head；任一有效 maintainer 按 scope grant 和 canonical base CAS 推进同一个 `latest_shared[scope_grant_id]`，撤销一人权限不删除他人 revision。 |
| 删除与重分类分离 | 真实文件删除才改变 base lifecycle 并原子提交 missing + unregister；重新分类为非 Design 只删除 Design view/claim，不能伤及 base、source binding 或 sibling views。 |
| Receipt 闭环 | queued / running 不标 centrally persisted；终态 receipt 在 revision、timeline、head、Manifest 和 search generation 全部提交后产生，客户端 reconcile 原子应用 canonical binding 与 exact head。 |
| 恢复不靠搜索 | 超过 100 个 Design 资源、标题不含“方案 / 设计”时，仍能通过 route-scoped 分页 catalog 完整同步 canonical identity 和 head。 |
| revision 级权限 | owner-private 与 project-shared head 隔离；任意 exact revision 和 summary / slice 读取都按该 revision publish record 授权，不能泄露未共享 owner revision。 |
| Source identity 稳定 | 同一聊天在 Design 与 User 的 30 天投影中共享 `source_ref_id`，但 projection、cursor、processed outcome 和 negative cache 完全隔离。 |
| Runtime 崩溃一致性 | worker 在 Effect 前后任一点退出都可由 lease + WAL + receipt 恢复；不重复副作用、不错误推进 cursor、不留下永久 running。 |
| Central commit 崩溃一致性 | 在 staging、prepared journal、control DB commit、receipt 返回和 cleanup 各点注入故障；恢复后 revision、timeline、named head、GeneratedRouteAssetManifest、search generation 与 terminal receipt 要么全部不可见，要么全部指向同一 exact revision，且不重复运行 LLM 或增版。 |
| 共享 LLM 预算与公平 | Design 的 120 秒只是单请求上限；后台事件 300 秒总时限始终生效。共享 128/48 日上限与显式 16/8 预留默认不限额、可由 CLI 启用。batch scheduler 按 workspace 持久化公平续跑，并保留 adoption 同一 worker pass 领取首批 backfill。 |
| 不新增个人权限 | 全部行为映射到现有 LocalPolicies。 |
| 遵循路由框架 | 使用 ContextEvent → Source → Material → Detector → Rule → Ability → Effect。 |
| 中央数据面隔离 | Generic、Artifact、Generated 分开落库与索引，由 Broker 聚合；Design 不靠空目录表示能力，也不向 Generic 双写。 |
| 可回答当前方案 | 能回答“当前 aaa 方案是怎么样的”。 |
| 可解释设计原因 | 能回答“当前 aaa 方案为什么这么设计”。 |
| 可解释模块变化 | 能回答“当前 aaa 方案中的 bbb 模块为什么要改动”。 |
