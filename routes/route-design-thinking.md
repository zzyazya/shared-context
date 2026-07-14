# 设计演进上下文 Route

> route_scope：`design_thinking`  
> 当前状态：上层设计对象准入、子 Artifact 证据归并、本地变化提案、中央统一对象治理、Artifact 批处理和使用端条件式 LLM 均已实现；现有 Conversation / generated / Proposal 工程能力仍位于 Design 私有模块且 generated content 仅保留 latest + previous，下一次公共基础设施改造必须在保持全部 Route 行为的同时一次迁入最终公共契约  
> 实现位置：当前为 `shared_context/plugin/design_thinking/`；目标是 Route 语义继续留在该目录，Conversation Governance、Generated Route Asset Repository、Generated Proposal Engine 和 Local Artifact Registry 迁入公共模块，通过 `plugin/default_routes.py` 统一注册  
> 核心口径：治理端低心智、低感知、后台异步、最终收敛；使用端依靠中央服预构建文件视图和索引快速返回。工程层按窗口完成时间边界、原生摘要/turn 归一、增量、幂等和检索；Route 先识别有长期维护价值的产品、技术或美术设计对象，再由 AI 对已收窄材料维护自然语言设计演进摘要。
> 事件契约：事件名、payload、节流、实现状态和订阅矩阵统一以 `../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` 为准。

---

## 1. 路由目标

本 Route 治理的不是设计文档，也不是要求用户主动登记的一组设计决策卡，而是**持久设计对象**在 Agent 协作过程中的形成、调整和演进。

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
| 窗口级处理 | 聊天窗口是历史治理的首要处理单元；优先使用 Agent 原生摘要和 turn 最终回答，不按任意 40 条消息机械回放。 |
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
governed_scope_type: project | product
governed_scope_id
binding_status: bound | unbound | rejected
binding_evidence_refs
```

这些字段只用于后台准入、对象匹配、归属、检索和审计，不要求出现在用户阅读的 Note 正文中，也不把设计过程改造成强工程 schema。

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
2. 保存安全相对路径、hash、标题、局部检索词和父对象 identity，作为父对象的 `artifact_members`。
3. 只有它改变父对象的定位、边界、跨模块契约或长期演进时，才允许更新父对象 Note。
4. 普通开发、维护、样式微调和已经收束的边缘功能写 negative cache，不进入中央长期目录。
5. 使用端仍可通过父对象的成员索引定位具体文档，再由当前 Agent 使用本地文件工具读取原文。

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

### 2.2 Observation Window

聊天窗口只作为短期观察范围，不直接成为 Context Resource。

用户打开或恢复一个 Agent 聊天窗口时，本机建立 `ObservationWindow`：

```text
window_id_hash
session_id_hash
workspace_id
agent_name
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
最初计划由客户端同步完成分类和发布。讨论调用延迟后，改为客户端先发布 Manifest，中央服异步治理，避免 LLM 阻塞用户启用项目。
```

而不是：

```text
第 37 行增加字段，第 52 行删除函数。
```

最小工程字段：

```text
resource_id
owner_user_id
design_domain
design_object_key
governed_scope_type
governed_scope_id
binding_status
binding_evidence_hashes
source_workspace_ids
subject
summary
evolution_text
source_window_hashes
artifact_refs
last_processed_cursor_hash
content_hash
revision
parent_revision
latest_content_ref
persistence_status: local_only | pending_backup | centrally_persisted
created_at
updated_at
```

其中 `summary` 和 `evolution_text` 是主要产品内容；对象、归属和来源字段只服务准入、增量处理、幂等、关联、检索和同步。`source_workspace_ids` 只记录材料从哪里被观察到，不能替代 `governed_scope_id`。当前实现只以 `governed_scope_id` 生成资源身份和项目 ACL，单一 `workspace_id` 不作为对象归属真相。

`summary + evolution_text` 是 LLM 生成后经 Route 校验提交的新资产，不是可随时丢弃的 cache，也不存在一个可以通过 `relative_path` 重新读取的外部事实源。每个正式 revision 必须保存当时的完整生成正文；不能只保存最新摘要、diff 或本机 locator。

### 2.4 Design Change Proposal

本地插件不再把每个窗口的 LLM 结论直接当作中央统一 Note。它先基于本机可见原文生成有界的 `Design Change Proposal`：

```text
proposal_id
owner_user_id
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
artifact_members[]: relative_path + hash + title + role
source_refs[]: opaque source id + cursor range + timestamp
base_resource_id / base_revision / base_content_hash
confidence
```

Proposal 是中央治理输入，不是可推荐的 Context Resource。它只包含本机 LLM 从授权材料中提取的紧凑语义变化和证据引用，不包含原始聊天、思维链、完整文件正文、patch 或绝对路径。

Proposal 不能继续伪装成一份 provisional `ResourceManifest + GeneratedContentRevision`。迁入公共 Generated Proposal Engine 后，公共 envelope 与 Design payload 分开：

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

本机 local revision 与中央 canonical revision 是两条时间线。两台设备都可以有 `local_revision=1`；Proposal 必须声明自己基于哪个 canonical revision / hash，中央 receipt 再返回实际接受的 canonical revision。不得把 local revision、local parent hash 或 Proposal queued 时间写成 central revision / centrally persisted。

同一台设备上的不同窗口和 Codex / Cursor / Claude Code 先进入同一 Sidecar。Sidecar 可以按稳定 scope + object identity 合并明显重复的 pending proposal，减少中央请求，但不能在本机把不确定对象静默合并。Cursor 历史不可安全读取时，只处理启用后的 Hook 增量，不影响其它 Agent 的历史 proposal。

Proposal outbox 必须固定当时的完整安全 payload、local revision、canonical base 和 content hash；重试读取这一份不可变 Proposal，不能只保存 resource_id 后再读取当时最新正文，否则离线期间的新 local revision 会静默替换旧 Proposal。

### 2.5 Design Checkpoint

检查点是一次增量处理记录，不单独作为推荐资源。

```text
checkpoint_id
window_id_hash
workspace_id
trigger_reason
input_cursor_from / input_cursor_to
input_hash
affected_resource_ids
artifact_ref_hashes
status
created_at
```

检查点用于防止重复处理、失败重试和审计。长期可只保留必要的 hash、游标和摘要，不长期保存原始聊天副本。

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
| 长时静默事实 | 将窗口视为适合后台处理的候选，不形成实时 SLA。 |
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
| 长时静默 | 作为适合后台处理的机会，不形成处理时限。 |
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
  -> 写本机 durable background wake signal
  -> 立即返回，不调用治理 LLM

常驻 Sidecar worker
  -> 最多 1 秒检查一次轻量 wake signal；没有 signal 时不运行治理
  -> 300 秒 maintenance interval 仅作丢失信号 / 重启恢复兜底
  -> 按容量选择 pending task
  -> adoption 完成后动态 claim 本轮新生成的首批 backfill，不等待下一轮
  -> 读取尚未处理的增量
  -> 运行 DesignThinkingRoute
  -> 成功后推进 cursor；失败则保留为 retryable
```

队列需要保证：

```text
同一窗口的高频事件合并，不产生任务风暴。
事件被节流不等于正文丢失；正文 capture 先于事件节流，消费仍按 cursor 幂等。
事件被节流也不等于 Artifact 丢失；`.md/.mdc` 路径 capture 同样先于事件节流，并按 workspace + relative path + 当前 hash 幂等。
后台处理慢或 LLM 暂时不可用时不影响 Agent。
Design 治理使用独立后台超时，默认 120 秒，可由 `SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS` 调整；不能继承交互式插件 LLM 的短超时而让中等窗口永久重试。
Sidecar 重启后仍能发现未完成任务。
MCP / CLI 与常驻 Sidecar 跨进程共享 durable wake signal；workspace 启用和 Hook 请求线程都不直接执行 LLM。
只要仍有到期可运行任务，worker 连续消费下一批；只有处于指数退避期的 retryable 任务时停止即时唤醒，等待低频兜底。
当前聊天增量和显式治理请求优先于历史 backfill。
重试中的旧历史任务降低优先级并指数退避，不能反复占满处理批次。
每个窗口先完成一次有界快速治理，再继续历史深度处理；单个超长窗口不能垄断队列。
历史处理顺序不构成时效承诺，但在有界范围内最终能够收敛。
```

逻辑上分为三条处理通道：

| 通道 | 内容 | 优先级 |
|---|---|---:|
| 当前增量 | adoption 后的新 turn、compact、session end 和用户显式治理请求 | 最高 |
| 窗口快速治理 | 最近 30 天内每个确定绑定窗口的原生摘要、用户输入和 turn 最终回答 | 中 |
| 历史候选深化 | 第一轮判断后仍需续接的低置信候选和失败重试 | 最低 |

如果未来实现周期性扫描，周期只属于部署和资源配置，不成为 Route 产品语义，也不需要新增一个强实时事件。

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

建议提供三类 SourceRef：

| SourceRef | 内容 |
|---|---|
| `workspace_history_snapshot` | 多个 Agent Resolver 返回的、与 workspace 确定关联且位于 `[adoption boundary - 30 天, adoption boundary]` 内的窗口级 SourceRef 和归一化 cursor range。 |
| `chat_window_delta` | 从 `last_processed_cursor` 到当前游标的本机聊天增量。 |
| `hook_window_inbox` | adoption 完成后由 HookCollector 写入的当前窗口增量；正文只在本机临时 inbox，事件只携带 opaque ref 和 high watermark。 |
| `existing_design_note` | 当前 workspace 下可能相关的已有 Design Evolution Note。 |
| `artifact_change_ref` | 同期文件变化的路径引用、hash、时间和可选差异摘要。 |

SourceCollector 不直接扫描任意聊天目录，也不把原始聊天上传中央服。但 `workspace_enabled` 首次接管时必须通过已授权的 Agent 专用 Resolver 枚举与 workspace 确定关联、且位于固定 30 天回补窗口内的既有历史。Resolver 先生成窗口级安全投影，再把有界材料交给 LLM；不能把原始 JSONL、整个聊天目录或整个服务器拼成全量上下文。

### 4.1.1 非空 workspace 与跨 Agent 历史

设计演进不能把 workspace 启用时刻当作绝对起点，但也不能无限回放项目全部历史。为了覆盖三到四周前仍有价值的真实测试和设计讨论，当前产品取舍调整为滚动最近 30 天；更早聊天仍不进入当前 Route 的自动历史治理，也不能静默扩大。

接管协议：

```text
workspace_enabled.created_at -> adoption_boundary_at
  -> history_window_start_at = adoption_boundary_at - 30 days
  -> Cursor / Codex / Claude Code 等 Resolver 枚举 source inventory
  -> 使用记录的 workspace root、cwd、repo fingerprint、Agent project binding 等证据绑定
  -> 按消息 / turn 真实时间戳排除 history_window_start_at 之前的记录
  -> 对每个聊天窗口生成原生摘要 + 归一化 turn 的安全投影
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
同一设计主题的历史和实时证据更新同一个稳定 resource_id。
时间戳缺失的历史默认不进入 30 天自动回补，不能用文件 mtime 猜测并扩大范围。
30 天只限制聊天原文接管，不删除已经形成的 Design Evolution Note、正式 revision 或中央持久化内容。
Resolver 不可用或只能读部分历史时保存 coverage，不生成“已还原完整过程”的表述。
```

这一过程默认后台进行，不要求用户逐个选择聊天，也不阻塞工作区启用。

### 4.1.2 Agent 原生摘要与窗口安全投影

历史治理的输入单位是聊天窗口，不是任意数量的消息分片。Resolver 应尽量复用 Agent 已经形成的原生结构：

| Codex 原生记录 | Design Route 用法 |
|---|---|
| `compacted.payload.message` | 作为 Handoff Summary 检查点；帮助识别当前状态和变化候选，但不直接视为已确认设计事实。 |
| `task_started` | 建立 turn 边界，并以其真实时间戳判断是否位于 30 天窗口。 |
| `task_complete.last_agent_message` | 作为该 turn 的最终回答；替代多条 assistant 过程播报。 |
| `turn_aborted` | 保留近期用户输入，不生成 assistant final，不把未完成回答写成设计事实。 |
| `function_call` / `function_call_output` / reasoning / token / patch / tool event | 不进入设计治理材料。 |
| `AGENTS.md instructions` / `environment_context` / `system-reminder` / 中断标记正文 | 属于 Agent 运行时注入，不作为用户方案讨论；整条强签名消息从安全投影排除。`turn_aborted` 仍作为边界保留它之前真实的用户输入。 |

Codex 窗口投影默认只包含：

```text
最近 30 天内生成的原生 Handoff Summary
+ 最近 30 天 turn 的用户输入
+ task_complete.last_agent_message
+ 与窗口同期的安全 artifact hint
```

没有原生摘要的窗口，使用归一化的 `用户输入 + turn 最终回答`。Codex 历史必须具有当前原生 turn 边界；缺少 turn 边界的记录不再走旧格式降级，直接跳过并依靠启用后的 Hook 增量。Claude Code 使用相同的 30 天时间边界和安全文本规则；Cursor 仍无法安全解码时返回 coverage/unavailable。

原生摘要是为 Agent 接续生成的压缩上下文，可能省略被否定方向或具体原因，因此只能作为高召回治理材料。LLM 仍需结合已有 Note、近期 turn 和 artifact hint 判断；信息不足时保留低置信候选，不向更早原文静默扩窗。

### 4.1.3 Adoption 与稳态增量必须分离

历史目录枚举只属于 workspace 首次接管，不是普通聊天治理方式：

```text
adoption
  -> 枚举最近 30 天的 Agent 历史窗口
  -> 固定 source inventory / bootstrap cursor
  -> 完成有界 backfill
  -> 写 history_inventory_closed_at

steady state
  -> 不再扫描 ~/.codex/sessions、~/.claude/projects 或 Cursor workspaceStorage
  -> HookCollector 捕获当前窗口的新 user / assistant / summary
  -> ArtifactCollector 捕获 Agent 实际创建、修改或删除的 .md/.mdc 相对路径
  -> 写本机 hook_window_inbox，并返回 opaque inbox_ref_id + high_watermark
  -> Route 只读取 last_processed_cursor 之后的记录
```

Hook 负责“发现并推进增量”，不是让每次触发都重新处理整个聊天。即使事件因节流被合并，HookCollector 仍可先幂等写入当前窗口 inbox；后续任一 turn end、静默或 service reconcile 都只消费尚未处理的 cursor range。Codex / Claude Code 的 `Stop` 降级读取也只从前一个 Hook 建立的 transcript byte offset 读到当前文件尾，不重新打开并投影整个会话；Cursor 没有可用历史 surface 时只使用启用后的 Hook 正文。

### 4.1.4 Agent 产物溯源与 Artifact Inbox

真实方案文档不通过全 workspace 扫描发现。正式发现口径是 Agent 产物溯源：

```text
Agent 实际文件操作
  -> 只提取 patch / tool / Hook 中的文件路径和 change_kind
  -> resolve 后确认仍位于已启用 workspace 内
  -> 只接受 .md/.mdc
  -> 先写本机 Artifact Inbox
  -> 后台读取当前文件、计算 hash 并做设计 Artifact 判定
  -> 生成 design_artifact Manifest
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
current hash / mtime / size 或 tombstone
provenance: cursor_hook | claude_tool | codex_transcript
coverage
```

约束：

```text
Inbox 不保存 patch 正文或项目文件正文。
同一路径按当前 hash 幂等；删除写 tombstone，不上传旧正文。
Hook capture 必须发生在 workspace event throttle 之前。
路径越界、后缀不符、无法验证来源时拒绝；不得回退为全项目扫描。
历史能力不足时保留 coverage，不能声称已覆盖启用前文档。
```

Artifact Inbox 和 conversation inbox 是两条独立输入：前者记录“Agent 真正改了哪些设计文件”，后者记录“用户和 AI 为什么这样讨论”。二者在治理时通过时间、窗口和设计对象关联，但不能互相代替。

Artifact Inbox 仍是 Design Route 的 `.md/.mdc` 观察队列，不升级为身份 Registry。Artifact 分类通过后，必须把 typed observation 交给公共 `Local Artifact Registry`：Registry 决定 local / canonical artifact identity、完整版本 hash、binding、rename / copy 和 route claim；Design Route 只追加 `design_artifact` 或 `artifact_member` claim。`source_reader`、Artifact Inbox 和 LLM 均不得再按 path + resource_type 各自生成资源 ID。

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

### 4.1.5 迁入公共 Conversation Governance Runtime

跨 Agent Resolver、Source Catalog、安全 projection、adoption / backfill / catch-up、cursor、任务 lease 和崩溃恢复迁入公共 `conversation_governance`；Design Route 继续提供 consumer policy：

```text
route_scope = design_thinking
consumer_partition = workspace
lookback_days = 30
projection_profile = design_conversation_v1
batch policy = 保持当前 Design 治理行为
priority / retry / timeout = Design 现有策略
```

以下内容绝不抽入公共层：Design 事件优先级、`related_artifact_hints`、Artifact Inbox / DesignArtifactIndexer、Design SourceCollector / Material、Object / Value / Binding Gate、Design LLM、candidate / negative cache、Effect 和中央发布策略。

公共身份拆为稳定 `source_ref_id`、`source_generation`、按 profile/range 生成的 `projection_ref_id` 和 Route 独立 `consumer_binding_id`。30 天查询参数、projection version 和 adoption boundary 不能进入原生聊天身份；同一聊天供 User Distillation 使用 14 天投影时仍是同一个 source，但两个 Route 的 cursor、processed outcome 和 negative cache 完全隔离。

旧 Design runtime 原子迁入带 lease / WAL 的公共控制面：保持既有 adoption boundary，不重开历史；旧 `running` task 转为 lease-expired，校验 bootstrap、live watermark、cursor、pending 和 coverage 数量后切换 active generation。迁移失败不启动新 writer，旧目录保持只读备份；最终运行态只有公共 scheduler，不保留第二套 Design scheduler。

本次抽取必须继续满足：30 天历史、14 天 Inbox retention、当前增量优先、同一 worker pass 可消费首个 backfill、失败不推进 cursor、backfill 期间 catch-up、跨 Agent 去重、清理后 coverage gap 和长时静默生产器 Route 无关。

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

| 条件 | 计划 |
|---|---|
| 没有持久设计对象 | 标记 rejected，写检查点和 negative cache，不创建资源。 |
| 有持久对象但没有新的设计价值 | 写检查点和 negative cache，不更新 Note。 |
| 只是汇报、分享稿、文案、案例组织、普通文档编辑、个人方法或一次性任务过程 | 标记 rejected；即使总结内容准确也不发布到 Design Evolution；其它 Route 可独立判断自己的治理对象。 |
| 对象和设计价值明确，但对象归属不明 | 写本机 `unbound_design_candidate`，等待后续材料补证，不挂当前 workspace、不上传。 |
| 对象、归属和已有 Note 均明确 | 更新摘要、演进描述、artifact refs 和 revision。 |
| 对象与归属明确，但没有已有 Note | 创建新的 Design Evolution Note。 |
| 低置信但可能相关 | 只保留本机候选或等待后续增量，不询问用户、不发布。 |
| 策略允许且内容发生有效变化 | 原子更新本机 latest/previous 有界快照，并将 Manifest + 最新完整生成正文加入中央持久化队列。 |

显式请求可以提高处理优先级，但不能绕过持久对象、设计价值和对象归属闸门。不要求 RouteRule 编码设计内容，也不需要为每种“决策、分叉、取舍”建立独立状态机。

### 4.5 Ability 与 Effect

建议 Ability：

```text
UpdateObservationWindowAbility
WriteDesignCheckpointAbility
UpsertDesignEvolutionNoteAbility
LinkDesignArtifactRefsAbility
QueueDesignRevisionPublishAbility
WriteDesignNegativeCacheAbility
WriteUnboundDesignCandidateAbility
RejectNonPersistentDesignCandidateAbility
```

建议 Effect：

```text
UpdateObservationWindowRuntime
AppendDesignCheckpoint
UpsertLocalResourceManifest
UpdateDesignEvolutionContent
PersistLocalDesignRevisionContent
QueueCentralGeneratedContentPublish
AppendEventLog
WriteNegativeCache
```

工程层负责幂等、版本、权限和写入；LLM 不能直接修改本机文件或中央 Registry。

### 4.6 本机状态

运行态继续沿用现有 `runtime / cache / queue / logs / resources.local.json`；但 Design Evolution Note 正文属于正式生成资产，必须进入 durable resource content 区，不能放在 `cache`：

| 路径建议 | 内容 |
|---|---|
| `runtime/design-thinking/windows.json` | Observation Window、游标、pending_since 和后台状态。 |
| `runtime/design-thinking/adoptions.json` | workspace adoption boundary、固定 30 天 history window、跨 Agent 窗口投影 inventory、coverage、backfill / catch-up 状态。 |
| `runtime/design-thinking/checkpoints.jsonl` | 检查点状态和受影响 resource_id。 |
| `runtime/design-thinking/pending-tasks.jsonl` | 可合并、可恢复的后台治理任务，不含聊天原文。 |
| `runtime/design-thinking/unbound-candidates.json` | 已通过对象和设计价值判断、但归属证据不足的本机候选；按 owner + domain + object key 合并，默认 30 天过期，等待后续增量重判，不进入中央服。 |
| `runtime/conversation-inbox/index.json` | 通用 Hook inbox 的 workspace / agent / window、high watermark、最近 hash 和 coverage；不含正文。 |
| `queue/conversation-inbox/{inbox_ref_id}.jsonl` | Hook 捕获的当前窗口 user / assistant final / compact summary；仅本机，执行 14 天 retention cutoff，不进入中央服。 |
| `resources/design-thinking/{resource_id}/latest.md` | 当前正式 `summary + evolution_text`；可由本机直接读取，不是 cache。 |
| `resources/design-thinking/{resource_id}/previous.md` | 上一份完整正文，只用于最近一次回退和 latest 损坏兜底。 |
| `resources/design-thinking/{resource_id}/history.json` | 最多 100 条紧凑 revision 元数据；不保存历史完整正文，也不参与恢复。 |
| `cache/design-thinking/index.json` | 可重建的本机 compact 索引，不保存唯一正文。 |
| `queue/route-hints/design_thinking.jsonl` | 待中央服治理的 Manifest / search hint，不包含聊天原文。 |
| `queue/central-publish/design_thinking.jsonl` | 待中央持久化的 revision、content hash 和 durable local content ref。 |
| `logs/design-thinking-events.jsonl` | Route 审计，不保存原始聊天全文。 |
| `resources.local.json` | 可检索的 Design Evolution Note Manifest。 |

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

中央服不监听聊天、不运行窗口定时器、不读取未授权聊天原文。它接收本机 Route 已生成、校验并在现有上传权限下允许持久化的 `Design Change Proposal`；中央服 LLM 负责把不同窗口、Agent 和 owner endpoint 提交的同对象 proposal 治理为统一 Design Evolution Note。

中央服只接收 `bound` 且通过本机基础 Object / Binding Gate 的 proposal。`unbound_design_candidate` 和 `rejected` 结果留在本机；中央可以在合法 scope 内归并对象 identity，但不能依靠主题相似度猜测项目归属，也不能先错误入库再等待 Steward 修正。

中央服负责：

```text
按 governed scope + 上层 object identity 查找中央 canonical object。
判断 proposal 是父对象更新、子 Artifact 证据、无长期价值细节还是冲突候选。
跨窗口、Codex / Cursor / Claude Code、设备和 owner endpoint 合并兼容变化。
保存统一对象的最新设计摘要和完整演进正文。
每个 canonical Note 只保留 latest 与 previous 两份完整正文；历史 revision 只保留限长紧凑元数据。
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

中央候选归并必须先经过既有 ACL 的确定性隔离，不能让 LLM 决定权限边界：项目共享 Proposal 只能看到和归并同一项目的共享 canonical Note；用户私有 Proposal 只能看到和归并同 owner 的私有 canonical Note。即使 scope、领域和对象名称相同，也不能跨越这两个权限维度互相作为 related candidate。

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
  -> 再更新中央当前视图、latest pointer 和搜索文件
  -> 不进入普通文件冲突逻辑
```

因此中央服需要按资源类型区分 upsert 语义：

| resource_type | 更新语义 |
|---|---|
| 项目规则、skill、workflow 等文件资产 | 保持现有 asset identity / mirror / conflict 逻辑。 |
| `design_evolution` | 按稳定 resource_id 和 revision 更新，hash 变化视为正常演进。 |

设计 Note 的稳定 resource_id 应由真实 `governed_scope_id`、`design_domain`、上层 `design_object_key`、权限维度和必要的稳定设计侧面生成。已经按现有 ACL 共享到项目的 canonical object 使用项目共享 identity，不包含 owner；个人 / 私有对象保留 owner identity，不能因为位于同一项目就被别人的 Proposal 合并。resource_id 不能由当前聊天窗口、Agent 名、source workspace、主题相似度或某次文件 hash 直接生成。

这里必须明确：

```text
source_workspace_id：材料在哪里被观察到。
governed_scope_id：设计对象真正属于哪个 product / project。
```

两者可以不同。只有 workspace binding 成功不能生成 `governed_scope_id`；跨项目讨论、新产品讨论或归属证据不足时，Route 必须先留本机未绑定候选。

需要保证：

```text
同 proposal_id 或同 source range + artifact hash：幂等 no-op。
proposal 已被 current canonical 完整吸收：必须返回 noop，不能因为 LLM 重新措辞生成 revision。
base revision 匹配且变化兼容：中央生成更高 revision，把旧 latest 旋转为 previous，再原子更新 latest。
proposal 基于旧 revision 但与当前变化兼容：在当前 revision 上 rebase 后生成新 revision。
proposal 明确替代旧方向：保留旧结论进入 evolution，再更新 current summary。
同对象变化互相冲突：记录 conflict candidate，不静默覆盖 canonical state。
子功能未改变父对象边界：只合并 artifact member 或拒绝，不生成 Note revision。
```

### 6.3 复用现有 ResourceManifest

第一版不新增复杂设计 schema，但不能把完整 `evolution_text` 只塞进 `description`。复用现有 Manifest 和 `snapshot_authorized` 内容策略，正文使用独立 content ref：

```text
resource_type = design_evolution
title = subject
description = 面向列表 / inspect 的短描述，不是完整正文
content_index.summary = summary
content_index.tags / intents = 本机 AI 生成的轻量检索字段
content_strategy.mode = snapshot_authorized
content_strategy.snapshot_policy = full_snapshot
content_strategy.allowed_load_modes = [summary, search, line_range, full_text]
source.source_type = generated_route_asset
source.relative_path = ""
source.last_known_hash = content_hash
source.metadata.route_scope = design_thinking
source.metadata.design_domain = product | technology | art
source.metadata.design_object_key = ...
source.metadata.governed_scope_type = project | product
source.metadata.governed_scope_id = ...
source.metadata.binding_evidence_hashes = [...]
source.metadata.source_workspace_ids = [...]
source.metadata.revision = revision
source.metadata.parent_revision = parent_revision
source.metadata.latest_content_ref = 中央服内部 opaque ref
source.metadata.source_window_hashes = [...]
source.metadata.artifact_refs = [...]
source.metadata.artifact_members = [{relative_path, source_hash, title, document_role, module_terms}]
source.metadata.last_checkpoint_hash = ...
```

`latest_content_ref` 不能暴露为客户端可拼接的服务器路径；使用端仍然只凭 `resource_id` 和允许的 operation 读取。中央服保存的是已经通过持久对象、设计价值和归属闸门的 AI 生成完整设计摘要与演进描述，不保存本机未绑定候选、LLM 思维链、原始聊天或完整文件 diff。

### 6.4 复用现有中央目录

不新增 `design_decisions`、`design_principles` 等顶层目录，继续沿用：

```text
resources
projects
users
capabilities
indexes
timeline
```

通过独立价值闸门的上层真实方案 Artifact 与 Design Evolution Note 可以是并列 Resource；父对象内部的局部文档只作为 `artifact_members`，不把每份项目文档都提升成中央 Resource，也不把项目文件正文放入 `resources/generated/`：

```text
design_artifact
  = Agent 实际创建或修改的 .md/.mdc
  = 只有描述上层产品能力、系统 / 框架 / 跨模块边界时才是独立当前方案 Resource
  = 中央只存 Manifest / summary / hash / relative path

artifact_member
  = 父对象内部的具体模块、路由、组件或动效文档
  = 只保存到父对象的薄成员索引，不成为可独立推荐 Resource
  = 使用端命中局部问题时返回父对象 + 相对路径引用

design_evolution
  = Route 根据聊天维护的生成资产
  = 设计原因和演进过程的事实来源
  = 中央保存完整 latest / revision
```

`design_artifact` 的稳定资源 identity 使用 `owner + repo_fingerprint + relative_path + resource_type`；文件内容变化更新同一 Resource。重命名默认形成新 identity，若同一观察窗口内出现 delete + add 且 hash 相同，可记录 `supersedes_resource_id`，不得仅按标题猜测重命名。

Artifact Manifest 的设计检索字段至少包括：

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

只有本机 AI 判断为具有独立长期价值的上层产品、技术或美术设计产物的文档才发布为 `design_artifact`。局部模块方案进入父对象 `artifact_members`；普通 README、汇报、分享稿、执行记录、临时笔记、开发 skill / 守门 Agent / 测试工具 / 个人工作流和已完成的边缘功能留在本机 negative cache。此判定不新增权限，也不把 Artifact 自动提升为 official resource。

Artifact LLM 只输出唯一分类结论 `artifact_disposition = standalone_resource | parent_member | reject`；`is_design_artifact` 仅可由工程内部从 disposition 派生，不能要求模型同时维护两个可能冲突的结论。批量返回中的单项 schema 错误只对该项执行一次受控 repair；repair 仍失败或该 observation 缺失时，仅该文档留在 Inbox 重试，同批已合法文档继续完成，不能整批回滚或一起重试。

落盘口径：

| 位置 | 内容 |
|---|---|
| `resources/{resource_id}.json` | Design Evolution Note 最新 Manifest、latest revision 和 opaque content ref。 |
| `proposals/design-thinking/{proposal_id}.json` | 仅保存 queued / retryable / conflict Proposal；普通终态归并完成后删除正文。 |
| `proposals/design-thinking/receipts.json` | 最多 5000 条终态幂等回执；只含 proposal hash、decision 和 canonical 结果，不保留 Proposal 正文。 |
| `resources/generated/{resource_id}/latest.md` | 当前正式的完整 `summary + evolution_text`，由中央读取链直接服务。 |
| `resources/generated/{resource_id}/previous.md` | 上一份完整 canonical 正文；不会继续形成完整历史链。 |
| `resources/generated/{resource_id}/history.json` | 最多 100 条 revision、parent/base hash、proposal/source hash 和生成时间；单文件、无正文。 |
| `indexes/search/by_project` | 按项目定位设计 Note。 |
| `indexes/search/by_user` | 按 owner 定位设计 Note。 |
| `indexes/search/by_type/design_evolution` | 按资源类型定位。 |
| `indexes/search/by_question_type` | 直接区分当前方案、设计原因、模块改动原因等使用端意图。 |
| `indexes/search/by_design_object` | 按 `governed_scope + design_domain + design_object_key` 关联真实 Artifact 与 Design Evolution Note；只存薄候选。 |
| `indexes/search/by_artifact_member` | 按父对象内相对路径标题、模块词和别名定位 child Artifact；结果始终回到父对象，不产生独立资源。 |
| `indexes/search/by_tag` / `by_intent` | 按主题、模块和使用意图定位。 |
| `indexes/search/docs` | 每个资源一份 compact search doc，包含摘要、演进节选、模块词和新鲜度。 |
| `indexes/search/lexical/terms` / `entities` | 使用固定 shard 保存中英关键词和实体倒排，避免按词生成文件风暴。 |

当前 generated content 使用有界快照：中央与本机都只有 `latest + previous + history.json`，revision number 与 parent/base hash 仍用于当前写入的幂等、乱序和冲突校验，但旧正文不参与下一版生成。Broker / HTTP / Client / Sidecar 支持中央 `summary / search / line_range / full_text`；本人本机优先读取 durable latest，新设备只下载中央 latest 快照，不枚举或重放历史 revision。普通文件资产的 owner read-through 和摘要 fallback 逻辑保持不变，不与 generated content 混用。

搜索索引采用 generation 发布：后台在新 generation 中完成 compact docs 和全部倒排索引，校验完成后原子切换 `indexes/search/current.json`。使用端始终读取一个完整 generation，不能在 `clear + rebuild` 的中间状态看到空索引或半套索引。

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

每个 `design_evolution` 和 `design_artifact` 资源都生成 compact search doc。Artifact 文档增加 `document_role/lifecycle_state/source_hash/relative_path_display`，但不包含原文或本机绝对路径：

```json
{
  "resource_id": "resource_xxx",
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
  "revision": 4,
  "updated_at": ""
}
```

第一阶段由工程搜索完成全库缩小：

```text
用户问题
  -> 确定性 QueryPlan 提取 project / subject / module / question_type / lexical terms
  -> 从 by_project / by_type / by_question_type / lexical shard 取得少量 resource_id
  -> 权限预过滤、状态过滤、风险降权
  -> 读取 compact search docs
  -> 确定性打分并截断为 top K
```

这里的“读取 compact search docs”只能按前一步取得的 `resource_id` 定点 hydrate。中央服启动时可把当前 generation 的 compact doc 和倒排表加载进内存；磁盘降级也只能读取候选所在固定 shard。禁止每个 `/resources/search` 请求调用 `list_resources()` 或遍历全部 `docs/*.jsonl`。

问题类型的资源优先级：

| question_type | 第一优先 | 第二优先 |
|---|---|---|
| `current_solution` | `design_artifact` 且 `lifecycle_state=current/unknown` | `design_evolution` 当前摘要 |
| `design_rationale` | `design_evolution` | 同对象 `design_artifact` |
| `module_change_reason` | 模块命中的 `design_evolution` | 同对象或同模块 `design_artifact` |

工程召回选中一个设计对象后，通过 `by_design_object` 只补齐同对象的少量资源，再交给中央 LLM 判断；不能为了关联 Artifact 与 Note 扫描全部 Manifest。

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

通用 rerank 与 Design 专用判断不能串行重复调用。精确 `current_solution` 查询必须走快速路径，不能为了形式上的“AI 判断”固定增加一次 8 秒调用。`design_rationale / module_change_reason`、宽泛查询、低置信或近比分候选仍由 LLM 判断。Design 专用 LLM 超时或不可用时，回退到已经按 `question_type + resource_type + project + lexical` 排好的工程候选，并明确标记语义判断未完成；不能因此把不相关 Skill 提到 Design Note 前面。

这与 Agent 使用文件工具的方式一致：LLM 可以反复搜索、读取和判断，但每次读取都通过工程工具限定范围，而不是一次性加载整个服务器。

设计演进查询建议提供三个中央内部工具：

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

本 Route 需要补充的是候选内的受控 `evolution_text` 片段抓取。对于“为什么这样设计”“bbb 模块为什么改动”这类问题，仅靠 360 字以内的 `summary_short` 可能不够，中央 LLM 应先选出少量 Note，再由工程工具返回相关演进片段供它完成判断。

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
  -> 从 by_project / by_type/design_artifact / lexical/entities 取得候选
  -> 工程层按 subject、tags、intents、document_role、lifecycle_state 和权限筛出 top K
  -> by_design_object 补齐同对象 Note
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
先定位 aaa 的最新 Design Evolution Note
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

当前用户本机生成的 Design Evolution Note 属于 shared-context 生成资产，不等同于业务工作区源文件。未同步时由本机 durable resource content 返回；中央持久化后由中央授权 snapshot 返回，新设备先拉取中央 latest revision 再继续生成。关联的业务文件仍按现有规则返回 `local_file_references`，由 Agent 使用原生文件工具读取。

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
| Artifact 批量结果中只有一个 observation schema 非法 | 只 repair / retry 该 observation；同批合法项照常生成 member、negative cache 或 Resource。 |
| Artifact 文件被删除或重新判定为非设计产物 | 本机写 tombstone 并撤销 Manifest；中央不可用时保留 `central_revoke_status=pending/failed`，后续 reconcile 重试。 |
| Artifact 分类 LLM 不可用 | Artifact Inbox 保留 retryable 并指数退避，不推进为正式 Manifest；确定性信号只用于收窄输入，不能替代 LLM 作设计语义结论。 |
| 中央服不可用 | 本机 Proposal 写入 durable queue 等待重试；已经提交的 canonical revision 仍可读取，不能由本机候选静默覆盖中央统一状态。 |
| 用户关闭上传 | Note 只留本机 durable resources，标记 `local_only`，明确无法保证换电脑后恢复。 |
| 用户只关闭分享 | 仍可在 `upload_enabled=true` 时把 latest/previous 完整快照作为 owner-private 内容持久化到中央；其他用户不可发现或读取。 |
| 用户清理 cache | 只删除可重建索引，不得删除本机正式 Note latest；若 latest 已中央确认，可直接重新拉取。 |
| 用户换电脑 | 先按 owner + resource_id 拉取中央 latest revision / hash，再以它作为 base 生成下一 revision。 |

---

## 9. 实现切片

| 阶段 | 目标 |
|---|---|
| 已实现 | Observation Window、稳定窗口/会话 id、增量游标和可合并、可恢复的后台治理队列。 |
| 已实现 | workspace 接管协调：Codex / Claude Code Resolver、Cursor coverage 降级、adoption boundary、分片 backfill、live high watermark、catch-up 和 coverage。 |
| 已实现 | 30 天固定历史窗口：按 adoption boundary 计算 `history_window_start_at`，按消息 / turn 时间戳过滤，缺失时间戳不盲目兜底；不迁移或重开旧 adoption 状态。 |
| 已实现 | Codex 窗口安全投影：`compacted.message`、`task_started`、`task_complete.last_agent_message`、`turn_aborted`，并去除双记录、reasoning、工具、执行过程和强签名运行时注入消息。 |
| 已实现 | 调度隔离：当前增量 / 显式请求高于历史 backfill，历史 LLM 重试降权并指数退避。 |
| 已实现 | Design 后台治理使用独立 120 秒默认超时，不继承交互式插件 LLM 的 8 秒默认值。 |
| 已实现 | adoption 完成后关闭全历史 inventory；reconcile 只合并已知当前 transcript delta 和 Hook inbox。 |
| 已实现 | 通用 HookCollector 在节流前幂等捕获 user / assistant final / compact summary；Cursor 从启用后开始形成当前窗口来源。 |
| 已实现 | Hook inbox 使用单调 cursor、turn/content hash 去重和 14 天 retention cutoff；当前窗口按日机会式清理，后台 reconcile 清理 workspace，清理后的 coverage 显式记录 cursor gap。 |
| 已实现 | DesignThinkingRoute 接入现有 ContextEvent / Source / Material / Detector / Rule / Ability / Effect 框架。 |
| 本轮实现 | 本机 AI 只生成 Design Change Proposal，支持一个窗口多个主题；LLM 失败不推进游标，不能把本地窗口结论直接宣布为中央 canonical state。 |
| 已实现 | 有界生成内容持久化：本机与中央 `latest + previous + compact history`、`snapshot_authorized/full_snapshot`、latest 直接恢复。 |
| 本轮实现 | Registry 接收 Proposal，并按 canonical object 的 base revision / parent hash 执行幂等、rebase、乱序和并发冲突语义。 |
| 已实现 | 中央 compact search docs、by_question_type 和固定 shard lexical/entities 索引。 |
| 本轮实现 | 精确对象 / Artifact member 查询走工程快速路径；歧义、宽泛和原因类问题才调用中央 LLM。 |
| 已实现 | 候选内受控 evolution 片段抓取，支持准确回答设计原因和模块改动原因。 |
| 已实现 | 关联同期 artifact hint，要求 LLM 保留模块名、变化动作和原因。 |
| 已实现 | Agent 产物溯源：Cursor/Claude Hook、Codex/Claude transcript tool header，`.md/.mdc` 路径在事件节流前写 Artifact Inbox；不扫描 workspace。 |
| 本轮实现 | Artifact 批量分类、父对象分组、negative cache、tombstone、manifest-only 发布和中央撤销重试；不上传文件正文、patch 或绝对路径。 |
| 本轮实现 | 只有上层 `design_artifact` 成为独立 Resource；局部文档作为父对象 `artifact_members`，当前方案可经 member 索引回到父对象和相对路径。 |
| 已实现 | 中央搜索 schema v4、原子 generation pointer、进程内 compact snapshot 和候选 ID 优先 hydrate；使用端搜索不再逐请求调用 `list_resources()` 或扫描全部 search docs。 |
| 已实现 | 中央搜索支持按项目、用户、主题、模块和原因召回。 |
| 本轮实现 | Central Steward 在同 scope 内归并跨窗口、跨 Agent、跨 endpoint 的 Proposal，维护一个 canonical Note；冲突不静默覆盖，也不提升为官方事实。 |
| 本轮实现 | `Persistent Design Object` 独立价值闸门：只允许产品 / 主要能力、系统 / 框架 / 跨模块约束和整体风格成为中央对象。 |
| 已实现 | Detector 按 Object Gate -> Design Value Gate -> Binding Gate 运行，显式请求也不能绕过。 |
| 已实现 | LLM 治理拆为轻量 Admission Pass 和通过后的 Note Maintenance Pass，拒绝项与未绑定项不生成完整 Note。 |
| 本轮实现 | source workspace binding 与 governed object binding 分离；canonical resource_id 基于 governed scope + domain + 上层 object key，owner 只参与 ACL 与来源，不制造同项目重复对象。 |
| 已实现 | 本机 `unbound_design_candidate` 按稳定对象身份积累、后续重判、默认 30 天过期并可转正；未绑定候选不进入 Manifest、中央队列或搜索。 |
| 已实现 | 中央服只接受 `binding_status=bound` 且具有设计域、对象 identity、governed scope、binding evidence hash 与 source workspace 的正式 Note；搜索 schema v4 同时写入对象字段、Artifact 角色和 lifecycle。 |
| 本轮不处理既有数据 | 不迁移或删除当前中央误产物；试用清库后由新准入规则重新治理。 |

---

## 10. 验收点

| 验收点 | 口径 |
|---|---|
| 低心智 | 普通设计过程不要求用户主动登记或填写字段。 |
| 低感知 | 后台异步观察和摘要不阻塞 Agent，不在低置信时频繁询问。 |
| 治理最终收敛 | 治理端不承诺实时完成；高频事件可以合并，后台按容量慢慢处理并支持失败重试。 |
| 使用端速度与准确性 | 精确对象 / member 查询工程快速返回；歧义、宽泛和原因类问题才由中央 LLM 筛选与受控抓取；不等待后台治理，不扫描全库。 |
| LLM 输入受控 | 中央 LLM 只接收权限过滤后的 compact candidates 和少量候选内演进片段。 |
| 窗口级处理 | 历史以聊天窗口的原生摘要和归一化 turn 为单位，不按任意消息数量机械回放；一个窗口仍允许识别多个主题。 |
| 30 天有界回补 | 只自动收集 adoption boundary 之前滚动最近 30 天且具有可靠时间戳的聊天；更早历史不进入自动治理。 |
| 执行噪声隔离 | reasoning、工具调用 / 输出、token、patch、assistant 过程播报以及 AGENTS/environment/system-reminder/中断标记不进入治理 LLM；Codex 双记录在 Resolver 去重。 |
| 增量处理 | 每次只处理未消费的窗口安全投影和同期 artifact hint。 |
| Artifact 不因节流丢失 | 两次高频 Hook 修改不同 `.md/.mdc` 时，即使第二个路由事件被节流，两条路径也都已经写入 Artifact Inbox。 |
| Artifact 来源真实 | 只接受 Agent 编辑 Hook、修改工具或 transcript patch/tool header；普通 workspace 文件变化提示不能进入 Artifact Inbox。 |
| Artifact 单一分类结论 | LLM 只输出 `artifact_disposition`，工程派生内部布尔值；单项 repair 失败不会拖累同批合法文档。 |
| 当前方案事实源优先 | `current_solution` 优先返回上层 `design_artifact`；命中 child member 时返回父对象与该相对路径，`design_evolution` 只作为摘要和原因补充。 |
| 中央搜索不读全库 | 倒排索引先召回 resource_id，compact snapshot 排序后只 hydrate 有界 Manifest；测试中禁用 `list_resources()` 仍可完成搜索。 |
| 非空 workspace 接管 | 启用前最近 30 天的跨 Agent 设计历史能被授权 Resolver 回补，不从当前尾游标开始，也不无限回放全部历史。 |
| 回补与实时合流 | backfill 期间产生的新聊天最终由 catch-up 消费，历史与实时形成同一 canonical object 的 Proposal；中央更新统一 latest，完整正文不会随窗口数形成无界 revision 链。 |
| 当前增量不被阻塞 | 当前聊天和显式治理任务优先于 backfill；旧历史重试不能持续占满批次。 |
| 启用后无人工轮询等待 | `workspace_enabled` 只入队并写 durable wake signal；常驻 Sidecar 在约 1 秒内开始后台处理，300 秒周期只作兜底。 |
| Adoption 同轮首批消费 | adoption 枚举完成后，本次 worker pass 继续动态 claim 新生成的 backfill；不得强制再等一个维护周期。 |
| 触发不等于全量重读 | 任意 user / response / turn / silence / reconcile 事件只消费 `last_processed_cursor..high_watermark`，不重新操作整个聊天。 |
| 当前聊天同样归一 | Hook 重放不新增 cursor；只保留 user、compact summary、assistant final，执行过程、工具输出与相邻重复不进入治理 LLM。 |
| 本机正文有界 | Hook inbox 采用 14 天 retention cutoff，清理不复用 cursor；被清理的前缀通过 coverage gap 明示。 |
| Cursor 稳态可治理 | Cursor 历史不可读时明确跳过；启用后的 user 与 assistant final 通过 Hook inbox 形成可恢复的当前窗口增量。 |
| 稳态不扫描历史目录 | `history_inventory_closed_at` 之后，普通 reconcile 不再枚举 Agent 全部历史缓存。 |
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
| 生成内容可恢复 | 当前正式 Note 的完整 `summary + evolution_text` 在现有上传权限允许时持久化到中央；清 cache 或换设备后直接恢复 latest。 |
| 不保存原始聊天到中央 | 中央保存完整 LLM 生成 Note，但不保存原始聊天、思维链或完整文件 diff。 |
| 历史正文有界 | 每个资源最多保留 latest 和 previous 两份完整正文；历史只保留单文件紧凑元数据，不能因 backfill 窗口数线性堆积 Markdown。 |
| 无变化不增版 | Proposal 已被 current canonical 吸收时返回 noop；终态 Proposal 仅保留限长回执，不永久保存正文。 |
| 不新增个人权限 | 全部行为映射到现有 LocalPolicies。 |
| 兼容现有路由框架 | 使用 ContextEvent → Source → Material → Detector → Rule → Ability → Effect。 |
| 兼容现有中央目录 | 继续使用 resources / projects / users / capabilities / indexes / timeline。 |
| 可回答当前方案 | 能回答“当前 aaa 方案是怎么样的”。 |
| 可解释设计原因 | 能回答“当前 aaa 方案为什么这么设计”。 |
| 可解释模块变化 | 能回答“当前 aaa 方案中的 bbb 模块为什么要改动”。 |
