# 公共项目工作进度 Route

> route_scope：`public_project_work_progress`
>
> 当前状态：六工具 MCP、后台监听、Agent 进度抽取、中央 Note 合并和负责人 exact read 已完成 clean cutover，并通过真实窗口数据与专项回归；上层使用端产品化不属于当前基座验收
>
> 必读原则：`路由设计原则与落地清单.md`
>
> 事件事实源：`../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md`
>
> 实现位置：`shared_context/plugin/public_project_work_progress/`

本 Route 只治理公共项目中已经进入项目关注范围的具体协作任务。它不治理私人项目，不发现或监听任意任务，也不从个人活动量推断进度。

本文定义 Route 如何理解和治理已登记事件。事件名、payload、节流、生产器状态和正式订阅矩阵仍以 07 为唯一事实源；Route 已进入代码级 `RouteRegistry`，一次性注册 13 个既有通用事件订阅，没有新增 Route 专用 `EventDefinitionRegistry` 事件。

本 Route 的唯一设计身份是 `design_object_key=shared-context-public-project-work-progress-route`，正式名称只使用“公共项目工作进度 Route”。“进度状态治理 Route”、`shared-context-progress-statistics-route` 和文件名 `route-progress-statistics.md` 都只是同一方案收敛前的历史名称 / 存储别名，不能再次建立为并行 active 设计对象；若 Route 2 已把旧名称保留成独立 canonical，正确修复是由 Route 2 建立 supersedes / alias 关系，而不是让 Route 4 运行两套逻辑、双写两份 Note 或兼容两个 route scope。

---

## 1. 产品定位

### 1.1 要解决的问题

多人共同开发公共项目时，任务进度通常依赖负责人逐个询问、成员主动汇报和临时会议同步，因此容易出现：

```text
成员已经推进，但团队视图仍停留在旧状态。
开发者认为“写完了”，测试人员认为“还没有验证”。
任务计划、人员分工、聊天结论和开发任务文档彼此分离。
不同角色收到相同的全量信息，却看不到自己真正需要关注的部分。
负责人需要反复追问具体任务做到哪一步、为什么受阻、何时可以测试。
```

本 Route 的目标是：

> 围绕公共项目明确关注的 Feature 和成员责任任务，按排期、人员和依赖形成每个成员的关注切片，从自然聊天和绑定开发文档中低感知维护任务细节，以测试 / 验收事实作为完成门，并在后台向上收敛为负责人可查询的功能和项目总览。

它减少的是团队同步的延迟、遗漏和人治成本，不是帮助个人记录私人项目，也不是统计个人效率。

### 1.2 长期治理对象

唯一正式治理对象是：

```text
Public Project Work Package Progress
公共项目某个 Feature 下，由一个明确责任边界、主要责任人、交付物和完成门组成的成员协作任务及其持续进展。
```

项目工作按以下层级表达：

```text
Workstream（可选目录分组）
  - 组织多个并行 Feature，例如“AIMC2 开发”
  - 只服务大项目分组和检索，不单独维护成员进度

Feature
  - 团队共同关注、可以独立说明交付和验收边界的功能
  - 例如“AIMC2 上下文协议接入”
  - 定义目标、边界、排期、参与人和 Feature 验收条件

Work Package
  - Feature 下某个成员或小组承担的可交付、可验证责任边界
  - 是本 Route 真正长期维护的任务进度对象

Execution Plan
  - 成员与 Agent 工作时形成的技术方案、开发步骤、测试项和临时待办
  - 默认只作为 Work Package Note 内部内容，不进入公共 Catalog
```

每个 Work Package 的正式产物是持续演进的 `Work Package Note`：

```text
负责的具体内容、目标和非目标。
当前理解和采用的技术方案摘要。
Agent 形成的执行任务结构，以及已完成、进行中和剩余部分。
当前阶段、阻塞、依赖、待决策和下一步。
测试计划、测试结果和完成门状态。
相关设计、交付物和验证证据引用。
```

`Feature Progress` 由其 Work Package 和 Feature 验收门派生；项目总览、人员工作台、待测试列表和历史视图继续向上派生。总览不是 Catalog 本身，也不是另一个需要成员维护的事实源。

### 1.3 它不是什么

| 不属于本 Route | 处理方式 |
|---|---|
| 私人项目进度 | 不建立任务进度，不接管聊天，不生成本机私人状态。单人项目不解决团队同步问题。 |
| 任意聊天中临时出现的 TODO | 默认只作为 Execution Plan 内容；没有归属已关注 Work Package 时拒绝治理。 |
| 全项目所有任务监听器 | 本地只处理当前成员关注切片内的任务。 |
| Agent 内部 Task | `agent_task_created / completed` 只表示 Agent 调度行为，不等于公共项目任务。 |
| 项目管理系统替代品 | 不负责任务创建审批、工时、排班、绩效、资源分配或完整项目流程。 |
| 个人窗口恢复 | 不为个人保存“上次做到哪里”的恢复状态；这不是本 Route 的产品目标。 |
| 人效或工作量统计 | 不记录在线时长、工具次数、消息数、文件数、速度、排名或效率分。 |
| 设计方案演进 | 归 `design_thinking`；这里只引用已登记决策作为任务依据。 |
| 项目规则、skill、workflow | 归 `project_context_assets`。 |
| 个人 AI 协作方法 | 归 `user_distillation`。 |

---

## 2. 本 Route 必须遵守的产品原则

| 原则 | 在本 Route 中的口径 |
|---|---|
| 低心智 | 成员通过自然语言与当前 AI 交互；AI 调用按业务动作拆分的 Progress MCP，或在用户按项目开启 Progress Participation 后从正常聊天、开发和既有任务文档形成后台贡献。用户不填写工程字段或结构化日报。 |
| 低感知 | Hook 只捕获安全引用和增量；抽取与合并在后台异步完成，不阻塞 Agent，不频繁询问成员。 |
| 统一跨 Agent 入口 | 不安装个人 Rule / Skill；后台 Resolver 保底提取，统一 Progress MCP 模块给当前 AI 提供项目工作上下文和业务命令。未来 UI 也复用同一 Application Command 层。 |
| 治理最终收敛 | 前台事件只登记新游标、文档 revision 或证据引用；后台按空闲、容量和维护周期逐步治理。 |
| 使用端快速且准确 | 工程先按 public project、feature_id、work_package_id、人员、里程碑和依赖筛选；Catalog Extractor 每次最多看到 40 个工程候选，Work Package Extractor 每次最多看到 24 个工程候选，不扫描全部功能。 |
| AI 优先 | AI 理解自然语言中的任务归属、阶段变化、阻塞和下一步；工程控制项目身份、任务集合、人员、权限、revision 和完成门。 |
| 窗口级治理 | 长时静默只冻结该窗口截至 producer high-watermark 的不可变治理 slice；一个可靠窗口恢复活跃只暂停并归还该窗口尚未提交的抽取，不阻塞同工作区其它静默窗口、detached history、绑定文档或已经落地的 effect / outbox。聊天窗口长度仍不是 LLM 输入规模：首次历史每窗先建立与消息数量无关的分层有界 preview；相关历史也只形成一个覆盖整窗的 `history-preview` projection，绝不按消息块回放历史全文。 |
| 有界回补 | 最近 30 天只定义 Source 候选的时间边界，不代表把 30 天正文整包拼成 preview 或送入 LLM；本机 Resolver 仍可为 Source snapshot / cursor index 线性解析当前候选文件。首次接管通过分页 inventory、共享缓存、单次批量采样、有界 preview 和批量 triage 筛掉无关窗口，更早内容不自动治理。 |
| 增量处理 | 首次历史窗口在 effect 或 durable no-op 后直接越过固定的 bootstrap end；只有接管期间增长的 catch-up range 和 Hook 捕获的 live 新内容使用普通增量 projection，不重复分析整个窗口或文档。 |
| LLM 硬预算 | 每个 Progress LLM 的完整最终序列化请求体不超过 64 KiB，并显式携带 completion cap；每轮调用数也有硬上限，剩余工作写入 durable continuation 后由 `runnable_backlog` 连续排空。 |
| 内容自然表达 | 核心进展、阻塞和下一步保留为简洁自然语言；只把身份、关系、状态、验证门、版本和权限结构化。 |
| 本机先行 | 原始聊天、任务文档和测试材料只在本机授权范围内读取；中央只接收用户显式提交，或在项目级 Progress Participation 授权下治理完成的任务贡献和安全证据摘要。 |
| 具体责任准入 | 只治理 Work Catalog 中的 Work Package。页面、文件、代码步骤和 Agent 待办默认留在 Execution Plan，不能自动膨胀成公共任务。 |
| 检索价值与生命周期 | 只有会影响团队同步、协作、测试或决策的变化才形成正式进度；普通实现噪音不入库。 |
| 来源与对象分离 | 聊天属于某 workspace 只证明可以读取，不证明内容属于某个 Feature / Work Package；归属必须有独立 binding evidence。 |
| 生命周期与关注分离 | 静默不改变 freshness、attention、完成、取消或替代等正式事实；freshness 只表达派生投影是否追上权威输入。 |
| 成本与对象数解耦 | 单 Route + Attention Index + top K；禁止为每个任务建立 watcher、timer 或独立 LLM 流程。 |

---

## 3. 上游前提与权威事实

### 3.1 三个治理入口的前提

整个 Route 的共同硬前提只有一个：项目已经由负责人显式确认为 public project。通过后再按入口类型、actor 和材料进入三个互斥治理入口：

```text
catalog_governance
  - actor 是当前 public project maintainer；
  - 可以从负责人自然交互建立或更新 Work Catalog Proposal；
  - 不要求已有非空 Attention Set，也允许从 catalog revision 0 开始。

work_progress_governance
  - Work Catalog 已经可用；
  - 当前用户存在 hot 且 contribute / verify 的 Local Attention Set；
  - 后台观察还要求当前用户对该项目存在 active ProgressParticipationGrant；
  - 只治理这些 Work Package 的内容和进度。

explicit_application_command
  - 当前用户通过 Progress MCP 显式提交本轮已经表达并确认的 bounded business command；
  - 每次调用本身构成该次提交的用户授权，不要求预先开启持续后台观察；
  - 仍必须通过 project / role / work package / verification PolicyGate。
```

不满足对应分支时返回 no-op 并记录安全原因：

```text
not_public_project
work_catalog_unavailable
no_relevant_work_packages_for_current_user
actor_not_project_maintainer
```

Route 不把 private project 自动提升为 public project，不从普通成员聊天中直接创建 Feature / Work Package，也不为了产生内容扩大关注范围。普通成员没有 Attention Set 时完全不治理；没有 active ProgressParticipationGrant 时不运行任何后台窗口治理，但仍可查询授权摘要或通过对应的显式业务工具提交单次命令。maintainer 在本人 active `background_contribution` 下，即使暂时没有具体 Work Package，也可以通过 catalog_governance 分支形成项目工作结构 Proposal。

### 3.2 Public Project Work Catalog 不是总览文档

Work Catalog 是本 Route 的上游权威索引，不是一份需要把全部功能平铺出来的 Markdown 总览。当前 Demo 只有两条 Catalog 输入链：项目负责人通过认证 MCP 提交一个闭合的原子 Catalog application command，服务端在 exact CAS 后一次形成一个 revision；负责人安全聊天投影经本机 LLM 抽取后只能形成 pending Proposal / Clarification，必须再由负责人显式采纳。普通成员只能从本人当前 Work Package 提出闭合 scope change / new Work Package Proposal，不能直接改 Catalog。

项目负责人可以在日常协作中明确功能、分工和计划，也可以让当前 Agent 在同一轮把整批已确认结构提交为认证 command，不需要离线维护复杂表单。工程始终校验来源身份、稳定对象、目标 revision、parent anchor、依赖闭环、角色和完成门；无法稳定识别或缺少阻塞事实时整批保持 `needs_clarification`，不留下半成品 Catalog，也不下发本地观察。

`project_id` 严格复用上游 `ProjectRecord` 的稳定项目身份并原样贯穿查询、Selector、内部 Observation、Proposal 与 Participation；它可以包含 Unicode，不得被 Progress Route 另行改名、转写或套用内部对象的 ASCII ID 规则。`feature_id`、`work_package_id`、Proposal / internal Observation ID 等由本 Route 生成或治理的内部标识继续使用闭合 ASCII safe-id 契约，但这些工程 ID 由服务端生成或从查询结果原样复用，不要求用户手写。

Catalog 只保存用于检索、订阅和绑定的薄条目：

```text
标识、标题、目标和边界
里程碑 / 版本 / 模块 / 时间窗口
负责人、参与人、reviewer、tester
依赖、当前阶段和业务 lifecycle
绑定任务文档和 Verification Policy 引用
catalog revision 与对象更新时间
```

负责人默认看到的是由 Catalog 派生的活跃总览，例如活跃 Feature、阻塞、待测、测试失败和本周变化。大项目不一次加载全部功能；使用端按里程碑、模块、负责人、状态、时间窗口和最近变化查询。已关闭 Feature 进入历史索引，除非查询否则不进入默认上下文。

Catalog 随官方计划增量演进，每周新增功能或多个功能并行只产生新的 catalog revision，不要求重写全项目总览。

### 3.3 Workstream 与 Feature

Workstream 是可选目录分组，用于大项目按产品域、版本或工作流组织并行 Feature。它不分配成员角色，也没有成员 Contribution、完成百分比或独立进度 Note；其状态完全由子 Feature 派生。

Feature 表示团队共同关注的功能或交付目标。Catalog 与派生 current view 合起来公开：

```text
workstream_id             # 可选目录分组
feature_id
title / aliases
goal_and_boundary
area / milestone / release
planned_start / planned_end
primary_owner_user_id
participant_user_ids[]
coordinator_user_ids[]
dependency_feature_ids[]
current_stage_id
feature_verification_policy
catalog_revision
business_lifecycle: planned | active | paused | cancelled | superseded | archived
derived overall_status: not_started | in_progress | blocked | ready_for_verification | verification_failed | done
feature_progress_revision / freshness / review_state
```

Feature 的粒度不由标题决定。一个对象只有能够独立说明交付目标、协作边界和验收条件，才适合作为 Feature。例如“AIMC2 开发”如果包含多个可独立交付和测试的能力，它只是 Workstream，下面应继续拆成多个 Feature；如果本身就是一个边界清晰的交付，则可以直接作为 Feature，不强制额外增加 Workstream。

### 3.4 Work Package

Work Package 是 Feature 下可独立交付和验证的责任边界。Catalog 与派生 state 合起来公开：

```text
feature_id / work_package_id
title / aliases
goal_and_boundary
primary_owner_user_id
contributor_user_ids[]
reviewer_user_ids[] / tester_user_ids[] / acceptance_owner_user_ids[]
planned_start / planned_end
current_stage_id / stages[]
dependency_work_package_ids[]
required: true | false
bound_development_document_refs[]
verification_policy          # 可选；存在时必须是完整闭合 Policy，缺失时合法但永远不能 done
catalog_revision
business_lifecycle: planned | active | paused | cancelled | superseded | archived
derived overall_status: not_started | in_progress | blocked | ready_for_verification | verification_failed | done
note revision / verification revision / freshness
```

不能机械地“一个成员等于一个任务”。同一成员可以负责多个 Work Package；一个 Work Package 可以有协作者，但应保留一名主要责任人。划分依据是：

```text
存在明确交付物或责任边界。
可以独立说明当前进展和下一步。
存在独立依赖、交接点或验证条件。
需要团队单独关注，而不是一次本地代码操作。
```

任务的“分为哪几段”优先读取排期、人员交接点、成员开发任务文档和验证计划，不使用全项目统一的固定研发流程。LLM 可以归一阶段候选，但阶段 ID、顺序、人员和完成门由工程依据 Catalog revision 固定。

### 3.5 Execution Plan 与提升门

成员与 Agent 交互形成的技术方案、代码步骤、测试项和临时待办，默认进入对应 Work Package Note 的 `execution_plan`，不进入公共 Catalog。

只有满足以下任一条件，执行项才形成 `new_work_package_candidate`：

```text
需要交给另一名成员或形成明确交接。
会阻塞其他人的 Work Package。
有独立交付物或独立测试 / 验收责任。
跨多个窗口或开发周期，项目需要单独跟踪。
已经超出原 Work Package 的目标与边界。
项目负责人明确要求单独跟踪。
```

普通成员的候选不能直接扩张公共 Catalog。成员 Proposal 只能来自本人当前 `hot + contribute` 的 Work Package，并且只能在同一 Feature 内提出两种闭合变更：`scope_change` 只携带当前 Work Package 的 `goal_and_boundary`，`new_work_package` 只携带新 Work Package 的 `title + goal_and_boundary`。负责人明确表达必须由当前 Agent 的前台认证 command 采纳，并通过工程 PolicyGate、schema 和对象相关 revision 校验后形成 Catalog revision。后台 AI 抽取本身只形成 Proposal，不能自行转成 Catalog revision。采纳 `new_work_package` 时，中央以 Proposal actor 作为新包 primary owner，并从 origin Work Package 继承已经正式定义的 verification policy、tester / acceptance owner 和 stages；新包直接进入正式 `planned` lifecycle，不产生 ownerless 或不可验证的过渡对象。

### 3.6 来源优先级

| 事实 | 权威来源 |
|---|---|
| Feature 的目标、范围、优先级和排期 | maintainer 认证 Catalog application command；负责人聊天抽取只形成 pending Proposal。 |
| Work Package 的责任边界和人员 | maintainer 认证 Catalog application command；成员只能提交本人范围内的 pending Proposal。 |
| 具体实现内容、Execution Plan 和当前开发进展 | 对应成员的本机 AI 交互和绑定开发任务文档。 |
| 评审结果 | Catalog 指定的 reviewer。 |
| 测试 / 验收是否通过 | Catalog 指定的 tester / acceptance owner 通过认证 Attestation。 |
| Feature 和项目总览 | 中央按 Work Package 与验证门派生。 |

### 3.7 示例：AIMC2 开发

```text
Workstream：AIMC2 开发
  ├─ Feature：上下文协议接入
  │    ├─ Work Package：成员 A 负责 Sidecar Adapter
  │    │    └─ Execution Plan：读协议、改模型、补异常分支、写单测……
  │    ├─ Work Package：成员 B 负责中央接收与索引
  │    └─ Work Package：成员 C 负责跨 Agent 集成测试
  ├─ Feature：Agent 会话恢复
  └─ Feature：管理后台展示
```

负责人默认先看 Workstream / Feature 薄总览；展开“上下文协议接入”后看到各成员 Work Package；继续查询成员 A 的责任任务时，才加载其 Work Package Note 中的任务理解、技术方案、Execution Plan、进展和测试结果。

### 3.8 跨 Agent 提取不依赖个人 Rule / Skill

本 Route 不为负责人或普通成员安装个人 Rule / Skill，也不要求不同 Agent 各自维护一份任务提示。跨 Agent 一致性依赖：

```text
统一 Progress MCP 模块
统一 user_id 和项目角色
public project identity
中央 Work Catalog revision
各 Agent 本机 opaque SourceRef、cursor 和 content hash
```

Rule / Skill 不作为主入口，原因是它们需要逐用户、逐 Agent 安装和升级，而且不能保证旧窗口、后台 Agent 或其它客户端始终加载。MCP Tool Description 可以提示当前 AI 使用项目工作上下文，但也不能保证每次都被调用，因此正式产品采用双链路：

```text
后台观察与抽取：保证负责人在任意 Agent 的自然表达不会因为没有调用 MCP 而丢失。
前台 MCP/Application Command：让当前 AI 取得 Catalog、调用按业务动作拆分的命令并只追问真正缺失的信息。
```

### 3.9 后台 Maintainer Conversation Extractor

负责人在 public project workspace 中的自然交互可以成为 Catalog Proposal 的可审计候选来源证据。Hook / Resolver 只捕获本机安全窗口增量；后台 `MaintainerConversationExtractor` 在工程确认 actor 是项目 maintainer 后，识别：

```text
新增或拆分 Workstream / Feature。
Feature 目标、边界、优先级、排期和依赖变化。
Work Package 的责任边界、primary owner、协作者、reviewer 和 tester。
暂停、恢复、取消、替代或范围调整。
测试 / 验收要求和项目级决策引用。
```

输出是带来源的 `WorkCatalogProposal`，而不是由 LLM 直接写 Catalog：

```text
proposal_schema / proposal_id / payload_hash
project_id / governed_scope_ref / expected_acl_version / observed_scope_lifecycle_epoch
base_catalog_revision
proposal_kind
origin_work_package_selector       # 成员 Proposal 必填；maintainer Proposal 禁止
actor_user_id / actor_project_role（由中央认证上下文记录）
target: target_kind / workstream_id / feature_id / work_package_id
patch: change_kind / set_fields
explicitness: inferred | ambiguous
missing_fact
source: source_kind / source_id / source_revision / source_hash / occurred_at / risk_flags
expires_at
```

Work Package target 的 `workstream_id` 固定为空，父 Workstream 只由 `feature_id` 对应 Feature 决定，避免重复身份产生分歧；Feature target 才可携带 `workstream_id`。同一 source revision、payload hash 和 proposal identity 幂等。工程校验角色、项目、origin、target 和字段白名单；中央保留认证 actor provenance。原始聊天不上传中央。

只有 `input_origin=user_authored`、attribution 完整且 claim subject 确认为当前 maintainer 的用户消息可以提供变更授权。assistant final、compact summary 和其它上下文只能帮助解释用户表达，不能独立形成新增、分工、排期、取消、替代或完成事实。引用、粘贴、转述、假设讨论和 Agent 建议一律只形成 pending Proposal。

后台 Extractor 始终只形成 pending Proposal。当前 Agent 在同一轮读取项目工作上下文、确认用户表达明确，并调用 Catalog application command 时，该调用可以作为前台认证命令直接进入工程校验，不要求用户再点击一次相同确认；后台 Proposal 不能冒充这条前台命令。若负责人采纳已有 Proposal，命令必须在独立的 proposal acceptance 项中引用其 ID，服务端按 Proposal 的 exact target 与 patch 采纳；同一原子命令中新增的其它明确变更必须作为独立 business change 审计，不能暗改 Proposal 内容。

### 3.10 MCP 前台交互入口

最终产品对外提供一个 Progress MCP 模块，模块内按业务能力拆成六个稳定工具。工具数量不是产品阶段；六个工具同时构成唯一产品面，避免用一个复杂 union 把不同权限、确认语义和状态机重新缠在一起。

| MCP 工具 | 只负责什么 |
|---|---|
| `get_public_project_work_context_tool` | 基于当前 workspace 做有界 query，返回项目绑定、当前用户角色与能力、Catalog revision、匹配集合的完整状态聚合、稳定分页、角色化 Feature / Work Package compact、pending Proposal / Clarification、Participation 摘要、允许的下一步和 exact selector。它不兼做 exact read，也不返回内部提交 schema；Composer 专用 source handle 默认不生成，只有明确请求把少量选中项用于 Catalog 组合时才附带。 |
| `read_public_project_work_item_tool` | 只接受上一个查询结果中的完整 `public_project_work_selector.v1`，exact 读取一个 Feature Progress 或 Work Package Note / 无 Note 的正式对象材料；禁止裸 ID 自动前进。 |
| `apply_public_project_work_catalog_tool` | maintainer 一次提交整批已确认的 Feature、Work Package、人员、依赖、lifecycle、阶段和验证要求；先验证完整 resultant Catalog，再以一个 CAS、一个事务、一个 Catalog revision 原子生效。也负责 exact 采纳或拒绝 pending Proposal。 |
| `submit_public_project_work_contribution_tool` | 当前成员对一个 exact Work Package 提交本轮已经明确表达的任务理解、方案、计划、进展、阻塞、下一步或普通验证 claim；只进入 Contribution Ledger。 |
| `submit_public_project_work_verification_tool` | 授权 tester / acceptance owner 对一个 exact Feature 或 Work Package 提交或撤回正式验证，绑定 required checks 和独立 delivery subject；只进入 Attestation 状态机。 |
| `set_public_project_work_participation_tool` | 预览或修改当前用户在当前项目的 Progress Participation；当前值由 context 工具读取。它只处理 `disabled / explicit_only / background_contribution` 与 `contribute / verify`，不改变 LocalPolicies、项目角色或 ACL。 |

现有通用低层 `submit_public_project_work_observation_tool` 不属于最终产品 MCP，也不保留为兼容入口。Contribution / Verification 的内部闭合 Observation、source provenance、payload hash 和中央 submission contract 继续作为 Sidecar、Application Command Handler 与 Central Control Store 之间的工程协议；Catalog 改为唯一闭合的 `catalog_transaction` 内部命令，一次携带整批 validated change items。旧的单条 `catalog_change` 提交入口不能留作逐对象备用路径；可以复用其 item validator，但不能循环调用它制造多个 revision。AI、用户和未来 UI 都不能手工组装这些工程 envelope。

#### 3.10.1 MCP 必须向 AI 提供的上下文

`get_public_project_work_context_tool` 的顶层请求是普通闭合 object，只包含客户端注入或从当前会话取得的 `workspace_selector`，以及 `query / filters / cursor / limit / include_composer_source_handles` 等查询字段；用户不手写本机路径。`cursor` 是中央签名并固定 query、filters、principal、正式 generation、页大小和 offset 的闭合对象，调用方只能原样回传；generation 或查询条件变化时旧 cursor 必须 stale，不能静默跳到新快照。`include_composer_source_handles` 默认为 false，只有明确进入 Catalog Composer 且结果已经有界到少量对象时才设为 true。Sidecar 在本机把 selector 唯一解析为 workspace，只有稳定 workspace identity 会参与后续 project binding，本机绝对路径永不发往中央；principal、endpoint 和 team 由认证 transport 提供。响应至少包含：

```text
project_binding
  - status / project_id / title / governed_scope_ref 的只读展示值
principal_capabilities
  - current roles
  - can_read / can_manage_catalog / can_contribute / can_verify / can_manage_own_participation
catalog
  - current revision / compact items / pagination
  - 每个对象的 exact read selector 与 submission target selector
query_summary
  - target_resolution：自然语言问题包含唯一完整 title / alias / id 时收敛为一个 exact target；多个独立对象同时出现时保留 ranked matches，不能擅自选一个
  - 整个匹配集合而非当前页的 object kind / formal status 计数
  - Work Package 的 no progress observed、implementation in progress、implementation reported complete、verification pending、reported blocker、waiting on dependency、formal done、verification failed 计数
  - Feature summaries：每个命中 Feature 的目标边界、正式状态、完整子 Work Package 数量、上述进度维度、最近工作事实时间，以及“实现已报告完成 / 实现中 / 真实阻塞 / 验证失败”的少量代表性 Work Package 标题与事实；总览不能等翻到第二页才看到 Feature，也不能为了说明完成了什么而遍历全部 Work Package 页面
  - 唯一或少量命中 Workstream 的身份与子树聚合；不能靠当前页猜测整个 Workstream
  - observation coverage：只覆盖中央已经接受并投影的 Route 4 事实；当前活跃窗口是否已全部提交必须保持 unknown，不能把 source projection fresh 误写成“已观察所有最新开发”
page
  - returned_count / matched_total / has_more / next_cursor
status_semantics
  - formal status、implementation claim、verification 和 dependency 是四个不同维度
  - `done=0` 或 `verification=missing` 只表示尚未正式交付，禁止据此声称代码尚未实现
  - reported blocker 与 waiting on dependency 分开；no progress observed 表示没有收到当前进度事实，不等于代码没有开始
pending_catalog_proposals[] / pending_clarifications[]
participation
  - current mode / allowed attention modes / grant revision
  - effective local gate summary，但不泄漏敏感本机配置
catalog_command_defaults
  - 当前项目可用的 stage profile、verification profile、默认值和业务枚举
  - 哪些值来自项目默认，哪些必须由用户明确提供
command_limits
  - 单次各业务数组和规范化 payload 的硬上限；必须容纳本文 7 Feature + 22 Work Package 验收样例
allowed_next_actions[]
assistant_guidance
  - missing_critical_fact / suggested_question / must_not_ask_fields[]
```

动态响应提供的是“当前 actor 在当前项目现在能做什么”、可复用的结构化进度事实和可引用的 profile / selector，不是几百行底层 JSON Schema。工具自身的客户端可见 schema 负责说明业务字段；查询响应不要求 AI学习 scope、ACL、source、hash、receipt 或数据库契约。Route 4 不生成固定的最终话术：Agent、管理看板、执行面板可以消费同一事实形成不同表达；但不能要求消费端从 `blocked + planning + missing` 自行猜测到底是代码未做、等待依赖、真实受阻还是实现完成待验证。

##### Priority Entry Query Closure

“当前唯一应该先推进什么、为什么它是入口、完成后直接解锁什么”不是普通相关性搜索。最终只读契约为 `public_work_query_closure.v2`：中央在同一个授权 Work View 上覆盖完整 Catalog，返回工作包总量、正式状态分布、`dependency_root_count / dependency_root_ids`、唯一入口、直接后继、假设入口完成后各后继仍剩的阻塞、`coverage_complete / answer_ready / proof_digest`。旧 `actionable_root_count / actionable_root_ids` 不再存在，也不兼容读取。

使用端通过 checkpoint v5 的必填 `consumption_request.result_extent` 声明最终结果范围：`bounded` 用于唯一入口、根数量、直接后继图结论、聚合结论和代表性摘要；`exhaustive` 仅用于最终答案必须逐项完整枚举当前授权匹配对象。Priority Entry 固定为 `bounded`，虽然中央为证明它需要覆盖完整授权 Catalog。当前 Demo 的 exhaustive 只接受无 typed Work Focus 的冻结查询快照；`exhaustive + work_focus_selectors` 必须在中央查询前 fail closed，Feature 子树使用聚合 Summary，聚焦 Work Package 的 Completion Gate 固定使用 bounded typed focus。Route 4 不扫描“全部、完整目录”等关键词，也不从 `goal / output_target / context_needs / planned_actions / uncertainties` 猜测范围；缺失或非法枚举直接 fail closed。

checkpoint v5 还要求每次声明一个且仅一个 `output_use`，全局闭合集合为 `plan / implementation / debug / testing / review / explanation / generation / collaboration / question_ordering / decision_support / verification`。它表达当前交付物的政策用途；`capabilities` 表达共享上下文如何参与交付，`task_phase` 表达任务进行到哪里，三者不得互相推导或替代。持续 Professional Lens 的 `allowed_uses` 只能取前十项，不能包含 `verification`；活动 Lens 是否覆盖后续交付，在用途维度只判断当前 `output_use ∈ allowed_uses`，不再以 capability、task phase 或 `output_target` 文字近似匹配。正式 Route 4 完成验证使用 `output_use=verification`，因此任何 Professional Lens 都不能充当 Verification 或完成证据。

`output_use` 是逐轮消费授权键，不进入任务 Intent fingerprint、Binding declaration applicability 或 source applicability；同一工作事实从解释切换到计划、Review 或验证，不应仅因用途变化创建新语义任务或使证据失效。`output_target` 可以保留在 Binding applicability 与审计中，但 Route 4 Completion Gate 不比较 Agent 自由文案 `goal / output_target` 的精确 intent hash；任务连续性由 task generation / revision CAS、实体 scope、typed Work Focus、Lease / Binding 和 Verification proof 保证。`output_use` 仍进入完整 Checkpoint / request-id 幂等 payload，并由 `assist_context_ledger_entry.v2.output_use` 和 `assist_usage_receipt.v3.output_uses[]` 审计实际交付。跨 Route Result 唯一为 `assist_checkpoint_result.v5`：`active_modes` 只交付当前 `output_use` 可实际应用的 active Mode，显式 activate / pause / close 状态变化单独进入 `mode_updates`；paused / dirty 或用途不匹配的 Lens 不能被 Route 4 答案误当作当前可用上下文。

依赖根固定定义为：未完成、非终态，且没有未完成 Catalog 前置依赖的 Work Package。`formal_status=blocked`、reported blocker、权限、Verification 或其它推进 gate 只说明该根当前应如何处理，不能取消它在依赖图中的根资格；仍有未完成前置依赖的对象也不能因为 formal status 活跃而成为根。

零根和多根都是覆盖完整后的成功负结论：Closure 明确返回根数量和证明边界，不选择任何与根证明无关的 active item，也不触发 Exact Read。负结论的 Selector 与 Binding 必须同时绑定 project、principal fingerprint、ACL version、lifecycle epoch、Catalog revision、source generation、query-view generation、focus digest、visible-object digest 和 proof digest；任一 fence 变化都使旧负结论 stale。只有覆盖完整且恰有一个依赖根时，响应才携带该根的一个 compact item 和绑定同一快照的完整 Exact Selector；使用端随后至多执行一次 Exact Read，把实现状态、完成声明来源、Verification、依赖、真实 blocker、Catalog 计划阶段、observed 执行阶段、最新进展和下一动作编译成 Work Facts。`answer_ready` 只证明该 Priority Entry 查询得到了唯一根，不证明任何工作已经实现、通过验证或正式完成。

每个直接后继必须分别返回 business lifecycle、`has_reported_blocker`、`dependency_gate_cleared_after_entry`、`becomes_actionable_after_entry` 和 `actionability_after_entry`。当前入口完成会移除对应依赖边；只有模拟后没有其它未完成依赖时，整个 dependency gate 才算 cleared。即使依赖门已经清除，terminal lifecycle、paused、done、reported blocker 或其它自身正式 gate 仍会使后继不可行动；reported blocker 必须来自同一 query-view generation 的权威 projection，不能由消费端猜测。Route 4 只提供这些 typed Work Facts，只有 `becomes_actionable_after_entry=true` 时 Agent 才能将其整理为“入口完成后可立即推进”。

#### 3.10.2 Catalog 原子命令

除客户端原样携带的当前 `workspace_selector` 外，`apply_public_project_work_catalog_tool` 的请求只包含一个 `expected_catalog_revision`、`dry_run`、`confirmed_by_user` 和若干各自定型的业务数组，例如：

```text
feature_creates[] / feature_updates[]
work_package_creates[] / work_package_updates[]
proposal_acceptances[] / proposal_rejections[]
```

各业务 item 至少覆盖这些产品字段；create 与 update 各有独立 schema，不能把所有字段塞进一个万能 patch：

```text
Feature create
  - client_ref / title / goal_and_boundary / optional workstream
  - primary_owner / participants / coordinators
  - dependency_feature_refs[] / business_lifecycle / current_stage
  - verification_profile_id 或显式 feature_verification_requirements

Work Package create
  - client_ref / parent_feature_ref / title / goal_and_boundary
  - primary_owner / contributors / reviewers / testers / acceptance_owners
  - dependency_work_package_refs[] / required / business_lifecycle / current_stage
  - stage_profile_id / verification_profile_id 或显式 required_checks

Feature / Work Package update
  - 查询返回的 submission_target_selector
  - 明确列出的可变业务字段；字段省略表示不变，清空使用该字段定义的显式空值

Proposal decision
  - proposal_id / decision / optional user-facing reason
```

不同数组使用不同 item schema，不使用一个 `observation_kind + oneOf`。创建项使用仅在本命令内有效的 `client_ref` 表达父子和依赖关系；服务端按 authenticated command identity + `client_ref` 确定性生成正式 ASCII safe ID，并在 receipt 返回 `client_ref -> feature_id / work_package_id / selector` 映射，相同 payload 重试不得得到另一组 ID。`dry_run` 不预留数据库对象，但同一冻结输入的预览和 commit 必须得到同一 proposed ID。更新项只复用查询返回的 exact submission target selector。AI 提交标题、目标边界、人员、依赖、lifecycle、stage profile 和 verification requirements 等业务内容，不提交这些工程字段：

```text
project_id / governed_scope_ref / ACL version / lifecycle epoch
authenticated actor / endpoint / team / claimed role
command id / observation id / source id / occurred_at
payload hash / source hash / authority fence / receipt identity
内部 patch envelope 或逐对象 Catalog CAS
```

Application Command Handler 必须按以下顺序处理：

```text
从本机 workspace selector 与认证 transport 唯一解析 workspace -> public project -> principal
  -> 读取 current scope / ACL / Catalog / role / profile
  -> 规范化业务数组并生成稳定对象 ID、command identity、hash 与认证 source
  -> 在内存构造完整 resultant Catalog
  -> 一次校验全部父子关系、依赖闭环、角色、lifecycle、stage 与 Verification Policy
  -> 在同一 authority lock 和 Control Store transaction 内比较一个 expected_catalog_revision
  -> 全部成功才写一个 immutable Catalog revision 和一个 terminal receipt
```

任一对象失败、缺少阻塞事实、权限变化或 CAS 冲突时，整批业务零写入；不能留下“Feature 已建、部分 Work Package 未建”的 Catalog。这里的零写入指 Catalog、Proposal 决策、人员、Attention 与 projection source generation 全部不变，只允许保存不参与业务读取的幂等 terminal receipt / audit。`dry_run=true` 只返回规范化预览与缺失事实，不要求用户确认也不保留业务状态。用户已经在自然语言中确认整批方案时，AI可直接以 `confirmed_by_user=true` 提交一次，不要求先 dry-run 或再次确认。7 个 Feature + 22 个 Work Package 仍然只产生一次业务命令、一次 CAS 和一个 Catalog revision，不允许退化成 29 次顺序写入。

数组数量、单项文本和规范化 payload 都执行 context 已公开的硬上限；超过上限在任何 ID 生成、持久化或业务副作用前返回 `request_too_large`。服务端不能静默截断或自动拆成多个 revision。当前 Demo 的上限必须覆盖真实验收样例；如果未来需要更大事务，应直接提升同一最终命令的受测上限和存储能力，而不是增加“临时草稿 Catalog”产品。

#### 3.10.3 Contribution、Verification 与 Participation

成员进展与正式验证必须使用两个独立工具。客户端可见字段保持业务化且显式：

```text
submit contribution
  - workspace_selector
  - submission_target_selector
  - understanding_delta / approach_delta / execution_plan_delta / progress_delta
  - blockers[] / next_actions[] / observed_stage / completion_claim
  - verification_claims[] / opaque_evidence_refs[]

submit verification
  - workspace_selector
  - action: attest | withdraw
  - submission_target_selector / expected_verification_revision
  - attestation_selector                    # withdraw 时原样复用
  - delivery_subject_selector / check_results[] / opaque_evidence_refs[]   # attest 时使用
```

字段即使因 action / role 暂不适用，也保持明确类型，不用 schema combinator 隐藏；服务端 validator 严格拒绝不应出现或缺失的字段。Contribution 服务端注入 authenticated source 并生成内部 Observation；Verification 服务端校验 verifier roster 与 PolicyGate。聊天、任务文档和普通 Contribution 永远不能代填正式 Attestation。

Participation 请求只包含 `workspace_selector / target_mode / allowed_attention_modes / dry_run / confirmed_by_user / participation_preview_selector` 这些明确字段；preview selector 只在正式确认调用时原样回传。`dry_run=true` 响应必须用用户可理解的语言精确说明：

```text
将读取：本机已授权 Agent 窗口的新安全增量；contribute 模式下已绑定开发文档的新 revision。
将提交：maintainer 的 pending Catalog Proposal，或本人 hot Work Package 的有界 Contribution / verification claim。
不会提交：原始聊天、完整文档、思维链、命令、diff、完整测试日志或本机绝对路径。
不会执行：创建角色、扩大 ACL、自动正式 Attestation、自动 done，或替其他成员开启授权。
当前缺口：哪些 LocalPolicies / project scope / role gate 使授权即使开启也暂不生效。
```

`verify` attention 只允许后台形成普通验证 claim / evidence Contribution，不产生正式 Attestation。`dry_run=true` 还返回一个不透明的 `participation_preview_selector`，冻结当前 project / scope / LocalPolicies gate / grant revision 与目标设置；真实修改要求用户对该预览做一次明确确认，并由客户端把 selector 原样连同 `confirmed_by_user=true` 回传。任一冻结事实已变化时返回 conflict 并要求重新预览，服务端不会用“刚刚读到的新状态”静默覆盖用户确认。未来设置页直接展示并提交同一 preview / command，不另写一套权限规则。

#### 3.10.4 Schema 可消费性与统一 receipt

客户端可见的六个工具 schema 必须是闭合、平坦且可移植的 JSON Schema：顶层固定 `type=object + properties + required + additionalProperties=false`；命令分支通过独立工具或独立数组表达，不依赖 `oneOf / allOf / anyOf / if-then` 让 MCP bridge 猜类型。必要的跨字段约束由服务端 validator 重复执行并返回稳定业务错误。Catalog item 可以是有界嵌套 object / array，但每层必须有明确 properties，不能在 Codex、Claude Code 或目标 MCP Inspector 中显示为 `args: unknown`、`observation: unknown` 或 `progress_participation: unknown`。

所有写工具返回同一种 application receipt 外壳：

```text
status: committed | no_op | needs_clarification | conflict | rejected
command_id / payload_digest（服务端生成，仅供幂等重试和诊断）
project display identity
base_revision / committed_revision
normalized_business_result
created_or_updated_object_mappings[]
pending_clarifications[] / field_errors[]
projection_status: ready | pending
allowed_next_actions[]
```

相同 principal、project、base revision 和规范化业务 payload 的重试必须返回同一 receipt；响应丢失后不能重新执行一半。`needs_clarification / conflict / rejected` 均保证业务零写入。错误必须指出用户或 AI 能修正的业务事实，不返回要求读取源码才能理解的 validator 名或 Python 类型。

#### 3.10.5 黑盒 Agent 与未来 UI 的共同边界

正式人工验收中的 Agent 只能依赖 MCP 工具声明、工具响应、用户消息和用户主动提供的文档；不得读取本项目源码、contracts、测试代码、数据库或本机临时脚本来反推请求。只要完成正常用户流程仍需要读取本地实现，MCP 产品面即判定失败，不能把“最终写入成功”算作通过。

Route 4 与使用端的职责必须分开：Route 4 对事实的正确性、聚合层级、唯一目标解析、覆盖范围和可裁剪查询负责；它返回稳定的结构化事实，不锁死一段面向某类用户的固定文案。Agent 或未来 UI 对受众、措辞、卡片、进度条和信息展开方式负责，也不得把 Route 4 的内部对象、selector、revision 或状态参数未经整理直接当成面向人的最终答案。后者属于使用端产品化，不在 Route 4 中建立第二套事实判断。

未来 UI 可以通过 HTTP facade 或 MCP adapter 调用同一 Application Command Handler，但不能有第二套 Catalog writer、另一套表单专用 schema 或客户端自行补齐 authority envelope：

```text
AI / UI
  -> 同一组业务 Query / Command DTO
  -> 同一 Application Command Handler 补齐 authority / envelope
  -> 同一 PolicyGate、validator、原子事务与 receipt/change feed
```

MCP Tool Description 统一提示各 Agent：在 public project 中讨论计划、分工、范围、暂停、恢复、取消、测试或完成时，先读取项目工作上下文，再调用与业务动作对应的工具。即使当前 AI 没有调用工具，后台分支也只会在当前用户的 active `background_contribution` Participation、对应角色和本机权限门全部满足时处理窗口增量；maintainer 侧不依赖 Work Package Attention、但仍只形成 Proposal，成员侧还必须命中获权 Attention。

### 3.11 渐进完整，不要求负责人离线整理

系统只在缺失事实会阻止当前正确动作时提问，不要求负责人一次补齐完整任务：

| 阶段 | 最低需要的信息 | 暂时不要求 |
|---|---|---|
| 建立 Feature candidate | 公共项目归属、大致目标、可靠来源；如果当前 context 明确返回可用默认 policy profile，可以引用该 profile，否则 Policy 缺失时必须标记 ambiguous 并指出该 missing fact | 完整排期、全部成员 |
| 原子进入 active Catalog | 可区分的 Feature 边界、负责人或至少一个 Work Package、Feature 的闭合 Verification Policy；Work Package 需有责任角色，Policy 可暂缺但必须显式标记且永远不能 done。标准 stage / policy 可来自本次 context 返回且已在确认摘要中说明的项目默认 | 所有 Execution Plan 细节、工程 envelope 字段 |
| 下发成员 Attention Set | 成员身份和责任边界 | 成员具体技术方案 |
| 进入 `ready_for_verification` | 实现完成声明；Work Package Policy 可以缺失，但此时只能停在该状态并显示 `verification_policy_missing` | 项目负责人重复描述开发细节 |
| 进入 `done` | 授权测试 / 验收结果 | 额外人工状态确认 |

澄清规则：

```text
一次相关交互最多追问一个当前最关键问题。
能从官方计划、已有 Catalog、成员 Note 或验证来源得到的信息不问用户。
非阻塞字段留在 pending，等待后续自然交互补齐。
多个相似 Feature、责任边界不明、重新分配语义不清时才询问。
不得把字段列表、表单或离线整理任务交给负责人。
```

`PendingClarification` 以 `project_id + target object + missing fact` 去重，可由该 maintainer 在任意 Agent 的下一次相关 MCP 上下文读取并自然询问；过期、已由其它来源补齐或对象离开 active lifecycle 后自动关闭。

### 3.12 明确表达与变更权限

负责人本轮自然语言已经明确表达并确认的内容，可以由当前 Agent 在同一轮通过 `apply_public_project_work_catalog_tool` 作为一个原子命令提交，不再要求对同一表达二次点击确认：

```text
新增 Feature 或 Work Package。
明确某成员负责某个责任范围。
调整优先级、计划阶段或依赖。
暂停、恢复、取消或声明被其它对象替代。
```

后台 Extractor 以及以下情况只保留 Proposal，并由当前或后续 Agent 在相关交互中自然澄清：

```text
存在多个同名或高度相似对象。
无法判断是在讨论假设还是实际安排。
只提到某成员，但没有可区分的责任边界。
重新分配、取消或替代的目标不明确。
普通成员提出超出自身 Work Package 的新范围。
```

负责人说“做完了”“应该结束了”只能形成 completion claim；没有满足 Verification Policy 时仍不能进入派生状态 `done`。Catalog lifecycle 从不包含 `completed`，`done` 只能由验证状态机派生。负责人通过官方来源或前台认证命令明确“不做了”可以进入 `cancelled`，明确“由新功能替代”可以进入 `superseded`，二者不伪装成完成。

### 3.13 跨 Agent 最终收敛

```text
任一 Agent 窗口产生安全增量
  -> 本机 Extractor 形成 WorkCatalogProposal / PendingClarification
  -> 权限允许时提交中央 pending proposal，不生成 catalog revision
  -> 后续任一 Agent 读取 pending；maintainer 在相关交互中澄清或通过 Catalog application command 采纳
  -> 服务端先校验完整 resultant Catalog；整批命令通过 PolicyGate + Catalog CAS 后一次生成新的 catalog revision
  -> 同设备其它 Agent 共享本机 runtime；其它设备和 Agent 拉取中央 revision
  -> 下一次 workspace open、MCP context 或 service reconcile 获得最新 Catalog
  -> 相同 proposal 按 source hash、proposal identity 和对象 ID 去重
```

Proposal 的 target-aware validity 只比较它真正依赖的对象：origin Work Package、目标对象及相关父 Feature。无关 Catalog 对象的 revision 增加不能使 Proposal 自动 superseded；同一 source 产生的多个不同 target Proposal 可以逐个选择。真正采纳时，AI先读取最新 context，并把选择的 Proposal 连同当前全局 `expected_catalog_revision` 交给原子 Catalog application command；因此 pending 的存活判断不会被无关修改误伤，最终写入仍只有一个线性 Catalog CAS。相关对象发生变化时才把对应 pending Proposal 标为 superseded。跨 Agent 共享治理后的 Catalog、Proposal、澄清事项和 Work Package Note，不共享原始聊天。某个 Agent 没有前台调用 MCP 不会丢失 Proposal，但权威 Catalog 不会因此后台静默改变；后续相关交互或官方来源负责安全收敛。

---

## 4. 任务关注与本地订阅

### 4.1 Local Attention Index 与 Set

每个成员从中央接收与自己相关的完整 Work Package 薄切片。中央 snapshot 对每项携带最小身份、别名、exact target selector 和最终 `hot / warm / cold`；本机 `attention_items` 只持久化当前可后台治理的 hot 项，warm / cold 不进入 LLM 或文档 reconcile，并由最小 tombstone / reactivation boundary 防止旧来源重放。

实现从一开始只使用最终的 `hot / warm / cold` 模型，不引入 `active_relevant`、布尔 active 标记或其它稍后删除的过渡状态。显式 Application Command 不依赖 Attention Set，只执行 exact selector、Catalog role、binding 和 PolicyGate 校验；后台治理只消费最终模型中的 hot Set。

每个切片项只允许两种后台 `attention_mode`：

```text
contribute   # 本人可能提供开发、协作、评审或协调的一手事实
verify       # 本人被完整 Verification Policy 指定为 tester 或 acceptance owner
```

来源包括：

```text
本人负责的 Work Package 或阶段。
本人作为 contributor 参与的 Work Package。
等待本人 review / test / acceptance 的 Work Package。
```

Attention snapshot 由工程只根据 Catalog 中的人员角色、父 Feature / Work Package lifecycle、正式派生 `overall_status` 和完整 Verification Policy 确定，LLM 不能扩大。相关集合最多 500 项：不超过上限时必须完整返回，不能用 top K 截断；超过上限时返回闭合 `attention_overflow` 负快照并暂停本地治理，不能用不稳定截断制造 tombstone。依赖、里程碑、聊天热度、静默时间、置顶或一次精确提及都不能自行增加后台观察权。人员移除或进入 warm / cold 后停止新的本地观察，并保留必要审计和中央历史。

### 4.2 观察范围与查询范围分离

本地成员后台观察范围只包含 `attention_state=hot`、`attention_mode=contribute | verify` 且当前用户对该项目存在 active ProgressParticipationGrant 的 Work Package。项目工作查询是独立的中央查询面，不是第三种 Attention mode，也不产生本地 Attention 行；warm / cold 条目不会参与成员 Work Package 内容 LLM、绑定文档 reconcile 或后台 Contribution。maintainer 的独立 Catalog governance 分支同样要求本人 current active `background_contribution`，但不要求 Work Package Attention；它只能在有界 Catalog 候选中识别既有对象并形成恢复 Proposal，不能绕过前台认证命令和 reactivation boundary。成员可以在使用端查询依赖任务、Feature 和项目授权摘要，但“能够查询”不等于本机可以读取或分析其他成员的聊天和文档，也不等于已经同意持续贡献自己的本机材料。

### 4.3 Work Package Binding Gate

聊天或文档进入治理前，必须从当前 Attention Set 中完成有界匹配：

```text
当前 hot 候选中的稳定 work_package_id / issue ID / bound document ref 精确命中；或
当前窗口已有已确认的 active work package binding；或
feature、分支、排期阶段、责任边界和人员关系提供组合证据，LLM 只能在工程给出的 top K 内选择。
```

只有 workspace 相同、主题相似、文件相邻或某人参与聊天都不足以建立 Work Package 绑定。对 warm / cold 对象的裸 ID 或别名提及也不能自行恢复对象；恢复必须先由新的权威 Catalog / formal progress snapshot 使其重新进入 hot，并建立 reactivation boundary。无法区分相邻责任任务时提交幂等 no-op，不更新公共状态，也不长期保留没有消费链的候选。

---

## 5. Work Package Note 与向上聚合

### 5.1 Work Package Note

每个 `project_id + feature_id + work_package_id` 只有一份中央正式 Note 及不可变 revision：

```text
resource_type: public_project_work_package_progress
canonical_resource_id: centrally allocated opaque id
natural_key: project_id + feature_id + work_package_id   # Progress Control Store 唯一约束，不从它计算 canonical id
exact selector metadata：catalog_revision / note_revision / note_content_hash / project grant
manifest：title / summary / primary_owner_user_id / business_lifecycle / current_stage_id
manifest：overall_status / freshness / review_state / conflict_fields / updated_at
正文 Identity and control：project / feature / work package / Catalog revision / owner / lifecycle / stage / status
正文 Goal and boundary
正文 Observed stage facts
正文 Dependency status：声明依赖与当前尚未正式 done 的阻塞依赖
正文 Current understanding / Technical approach summary / Execution plan
正文 Progress / Blockers / Next actions / Verification claims
正文 Verification summary / Evidence references / Contribution ledger
```

`goal_and_boundary / current_understanding / technical_approach_summary / execution_plan / progress / blockers / next_actions` 以自然语言为主，用来保留成员真实开发细节。工程只结构化对象身份、人员、关系、状态、阶段、完成门、revision、来源和权限。

Catalog `current_stage_id` 是 maintainer 编写的计划 / 编排元数据，Note 必须标成 `Catalog planned stage (maintainer-authored)`，不能写成含混的 `Current stage`。成员真实执行到哪里只来自当前 Contribution heads 的 `observed_stage`，单独列在 `Observed stage facts`；缺少 observed stage 时只能说“没有当前执行阶段事实”，不能从 Catalog planning 反推尚未实现。

Work Package 声明了 `dependency_work_package_ids` 时，Note 必须直接列出全部声明依赖以及当前 `status != done` 的 `blocking_dependency_ids`。依赖导致的 formal `blocked` 不能只显示一个无解释的 Overall status；依赖全部正式完成后也要明确写出当前没有依赖阻塞。依赖状态变化属于 Note 输入，即使目标 Work Package 仍然保持 blocked，也必须刷新阻塞集合，不能等该任务出现新聊天才更新。

Execution Plan 可以随着成员与 Agent 的交互持续变化，但它是 Note 的内部内容。新增一个开发步骤不会自动增加 Catalog 条目或公共资源数量。

### 5.2 通用状态

Work Package 的具体阶段来自排期、责任分工和开发文档；跨项目只保留以下通用状态：

```text
not_started
in_progress
blocked
ready_for_verification
verification_failed
done
```

规则：

```text
开发者说“完成 / 写完 / 已提交”最多进入 ready_for_verification。
开发任务文档勾选完成最多进入 ready_for_verification。
Agent 回合、内部 Task、文件修改、构建成功都不能直接进入 done。
当前 Demo 没有独立的“验证开始”权威输入，因此最终状态集不包含不可达的中间态；tester 待办统一由 ready_for_verification 表达。
只有满足 verification_policy 后才能进入 done。
测试失败进入 verification_failed，并保留失败范围和下一步，不把任务当作零进展。
阻塞解除后回到排期阶段对应的状态，不自动进入 done。
```

### 5.3 Work Package Contribution

每个相关成员可以对其有 `contribute / verify` 权限的 Work Package 产生带来源的 `Work Package Contribution`：

```text
project_id / feature_id / work_package_id / catalog_revision
contributor_user_id / contributor_role
observed_stage
understanding_delta / approach_delta / execution_plan_delta
progress_delta
blocker_delta
next_action_delta
completion_claim
verification_claim
evidence_refs
source_revision / occurred_at
```

Contribution 是中央合并 Work Package Note 的输入，不是各成员各自维护一套项目事实。中央始终按 work_package_id 合并，并保留贡献者、角色、时间和来源；主要责任人的实现细节是一手来源，但不能覆盖 tester 的验证结果，不同成员的陈述也不能相互静默覆盖。

Note 事实与交付事实使用两组独立的 source head：所有角色按完整 source identity 的最新 Contribution 都进入 canonical Note，并在正式发布后推进 Work Package 与父 Feature 的读取 selector；只有 `primary_owner / contributor / coordinator / maintainer` head 中的阶段、开发内容或 completion claim 才属于交付事实，能够改变开发状态并使旧 Attestation 失效。reviewer 可以提交只进入 Note 的 review 事实，但不能驱动交付状态；tester / acceptance owner 的普通 Contribution 必须是纯 `verification_claim`，连 `observed_stage` 也不能携带。Note 每次渲染使用 Note source heads 与 delivery source heads 的并集，并按 contribution id 去重，因此同一来源更晚的 Note-only head 不会遮蔽最近的交付 head。当前状态另使用连续 status channel：同一 actor / role 的 `conversation_window` 与 `authenticated_mcp` 分别跨 source ID 按 `source.occurred_at` 只保留最新阶段、blocker、next action 和 completion；旧窗口仍留在 Ledger 与 Note 审计，但不能成为当前状态或回退 selector。不同 actor、role、source kind 和绑定开发文档仍独立并存。

### 5.4 Feature Progress 与项目总览

Feature 不复制每个成员的完整 Note，只保存薄的派生状态：

```text
feature_id / catalog_revision / feature_progress_revision
input_note_revision_set_digest
business_lifecycle
goal_and_boundary
active_work_packages
status_by_work_package
current_stage_summary
key_blockers
feature_dependency_ids / work_package_dependency_edges
ready_for_verification_items
feature_verification_summary / feature_verification_revision
freshness / review_state / updated_at
```

Feature 状态由 Work Package 状态和 Feature Verification Policy 派生，不能用聊天活跃度或简单平均值计算。项目负责人默认读取 Feature 总览；需要细节时再展开相关 Work Package Note。项目总览继续按 Feature 派生，不重复保存另一套人工维护状态。

---

## 6. 完成门：测完才算完成

### 6.1 Verification Policy

每个要进入 `done` 的 Work Package 都必须具有完整完成门：

```text
verification_kind: automated_test | manual_test | integration_test | acceptance
required_checks[]
verification_owner_user_ids[] 或 verification_role
authorized_result_sources[]
pass_condition
delivery_subject_policy
```

开发 Work Package 必须有实际测试结果。非代码交付如果不存在自动化测试，也必须使用 Work Catalog 明确规定的验收方式，不能因为“没有测试”而自动完成。

验证结果必须绑定独立的 `delivery_subject_selector`，不能把 Work Package Note revision 当作被测交付 revision：

```text
subject_kind: commit | build | artifact | deployment | document | acceptance_subject
subject_id
subject_revision
subject_digest（来源支持时必填）
source_system
observed_at
```

Catalog 负责定义哪个 delivery subject、哪些 checks、哪些 result source 和哪些 tester / acceptance owner 构成完成门。当前 Demo 只接受这些授权人员通过认证 MCP 提交的闭合 Verification Attestation，并允许在 check result 中引用已登记的 opaque evidence ref。Work Package 只有底层开发事实已经精确处于 `ready_for_verification` 时才接受 `attest`；`not_started / in_progress / blocked` 不能凭一份通过或失败结果跳过开发完成门，`withdraw` 仍可随时撤回当前本人 Attestation。聊天里出现的 commit SHA、命令结果、“我测过了”或测试报告摘要只能进入普通 Contribution 的 verification claim / evidence，绝不自动生成 Attestation。

Attestation 的 freshness 还绑定当前 Catalog verifier roster：verification policy basis 同时冻结 explicit owner 列表和 verification role，结果记录真实 attestor。后续 Catalog 删除该 explicit owner，或 attestor 不再具有当时要求的 tester / acceptance owner 角色，Work Package 与 Feature 都必须重新打开；历史 Attestation 保留，但不能继续证明当前完成门。Work Package Note 与 compact 查询必须和 overall status 使用同一套当前性派生：新交付显示 `stale_after_new_contribution`，Policy 或交付边界变化显示 `stale_after_catalog_change`，attestor 离开当前 verifier roster 显示 `stale_after_verifier_change`，不能在任务已经重新打开后继续显示当前 `passed / failed`。

Work Package 缺少完成门时：

```text
Work Package 可以正常展示开发进展；
最高只能到 ready_for_verification；
Route 标记 verification_policy_missing；
不能生成 done。
```

Work Package Policy 不是 Catalog 建立的必填字段；但只要出现，就必须一次提交完整闭合形态，任何半截 Policy 都直接拒绝，不能靠默认值补齐。

如果验证工作本身需要多人协作、跨多个周期或有独立交付物，可以在同一 Feature 下建立 `verification Work Package`；但“测试工作被创建或执行”仍不等于被测 Work Package 已通过。

### 6.2 可接受的 Work Package 完成证据

| 证据 | 能否产生 done |
|---|---|
| 与 work_package_id 精确绑定、覆盖 required checks 的 CI / 测试报告通过 | 报告本身不提交状态；Catalog 指定的 tester / acceptance owner 可在正式 Attestation 中引用其 opaque evidence ref。 |
| 指定 tester 在授权测试记录中确认通过 | 可以，需满足 verification owner 和 pass condition。 |
| 任务要求的负责人验收记录 | 仅 `verification_kind=acceptance` 且人员、来源匹配时可以。 |
| 开发者聊天中说“我测过了” | 只形成 verification candidate，除非同时存在可验证的授权结果来源。 |
| 命令退出码为 0 | 单独不可以；必须证明命令对应 required checks 且结果可追溯。 |
| 测试文件被修改、测试被运行 | 只作为 evidence hint。 |
| 开发任务文档勾选完成 | 单独不可以。 |

### 6.3 Work Package 完成状态迁移

```text
实现完成声明
  -> ready_for_verification
  -> required checks 失败：verification_failed
  -> required checks 全部通过：done
```

后续发现验证结果被撤回、覆盖不足或对应 delivery subject 已过期时，工程按 verification revision 重新打开到 `ready_for_verification / verification_failed`，记录原因，不能静默保留 done。

### 6.4 Feature 完成门

Feature Verification Policy 只允许以下两种完整闭合形态：

```text
derived_from_required_work_packages   # required Work Package 的验证已经完整覆盖 Feature 验收
additional_required_checks            # 除 Work Package 外还需要集成 / E2E / 人工验收
```

Feature 只有同时满足以下条件才能 `done`：

```text
Catalog 标记为 required 的 Work Package 全部 done。
没有未解决的阻断性交接或依赖。
`additional_required_checks` 模式要求的集成测试 / 端到端测试 / 验收全部通过。
验证结果绑定当前 Feature 和当前 delivery subject selector。
```

某个成员 Work Package 完成，只表示该责任边界完成，不代表整个 Feature 完成。Feature Catalog upsert 必须给出上述一种完整 Policy；缺失 Policy 的后台 Proposal 只能是 `ambiguous + missing_fact`，不能被采纳。`required=false` 的可选 Work Package 可以展示 blocked / failed 风险，但不能阻止 Feature done，也不能覆盖 required Work Package、Feature dependency 和额外 Feature verification 的正式聚合语义。选择 `derived_from_required_work_packages` 时，required Work Package 全部 done 且没有阻断依赖即可派生 Feature done，不强迫 Feature 再造一套重复测试。

---

## 7. 来源与材料

### 7.1 SourceRef

| SourceRef | 内容 | 边界 |
|---|---|---|
| `public_work_catalog_ref` | 公共项目 Feature、Work Package、排期、人员、依赖和验证策略 revision | 中央权威 compact 数据；本地不能改写。 |
| `maintainer_conversation_ref` | public project maintainer 的本机窗口 opaque ref、cursor range、actor role evidence | 只在本人 current active `background_contribution` 下读取窗口级安全投影和未处理增量，用于 Catalog Proposal；不要求先绑定现有 Work Package。 |
| `work_package_bound_conversation_ref` | 当前用户本机窗口 opaque ref、cursor range、work package binding evidence | 只读取有界窗口投影和未处理增量。 |
| `bound_development_document_ref` | Catalog 明确绑定到 Work Package / participant 的开发任务文档 | 只读取新 revision 的相关片段，不监听任意文档。 |
| `verification_result_ref` | 认证 tester / acceptance owner 的闭合 Attestation 及其 opaque evidence ref | 不自动读取报告正文、命令输出或本机 locator。 |
| `registered_design_decision_ref` | 已治理设计决策摘要 | 只作为 Feature / Work Package 范围、方案变化或阻塞依据。 |
| `registered_delivery_artifact_ref` | 与 work_package_id / feature_id 稳定绑定的交付物摘要 | 只能证明交付线索，不能替代验证。 |

### 7.2 Material

```text
WorkCatalogMaterial
  - 当前用户 Attention Set
  - feature / work package top K、责任边界、人员、依赖、完成门和 catalog revision

MaintainerCatalogMaterial
  - current active background participation、maintainer role evidence、窗口级安全增量和 base catalog revision
  - 相关 top K Workstream / Feature / Work Package；允许 new object candidate

WorkCatalogProposalMaterial
  - change kind、target object、proposed patch、explicitness
  - source ref、missing critical facts、risk flags

PendingClarificationMaterial
  - target object、missing fact、suggested question、status / expiry

ConversationProgressMaterial
  - 窗口级安全投影或未处理 delta
  - work package binding evidence
  - occurred_at / cursor range / coverage

BoundDevelopmentDocumentMaterial
  - 绑定 feature_id、work_package_id、participant 和 document revision
  - technical approach / execution plan / progress / test plan 的相关变化

VerificationMaterial
  - 只来自显式 verification command 的 required check、result 和 delivery subject selector
  - authenticated tester / acceptance owner、authorized source、occurred_at、coverage

ExistingWorkPackageNoteMaterial
  - 当前 note revision、Feature compact state
  - 本次相关的有界 contribution、execution plan 和 evidence
```

原始聊天、完整文档、完整命令输出、diff 和测试日志不进入 ContextEvent，也不上传中央服。处理完成后只保留授权摘要、opaque ref、hash、revision 和 coverage。

---

## 8. 已实现事件订阅

显式 MCP/Application Command 控制链不依赖 ContextEvent。下表是最终完整订阅矩阵，不表达实现阶段；P0 / P1 / P2 只在第 18 节定义。后台治理不新增 Route 专用事件，只复用现有通用事实订阅：

| 已登记事件 | 最终 Route 行为 |
|---|---|
| `workspace_enabled` | 仅当 workspace 可确定匹配 public project 时固定 30 天 adoption boundary、当前 high watermark 和治理前提。private project 直接 no-op。 |
| `workspace_opened` | 刷新 public project binding、当前 principal 项目角色、Work Catalog revision、Participation Grant、PendingClarification 和最终 Attention Set；恢复未处理增量。 |
| `agent_document_candidate_changed` | 仅当相对路径命中 Work Catalog 中绑定的开发任务文档时登记新 revision；其它文档 no-op。当前默认 surface 只覆盖受支持的 Agent 修改 `.md / .mdc`，其它已绑定来源由低频 reconcile 按 revision 发现，不扩成文件系统监听。 |
| `agent_window_long_silence_observed` | producer 固定 `window_id_hash + activity_generation + inbox_high_watermark`、exact inbox ref 和 silence period；事件线程只登记安全 durable envelope，后台在项目与 Participation authority 闭合后只 reconcile 该窗口截至冻结游标的 slice，禁止扫描 sibling window。静默本身不计算 freshness、Attention 或 lifecycle。 |
| `service_reconcile` | 刷新 Work Catalog、Participation、项目角色、PendingClarification、Attention、验证、历史接管、tombstone 和失败任务；不扫描任意聊天或文件，不执行自动 archive。 |
| `explicit_refresh` | 提高已绑定 Proposal、Work Package 材料、Note 和 Feature 聚合优先级，不扩大对象范围。 |

Sidecar 的通用 Conversation Inbox 仍在 Route 分发前捕获获权的 session、owner input、assistant final、turn completion、compaction 和 session end 安全增量；其中 assistant final 仍按 `agent_progress_report` 投影，summary 仍为 context-only。Route 4 不再订阅这些高频事件，也不为每个回合创建无作用的 Route job；它只在窗口长时静默的 exact frozen boundary 或 workspace maintenance 时消费 Inbox。

明确不监听：

```text
agent_task_created / agent_task_completed
agent_subagent_started / agent_subagent_completed
agent_tool_use_observed / agent_shell_command_observed / agent_mcp_tool_observed
agent_file_read_observed / agent_file_edit_observed / workspace_file_change_hint
agent_teammate_idle_observed
```

这些事件不能证明公共项目 Work Package 发生进展。当前 Demo 的正式测试结果只能由认证 Verification Attestation 提交，并可引用已登记 opaque evidence；不能通过监听 shell、工具次数或文件变化推断。

---

## 9. 有界接管与稳态增量

### 9.1 首次接管

当前已注册 Route 同时具备以下 30 天 adoption、catch-up 和 incremental。30 天只限定哪些 Source 可以进入候选 inventory，不表示把 30 天聊天正文整包拼接、持久化为 preview 或发送给 LLM；本机 Resolver 可以为不可变 Source snapshot 和 cursor index 解析当前候选文件。三者共享同一套最终 SourceRef、cursor、processing unit、outbox、receipt 和 Contribution 契约；`history-preview` 只是同一处理模型中的有界 projection kind，不是历史专用模型、第二套产品或兼容路径。

```text
确认 public project identity
  -> 拉取项目角色、Work Catalog revision、PendingClarification 和 Attention Index / Set
  -> 原子固定 adoption boundary、每个候选 Source 的 bootstrap end 和本轮 live high watermark
  -> Resolver 先枚举其可信 root 下的 JSONL locator 并一次排序为 opaque candidate cursor；locator 枚举本身不声称已满足 30 天或 workspace 归属
  -> 同一 resolver / workspace / history_since_at 的 ordered candidate-path snapshot 使用大于一小时的 2 小时滑动 TTL、bounded LRU 和线程安全复用；后续页以 durable source_after 对缓存 cursor 做 bisect，每页最多取 200 个 locator，再只在本机 inspect / filter 该页的 workspace 归属和 30 天 lookback；缺失 locator 安全跳过，正文不形成 LLM 输入
  -> 每页保存 durable continuation cursor；进程内 continuation 不再枚举或排序 locator；进程重启后允许重新枚举 locator snapshot，但仍以 durable cursor bisect 跳过已过页面，不重新 inspect 已过 cursor 的 Source
  -> 相同 workspace / adoption boundary / page 的完整 inventory 结果另共享 15 分钟缓存；复用前校验 Source 身份和 revision，只刷新发生变化的 Source
  -> 对每个首次接管窗口只生成一个与窗口消息数量无关的分层安全 preview：
       Agent 原生 summary 最多 3 条
       窗口首部最多 3 条、尾部最多 4 条 context-only assistant / summary
       全窗口均匀采样 owner turn 最多 12 条，每条最多 220 字
       相同 owner 内容去重；tool、reasoning、定位器和未授权正文不进入 preview
       head、tail 和最多 12 个 cursor anchor 必须通过一次 resolver batch 从同一不可变 snapshot 提取；冷 cache 最多完整解析该 snapshot 一次，不能按 range 重复从文件头扫描
  -> 将当前成员 hot Attention 中的 Work Package id、title、aliases、父 Feature 和 goal boundary 作为闭合候选，与 preview 一起按“完整最终序列化 request body <= 64 KiB”动态装箱后调用 triage；不能只按窗口个数装箱
       triage 必须先判断窗口实际在做什么，再判断是否属于候选；同仓库、同基础设施或 no-op / revision / 权限 / 性能等通用词重叠不能形成任务绑定
       明确讨论另一个 Route、产品或候选外任务时必须 rejected；不能把“最相似候选”当成默认归属
  -> triage=rejected：原子写入 durable triage 结果并把该 Source cursor 推进到 bootstrap end；不建立 projection，不调用 Catalog / Work Package Extractor
  -> triage 有两个互不替代的闭合结果通道：任务进度通道的 relevant / uncertain 必须返回至少一个候选内 work_package_id 作为 source affinity；负责人 Catalog 通道只有在 `catalog_proposal_authorized=true` 且 owner 本人明确表达 Catalog 规划、范围、分工或生命周期变化时，才可返回 `catalog_proposal_candidate=true` 而不绑定现有 Work Package。Agent 报告、实现细节和普通成员不能取得 Catalog 通道
       rejected 必须同时为空 affinity 且 `catalog_proposal_candidate=false`；relevant / uncertain 至少闭合一个通道。只建立一个覆盖整个首次窗口的 history-preview projection，并把两个结果写入 coverage；后续 Work Extractor 只能看到固定 affinity，Catalog Extractor 也只在负责人 Catalog 候选为 true 时深化
       禁止把历史窗口改走普通 40-message / 24,000-char projection 并逐块回放全文
  -> preview 没有 authenticated、nonquoted owner evidence：不进入 Catalog / Work Package Extractor，写入 durable no-op / rejected 结果并把 Source cursor 直达 bootstrap end
  -> active background participation 下的 maintainer history-preview 只有 `catalog_proposal_candidate=true` 时进入 Catalog Proposal 分支；该分支不要求先绑定 Work Package，也不能把无 affinity 材料转成 Work Package Contribution
  -> 普通成员 history-preview 只在 triage 固定的 hot Work Package affinity 内按最多 24 个候选抽取；没有 affinity 时确定性 no-op
  -> 只枚举 hot Work Package 明确绑定的开发任务文档；正式验证不做后台枚举
  -> history-preview 成功形成 effect 或 durable no-op 后，原子把 Source cursor 直接推进到 bootstrap end
  -> 只有接管期间在 bootstrap end 之后增长的 catch-up range 才进入普通增量 projection
  -> 追平后关闭全历史 Source discovery，进入稳态增量；只刷新已绑定 Source 的 revision / high watermark，并由 live Hook 接入新内容
```

triage、Catalog Extractor 和 Work Package Extractor 的每个请求都必须显式设置 completion cap；每轮 Progress LLM 调用数有统一硬上限。达到上限后，未处理 triage preview、history-preview projection、candidate shard 和 catch-up range 都保留为 durable continuation，由 `runnable_backlog` 立即驱动后续 drain。未穷尽的 inventory page 独立保存 durable cursor 和 `next_due_at_epoch`：只有到期时才令 `runnable_backlog=true`，未来页由通用后台调度唤醒，不能在到期前空转，也不建立 Route 专用 timer。

首个可见价值不能被人为拆成三次 maintenance：本轮先完成已经存在的 Projection，再做 history triage；如果 triage 在本轮新建立 relevant Projection，且仍有 LLM 调用预算与 deadline，则同轮立即再处理最多一个新 Projection，随后沿用同一轮既有 outbox drain 提交首条 Contribution。任何一步预算不足都保留原有 durable continuation，不为“快速路径”新增另一套模型、临时队列、fallback 或双写。

30 天窗口不因材料稀少自动扩大。Work Package 已开始超过 30 天时，当前权威状态优先来自 Catalog、绑定开发文档、已有中央 Note revision 和正式 Attestation；更早聊天不静默回放。在候选 Source 数不变时，首次接管的 LLM 输入、LLM 调用数和历史 projection 数不随单个窗口的消息数增长；总成本仍随 inventory 页数、候选 Source 数、triage 装箱批次及 relevant / uncertain 窗口数变化。本机 inventory / safe projection 对冷 Source snapshot 仍有与候选文件大小线性相关的解析成本，但同一 preview 只允许一次 batch 解析，不能把 14 个采样 range 放大成 14 次整文件解析。

### 9.2 稳态增量

稳态聊天治理采用 `window_incremental`，不是“任一窗口静默后扫描整个工作区”。`agent_window_long_silence_observed` 先以 Route job 持久化 producer 已认证的 exact window envelope；Route 4 取得当前 public project、Participation 与 Attention authority 后，才把原事件交给公共 Conversation Runtime 建立不可变 `window_governance_slice`。该次 inventory 只能读取事件中的 opaque inbox ref，并严格停在 `inbox_high_watermark`；同工作区其它窗口不 stat、不读取、不建立 Projection。`conversation_slice_available=false` 只形成显式 coverage no-op，也不能回退到 workspace inventory。

Route job 以 `owner + workspace + window + activity_generation + inbox_ref_id + inbox_high_watermark` 幂等；相同冻结边界的 producer 重试、重复静默或 Route 重放只能复用同一 job / governance slice / processing unit，cursor 没增长时不得再次调用 LLM 或产生 Contribution。窗口恢复后不撤销已提交 slice、LLM shard、processing effect、durable no-op 或 outbox；尚未提交的 Route job、history triage claim 和 Projection lease 只按该 `origin_window_id_hash` 立即归队。下一次可靠静默使用新的 generation、不同 inbox ref 或更高 cursor 形成下一段增量，同一窗口不会回读已提交 prefix。

Route 4 的窗口原子单位是 `window governance slice -> bounded Projection -> Work Package Contribution`。不同窗口即使命中同一个 Work Package，也不在本机互相覆盖或维护第二份 Note：本机只保证 source / generation / cursor / digest 幂等，中央 Contribution Ledger 按 `work_package_id` 合并，并以 actor、role、source kind 与 `source.occurred_at` 派生当前阶段、blocker、next action 和 completion channel。迟到但发生时间更旧的窗口只保留审计，不能回退当前状态；不同成员、角色和真实独立来源仍可并存并暴露冲突。绑定开发文档继续使用独立 document revision / hash 路径，不伪造成窗口 episode，也不因任何窗口活跃而暂停。

```text
聊天：只消费 exact window governance slice 中 bootstrap end / last_processed_cursor 之后的安全 catch-up 或 live 增量；普通 projection 每片最多 40 条消息 / 24,000 字符。已 triage 的 Source 继承其 Work Package affinity；没有 affinity 的实时来源只有在材料明确点名 candidate id、完整 title 或 alias 时才可进入抽取，不能回退成 top-K 最近似绑定。
绑定开发文档：只消费 last_processed_revision 之后的新 revision 或相关片段 hash。
正式验证：只由认证 `submit_public_project_work_verification_tool` 写入新的 Attestation revision，不经过后台来源抽取。
Work Catalog：只处理 catalog revision 中与当前用户 Attention Set 有关的增删改。
负责人 Catalog Proposal：只消费 current active `background_contribution` 下的 maintainer 窗口新 cursor；相同 source range / hash 不重复治理。
关注状态：只在 Catalog 人员角色、父子 lifecycle、正式 overall status 或中央 attention snapshot revision 改变时同步；没有 timer。
```

同一来源区间 / revision / hash 成功提交一次。失败不推进游标；首次窗口成功 effect / durable no-op 直接推进到 bootstrap end，普通增量只推进本次实际提交的精确区间。Work Package 移出 Attention Set 后停止新消费；新加入 Attention Set 的 Work Package 只按该对象的接管边界执行上述同一套 preview-first 有界接管。

---

## 10. 标准治理链

```text
Final Background ContextEvent
  -> PublicProjectWorkProgressRoute.accepts(event)
  -> PublicProjectGate：确认 public project
  -> WindowEpisodeGate
       长时静默：持久化 producer-attested exact window envelope；authority 闭合后只 reconcile 该窗口 frozen high-watermark
       当前活跃 reliable origin：只从 claim 集排除该 origin；其它静默 origin 与 detached work 继续
       窗口恢复：只释放该 origin 尚未提交的 claim；已提交 effect / no-op / outbox 永久保留
       workspace_enabled / workspace_opened / service_reconcile / explicit_refresh：只负责 workspace-coalesced 历史发现与维护，不替代窗口增量，也不由静默 job 隐式触发 sibling scan
  -> ConversationSourceGate
       首次窗口：paged inventory -> bounded layered preview -> byte-budgeted batched triage
         rejected：durable triage no-op + cursor 直达 bootstrap end
         relevant / uncertain：唯一 history-preview projection，只复用已建立的 bounded preview，不再次读取或分块回放历史全文
       catch-up / live：普通 bounded incremental projection
  -> GovernanceBranchGate
       catalog_governance：校验 active background participation 与 maintainer role，读取窗口增量和 base Catalog
         -> MaintainerCatalogChangeDetector
         -> MissingCriticalFactDetector
         -> WorkCatalogProposalRule
       work_progress_governance：取得当前用户 hot Work Package，并先应用 Source affinity 或明确对象锚点；没有安全绑定时直接 no-op
         -> SourceCollector：解析窗口、绑定开发文档和已有 Work Package Note / current status
         -> WorkPackageBindingDetector
         -> WorkPackageContentDeltaDetector
         -> TeamSyncValueDetector / ExecutionPlanPromotionDetector
         -> WorkPackageProgressRule
  -> 只消费中央最终 hot / warm / cold 和权威 reactivation，不自行推断迁移
  -> 闭合 LLM effect：catalog proposal / work package contribution / durable no-op
  -> 单事务写 processing unit、outbox 或 no-op receipt；文档 cursor 以“该 revision 仍未处理”的 exact CAS 在同一事务推进，并发 loser 整体回滚
       rejected 首次窗口在 triage 事务中直达 bootstrap end
       relevant / uncertain 首次窗口在 history-preview effect 或 durable no-op 事务中直达 bootstrap end
       catch-up / live 只在成功后推进本次普通增量的精确 cursor range
  -> 中央确定性合并器：Catalog Proposal 只进入 pending；授权 Contribution 按 work_package_id 渲染 Note，再按 feature_id 派生进度

Authenticated Progress Application Command
  -> Catalog | Contribution | Verification | Participation 专用 business DTO
  -> Application Command Handler 从 transport 补齐 principal / project / scope / source / hash
  -> PublicProjectGate + role PolicyGate + exact selector / revision 校验
  -> Catalog 整批先验证 resultant state，再原子创建一个 revision；Contribution / Attestation / Grant 分别进入自身状态机
  -> Progress Control Store durable status / unified terminal receipt
```

事件线程只登记安全引用、revision 和 durable Route job。窗口长时静默 job 保留完整的 producer-attested selector，但不保留原文；后台维护循环先复核 current authority 与该 origin 的静默 admission，再做 exact-window reconcile。Conversation inventory / triage / projection、绑定文档 reconcile、LLM 抽取、outbox 发送、中央确定性合并和投影都由已有后台维护循环 claim；一次维护 drain 达到 Progress LLM 调用硬上限时必须提交 durable continuation，并返回 `runnable_backlog=true` 触发连续 drain。Route 不创建自己的定时器、跨进程 wake 协议或 Hook 系统。

Application Command 是显式控制链，不为它伪造 ContextEvent。内部 Observation 只是服务间工程协议，不注册成面向 AI 的通用提交工具。当前最终方案不新增 `work_item_status_reported`；以后只有在任务系统、CI 或测试平台存在独立、可复核的事实生产器时，才按 07 的登记流程增加通用事件。

---

## 11. Detector、Rule、Ability 与 Effect

### 11.1 Detector

| Detector | 输出 | 边界 |
|---|---|---|
| `PublicProjectGateDetector` | `public_project_matched / rejected` | 工程根据 Project Registry 和 repo fingerprint 判断。 |
| `GovernanceBranchDetector` | `catalog_governance / work_progress_governance / no_op` | 后台工程先校验 current active Participation，再根据项目角色、Attention Set 和材料类型选择。 |
| `MaintainerCatalogChangeDetector` | Feature / Work Package 新增、范围、分工、计划、依赖和 lifecycle proposal | 只处理 current active `background_contribution` 下、工程确认的 maintainer 窗口；LLM 不直接写 Catalog。 |
| `MissingCriticalFactDetector` | `complete_enough / clarification_needed` | 只标记阻止当前正确动作的事实；非阻塞字段不追问。 |
| `WorkAttentionDetector` | `attention_set_ready / no_relevant_work_package` | 工程根据 Catalog 人员角色、父子 lifecycle、正式 overall status 和中央 attention snapshot 生成。 |
| `WorkPackageBindingDetector` | `work_package_matched / ambiguous / unrelated` | 精确 ref 工程匹配；LLM 只能选 top K work_package_id。 |
| `WorkPackageContentDeltaDetector` | 理解、方案、Execution Plan、阶段、进展、阻塞、下一步和完成声明 | LLM 理解自然语言，不评价个人表现。 |
| `TeamSyncValueDetector` | `note_only / feature_rollup / project_attention / execution_noise` | 任务细节可以更新 Note；只有影响协作、测试或决策的变化才上卷。 |
| `ExecutionPlanPromotionDetector` | `stay_in_note / new_work_package_candidate / scope_change_candidate` | 只能产生候选，不能直接扩张 Catalog。 |
| `LifecycleAttentionDetector` | lifecycle proposal、`hot / warm / cold`、retire / reactivate | lifecycle 只接受权威事实；attention state 只按冻结的角色 / lifecycle / overall-status 规则同步。 |
| `ContributionConflictDetector` | `consistent / conflict / out_of_order` | 工程比较 work package、role、time 和 revision；LLM解释语义差异。 |

### 11.2 RouteRule

| 条件 | Plan |
|---|---|
| 非公共项目 | no-op，不建立任何进度状态。 |
| maintainer 没有 Attention Set，但本人 active `background_contribution` 且窗口包含项目计划或分工 | 走 catalog_governance，允许建立 WorkCatalogProposal。 |
| 普通成员当前 hot Attention Set 为空 | no-op，不接管聊天或文档。 |
| 当前 Agent 收到负责人明确表达且整批对象、人员和变更目标足够清楚，并在同一轮调用 `apply_public_project_work_catalog_tool` | 生成一个原子 WorkCatalogApplicationCommand；完整 resultant Catalog 校验后可提交，不二次要求相同确认。 |
| 后台 Extractor 识别到负责人表达 | 只生成 WorkCatalogProposal；不得冒充前台认证命令。 |
| 负责人表达存在关键歧义 | 写去重 PendingClarification；本轮最多建议一个问题，不猜 Catalog 变更。 |
| 普通成员提出超出责任范围的新工作 | 只写 scope / new work package candidate，不直接改 Catalog。 |
| 材料无法绑定具体 Work Package | 形成带 receipt 的幂等 no-op，不进入中央，也不保存没有后续消费链的辅助状态。 |
| 材料只包含工具、文件或 Agent 行为 | execution-noise no-op。 |
| 材料改变任务理解、方案或执行计划，但不影响团队协作 | 更新 Work Package Note，不进入 Feature 最近变化。 |
| 材料包含进展、阻塞、依赖、交接或测试变化 | 生成带来源的 Work Package Contribution，并标记 Feature rollup。 |
| Execution Plan 项仍在当前责任边界内 | 留在 Note，不创建 Catalog 条目。 |
| Execution Plan 项跨人员、跨边界或需独立验证 | 写 new_work_package / scope_change candidate，等待负责人来源确认。 |
| 开发者声明完成但无正式 Attestation | Contribution 使开发状态最高进入 `ready_for_verification`，不能 done。 |
| 认证 tester / acceptance owner 提交 failed Attestation | 中央状态机更新为 `verification_failed` 并推进 verification revision。 |
| 认证 Attestation 覆盖当前 delivery subject 和全部 required checks | 中央工程状态机派生 done；本机 LLM 不生成 done candidate。 |
| 不同角色或来源冲突 | 保留全部贡献，标记 review_state=conflict，不静默覆盖。 |
| 同 source revision + 同 hash | 幂等 no-op。 |
| Work Catalog revision 改变 | 重算 Attention Set 和阶段映射，不把旧 Note 内容自动挂到新的 Work Package。 |
| 派生 `overall_status=done`，或 `cancelled / superseded / archived` 已由中央确认 | 退出 hot Set，停止来源治理，写最小 tombstone 并清理可重建本机状态。 |
| warm / cold 对象被权威 snapshot 重新置为 hot | 按当前 principal、ACL 和项目 grant 恢复 exact Note / Catalog revision，先建立 reactivation boundary，再登记来源；不回放旧聊天或 cold 期间的旧文档内容。 |

### 11.3 实际持久效果

| 触发结果 | 唯一落点 |
|---|---|
| 中央 background snapshot 到达 | 同步 `attention_items`；绑定文档只登记到 `document_sources`；退出热关注时写 `local_tombstones` 并按 boundary 清理可重建状态。 |
| 通用事件到达 | `route_jobs` 只保存闭合安全 payload 和 durable 执行状态，不保存聊天或文档正文。 |
| Conversation / 文档抽取成功 | 一个 `processing_units` 事务写入零到多个 `catalog_proposal / work_package_contribution` outbox；没有安全效果时写 `durable_no_op` receipt。 |
| outbox 提交 | `progress_outbox` 以 authority fence、lease、retry / suspended / awaiting receipt / terminal 状态收敛；关闭 upload、share 或 team broker 时不得发送。 |
| maintainer 显式 Catalog application command | 中央在完整 resultant Catalog 校验后，以一个 exact Catalog CAS 原子创建一个不可变 Catalog revision；后台 Catalog effect 只能形成 pending Proposal / Clarification。 |
| 成员 Contribution | 中央写 Contribution Ledger，按 source `occurred_at` 选择同一来源的当前事实，并排入 Work Package merge unit。 |
| tester / acceptance verification command | 中央写 Feature 或 Work Package Attestation；撤回沿用原 delivery subject，状态机按当前 delivery / input digest 重新计算。 |
| Work Package merge | 确定性渲染完整 Note，提交 Generated project collective revision，只推进项目 grant 的 `latest_shared`，随后在 Progress Control Store 固定 exact Note pointer。 |
| Feature / 查询投影 | `projection_jobs` 按单调 source generation 生成 `feature_progress_current` 与专用 `index.sqlite3`，lease 或 generation 失效时不能发布旧 pointer。 |

LLM 不能创建公共项目、冒充 maintainer、扩展 Attention Set、直接生成人员关系、改 feature_id / work_package_id、直接提升 Execution Plan、决定权限、伪造验证结果、根据静默关闭对象、直接写 done、推进游标或覆盖中央 revision。

---

## 12. 本机 LLM 契约

### 12.1 Maintainer Catalog Extractor

只看到：

```text
工程确认后的 public project 和 maintainer role
当前窗口的有限 user 增量，以及单独标为 agent_progress_report 的 assistant final
当前 Catalog revision 和语义相关 top K Workstream / Feature / Work Package
尚未解决的相关 PendingClarification
允许的 Catalog change kind 和字段白名单
```

建议输出：

```text
contains_project_work_change
change_kind
matched_existing_object_ids[]     # 只能来自 top K
new_object_candidate              # 只允许 maintainer 明确表达或官方来源
goal / boundary / schedule / dependency delta
participant_role_deltas[]
lifecycle_claim
explicitness
missing_critical_facts[]
suggested_single_question
reason / confidence / risk_flags
```

LLM 只能输出 Proposal。工程负责确认 actor role、输入 attribution、claim subject、解析成员身份、生成稳定 ID、校验 base Catalog revision，并把后台结果提交为 pending Proposal。只有另行通过 PolicyGate 的前台认证命令或授权官方 Resolver 才能提交 Catalog 变更；`agent_progress_report` 即使复述了明确安排，也不能产生 Catalog effect 或把 `explicitness` 提升为 explicit。

### 12.2 Work Package Content Extractor

只看到：

```text
当前窗口或绑定文档的有限增量，以及每段内容的 input origin / attribution / claim subject
conversation_window 中每段 owner_statement / agent_progress_report 的 opaque evidence ref；summary / 引用仍为 context_only
当前用户 Attention Set 内 top K Feature / Work Package compact definitions
已有 Work Package Note 的相关摘要
授权 verification summary
```

建议输出：

```text
matched_feature_id          # 只能来自 top K
matched_work_package_id     # 只能来自 top K
work_package_match_reason
observed_stage_id           # 只能来自 Work Package 计划阶段
understanding_delta
technical_approach_delta
execution_plan_delta
progress_delta
blockers
pending_decisions
next_actions
implementation_complete_claimed
verification_claim
evidence_relations
occurred_at
confidence / risk_flags
```

### 12.3 统一请求、输出与单轮调用预算

所有 Progress LLM 调用使用同一套硬预算，不允许某个 Extractor 或首次接管路径绕开：

```text
完整最终 serialized provider JSON request body：<= 65,536 UTF-8 bytes（64 KiB）
history triage completion：max_completion_tokens = min(4,000, 240 + 180 * 本批窗口数)
Catalog Extractor completion：max_completion_tokens = 8,000
Work Package Extractor completion：max_completion_tokens = 8,000
Catalog 工程候选：每个请求最多 40 个
Work Package 工程候选：每个请求最多 24 个
每次 maintenance drain 的 Progress LLM 调用：最多 4 次
单次 Progress provider 请求：最终硬超时 110 秒；启动至少保留 115 秒完整 runway
```

64 KiB 统计最终真正交给 provider 的完整 JSON 请求体，包含 model、system / user messages、规则、输出 schema、preview / material、候选和 completion cap；不能只统计正文或某个 payload 子树。必须在取得 provider slot、记账和发起网络请求之前完成 UTF-8 序列化与字节校验；65,537 bytes 起 fail closed，不能先发送再依赖 provider 截断。

history triage 按最终 request bytes 动态装箱，而不是只按窗口数量装箱。Catalog / Work Package 候选先由工程召回，再在上述候选上限和请求字节上限内确定性装箱。stable ID / exact phrase 强命中、父链闭包和歧义闭包不能为凑预算而静默丢弃；若必选闭包无法放入单个请求，则使用稳定 operation identity 确定性分批，无法安全分批时 fail closed。completion cap 必须显式出现在每次 provider 请求中，不能使用 provider 默认值。

同一个 processing unit 的所有 candidate shard 共同消耗每轮 4 次调用预算。预算耗尽不把剩余工作标成成功，也不在当前线程继续调用；未完成的 triage、projection 或 candidate shard 保持 durable continuation，并以 `runnable_backlog=true` 进入下一次连续 drain。inventory page 不消耗 LLM 预算，按自身 durable cursor 与 `next_due_at_epoch` 到期调度。

110 / 115 秒是 Route 4 的最终运行预算，不继承上层约 125 秒维护窗口的全部剩余时间。这样给快照、租约、持久化和 outbox 留出确定性余量，避免 Route 4 因 `timeout + 5` 恰好等于整个可用窗口而在少量前置开销后永远无法启动；超时仍保持 retryable / continuation，不降级为关键词抽取。

### 12.4 共同工程校验

工程必须拒绝：

```text
候选集外 feature_id / work_package_id。
根据聊天参与者推断任务负责人。
普通成员创建 Feature / Work Package 或改变他人分工。
maintainer 的模糊讨论被写成明确安排。
agent_progress_report 被写成 Catalog 变化、正式 verification claim / Attestation 或 done；或没有工程强制 Agent provenance / risk flag 就写入进度。
summary、引用、转述或其它 context_only 内容被独立写成成员进度、完成声明或验证事实。
根据文件数、工具数、消息数或耗时推断完成度。
没有 verification evidence 的 done。
根据静默推断 done / cancelled / resolved。
把普通 Execution Plan 步骤扩成公共 Work Package。
把其它成员、其它项目或 private project 内容挂入当前 Work Package。
```

LLM 不可用时不使用关键词把自然语言硬判成 Catalog 变更或正式进度。精确 Work Package ref、负责人通过 Catalog application command 提交的闭合业务变更和 tester / acceptance owner 的 verification command 可以由工程确定性处理，其余自然语言保持 pending。

---

## 13. 权限、隐私与自动提交

### 13.1 复用 LocalPolicies

| 权限 | 本 Route 的解释 |
|---|---|
| `route_enabled` | 关闭后完全不运行 Route。 |
| `hook_observation_enabled` | 控制通用 Agent Hook 是否继续向本机 Conversation Inbox 捕获新的安全增量；不控制 Sidecar 产生的窗口长时静默 envelope，也不能丢弃或跳过已经冻结的 window governance slice。 |
| `workspace_index_enabled` | 控制是否绑定 public project checkout、开发任务文档和 workspace 来源。 |
| `upload_enabled / share_enabled / team_broker_enabled` | 控制有界 Progress 内容能否离开本机并进入项目授权范围；三者不能单独表示用户同意持续从聊天自动贡献进度。 |
| `owner_read_through_enabled / snapshot_fallback_enabled` | 只用于现有授权读取降级，不允许中央读取本机原始聊天或完整任务文档。 |

本 Route 不复用 `distill_enabled`。持续后台观察使用独立的项目级 `ProgressParticipationGrant`，而不是新增全局 LocalPolicies 布尔字段：

```text
principal_user_id / project_id
participation_mode: disabled | explicit_only | background_contribution
allowed_attention_modes[]: contribute | verify
grant_revision / scope_acl_version / scope_lifecycle_epoch
```

Grant 的 principal 只来自认证 transport，成员只能修改自己的 Grant；持久化行不重复保存 actor 或授权时间戳。`set_public_project_work_participation_tool` 的产品请求不要求 AI提供 scope / ACL / lifecycle / grant revision；Application Command Handler 根据当前 workspace 和 principal 解析这些 authority 字段，并用 current grant revision 做闭合 CAS。`disabled` 是最终撤销状态。

默认是 `explicit_only`。用户可以查询授权项目摘要，也可以通过对应的认证业务工具显式提交一次 bounded command；只有 current active `background_contribution` 才允许 Conversation Runtime 持续处理该用户的本机来源。成员 Contribution 还必须命中该项目 Attention Set 和 `allowed_attention_modes`；maintainer 后台 Catalog Proposal 不依赖 Work Package Attention，`allowed_attention_modes` 也只表达 `contribute / verify`、不虚构 Catalog mode，但同样必须满足 `participation_mode=background_contribution / background_enabled=true / scope binding current`。项目负责人和团队管理员不能替其他成员开启该授权；maintainer 的前台 Catalog application command 是单次显式命令，不受后台 Participation 门影响。

Progress 不自动读取 Artifact Registry 或测试产物正文。正式 Attestation 可以携带已经登记的 opaque evidence ref，但证据内容仍由原事实源与其独立权限负责。

MCP 工具不给调用它的 Agent 额外项目角色。maintainer 身份、成员关系、reviewer / tester 角色和 project scope 必须由中央 Project Registry、Work Catalog 和 PolicyGate 校验；actor user id、角色、endpoint、team、project 与 scope 由 transport 和 workspace binding 解析，禁止在写请求 body 中覆盖。对象 selector 只作待校验意图，必须落在 principal 获权的 exact scope 内。

### 13.2 本机与中央边界

中央允许接收：

```text
project_id / feature_id / work_package_id / catalog revision
contributor id 和任务角色
WorkCatalogProposal 的 change kind、白名单 patch、explicitness 和安全来源摘要
PendingClarification 的 target、missing fact、状态和过期时间
治理后的 understanding / approach / execution plan / progress / blocker / next action delta
stage / status / verification summary
opaque evidence ref、hash、type、time 和 coverage
source revision、content hash 和 risk flags
```

中央禁止接收：

```text
raw prompt / response / reasoning
完整聊天、任务文档、命令、diff 或测试日志
本机绝对路径和内部 locator
在线时长、工具次数、消息数、文件数、个人速度或效率评价
Attention Set 之外 Work Package 的本机材料
private project 的任何工作进度
```

后台自动提交的共同前提是：项目治理状态为 public、当前 principal 可访问 exact project scope、LocalPolicies 允许上传和分享、当前用户存在 current active `background_contribution` ProgressParticipationGrant。成员 Contribution 还要求用户属于对应 Work Package 人员关系、对象绑定明确且所需 `contribute / verify` mode 获权；maintainer Catalog Proposal 要求当前 principal 仍是 maintainer，但不要求 Work Package Attention。Grant 撤销或 scope binding 失效后，新提取停止；每条 outbox 在发送前必须让冻结的 `authority_grant_revision` 与中央 snapshot 的 current grant revision 完全相等，因而 rev1 effect 不会在 disabled rev2 之后被 active rev3 重新放行。单纯 LocalPolicies 暂停且 grant revision 未变时，effect 保持 suspended 并可在策略恢复后按同一 authority 重新绑定。中央后台 submission 入口还要基于中央 grant 行与当前 project scope revision 独立重复校验，不能信任客户端已经做过门控。所有中央写入口从最后一次 scope / ACL / lifecycle 校验到 Progress Control Store 事务提交共同持有同一 authority lock，使撤销与写入只有一个确定顺序；显式 Application Command 只授权当前 bounded payload，不能被后台复用成持续授权，也不受后台 Grant 状态影响。

Catalog 变更必须通过 `manage_project_work_catalog`，成员进度通过 `contribute_project_work`，验证结果通过 `verify_project_work`，读取通过 `read_project_work`，参与授权通过 `manage_progress_participation`。一个笼统的 `progress_aggregate` 动作不足以表达这些权限；六个产品工具正好映射这些动作，不共享一个通用 observation 权限。当前 Agent 的前台认证命令可在同一轮承接 maintainer 明确表达；后台 Proposal、模糊推断、普通成员越界 command 和高风险对象冲突只保留 pending，不扩大 Catalog。

---

## 14. 中央 Work Package 与 Feature 治理

### 14.1 权威状态与派生状态分层

Progress 不能被实现成“再注册一种 Generated Markdown”或把所有状态散写到 Generic `indexes/search/by_*`。中央采用混合架构：

```text
Progress Control Store（结构化权威）
  - Work Catalog immutable revision + current CAS pointer
  - authenticated WorkCatalogCommand / WorkCatalogProposal
  - append-only Work Package Contribution Ledger
  - Verification Attestation / state machine
  - ProgressParticipationGrant / role / attention input

Generated Asset Core（正文权威）
  - canonical Work Package Note full immutable revisions
  - exact revision access / project shared head / terminal receipt

Derived Progress Views（可重建）
  - Feature Progress / maintainer overview / member dashboard / Attention slice
  - dedicated Progress query index and compact search docs
```

Contribution 是带来源的结构化治理输入，不是独立 Generated Asset，也不为每次聊天 delta 创建一份 Markdown resource。Work Package Note 才是 Generated Asset。Catalog、Contribution Ledger 和 Verification 状态必须有自己的单一 writer、revision / CAS、幂等、lease、terminal receipt 和审计；它们不通过 Generated Proposal envelope 冒充正文 revision。

### 14.2 合并规则

中央先处理带 base revision 的 WorkCatalogApplicationCommand / WorkCatalogProposal，再按 `project_id + feature_id + work_package_id` 汇聚 Contribution 并提交 Work Package Note revision，最后按 feature_id 派生 Feature Progress：

```text
maintainer foreground application command + PolicyGate + resultant-state / base revision 通过
  -> 整批创建一个新的不可变 Catalog revision
background proposal / ambiguous / inferred / object conflict
  -> pending proposal + 去重 PendingClarification
普通成员超范围 contribution / command
  -> scope / new work package candidate，不直接修改 Catalog
```

Catalog revision 成功后向各 Agent 提供最新对象、lifecycle、角色、依赖和 Attention 计算输入。旧 revision 不被覆盖；同 application command identity + 同 payload digest 幂等，同 base revision 的整批命令冲突时零写入并返回 current revision。

Work Package Note 合并规则：

```text
主要责任人贡献任务理解、技术方案、Execution Plan、实现阶段和阻塞。
协作者贡献自己负责部分的进展、依赖和交接。
reviewer 贡献评审结果。
tester / acceptance owner 的普通 Contribution 只能贡献验证 claim；正式验证状态来自独立 Attestation Ledger。
coordinator / maintainer 贡献范围调整和项目决策引用。
角色权限来自 Work Catalog，不由 LLM猜测。
```

同一 source identity 的新 source revision 可以取代自己的旧 revision，但历史保留。对当前状态字段还必须区分“连续状态通道”和“独立交付来源”：同一成员、同一角色的 `conversation_window` 与前台 `authenticated_mcp` 分别是连续状态通道，新的窗口或命令即使分配了新的 source id，也按 `source.occurred_at` 推进本通道的 `observed_stage / blocker_delta / next_action_delta / completion_claim` current head；较晚接收的旧窗口不能压回当前状态。旧 Contribution 及其任务理解、方案、计划和进度叙述仍保留在不可变 Ledger 和 Note 审计历史中。不同成员、不同角色、不同 source kind，以及不同绑定开发文档仍作为独立 current head 并存，不能被另一来源静默覆盖。主要责任人对实现细节最有解释权，但不能覆盖 reviewer / tester 的职责事实；`done` 只由 Verification Policy 决定，maintainer 的普通进度陈述也不能绕过完成门。

### 14.3 中央确定性合并与派生

LLM 只存在于各 endpoint 本机，用于在工程限定的 Catalog / Attention 候选内把安全聊天投影或绑定文档增量抽取成闭合 Proposal / Contribution；前台业务命令经 Application Command Handler 补齐内部 authority / Observation envelope 后，中央完全确定性处理：

```text
Catalog application command：校验 maintainer、唯一 project binding、base Catalog revision 和整批 business changes；先生成并验证完整 resultant Catalog，只有全部合法且业务状态实际变化才用一个 CAS 生成一个新 Catalog revision，任一项失败则零写入，语义 no-op 只返回终态 receipt。
Catalog proposal：按 proposal id / hash / target revision 幂等保存为 pending，并确定性推进 resolved / expired / superseded。
Contribution：按 project + feature + work package + contributor + role + source identity 保存 ledger；同一来源的当前事实按 source occurred_at 选择，不按中央接受顺序覆盖；超过固定小时钟偏差的未来时间直接拒绝，不能长期压住后续事实。
Work Package Note：按 Catalog 字段、当前角色贡献、observed stage、正式验证和 evidence ref 确定性渲染完整 Markdown。
Work Package status：开发事实、依赖、完整 Verification Policy 和当前 Attestation 共同派生；缺 policy 永远不能 done。
Feature Progress：只让 required Work Package、Feature dependency 和 Feature policy 进入完成门；optional Work Package 只展示。完成门 digest 与完整 view digest 分离，optional 状态、Note、阶段或展示字段变化会推进 Feature selector revision，但不会撤销已经成立的完成或 Attestation。
Attention / clarification / role view：由当前 Catalog、Participation、scope、角色和正式状态确定性生成。
```

中央不会归一或润色成员陈述，不把 Execution Plan 自动提升为 Catalog 对象，不读取 Artifact 或原始来源，不根据活跃度评价个人，也不在验证条件不足时生成 done。语义冲突作为多个带 attribution 的当前贡献与 `review_state=conflict` 展示，不让模型裁决谁更可信。当前确定性冲突至少包括多个不同 `observed_stage`，以及当前 delivery heads 同时存在 blocker 与 completion claim；冲突字段持久化到 Work Package pointer，并上卷到父 Feature 的 `review_state=conflict + conflict_work_package_ids`，但状态仍只由 delivery heads 和正式 Attestation 派生。

### 14.4 中央落盘

中央只使用以下最终产品落点：

```text
resources/generated/{canonical_resource_id}/manifest.json
resources/generated/{canonical_resource_id}/revisions/{revision}-{content_hash}.md
resources/generated/{canonical_resource_id}/revisions/{revision}.json
resources/generated/{canonical_resource_id}/revision-access/{revision}.json
resources/generated/{canonical_resource_id}/heads.json
transactions/public-project-work-progress/control.sqlite3
indexes/public-project-work-progress/state.json
indexes/public-project-work-progress/generations/{generation}/index.sqlite3
```

`control.sqlite3` 的业务表固定为 `project_state / catalog_revisions / catalog_proposals / pending_clarifications / contributions / verification_attestations / feature_verification_state / participation_grants / work_package_state / merge_units / terminal_receipts / projection_jobs / feature_progress_current`，另有 `control_meta`；表名和列集合均 exact 校验。Catalog current JSON、Catalog history、Proposal、Clarification、Contribution、Attestation、Feature current view 和 exact Note pointer 都只在这一个 WAL writer 中维护，不再写第二套 JSON 文件投影。

正式 `Work Package Note` 是中央持久化的 Generated project collective resource，每个 canonical revision 保存完整 Markdown 正文和 revision metadata；读取必须先按 principal、project scope、Catalog / Note revision 和 shared grant 解析 exact selector。没有 Note 的 Work Package 仍由 Catalog 与 `work_package_state` 进入 Progress 查询，并获得显式 Contribution 所需的 submission target selector。

Work Package Note 是 project-scope 多贡献者 canonical，不属于首个提交者的个人对象：它只按 exact project grant 推进 `latest_shared[grant_id]`，不写任何成员的 `latest_owner / latest_owner_confirmed`。成员本机 Contribution 的 author 身份保留在 Ledger 中，但不能因此取得其它成员原始来源或绕过项目 Note ACL。

Progress Control Store 与 Generated Asset Core 是两个 store，不能声称存在跨库事务。中央合并使用 `merge_unit_id + input_revision_set_digest` 幂等：先在 Progress Control Store 冻结 Catalog、Note heads 与 delivery heads 两套 exact identity、Verification revision、scope / ACL、Control base、Generated base、review/conflict snapshot 与 lease，再提交 Generated project collective revision。Control base 表示当前正式查询 pointer，Generated base 表示下一次 Generated CAS 的真实父 revision；正常时二者相同，但 Generated 已提交而 Control 尚未 finalize 时允许明确分离。

Generated primitive 在 commit 和 terminal receipt replay 前都会在 authority lock 内重新核对当前 scope 仍为同一 active project、ACL version、lifecycle epoch 和 principals material；Progress finalize 也必须在当前 authority lock 内重新核对同一冻结 binding，并持锁完成 Control transaction。若 Generated 提交成功后 scope 从 S1 变为 S2，旧 receipt 绝不直接推进 Control：中央在 S2 authority 下严格验证旧 receipt identity、S1 frozen binding 和 Generated current head，创建 Control base 仍为 B、Generated base 为 N 的 replacement；replacement 从 N 写 N+1/S2，最后 Control 从 B 原子推进 N+1。scope inactive 且 Generated commit 已开始时 merge 持久进入 suspended，不删除 orphan 信息；重新 active 后按同一证明链恢复。若 inactive 发生在 Generated commit 前，旧 merge 可以 supersede，但 authority 即使以完全相同的 binding 恢复，也必须按当前 Catalog 与未合并输入幂等重建 merge，不能等待下一次无关写入。任何 receipt、canonical identity、head 或 authority material 不闭合都 fail-closed。

projection worker 只消费已提交的 source generation，确定性重建 `feature_progress_current` 与专用查询 documents。发布前、写 `state.json` 前和提交 DB pointer 前都必须复核 lease 与 generation fencing；旧 worker 不能覆盖新 generation、回退 `query_view_generation` 或删除新目录。投影失败不回滚已提交 Note，查询继续返回上一正式 generation；响应层将本次返回项的 freshness 保守标为 `pending_merge`，同时保留旧 generation 的 immutable compact、selector 和读取材料，不从 current Control 行猜测受影响对象或拼接新材料。

Progress 使用独立产品查询平面，不写通用 Generic search，也不加入 `/resources/search` 的 Generated 分支。查询入口先校验 exact project scope / ACL / lifecycle，再让 `index.sqlite3` 在该 project_id 内提供 catalog / feature / work package、owner、role、status、lifecycle、freshness 和 dependency 的结构化过滤与有界 lexical postings；每个 document 在 generation 构建时已经冻结闭合 `public_project_work_selector.v1` 与读取材料，查询不得再从 current Control 行或 Generated current head 重新拼接。compact docs、selector material 和整个 generation 都可从权威状态重建。

---

## 15. 使用端

### 15.1 最小真实交互：从设计文档一次建立任务

Route 的真实产品交互应接近普通用户的自然表达，而不是要求用户执行工程链路：

```text
用户：把当前 workspace 建成公共项目。
  -> 当前 AI 调用上游 Project MCP；Progress Route 只消费已经成立的 public project binding。

用户：帮我看一下任务进度；这是任务设计 MD，请先拆出大体功能。
  -> AI读取用户主动提供的文档正文。
  -> 调用 get_public_project_work_context_tool，发现 catalog revision 0、当前用户是 maintainer、可用默认 stage / verification profiles。
  -> AI形成 Feature / Work Package 业务草案，只向用户展示可理解的功能、边界、依赖、人员空缺和验收口径。

AI：目前可拆为 7 个 Feature、22 个 Work Package；还缺负责人和测试 / 验收安排。由谁负责？
用户：gz1270 负责开发、测试和验收，我确认按刚才拆分正式建立。
  -> 当前回复已经同时补齐业务事实并确认整批方案。
  -> AI只调用一次 apply_public_project_work_catalog_tool；不生成 JSONL、不运行本地脚本、不读取源码、不逐条写 29 次。
  -> 服务端原子返回 committed revision 1、对象 ID / selector 映射和 projection status。

AI：已一次建立 7 个 Feature、22 个 Work Package，Catalog revision 为 1；如需后台检测，我可以先说明将读取和提交什么。
```

若文档内容不足、成员身份不存在、依赖成环、默认 policy 不可用或 CAS 已变化，命令返回 `needs_clarification / conflict` 且零写入；AI最多问一个当前阻塞问题，再基于最新 context 重试整批命令。不能为了“尽量成功”先写一部分，也不能退回本地 contracts 找字段。

后台检测是上述建任务流程之后的独立授权：AI先调用 `set_public_project_work_participation_tool(dry_run=true)` 取得准确预览并向用户说明；只有用户明确同意后才提交一次真实变更。创建 Catalog 不自动开启后台观察，开启后台观察也不创建任务角色或正式验证权。

### 15.2 用户真实问题

```text
AIMC2 开发下面现在同时推进哪些 Feature？
某个 Feature 分给了哪些成员，每个人具体负责什么？
成员 A 负责的 Work Package 当前理解、技术方案和执行计划是什么？
这个 Work Package 最近发生了什么变化，下一步是什么？
哪些 Work Package 已经开发完但还没有测试？
某个 Work Package 为什么还不能算完成，缺哪个测试或验收？
我负责的工作被哪些上游 Work Package 阻塞？
作为测试人员，我现在需要关注哪些待测 Work Package？
作为项目负责人，哪些 Feature 状态过期、冲突、测试失败或需要决策？
从上次同步以后，公共项目有哪些实质变化？
```

### 15.3 角色化视图

| 使用者 | 默认关注内容 |
|---|---|
| 开发者 | 本人 Work Package Note、Execution Plan、当前阶段、直接依赖、阻塞和待验证项。 |
| reviewer | 等待评审的 Work Package、方案 / 变更摘要和评审依据。 |
| tester | `ready_for_verification / verification_failed` Work Package 及 required checks。 |
| coordinator / maintainer | 活跃 Feature 总览、成员责任切片、过期、冲突、依赖和待决策事项。 |
| 普通项目成员 | 权限内的 Feature 和 Work Package 公开摘要，不读取其他成员原始来源。 |

### 15.4 查询链

```text
public project + current user role
  -> exact project scope / ACL version / lifecycle epoch 与 read_project_work 权限复核；Participation 只随结果返回，不作为查询许可
  -> 专用 Progress index 按 workstream_id / milestone_id / feature_id / work_package_id / owner_user_id / role / status / business_lifecycle / freshness / dependency_id 的闭合 filters 工程过滤
  -> stable_object_id 裸文本、带 kind ID、alias、title 和父 Workstream title / alias 做确定性 exact / lexical recall
  -> 在同一正式 generation 内对完整匹配集合先派生 query_summary，再按 exact 命中、当前用户角色关系、更新时间和稳定 object id 确定性排序，以签名 cursor 分页返回有界 compact 结果
  -> 中央直接返回结构化 Feature Progress / Work Package 摘要、交付状态维度和闭合 exact selector，不运行查询解释 LLM
  -> 调用 MCP 的当前 Agent 只基于返回结果组织面向人的答案；需要正文时原样回传 selector，读取候选对象内的授权 Note revision 或 Feature Progress
```

查询结果必须返回闭合 `public_project_work_selector.v1`，至少固定：

```text
project_id / governed_scope_ref / acl_version / lifecycle_epoch
catalog_revision
feature_id / work_package_id（按对象类型要求）
note canonical resource id / exact revision / content hash（读取 Note 时）
feature_progress_revision / input_note_revision_set_digest（读取 Feature 时）
object_read_digest（固定该对象正式读取材料，覆盖无 Note Work Package 的状态与验证材料）
query_view_generation
```

专用索引在每个正式 generation 中同时冻结 compact、闭合 selector 和该对象的读取材料；`object_read_digest` 对读取材料的 canonical JSON 求 SHA-256。Catalog 正文按 selector 指定的 Catalog revision 读取，Feature 正文直接来自该 generation 冻结的 Feature Progress，Work Package Note 正文仍按 canonical resource id、exact revision 和 content hash 读取；尚无 Note 的 Work Package 使用该 generation 冻结的 Catalog 薄条目、正式状态与验证材料。查询不得把旧 generation 的 compact 与当前 mutable Control 行拼成 selector。

对象读取材料只包含会改变该对象正式读取结果或当前用户对象关系的输入，不包含项目级命令 CAS 的重复副本：Feature 固定自身 Catalog 条目、父 Workstream、按 `work_package_id` 稳定排序的直属 Work Package、Feature Progress、对象角色关系和 Feature verification revision；Work Package 固定自身 Catalog 条目、父 Feature、父 Workstream、exact Note pins（有 Note 时）或正式状态与验证材料（无 Note 时）、对象角色关系和 Work Package verification revision。无关 Feature、无关 Work Package 以及 `submission_target_selector` 不进入该对象的 `object_read_digest`。

Catalog selector 的等价性继续包含项目级 `catalog_revision`；Feature / Work Package selector 判断旧对象是否仍等价时只忽略 `query_view_generation` 与项目级 `catalog_revision`，scope fence、对象 identity、Note / Feature pins 和 `object_read_digest` 必须全部一致。最新 query 的 selector 与 `submission_target_selector` 使用当前正式 Catalog CAS；旧 selector 仍等价而被 exact read 接受时，响应原样保留旧 selector 的 Catalog CAS，并由该 selector 确定性派生 submission target，禁止在读取过程中静默前进到当前 CAS。`verification_revision` 属于对象读取材料，随对应 selector 一起返回。

空 query 且没有显式 filters 时只返回默认可见对象：排除自身 `overall_status=done`、自身 terminal lifecycle，以及父 Feature / Workstream terminal lifecycle 关闭的 Work Package；父 Feature 已 done 但仍未完成的 optional Work Package 可以继续展示风险。任一非空 query 或显式 filter 可以召回中央保留的历史对象。`paused` 是 warm 而非历史，仍可进入默认查询。

工具的机器响应必须携带 `feature_id、work_package_id、catalog_revision、note / feature_progress revision、updated_at、freshness、verification_state` 并区分正式状态、实现声明、pending、conflict 和未读取证据。Work Package compact 还必须包含 `formal_status / implementation_status / implementation_reported_complete / completion_claim_provenance / catalog_stage_id / observed_stage_ids / blocked_reason_types`，以及有界的最新 progress、当前 blocker 和 next action；`declared_dependencies / blocking_dependencies` 必须在当前可见范围内同时给出稳定 ID 与人可辨认标题，不能只交付裸 ID。Feature compact 必须给出其直属 Work Package 的正式状态、实现完成声明和待验证聚合。Catalog `current_stage_id=planning` 是负责人维护的目录计划字段，不能覆盖成员窗口的 `observed_stage=implementation / verification`。`delivery_state`、`delivery_summary` 和 `query_summary` 必须由当前 Work View Token 与对象 Selector 或聚合 digest 完整约束；`allowed_next_actions` 只表示当前角色获准执行的动作集合，不代表推荐顺序，也不能被消费端取第一项冒充 Next Best Action。

AI 对状态的解释必须遵循下表，不能把不同维度压成一个“完成/未完成”：

| 返回事实 | 可以说什么 | 不能说什么 |
|---|---|---|
| `implementation_reported_complete=true`，`formal_status!=done`，`verification_state=missing` | 实现已由成员或 Agent 报告完成，尚待正式验证/验收；若来源是 Agent，明确为未验证声明。 | 代码尚未实现；功能已经正式交付。 |
| `formal_status=blocked` 且 `blocked_reason_types` 只有 `dependency` | 当前正式推进受依赖门阻塞。 | 当前对象没有实现进展。 |
| `formal_status=blocked` 且包含 `reported_blocker` | 当前来源仍报告一个真实运行或交付 blocker；同时独立展示已有实现进展与完成声明。 | 所有实现都未开始。 |
| `formal_status=done` | 当前验证、交付输入和依赖门均满足，可以称正式完成。 | 只依据旧 Attestation 或 Agent completion claim 称 done。 |

当前 AI必须保留这些字段用于后续调用，但普通用户回答默认先给“实现到了哪里、还缺什么、为什么没正式 done”，不倾倒 ID / revision / selector。Route 4 负责事实正确、分层和可裁剪，不生成固定人话文案；typed Work Facts 也不是 UI schema。使用端的 Interaction Guidance 告诉 Agent 哪些结论、影响和边界必须表达，Agent 再结合完整聊天、用户专业程度和 Host 能力选择自然语言、列表、选项、表格、图示或静默应用。只有对象歧义、用户要求追溯或人工验收诊断时才展示工程身份。后续 inspect / read 必须原样回传 selector；ACL / scope fence 变化立即 stale。对象的新输入尚未进入正式 query generation 时，上一正式 generation 的 selector 仍精确读取旧材料，不读取 current mutable pointer；新的正式材料发布后，pins 或 `object_read_digest` 不再相等的旧 selector 返回 stale。其它项目或无关对象推进 generation、但目标对象正式材料完全相同时，不使 selector 失效；任何读取都不能按裸 ID 静默前进到新版本。

### 15.5 后续使用端产品化

聊天式 AI、设置页、任务树、角色化总览和验收面板只是同一业务能力的不同呈现，不拥有独立写语义：

| 使用端动作 | 统一基座 |
|---|---|
| 首屏 / 项目总览 | `get_public_project_work_context` application query；UI按角色渲染 compact 与 allowed actions。 |
| 展开 Feature / Work Package | `read_public_project_work_item` exact query；UI原样保存和回传 selector。 |
| 批量建任务、调整分工或 lifecycle | `apply_public_project_work_catalog` application command；UI可先 dry-run，但 commit 仍是一次原子事务。 |
| 填写进度 / 阻塞 / 下一步 | `submit_public_project_work_contribution` application command。 |
| 测试 / 验收 | `submit_public_project_work_verification` application command。 |
| 后台检测设置 | `set_public_project_work_participation` preview + command。 |

HTTP facade 与 MCP adapter 只做协议映射、认证上下文注入和响应序列化，二者调用同一 handler。UI不能直接访问 Progress Control Store，不能自行生成 observation/hash/source/CAS，也不能把一批 Catalog 改动循环成逐项写入。统一 receipt 直接驱动 toast、错误定位、冲突刷新、对象 ID 回填和 projection pending 状态；未来产品化因此只增加展示与交互，不重做业务基座。

---

## 16. 生命周期、关注成本与清理

### 16.1 四类状态必须分离

同一个 Feature / Work Package 同时维护四类正交状态：

```text
business lifecycle：maintainer-authoritative 的 planned、active、paused、cancelled、superseded 或 archived。
overall status：由 Contribution 与 Verification 状态机派生的 not_started 到 done。
attention state：中央切片给出的 hot、warm 或 cold，本地只对 hot 投入观察成本。
freshness：当前查询投影是 `fresh`，还是已有权威输入尚待合并的 `pending_merge`。
```

不能用其中一类替代另一类。尤其是：

```text
静默、里程碑、置顶、聊天热度或一次精确提及不能改变 lifecycle、overall status 或 attention state。
pending_merge 不表示成员懈怠、延期或失败，只表示派生投影尚未追上权威输入。
cold 只表示停止主动治理，不表示对象已经结束。
archived 不表示删除中央历史。
```

### 16.2 Business Lifecycle

```text
planned
active
paused
cancelled
superseded
archived
```

| 设置或修正 | 唯一允许的事实 |
|---|---|
| 任意 lifecycle 值变化 | 只接受 maintainer 前台认证 Catalog application command，或真实存在的授权官方 Resolver。 |
| 设置为 `paused / cancelled / superseded / archived` | 必须是明确产品事实；Route 不根据时间、静默、依赖或其它对象状态自动改变。 |
| 回到 `planned / active` | 必须有新的权威 Catalog revision；本机不能从聊天或文档自行恢复。 |

`superseded` 只是负责人明确设置的 lifecycle 值，不隐含另一个对象引用。完成也不发生在 Business Lifecycle 中：Work Package / Feature 满足 Verification Policy 时派生 `overall_status=done`；测试失败、验收撤回或新的 delivery subject revision 使旧验证失效时，状态机重新打开到 `ready_for_verification / verification_failed`，business lifecycle 保持不变。当前实现没有任何基于时间、保留期或对象关系的自动 lifecycle 改写。

### 16.3 Local Attention State

```text
hot
warm
cold
```

| 状态 | 进入条件 | 本机行为 |
|---|---|---|
| `hot` | 当前用户在 Work Package 上具有 contributor / reviewer / tester / acceptance 职责；对象及父 Feature lifecycle 允许执行；正式 overall status 仍需贡献或验证。 | 进入有界候选；处理新窗口增量；检查绑定文档 revision。只有存在完整 Work Package Policy 时才产生 verify Attention。 |
| `warm` | 仍保留相关角色，但对象或父 Feature 明确处于 `paused`，当前不应消费来源。 | 不保留长期 Attention 行，不进入成员内容 LLM，不检查绑定文档；只等待新的权威切片。 |
| `cold` | 正式 overall status 已 done，或对象 / 父 Feature lifecycle 为 cancelled、superseded、archived。 | 不保留长期 Attention 行，不进入成员内容 LLM，不检查绑定文档；以 tombstone 阻止旧来源重放。 |

Attention State 只由人员角色、父子 lifecycle、正式 overall status 和中央返回的 attention state 决定；LLM、静默时长、里程碑、依赖、置顶、显式刷新和聊天提及都不能计算或提升 Attention。当前 Demo 不存在 inactivity / archive timer 或相关配置阈值。

### 16.4 只有一个 Route，不为每个任务创建监听器

实现上始终只有一个 `public_project_work_progress` Route 和一个轻量 Attention Index：

```text
首次接管 Source
  -> 200 / page 的共享 inventory；只在本机建立 Source snapshot，不把 30 天正文整包送模
  -> 每窗一次 resolver batch，从同一 snapshot 提取 constant-size layered preview
  -> <= 64 KiB 完整请求动态装箱后批量 triage
  -> rejected：零深化调用，cursor 直达 bootstrap end
  -> relevant / uncertain：每窗唯一 history-preview projection，仍不回放历史全文

catch-up / live 新增窗口增量
  -> public project / actor role 工程过滤
  -> 只在当前用户 hot Attention slice 做 stable ID / alias / title / lexical 召回
  -> stable_object_id 裸文本也计入 exact phrase 强命中
  -> Catalog 每批最多 40 个工程候选；Work Package 每批最多 24 个工程候选
  -> parent closure、歧义闭包与强命中不能静默截断；超限时确定性分批，无法安全分批则 fail closed
  -> 每个完整请求仍必须 <= 64 KiB，并显式携带 completion cap
```

禁止实现为“每个 Work Package 一个 watcher / timer / Hook / LLM 任务”。LLM 与治理调用成本应近似：

```text
首次接管：inventory page 数（无 LLM）
        + bounded preview 按完整 request bytes 装箱后的 triage 批次数
        + relevant / uncertain 窗口数 × 有界候选批次数
稳态：新增 catch-up / live projection 数 × 有界候选批次数
```

而不是：

```text
30 天消息总数 × LLM 调用
或 本地历史任务总数 × 所有窗口
```

单个首次窗口无论包含几十条还是数万条消息，preview 项数和单项长度都保持同一硬上限；它不会因为窗口更长而产生更多历史 projection。一次 drain 最多调用 4 次 Progress LLM，剩余批次通过 durable continuation 和 `runnable_backlog` 连续排空，因此不会把大项目的首次接管集中成一次无界请求或无界调用风暴。

本机 I/O / parse 成本另行计算：inventory 为候选 Source 建立安全 snapshot，preview 在 cache 未命中时最多再完整解析该不可变 snapshot 一次；head、tail 和全部 uniform cursor ranges 在同一个 batch 内按 cursor index / bisect 抽取。热 cache 直接复用 safe-message projection，任何窗口长度都不能触发“每个 range 一次整文件扫描”。

绑定开发文档也不创建永久文件 watcher：

```text
hot：低频比较已绑定文档 hash / revision；未变化不调用 LLM。
warm / cold：停止检查，也不会因为聊天精确提及自行恢复。
```

### 16.5 本机退出、Tombstone 与安全清理

Work Package 派生为 `overall_status=done`，或进入 `cancelled / superseded / archived` 并由中央确认 revision 后：

```text
从本机 hot Attention 行移除。
停止新的窗口匹配和绑定文档 reconcile。
不再创建该对象的新后台 Contribution。
保留最小 local tombstone，防止旧聊天或旧文档被重新识别成新对象。
```

最小 tombstone 只包含：

```text
project_id / user_id / workspace_id / work_package_id
reactivation_boundary_at
is_reactivated
```

inactive tombstone 必须一直保留到权威 reactivation，不能因为一次 reconcile 或当前队列为空就删除。reactivated tombstone 也只有同时满足以下条件才可清理：conversation backlog 已越过 boundary；该 Work Package 不存在非终态 outbox；每个绑定文档都已按 boundary 后的完整 baseline / reconcile 推进。项目与 workspace 确认解绑时，才可以整体清理该旧项目的本机状态。完整 Work Package Note、Feature Progress、Contribution 和不可变 revision 保存在中央授权资源中，本机清理不能删除团队历史。

### 16.6 权威恢复与 Reactivation Boundary

以下事实可以重新激活对象：

```text
maintainer 认证 Catalog application command 或授权官方 Resolver 产生新 revision，使对象及父 Feature lifecycle 回到 planned / active。
测试失败、验收撤回或 delivery subject 变化使正式 overall status 重新打开，并由中央 Attention snapshot 明确返回 hot。
角色变化使当前用户重新获得 contribute / verify 职责，并由中央 Attention snapshot 明确返回 hot。
```

聊天中的 stable ID、唯一别名或“恢复”字样本身都不是 reactivation authority。重新激活时先认证 principal，并按项目 grant 与 revision publish record 取得权威 Catalog / Note snapshot；在登记任何来源任务前先建立新的 `reactivation_boundary`。conversation 只消费边界之后的增量；绑定文档以边界时的权威 document revision、content hash、role 和本机文件 mtime 建立完整 baseline，不能把 cold 期间积累的旧内容重新上传。旧 suspended outbox 必须先按当前 ACL、lifecycle、Catalog、grant、workspace binding 和 boundary 重新校验，不满足时进入终态，不能恢复发送。

### 16.7 新鲜度与冲突

`freshness` 只表达当前查询投影是否已追上权威 Progress 状态：正式 generation 为 `fresh`，有已接收但尚未进入 Note / Feature 投影的输入时为 `pending_merge`。它不按静默时间、里程碑、计划阶段或聊天热度计算。

```text
不同成员对同一 Work Package 的实现状态陈述冲突：并存 contribution，Note 和 Feature 状态标记 conflict。
开发者称完成、tester 报告失败：正式状态为 verification_failed。
旧验证结果对应旧代码 / 旧交付 revision：不能证明当前 revision 完成。
Work Catalog 拆分或合并 Feature / Work Package：旧贡献留在旧对象 revision；当前 Demo 不实现迁移器，也不由 LLM 自由搬运。
```

### 16.8 失败降级

| 失败 | 行为 |
|---|---|
| 当前 Agent 没有调用项目工作 MCP | 仅在本人 current active `background_contribution` 下，后台 Extractor 继续最终处理；否则安全 no-op。 |
| MCP discovery 把任一产品工具参数退化成 `unknown` | 视为产品契约不可用，禁止读取本地源码 / tests / contracts 反推参数，也禁止用临时脚本绕过；报告具体工具与客户端，并保持中央业务状态不变。 |
| workspace 唯一绑定到非 public project | 返回闭合 `not_public_project`，Route no-op。 |
| workspace 项目绑定歧义 | 保持 adoption、Route job 和 outbox suspended，不选择 hint、不写负事实；唯一绑定恢复后重新校验。 |
| Work Catalog 暂时不可用或 revision 不一致 | 成员进度分支不读取新材料；本人 active `background_contribution` 下的 maintainer 明确表达可以形成本机 Proposal 并等待 base revision 恢复，不能直接覆盖中央。catalog revision 0 的新项目仍允许正常建立首版 Proposal。 |
| Catalog application command 任一项无效或缺少关键事实 | 返回闭合 field error / PendingClarification，整批零写入；不能先提交可用对象，也不能把一次命令拆成逐条 CAS。 |
| 普通成员没有相关 hot Work Package | 不建立主动来源任务，不运行成员进度 LLM；精确对象提及也不能绕过权威 reactivation。maintainer Catalog 分支另按 active Participation 与角色门判断。 |
| 聊天无法绑定具体 Work Package | 提交本机 no-op receipt，不进入中央，不保留没有消费链的占位状态。 |
| Maintainer 表达存在关键歧义 | 写 PendingClarification；不猜对象、人员或生命周期。 |
| Agent Resolver 不可用 | 保存 coverage，不推进 cursor，不假装已读取。 |
| 绑定开发任务文档被删除或不可读 | 保存本机 unavailable reason，不推进文档 cursor；已有中央 Note 继续保持其正式 revision。 |
| background snapshot 临时网络 / transport 异常 | 只把 durable route job / outbox 延后到准确的下一重试时间；不改变 adoption、Attention、tombstone、document baseline 或 authority，不把中断期间合法文档变化吞成新 baseline。只有闭合 negative snapshot 才执行撤权 / 解绑。 |
| LLM 不可用 | 结构化 Work Catalog / verification 事实可确定性处理，自然语言保持 pending。 |
| 没有当前、合法且完整的正式 Attestation | 最高停在 ready_for_verification；聊天或文档证据不能替代。 |
| Broker 网络不可用或提交响应不确定 | 已授权的本机 outbox 保持 retryable；请求可能已经到达中央但响应丢失 / 畸形时进入 `awaiting_receipt`，先按 message id + 非空 `sha256:<64 lowercase hex>` payload hash 精确查询 terminal receipt，不能退化为仅按 ID 查询，也不能误终态为 rejected；团队继续显示最近正式 revision，网络错误不能改写为 `not_public_project`。 |
| upload / share / team broker 被关闭 | 不提交新 payload，已有 outbox 转 suspended；重新授权后按当前 project、ACL、Catalog、Participation、workspace binding 和 reactivation boundary 逐条重新校验，禁止盲发。 |
| 中央 merge / projection 暂时失败 | Contribution / Proposal 保持 durable pending；查询返回上一正式 generation，并在响应层把本次返回项保守标为 `pending_merge`，表示旧投影尚不能证明已追平；不修改旧 generation 的 selector / 读取材料。 |
| Effect 写入失败 | 不推进 source cursor / revision。 |

---

## 17. 本机状态

```text
runtime/public-project-work-progress/control.sqlite3
  - schema_meta                       # 最终 schema version 与每 project / user / workspace 的首次正式 snapshot boundary marker
  - attention_items                  # 仅当前可后台治理的 hot Work Package identity
  - route_jobs
  - document_sources                 # revision/hash processing cursor
  - processing_units
  - llm_shards                       # 每个真实 provider candidate shard 的 validated result checkpoint
  - progress_outbox                  # payload、authority fence、重试与 terminal receipt 同行保存
  - local_tombstones
runtime/conversation-governance/control.db
  - 公共 SourceRef / consumer binding / cursor / coverage / projection task；不在 Progress 重复保存
```

本机 Progress 状态使用单一 WAL SQLite writer。每个真实 Catalog / Work provider candidate shard 使用独立 operation id；validated result 先写入 `llm_shards`，后续 drain 精确复用已经成功的 shard，只调用尚未完成的 shard。shard identity 或 result 冲突必须 fail closed；processing unit 的 effect / durable no-op、outbox 与 receipt 原子完成时一并清空该 unit 的全部 shard。一个 processing unit、对应 outbox、terminal status / receipt 和 Route 完成标记按最终 schema 原子推进，不能用多个 JSON / JSONL 文件顺序写假装原子，也不再建立独立候选表、Proposal 表、Clarification 表、effect receipt 表或 terminal receipt 表。公共审计日志即使记录了 Progress 动作也只用于审计，不是权限、cursor、outbox 或 receipt 权威。

本机 Work Package Contribution 是带 processing unit id、source revision 和 payload hash 的结构化 durable outbox 记录，不进入 Local Generated Repository，也不创建 `work-package-contributions` Markdown 资源。退出 hot Attention Set 后停止主动治理；派生 `overall_status=done`，或进入 cancelled / superseded / archived 后按 tombstone / boundary 安全条件清理可重建状态，但不能恢复发送 boundary 之前的 effect，也不能删除中央已经接收的 Contribution、Catalog / Note exact pointer 或公共审计记录。

---

## 18. 单一产品形态与内部实现追溯

P0 / P1 / P2 只定义代码依赖、评审和内部测试顺序，不是产品版本、可部署版本或兼容代际。最终对外只有本文定义的一套完整产品：一个 Route、一个包含六个业务工具的 Progress MCP 模块、映射到同一 Application Command Handler 的 HTTP facade、六个最终事件订阅、中央控制面、本机 durable Route 与专用查询。现有“两工具 + 通用 observation”的产品面已经被黑盒测试证明不可消费，不算可保留版本；实现时 clean cutover 到本文产品面并删除旧注册、旧 adapter 和对应产品测试，不做兼容、别名或双写。

最终代码始终满足：

```text
只存在一个 route_scope、一个最终 schema 集和一套最终存储路径。
从第一行代码起就使用 hot / warm / cold，不实现 active_relevant 或临时布尔状态。
不实现 v0 / simplified schema、临时 JSON、双写、兼容 reader、迁移器、feature flag 或稍后删除的 adapter。
AI 与 UI 只调用同一组业务 Query / Command DTO；内部 Observation 不暴露为产品 MCP，也没有第二个 writer。
Catalog 批量命令始终构造完整 resultant state 并一次提交一个 revision，不存在逐对象 CAS 的备用路径。
某项外部集成不属于当前 Demo，就完全不写 producer、stub、表和兼容层，而不是先放一套永远用不到的占位代码。
```

| 内部实现顺序 | 必须直接形成的最终代码 |
|---|---|
| P0 Contract / Control | 一次冻结最终 `route_scope=public_project_work_progress`、六个客户端可消费的业务 tool schema、共享 Application Query / Command DTO、统一 receipt、ProgressParticipationGrant、五类权限动作、内部 Catalog Transaction / Contribution Observation / Verification Observation 契约、最终 `hot / warm / cold` Attention schema、Catalog / Contribution / Verification revision、delivery subject selector、`public_project_work_selector.v1`、Progress Control Store 与投影路径。 |
| P0 Vertical Path | 使用最终 Application Command Handler、原子 Catalog transaction、Contribution Ledger、Verification state machine、Generated Commit Coordinator、Note / Feature 派生和专用查询索引，在内部测试闭合：`maintainer 一次原子建立整批工作结构 -> 成员显式提交 Contribution -> tester 显式提交验证 -> canonical Note / Feature Progress -> exact-selector 查询`。这不是对外的“显式版产品”。 |
| P1 Conversation / Attention | 将最终 Conversation Runtime、Maintainer Proposal、成员 background contribution、最终 `hot / warm / cold`、contribute / verify Attention、专用 query、top K binding、no-op、cursor / receipt 和撤销授权行为接入同一条正式数据链；不建立简化 Attention 或第二套 Contribution。 |
| P1 Merge / Recovery | 完成多角色 Contribution 合并、PendingClarification、跨成员依赖、角色化视图、验证失败 / 撤回 / delivery subject 更新后的重新打开，以及跨 store receipt 恢复。所有输出继续使用 P0 已冻结的最终 revision 和 selector。 |
| P2 Adoption / Retention | 在同一 SourceRef、cursor、processing unit、outbox 和 receipt 模型上直接形成最终首次接管结构：200 / page inventory、durable continuation、15 分钟共享 inventory cache、每窗一次 resolver batch 提取 constant-size layered preview、64 KiB request 动态 triage、rejected 直达 bootstrap end、相关窗口唯一 history-preview projection、每轮 4 次 LLM 上限，以及只对 catch-up / live 使用普通增量 projection；同时闭合绑定开发文档 revision、跨 Agent coverage、显式终态、最小 tombstone、reactivation boundary 和大项目压力验收。它不是历史专用模型或临时 backfill 产品。 |
| Final Assembly | 在完整验收通过后一次性注册 `public_project_work_progress` Route、六个产品 MCP 工具和完整事件订阅矩阵，并执行单次 clean cutover；删除 `submit_public_project_work_observation_tool` 产品注册和复杂 union adapter。不安装个人 Rule / Skill，不新增事件名，不修改 Dispatcher，不保留任何内部批次开关。 |

当前 Demo 的最终验证来源只有 tester / acceptance owner 通过认证 MCP 提交的 Verification Attestation。官方任务系统、CI 和测试平台不属于本产品实现，也没有对应接口层、表或后台任务。

上述首次接管执行结构就是最终运行结构。代码不保留“先逐块回放、以后再换 preview”的中间实现，也不增加旧回补 reader、兼容 schema、迁移器、双写、feature flag 或历史路径 adapter。

---

## 19. 验收清单

本章所有条目共同构成唯一最终产品的发布与持续回归门槛。现有后台 Route 注册不代表前台产品已经通过；六工具 MCP 模块只有在整套验收闭合后才能一次进入正式 Registry。后续修改仍必须整体满足这些条目，不能重新引入 P0 产品、P1 产品、部分链路部署或兼容分支。

### 19.1 对象和范围

```text
private project 和普通本机 workspace 不产生任何 Work Package Note 或 Feature Progress。
Work Catalog 外的聊天 TODO、Agent Task 和文件改动不会创建 Feature / Work Package。
大项目 Catalog 可以按里程碑、模块、负责人、状态和时间增量查询，不要求一次列出所有功能。
同一项目每周新增 Feature、多个 Feature 并行和旧 Feature 归档不会重写全量总览。
本地只枚举当前用户 Attention Set 相关窗口和绑定开发文档。
页面、文件和执行步骤默认进入 Execution Plan，不自动拆成公共 Work Package。
只有跨人员、跨责任边界、独立交付 / 验证或负责人明确关注的执行项才形成提升候选。
source workspace 绑定不能代替具体 Work Package binding。
```

### 19.2 负责人跨 Agent 提取

```text
不为负责人或成员安装个人 Rule / Skill；Cursor、Codex、Claude Code 复用统一 Progress MCP 模块和中央 Catalog。
负责人在任意 Agent 自然表达功能、分工、暂停、恢复、取消或替代时，后台 Extractor 即使没有 MCP 调用也能形成幂等 Proposal。
当前 AI 调用 MCP 后能看到 role-aware top K Catalog、pending proposal 和最关键 PendingClarification。
当前 Agent 在同一轮把整批明确 maintainer 表达提交为一个 Catalog application command 后，经过完整 resultant Catalog、Policy 与 revision 校验原子更新一个 revision，不要求第二次填表或确认；后台 Extractor 永远只产 Proposal。
assistant final、摘要、引用和转述不能独立成为 Catalog 授权来源。
模糊表达一次最多追问一个关键问题，非阻塞字段等待后续自然补齐。
普通成员超出责任范围的表达只形成 candidate，不能直接创建 Feature / Work Package 或分配他人。
同一负责人内容经多个 Agent 观察不会重复创建对象；相同 source / hash / proposal identity 幂等。
一个 Agent 产生的新 Catalog revision 能被其它 Agent 在 workspace open、MCP context 或 reconcile 后读取。
```

### 19.3 生命周期与成本

```text
business lifecycle、overall status、attention state 和 freshness 四者独立。
静默、里程碑、置顶和聊天提及不能改变 attention、lifecycle 或 overall status。
done 必须通过验证状态机派生；cancelled / superseded / archived 必须来自 maintainer 或授权官方来源的明确事实。
cold Work Package 不进入日常窗口 top K，不检查绑定文档，不调用治理 LLM。
实现中只有一个 Route 和 Attention Index，不为每个 Work Package 创建 watcher、timer、Hook 或独立 LLM 任务。
201 个候选 locator 必须按 200 + 1 分成两页；同一进程的第二页复用 2 小时滑动 TTL 的 ordered candidate-path snapshot，`candidate_files` 枚举 / 排序总计一次并用 `source_after` bisect 定位。第一页提交 durable continuation cursor 后，进程重启可以重新枚举 / 排序 locator，但必须以该 cursor 跳过已过 locator，不能重新 inspect 第一页 Source。
相同 workspace / adoption boundary / page 在 15 分钟内跨 Progress、User、Design 等消费方复用同一 inventory；复用时只重新读取 identity / revision 变化的 Source，缓存不能跨 workspace、boundary 或 page 泄漏。
所有 Progress LLM 最终 provider request body 均 <= 65,536 UTF-8 bytes；65,537 bytes 必须在 provider slot、记账和网络调用前 fail closed。triage、Catalog、Work completion cap 分别符合 `min(4,000, 240 + 180 * window_count)`、8,000、8,000。
Catalog 请求最多 40 个工程候选，Work Package 请求最多 24 个；exact 强命中、父链和歧义闭包不能静默丢失，无法安全分批时 fail closed。
一次 maintenance drain 最多发生 4 次 Progress LLM 调用；存在未完成 triage / projection / candidate shard 时必须持久化 continuation 并返回 `runnable_backlog=true`，连续 drain 后最终排空。未来才到期的 inventory continuation 必须通过 `remaining_due.history_discovery.next_due_at_epoch` 唤醒，到期前 `runnable_backlog=false`。
hot 文档只比较 hash / revision，内容未变化不调用 LLM；warm / cold 完全不进入文档治理。
overall_status=done，或 lifecycle=cancelled / superseded / archived 的对象退出热关注并清理可重建本机状态，中央完整 Note / Catalog revision 不删除。
最小 tombstone 能阻止旧聊天和旧文档把关闭对象重新创建成新任务。
恢复对象必须由权威 snapshot 重新置 hot，先读取中央 latest 并建立 reactivation boundary，不回放旧聊天或 cold 期间旧文档内容；同一 project / user / workspace 已经应用过正式 snapshot 后，后来因新增角色首次进入 hot 的 Work Package 也必须先为绑定文档建立授权基线，即使 Hook 当前关闭且本机没有该 Work Package 的旧 Attention 行。
```

### 19.4 低心智与增量

```text
成员不填写结构化日报也能通过 `submit_public_project_work_contribution_tool`，或在主动开启项目级 background contribution 后从自然聊天和既有开发任务文档维护 Work Package Note。
成员与 AI 形成的任务理解、技术方案、Execution Plan、进展和测试计划能够增量进入 Note。
Hook 线程不运行 LLM，不阻塞 Agent。
首次接管的最近 30 天只限制 Source 候选时间；本机可以为 Source snapshot / cursor index 解析候选文件，但不能把 30 天聊天全文整包拼成 preview、持久化到 processing unit 或发送给 LLM，更早历史也不自动扩窗。
一个超长窗口与一个短窗口都只生成一份相同上限的 layered preview：native summary <= 3、assistant / summary head <= 3、tail <= 4、全窗均匀 owner turn <= 12 且每条 <= 220 字；assistant final 投影为 agent_progress_report，summary 仍为 context_only。每窗 resolver batch 调用必须恰好为 1，range 数不得超过 14，冷 cache 下 safe projection 完整解析次数不得超过 1，窗口增长不能增加 preview 项数或历史 projection 数。
多个窗口 triage 必须按完整最终序列化 request <= 64 KiB 动态装箱；不是固定塞入 N 个窗口后再由 provider 截断。
triage=rejected 时 Catalog / Work Package 深化 LLM 调用数为 0，并在同一 durable 事务把 Source cursor 直达固定 bootstrap end。
任务进度 triage=relevant / uncertain 必须同时返回至少一个当前 hot 候选内的 Work Package affinity；明确属于 Design Route、其它 Route、其它产品或候选外任务的窗口，即使共享 revision、no-op、权限、性能等技术词也不得取得任务 affinity。affinity 必须进入 history-preview coverage 并约束后续 Work Extractor，不能在深化阶段重新扩张到其它候选。负责人明确 Catalog 规划可以独立返回 `catalog_proposal_candidate=true`，但只授权 Catalog Proposal 深化，不能授权 Work Extractor；两个通道都不成立时必须 rejected。
preview 同时没有 authenticated、nonquoted owner evidence 和 assistant agent_progress_report 时，即使 triage 返回 relevant / uncertain 也不能进入 Extractor；必须 durable no-op / rejected 并把 Source cursor 直达 bootstrap end。只有 Agent 报告时仍可进入 Work Package Extractor，但 Catalog Extractor 对它保持零授权。
triage=relevant / uncertain 时每个 Source 恰好建立一个覆盖整窗的 history-preview processing unit；Extractor 只看到 bounded preview，不能按普通 40-message / 24,000-char projection 对历史全文分片回放。
history-preview 成功产生 effect 或 durable no-op 后，Source cursor 在同一事务直达 bootstrap end；中途失败则 cursor 不推进。每个 provider candidate shard 的 validated result 以独立 operation id 持久 checkpoint，重启只调用未完成 shard；unit 完成时原子清理 checkpoint，identity / result 冲突 fail closed。
只有 bootstrap end 之后的 catch-up range 和 live Hook 新内容使用普通 40-message / 24,000-char 增量 projection；绑定开发文档和验证结果仍只消费新 revision。
catch-up / live projection 继承已有 Source affinity；没有 affinity 时，只有材料逐字命中 Work Package ID、完整 title 或 alias 才能进入抽取，不能回退成“语义最相似”的 top K 默认归属。
owner 文本在同一 history-preview 中不能同时作为 owner sample 和 projected message 重复计费；agent_progress_report 必须携带工程生成的 opaque message evidence ref，并在 Contribution source 强制标记 `agent_reported_progress`，其 completion claim 另标记 `agent_reported_completion_unverified`；summary 等 context_only 内容不能提供正式事实。
失败不推进游标，重启可恢复，成功区间不重复提交。
```

### 19.5 完成门

```text
开发者说“完成”、Agent Task 完成、文件修改或开发文档勾选都不能生成 done。
Work Package 没有 Verification Policy 时最高只能到 ready_for_verification。
Work Package 在底层开发状态进入 ready_for_verification 前拒绝 attest；withdraw 不受此门限制。
测试结果必须绑定正确 work_package_id、required checks 和闭合 delivery subject selector；Note revision 不能冒充被测 revision。
测试失败进入 verification_failed，并保留失败事实和下一步。
全部 required checks 通过后才能 done。
过期、撤回、被新 delivery 覆盖或 attestor 已不在当前 verifier roster 的验证结果会重新打开任务，不静默保留 done。
Feature 必须等 required Work Package 全部完成；`additional_required_checks` 模式还必须通过 Feature 集成 / 验收门，`derived_from_required_work_packages` 模式不得强迫重复测试。
```

### 19.6 人员与聚合

```text
Feature / Work Package 人员关系来自 Work Catalog，不从聊天参与者推断。
开发者、reviewer、tester 和 maintainer 得到不同 Attention / Query View。
主要责任人的实现细节进入 Work Package Note；reviewer / tester 的职责事实不被其覆盖。
tester / acceptance owner 的普通 Contribution 只能提交 verification claim，不能提交 observed stage、开发进度、blocker 或 completion claim。
不同成员贡献按 work_package_id 汇聚但保留来源，不相互覆盖。
Note current heads 与 delivery current heads 的并集不丢交付事实；多阶段或 blocker/completion 冲突同时在 Work Package 和 Feature 暴露。
同一成员、同一角色的 `conversation_window` 与 `authenticated_mcp` 分别形成连续状态通道；本通道按 `source.occurred_at` 只取最新 `observed_stage / blocker_delta / next_action_delta / completion_claim`，即使新窗口或新命令使用新的 source ID。较晚到达但发生时间更旧的输入不能回退当前状态。
连续状态通道中被替代的 Contribution、理解、方案、计划和进度叙述仍保留在不可变 Ledger、Evidence 与 Note 审计历史中，但旧 blocker 和旧 next action 不得继续显示为当前事实。不同成员、角色、source kind 和不同绑定开发文档仍是独立 current head，能够形成真实 conflict。
Feature Progress 能由相关 Work Package 和验证门重建，不依赖负责人手工重复维护。
中央确定性合并、派生和查询不能越过角色、权限和验证门；调用 MCP 的当前 Agent也只能使用授权结果。
不得生成个人速度、效率、工作量、排名或责任评价。
```

### 19.7 隐私和中央服

```text
原始聊天、完整任务文档、命令、diff、测试日志和本机绝对路径不上传中央。
共享权限关闭、ProgressParticipationGrant 不允许后台贡献或 project scope 授权失效时不自动提交 contribution，团队视图明确可能缺失。
中央正式 Work Package Note 每个 revision 保存完整正文，Feature 派生 revision 可追溯，compact index 可重建。
中央在返回结果前完成权限过滤、Attention 计算、Query filters、确定性召回和 exact selector 生成；查询链只做确定性工程处理。
本机抽取 LLM 只能看到工程给出的有界 hot Attention / Catalog 候选和安全 evidence ref；调用 MCP 的当前 Agent 只能继续读取返回候选中的授权 exact revision。
Progress 查询返回闭合 exact selector；stale selector 不能按裸 ID 自动前进到新 Catalog 或 Note revision。
```

### 19.8 真实问题验收

至少在一个多人公共项目中，用真实排期、人员分工、聊天、开发任务文档和测试结果验证：

```text
负责人默认总览能否在不加载全部历史功能的情况下展示活跃、阻塞、待测和最近变化？
AIMC2 Workstream 下有哪些并行 Feature，各自处于什么状态？
某个 Feature 分给了哪些成员，每个人具体负责什么？
成员 A 的 Work Package 当前理解、技术方案、Execution Plan 和进度是什么？
哪些 Work Package 开发完成但还没有测试？
为什么某个 Work Package 或 Feature 还不能算完成？
测试人员现在需要关注哪些 Work Package？
当前成员的工作被哪个上游 Work Package 阻塞？
从上次同步之后有哪些实质变化？
哪些状态存在冲突、过期或证据缺口？
一个明确开发 Design Route、但包含 revision / no-op / 权限等共享技术词的历史窗口，是否被任务路由拒绝且 Contribution / Note revision 均不增加？
同一成员的新窗口明确解决旧 blocker 后，负责人是否只看到新阶段、当前 blocker 和下一步，同时仍可在 Ledger 审计到旧窗口？
较晚提交但 `source.occurred_at` 更旧的窗口是否无法把已解决状态压回 blocked？两个不同绑定开发文档的真实 blocker / completion 冲突是否仍会同时暴露？
```

### 19.9 MCP 黑盒与使用端基座验收

这一组是产品面发布门，不允许用源码级单元测试替代：

```text
在 Codex、Claude Code 和目标 MCP Inspector 的真实 tools/list 结果中，六个产品工具都显示明确 properties / enums / arrays；任何 args: unknown、observation: unknown 或 progress_participation: unknown 都直接失败。
最终 Registry 不再暴露 submit_public_project_work_observation_tool；Sidecar / Central 内部 Observation validator 仍由内部集成测试覆盖。
新 Agent 窗口只允许使用 MCP、用户消息和用户主动提供的 MD；不得读取 shared-context 源码、contracts、tests、SQLite 或临时 JSONL。
catalog revision 0 时，AI读取 context、拆解 MD、只问缺失成员；用户回答“gz1270 负责开发、测试和验收，并确认正式建立”后，只发生一次 apply Catalog 调用。
一次调用可以建立至少 7 个 Feature + 22 个 Work Package，只产生一个 committed Catalog revision 和一个 receipt；服务端返回全部 client_ref 到稳定 ID / selector 的映射。
在第 1、任意中间项和最后一项注入非法角色、依赖环、缺 policy、权限变化或持久化失败，结果都必须是零对象改变、零 revision 推进；不能出现半成品 Catalog。
提交成功但 MCP 响应丢失后，用同一规范化业务 payload 重试返回原 receipt，不创建第二个 revision。
另一 Agent 或未来 UI 随后通过 context/query + exact read 看到同一 revision、对象、人员、验证门和 allowed actions，不需要客户端重建内部 envelope。
真实成员窗口中，用户只下达“继续实现”一类指令、assistant final 汇报具体实现/测试/阻塞/下一步时，生产 Conversation Runtime 必须投影为 `agent_progress_report`，Work Extractor 必须引用工程生成的 message evidence ref，中央 Contribution / Note 与负责人 compact query 必须显示 `agent_reported` provenance；自动化测试不得把 assistant 消息伪装成 owner_statement。
Agent 报告可以把开发完成声明推进到 `ready_for_verification`，但 Catalog revision、Verification Attestation 和 `done` 均不得因此改变；负责人 exact read 必须明确显示 Agent 报告不是权威验收。
Contribution 与 Verification 的工具和权限互不代替；普通 verification claim 不能通过 Contribution 变成正式 Attestation。
Participation dry-run 准确说明本机来源、中央提交内容、明确不做的动作和当前 LocalPolicies 缺口；未确认时 grant 不变，确认后只修改当前用户当前项目 Grant。
HTTP facade 与 MCP adapter 对相同 Query / Command DTO 产出相同业务状态、field errors、id mappings 与 receipt；两端不存在各自的 Catalog writer。
```

---

## 20. 本轮已收敛的方案决策

1. 唯一正式 Route scope 是 `public_project_work_progress`；当前文档文件名只是既有导航名称，不是产品 identifier，代码、权限、outbox、索引和 receipt 只使用正式 scope。
2. Route 只服务负责人确认的 public project；private project 完全不运行。public 是治理状态，真实访问仍由 exact project scope / ACL 决定。
3. Work Catalog 是 Feature / Work Package 的可检索薄索引；负责人总览是派生视图，不是一份平铺全部功能的文档。
4. Feature 是团队共同关注的交付目标；Work Package 是可交付、可验证的成员责任边界，也是 Route 的正式治理对象。Workstream 是最终模型中的可选分组，不要求出现在普通交互中，也不是临时占位层。
5. 成员与 Agent 形成的任务理解、技术方案、Execution Plan、实施进度、阻塞、下一步和开发完成声明可以进入 Work Package Note；Agent 报告必须显式显示未验证 provenance，不能产生 Catalog 提升候选或正式验证。Execution Plan 只有 owner_statement 跨人员、跨边界或独立验证时才产生提升候选。
6. Feature / Work Package 边界、人员和完成门来自官方来源或 maintainer 的原子 Catalog application command，不由普通成员聊天直接创建。
7. 后台 Maintainer Extractor 只产 Proposal，并要求 maintainer 本人的 current active `background_contribution` Participation；它不依赖 Work Package Attention，`allowed_attention_modes` 只用于成员 `contribute / verify`。agent_progress_report、摘要、引用和转述不能提供 Catalog 授权。当前 Agent 在同一轮通过 `apply_public_project_work_catalog_tool` 提交 maintainer 已确认表达时，不要求重复确认，也不受后台 Participation 门影响。
8. 持续成员聊天观察必须由本人按项目开启 `background_contribution` ProgressParticipationGrant；默认 `explicit_only`，maintainer / admin 不能替成员开启。
9. 本地成员进度只观察当前用户相关 Attention Set，不监听公共项目全部 Feature / Work Package；能够查询不等于允许分析本机来源。
10. owner 或 Agent 的 Work Package 开发完成声明最高进入 `ready_for_verification`；Agent completion 还必须显示 `agent_reported_completion_unverified`。正式测试结果必须绑定 delivery subject selector。`done` 只能由验证状态机派生，Catalog lifecycle 不存在 `completed`，Catalog patch 不能直接写完成状态。
11. Feature Verification Policy 可选择由 required Work Package 派生，或要求额外集成 / 验收 checks；不强迫重复验证。
12. 当前最终方案复用现有窗口和维护事件，不新增 `work_item_status_reported`，也不监听 Agent Task、工具、shell 和任意文件事件。显式 Application Command 不是 ContextEvent；内部 Observation 不暴露为产品工具。
13. P0 / P1 / P2 只是内部实现顺序，不形成中间产品、临时 schema 或分阶段部署；Route、六个产品 MCP 工具和完整事件矩阵只能在全部最终验收通过后一次性 clean cutover。
14. 中央使用 Progress Control Store 保存 Catalog、Contribution、Verification、Participation 和 receipts；Work Package Note 才使用 Generated Asset Core，Feature Progress 与 Attention 是派生视图。
15. Contribution 是结构化 ledger 输入，不为每次聊天 delta 创建 Generated Markdown resource。
16. Progress 使用独立产品查询平面，不写 Generic search，也不默认加入 `/resources/search`；查询和读取固定 `public_project_work_selector.v1`。
17. 中央按 work_package_id 形成正式 Work Package Note，再按 feature_id 派生 Feature Progress，保留各角色贡献、验证证据和输入 revision 集。
18. Progress MCP 最终同时提供 context query、exact item read、原子 Catalog apply、Contribution、Verification 和 Participation 六个业务工具；内部使用一个批量 Catalog Transaction、Contribution Observation、Verification Observation 与各自 PolicyGate，但不要求 AI组装，也不存在单条 Catalog 写备用入口。
19. Catalog 渐进完整，一次最多询问一个阻塞当前动作的关键事实，不要求负责人离线整理完整表格。
20. business lifecycle、overall status、attention state 和 freshness 正交；Attention 只依赖人员角色、父子 lifecycle、正式 overall status 和中央 hot / warm / cold，静默、里程碑、置顶或聊天提及都不能改变它。
21. warm / cold、overall_status=done，或 lifecycle=cancelled / superseded / archived 的对象停止主动观察；恢复必须由权威 snapshot 重新置 hot，并从新的 reactivation boundary 增量继续。
22. 实现始终只有一个 Route 和 Attention Index，不为每个 Work Package 创建 watcher / timer / Hook；窗口和文档先做工程索引与 hash 过滤，再对 top K 调用 LLM。
23. 当前 Demo 只实现认证 tester / acceptance owner 的 Verification Attestation；官方任务系统、CI 和测试平台没有真实生产器时完全不创建 stub、专用表、后台任务或兼容层。
24. 专用查询 generation 一次冻结 compact、角色关系、命令 CAS、exact selector 与读取材料摘要；partial 继续精确读取上一正式材料并逐项标记 `pending_merge`，不得拼接 current mutable 行。ACL / scope fence 变化立即 fail-closed；其它输入只有在新的正式对象材料发布后才使相关 selector stale。
25. 默认空查询只展示非 cold 的当前对象；done、terminal lifecycle 及被 terminal 父级关闭的对象保留在同一历史索引中，仅由显式 query / filter 召回。Workstream 只作为 Catalog 分组和过滤维度，不新增第四类正文 selector。
26. Merge unit 永久区分 Control base 与 Generated base；Generated 成功后的 scope race 通过严格 head recovery 和新 binding replacement 收敛，不重放旧 scope receipt，也不回退或跳过 Generated revision。
27. tester / acceptance owner 的普通 Contribution 是 verification-only；Attestation 只能从 ready_for_verification 开始，并且必须由当前 Catalog verifier roster 中的 attestor 持续满足完成门。
28. Note 使用 Note heads 与 delivery heads 并集渲染；多个 observed stage 或当前 blocker/completion 并存形成确定性 conflict，并上卷 Feature。
29. 本机 snapshot transport 异常不是撤权事实；它只延后工作。outbox 的 frozen grant revision 必须与 current grant revision exact 相等，后续重新授权不能复活旧 grant effect。
30. Note 与 delivery source head 继续按完整 source identity 保留不可变交付叙述和审计；当前状态另按最终连续通道规则派生：同一 actor / role 的 `conversation_window` 与 `authenticated_mcp` 各自在跨 source ID 时按 `source.occurred_at` 前进，旧窗口不能使 blocker、阶段、下一步或完成声明永久存活，也不能以迟到旧事实回退状态。不同 actor、role、source kind 和绑定开发文档仍独立并存并参与真实冲突与 Feature stage summary。
31. Work Package overall status、Note 和 compact 共用同一 Attestation 当前性判断；新交付、Catalog delivery / Policy 变化或 verifier roster 变化都会把历史 `passed / failed` 显示为对应 stale 状态。
32. terminal receipt 外部查询始终要求 message id 与合法 payload hash 精确闭合；pre-commit authority 暂停即使以相同 binding 恢复，也会幂等重建未完成 merge。
33. 首次接管性能结构一次冻结为最终形态：30 天仅是 Source 候选边界；inventory 固定 200 / page，同 resolver / workspace / history_since_at 的 ordered locator candidate snapshot 以 2 小时滑动 TTL 跨页复用并按 cursor bisect，durable continuation 在重启后允许重枚举 locator 但不重新 inspect 已过 cursor，完整 page result 另由同 workspace / boundary / page 的 15 分钟 cache 共享；本机允许为 Source snapshot / cursor index 线性解析当前页候选文件，但每窗 head / tail / uniform anchors 必须以一次 resolver batch 从同一 safe projection 抽取，冷 cache 下该 preview 最多完整解析一次；每条 sampled message 在本机先限制为 600 字，每窗 preview 固定为 native summary <= 3、assistant / summary head <= 3、tail <= 4、均匀 owner turn <= 12 × 220 字，assistant final 按 agent_progress_report 进入 Work 抽取、summary 保持 context_only；triage 按完整 64 KiB request 动态装箱，rejected 零深化并直达 bootstrap end，relevant / uncertain 只产生一个整窗 history-preview projection，effect / durable no-op 后同样直达 bootstrap end；普通 40-message / 24,000-char projection 只处理 catch-up / live；Catalog / Work 候选分别 <= 40 / 24，每轮 Progress LLM <= 4 次，剩余 LLM 工作由 durable continuation + `runnable_backlog` 连续排空，未来 inventory page 只在 `next_due_at_epoch` 到期时唤醒。它属于唯一 SourceRef / cursor / processing / outbox / receipt 产品模型，不存在历史兼容层、中间版本、迁移器、双写或 feature flag。
34. MCP 客户端可见 schema 不使用组合条件表达业务分支；真实客户端发现结果出现任何 `unknown` 即发布失败，不能靠工具描述、源码或临时脚本补契约。
35. Catalog 初始化和批量修改使用一个 expected revision、完整 resultant-state validation、一个 Control Store transaction 和一个 Catalog revision；任一项失败整批零写入，不存在逐对象 CAS 或半成品恢复流程。
36. Application Command Handler 从认证 transport 与 workspace binding 补齐 project、scope、ACL、principal、source、hash、authority fence 和 command identity；AI / UI 只提供业务事实和查询返回的 selector。
37. AI、MCP adapter、HTTP facade 和未来 UI 复用同一组 Application Query / Command DTO、handler、PolicyGate、事务与 receipt；不存在表单专用 writer 或第二套业务契约。
38. Participation 是独立业务工具，必须先能 dry-run 说明读取、提交、不执行事项和权限缺口；`verify` attention 只形成普通 claim，不能自动产生 Attestation 或 done。
39. 正式人工测试是黑盒测试：新窗口只依赖 MCP、用户输入和用户主动提供的文档。若必须读取 shared-context 本地实现才能完成建任务、提交进度、验证或授权，基座即未完成。
40. 历史 triage 最终只有两个显式且互不替代的深化通道：候选内 Work Package affinity 授权任务进度抽取；认证 maintainer 的 `catalog_proposal_candidate` 只授权 Catalog Proposal。任务 affinity 不能由通用技术词或最近似候选产生，Catalog 通道不能由 Agent 报告、实现细节或普通成员取得；无任一闭合通道的窗口直接 rejected。
41. Route 4 对聊天采用 `window_incremental`：可靠长时静默只冻结并消费本窗口 exact cursor slice；一个窗口恢复只释放该 origin 未提交的工作，不再以工作区任意活跃窗口暂停所有任务抽取。
42. Route 4 不新增本地任务 Note 聚合层。窗口 Projection 是原子来源，跨窗口命中同一 Work Package 后仍以 Contribution 进入中央 Ledger，由中央 current-head、Note merge 和 Feature projection 收敛；Route 2 的设计对象 delta 聚合与 Route 3 的人物 Evidence 门槛都不复制。
43. `workspace_enabled / workspace_opened / service_reconcile / explicit_refresh` 可以执行 workspace-coalesced 历史发现；`agent_window_long_silence_observed` 只能执行 exact-window reconcile，两类路径不能互相 fallback。绑定开发文档保持 detached document revision 路径。
44. live window work、generation 0 conservative history、绑定文档与 outbox 的 admission 必须分离：只有 generation > 0 的可靠 origin 受对应窗口恢复 fencing；history / document / 已治理 outbox 不因 sibling window 活跃而暂停。
45. “实现声明、正式状态、验证状态、依赖状态”是四个正交查询维度。`done=0 / verification=missing / feature=blocked` 不能推出“代码尚未实现”；查询 compact 和聚合必须直接暴露当前 completion claim、observed stage、progress、blocker 类型和 next action。
46. Workstream 查询先对完整匹配子树生成聚合，再分页返回对象；页被截断不能导致 AI 用首个 Feature 或 Work Package 代表整个 Workstream。普通查询默认不生成 Composer source handle，单页上限与签名 cursor 共同保证响应有界。

---

## 21. 2026-07-28 实现与自动化验收记录

本文定义的六工具产品面已经完成 clean cutover。最终 Registry 只保留 `get_public_project_work_context_tool`、`read_public_project_work_item_tool`、`apply_public_project_work_catalog_tool`、`submit_public_project_work_contribution_tool`、`submit_public_project_work_verification_tool`、`set_public_project_work_participation_tool` 六个 Progress 业务工具；旧 `submit_public_project_work_observation_tool`、通用权限工具中的 Participation 分支、中央单条 Catalog observation writer、直接 Participation writer、组合式 MCP schema builder 和查询兼做 exact read 的 Sidecar 参数均已删除。内部 Observation 只剩 Contribution / Verification 两类工程协议；Catalog 唯一写路径是批量 Transaction。

自动化验收已覆盖以下最终链路：

1. 从 revision 0 用 Sidecar 业务数组一次编译并提交 7 个 Feature、22 个 Work Package，中央只产生 Catalog revision 1 和一个 application receipt；dry-run 与 commit 返回完全相同的稳定对象 ID / submission selector 映射，Unicode `project_id=共享上下文能力推荐插件` 在 Sidecar、命令和中央 Catalog 中原样保留。
2. Catalog Transaction 在第一个、中间和最后一个 change 非法时均整批回滚，Catalog、对象状态和 terminal receipt 零业务写入；相同 commit payload 在中央已经提交后经 Sidecar 重放，返回原 receipt 并保持 revision 1。
3. Contribution 与 Verification 权限分离：tester / acceptance owner 不能借 Contribution 写普通开发进度，primary owner / maintainer 不能借 Verification 产生正式 Attestation；合法 tester / acceptance owner 只能针对当前 Policy、required checks 和 delivery subject 提交。
4. Participation 必须先 dry-run，错误 target 或旧 preview selector 返回 `participation_preview_stale`，只有当前用户对同一 preview 明确确认后才推进 Grant revision；旧 preview 不能重放授权。
5. 真实 FastMCP `list_tools()` 与 fallback `tools/list` 使用同一权威 schema。六工具递归检查无 `oneOf / allOf / anyOf / if / then`，每层 object 都有明确 `properties + additionalProperties=false`，每个 array item 类型明确，Registry 不含旧 observation 工具，`set_personal_permissions_tool` 不含 Progress Participation。
6. 实际 Application API 黑盒测试暴露并修复了两项仅靠单元测试无法发现的问题：规范化命令发送前必须重新计算 payload hash；Sidecar 不能在中央幂等 receipt 查询前抢先拒绝旧 Catalog CAS，否则“提交成功但响应丢失”无法安全重试。
7. Conversation Runtime 按真实 speaker role 投影事实：用户消息是 `owner_statement`，assistant final 是 `agent_progress_report`，summary、引用和转述保持 `context_only`。每条可靠事实消息生成 opaque evidence ref；每个业务 effect 必须引用实际支撑它的 ref。工程不信任旧投影自带的 evidence 标签。
8. 损坏编码在进入 LLM 前由工程事实门拒绝。包含典型 CJK 问号替换与乱码信号的消息不生成事实 evidence；整条 projection 没有可靠 owner / Agent 事实时不调用 LLM，直接形成 reason=`no_reliable_progress_evidence` 的 durable no-op。TypeScript `?.`、`??` 等正常问号不受影响。
9. Agent 报告可以形成任务理解、技术方案、执行计划、进度、阻塞、下一步和 `completion_claim`，并自动带 `agent_reported_progress` / `agent_reported_completion_unverified` 风险；它不能生成 Catalog 变更、正式 Verification Attestation 或 `done`。compact 与 Note 都返回 `progress_provenance`。
10. exact read 的非 search 操作接受客户端 schema 默认产生的空字符串 `query=""`，同时继续拒绝任何非空 query；MCP 客户端无需省略一个 schema 已声明默认值的字段才能成功读取。

本轮只运行任务路由相关回归，没有运行全仓：`test_public_project_work_progress_route.py`、`test_public_project_work_contracts.py`、`test_public_project_work_clean_cutover.py`、`test_conversation_runtime.py`、`test_public_project_work_application_api.py`、`test_public_project_work_control_store.py`、`test_mcp.py`、`test_llm_budget.py`、`test_setup_and_boundary.py` 共 431 项，全部通过。

### 21.1 真实成员窗口到负责人查询的闭环记录

本轮使用生产 Hook 已监听到的一条真实开发窗口，不把测试字符串伪装成成员事实。该窗口中用户下达任务，assistant final 报告具体实现、测试、阻塞和下一步；Route 从四条可靠 message evidence 形成唯一 Contribution `work-progress-observation_e2a0e0da73416b49598e`，中央为 Work Package `wp_9ea96ba60f383180d3c0` 生成唯一 `note_revision=1`。

实际抽取结果包括：

```text
任务理解：Route 2 占满公共 LLM 并发槽，Route 3 排队并耗尽启动窗口；Route 4 只是放大既有调度缺陷。
技术方案：并发槽公平分配、启动时计算截止时间、按 Route 公平切片、未执行 Route 延续调度。
完成进度：Agent 报告 Route 2 / 3 调度修复已完成，并声称 38 + 11、合计 49 项测试以及编译、diff 检查通过。
阻塞：服务尚未重启，缺少运行态复测。
下一步：重启服务并复测 Route 3 在共享调度和并发竞争下能否正常完成。
```

中央治理结果没有把“代码写完”误判为产品完成：Work Package 为 `blocked`、`review_state=conflict`、`verification_state=missing`，`progress_provenance.kind=agent_reported`，并明确 `agent_completion_unverified=true`；Catalog revision 仍为 1，没有产生 Attestation，也没有变成 `done`。

随后用全新 MCP 子进程完成黑盒反查：`tools/list` 只出现最终六个 Progress 工具，旧 Observation 工具不存在；`get_public_project_work_context_tool` 约 304 ms 返回 compact、完整 exact selector 与 submission selector，`read_public_project_work_item_tool(operation=summary, query="")` 约 259 ms 返回同一 Note revision 的完成内容、测试声明、阻塞、下一步、evidence 与未验证状态。负责人或未来 UI 因而可以先用 compact 掌握状态，再按需 exact read 细节，无需读取本机代码、数据库或原始聊天。

一次测试污染清理曾只移除 Generated 对象文件、遗漏 Commit Coordinator 的 active target / commit 控制行，导致中央 merge worker 持续返回 `retryable`。在严格删除同一批污染事务后，唯一可靠 Contribution 正常合并，专用 query generation 同步推进；后台 `process_pending` 现在还会把 merge / projection 异常类型与堆栈写入 Broker 日志，避免以后只看到超时而没有根因。

当前基座验收结论是：真实监听、事实抽取、中央治理、负责人查询和未验收边界均已闭合。后续产品化只需在同一六工具 Application API 上设计列表、详情、筛选、提醒与验收交互，不需要另建任务状态模型或第二套 writer。完整多人长期运行、正式 tester Attestation 与产品 UI 体验仍应按 19.8 / 19.9 持续做真实场景验收，但不再是当前 MCP 基座缺失能力。

### 21.2 2026-07-29 第二轮真实 1–4 验证暴露的问题与修复

第二轮从全新 Codex 窗口执行 1–4 黑盒流程时，公共项目、原子 Catalog、Participation 和查询均正常，但首次后台处理没有产生任何 Work Package Contribution / Note。中央 Catalog 已是 7 个 Feature、22 个 Work Package，Participation 已开启 `background_contribution`，30 天历史 inventory、重复快照折叠、有界 preview 与 triage 也都实际执行；失败不在“把 30 天全文交给 LLM”，而在本地 Source boundary：22 个 Work Package 在首次获权时被统一写成 reactivation，所有历史候选都早于该边界，因此 Work Package Extractor 根本没有获得 candidate batch。

根因是本地 snapshot 状态把“首次授权前已经看见 Catalog 中的 hot 任务”与“曾经监听、后来撤权或重新激活”混为一谈。最终规则已收口为：

1. 项目第一次获得一组 hot Work Package 时不建立 reactivation boundary，允许首次接管按既定 30 天 Source 候选边界做有界历史抽取；此前的空 snapshot 或尚未开启后台 Participation 的 hot Attention 不能改变这个语义。
2. 已经在监听其它 Work Package 后新增的 hot Work Package 必须从分配时刻建立边界，不能读取新分配前的历史。
3. cold / warm 任务重新变 hot、已实际 active 后撤销 Participation 再恢复、以及已有 tombstone 的对象仍建立新的 per-Work-Package reactivation boundary；绑定文档同时要求新的授权 baseline。
4. 不保留旧 snapshot marker、兼容分支或污染状态迁移。第二轮真实运行已经写入的 22 个错误 tombstone 必须在下一次黑盒复测前通过干净 reset 清除，不能让生产逻辑猜测或修补历史错误状态。

同一次运行还发现 Catalog Proposal 噪声：多数 pending Proposal 的 target patch 与当前 Catalog 逐项相同。现在使用双层最终规则处理：本机在候选 snapshot 足以证明 resultant 不变时直接过滤，不创建 outbox；中央对全部允许字段再次以当前 Catalog 判断 resultant no-op，并把新提交或历史仍 pending 的纯 no-op Proposal 终结为 `proposal_state=no_op`。`no_op` 行继续保留 proposal ID、payload hash 和幂等回执，用于响应丢失后的安全查询，但不进入 pending Proposal、Pending Clarification 或 Catalog revision。

本轮只运行并通过三个任务路由相关测试文件：`test_public_project_work_progress_route.py`、`test_public_project_work_control_store.py`、`test_public_project_work_application_api.py`，没有运行全仓。回归覆盖首次授权前已有 hot Attention、首次接管、later assignment、cold / revoke reactivation、绑定文档 baseline、本机 no-op 过滤、中央 no-op 持久化与幂等回执。下一次真实验收仍必须在干净 reset 后确认 Work Extractor 实际被调用、中央 `Contribution > 0`、`Note > 0`，并由负责人通过 context + exact read 看到真实任务理解、完成进度、阻塞、下一步和未验证完成边界；自动化通过不能替代这项黑盒结果。

### 21.3 2026-07-29 第三、四轮验证的错误归属与跨窗口状态修复

第三、四轮真实验证确认中央 Work Package Note 保留完整 immutable revisions 是预期设计，revision 数量本身不是异常。真正的问题是旧代码把无关历史窗口写成了任务 Contribution：Source `history_bdd3a8e2860034848c37` 的 triage reason 已明确说明其内容属于 Design Route，却仍因 revision、no-op、权限、性能等通用实现词被放行并默认绑定到 Work Package `wp_55bcb3b53d00cf25cf9c`，使“Design Route 不再保存完整 revisions 正文链”等内容进入任务进度 Note，产生无效 revision 和假 conflict。

最终修复不删除 revision 机制，而是在写入前关闭错误归属：

1. 历史 triage 同时读取当前 hot Work Package 的 ID、title、aliases、目标边界和父 Feature 边界；任务进度结果必须返回候选内 `matched_work_package_ids`，明确属于其它 Route、其它产品或候选外任务时不得取得 affinity。
2. affinity 写入唯一 history-preview projection coverage，catch-up / live 继续继承；Work Extractor 有 affinity 时只能读取这些对象，无 affinity 时只有逐字命中 ID、完整 title 或 alias 才可进入，彻底删除“最相似 top K 即默认归属”的路径。
3. 负责人 Catalog Proposal 不是任务 affinity 的例外或替代品，而是独立的 `catalog_proposal_candidate` 通道：只有认证 maintainer、active background participation 和 owner 本人明确 Catalog 变化时可进入 Catalog Extractor；Catalog-only 历史不得进入 Work Extractor，普通成员与 Agent 报告不能打开该通道。
4. Conversation projection profile 直接 clean cutover 到 `public-project-work-progress.v2`；没有 `.v1` 兼容读取、双写、迁移器、fallback 或 feature flag。

同轮还确认旧窗口状态长期并存会让负责人永远看到已经失效的 blocker、阶段和下一步。中央现按最终连续状态通道派生 current：同一成员、同一角色的 `conversation_window` 与 `authenticated_mcp` 各自跨 source ID 按 `source.occurred_at` 前进 `observed_stage / blocker_delta / next_action_delta / completion_claim`；迟到但发生时间更旧的窗口不能压回状态。被替代 Contribution 仍完整保留在 Ledger、Evidence、Note 审计和 immutable revisions 中，但旧 blocker / next action 不再显示为当前事实。不同成员、角色、source kind 和不同绑定开发文档继续独立并存并形成真实 conflict，避免把修复做成过度折叠。

本轮只运行任务路由直接相关的四个完整专项文件，没有运行全仓：`test_public_project_work_progress_route.py` 87 项、`test_conversation_runtime.py` 77 项、`test_public_project_work_control_store.py` 113 项、`test_public_project_work_application_api.py` 3 项，共 280 项全部通过。覆盖 Design Route 候选外拒绝、affinity 越界关闭、负责人 Catalog-only 历史、普通成员 Catalog 越权拒绝、Catalog-only 不进入 Work Extractor、同 actor 新窗口替代、迟到旧窗口不回退、旧 Ledger 保留以及不同绑定文档真实冲突。

旧代码已经写入的错误 Contribution 与 Note revisions 属于现有测试数据，clean cutover 不自动重写或猜测删除不可变历史。安装 / 重启新代码后，要验证修复必须由用户明确执行一次干净测试数据 reset，再重新跑 1–4 黑盒流程；本轮代码修改没有擅自清理中央数据。

### 21.4 2026-07-29 Route 4 前台抢占后的持久任务释放

第五轮真实运行确认 Route 4 已能建立 22 条 Attention、接管 13 个历史来源并形成 Conversation Projection，但前台窗口在历史 triage LLM 执行期间恢复活跃后，已领取的 5 条 binding 继续保持 `running`，直到 5 分钟 lease 过期并由后续 drain 回收。该问题只属于 Route 4 自身的领取后清理，不改变窗口调度、后台唤醒或其它 Route 的产品语义。

Route 4 现统一闭合四类被抢占任务：

1. Route job 在 adoption 与权限准备完成后才领取；批次中断时，已完成 job 保持 terminal，当前和后续仍持有 lease 的 job 携带最新 cursor 立即回到 `retryable`。
2. History triage 在存在当前获权 Work Package 候选或 maintainer Catalog 通道后才领取；中断时仅把未 commit 的 binding 释放为 `pending`，已经提交的 affinity / rejected 结果不回退。
3. Conversation Projection 中断时立即释放 source processing unit，同时保留已验证 LLM shard、本机 processing effect、durable no-op 与 outbox。重试先读取同一 processing unit receipt，只补 Conversation cursor commit，不重复调用 LLM 或产生 Contribution。
4. Progress outbox 在中央提交前被中断时立即进入 `retryable`；提交请求可能已经到达中央时进入 `awaiting_receipt`，下次必须先按 message ID 与 payload hash 查询 terminal receipt，禁止盲目重发。批次内尚未开始的 outbox 同步释放。

这些都是既有最终状态的确定迁移，没有新增 schema、兼容分支、迁移器、双写、feature flag 或中间产品。该轮 Route 4 完整专项 `test_public_project_work_progress_route.py` 共 93 项全部通过；另定向通过 Conversation Runtime 的 processing continuation、projection batch heartbeat、owned release 和 final commit fence 4 项，没有运行全仓或 Route 2/3 测试。

### 21.5 2026-07-29 Route 4 窗口级 episode clean cutover

上层通用调度与 Route 2 / Route 3 已完成窗口级静默改造后，复核确认 Route 4 使用的 `public-project-work-progress.v2` Conversation Projection 本身已经携带 `governance_slice_id / origin_window_id_hash / activity_generation / cursor_upper_bound / work_episode_ref`，公共 Runtime 也已支持 exact / excluded origin 的 due、claim、release 和 frozen high-watermark 校验。Route 4 不缺新的 episode 存储，缺的是 Route 层仍在用旧的工作区消费方式：静默 marker 被当作普通 wake，随后无条件 workspace reconcile；route job、history triage 和 projection claim 均未贯穿 window selector；领取后的 guard 也无法只抢占来源窗口。

最终实现只做一次 clean cutover：

1. Route 声明 `durable_window_partition_aware`，durable drain 接受 exact / excluded origin selector。generation > 0 的可靠 live work 按 origin 分区；generation 0 history、绑定文档、中央 outbox 和其它 workspace maintenance 保持 detached。
2. 长时静默 Route job 原样保存无正文的 producer envelope，并以 `owner + workspace + window + activity_generation + inbox_ref_id + inbox_high_watermark` 幂等。消费该 job 时重建同一通用 ContextEvent，调用 Conversation Runtime 的 `governance_event` exact reconcile；`conversation_slice_available=false` 形成 no-op coverage。静默 job 永不调用无 selector 的 workspace inventory。
3. 只有 `workspace_enabled / workspace_opened / service_reconcile / explicit_refresh` 可以合并请求一次 workspace reconcile。session、input、assistant final、turn、compaction 和 end 等安全增量由通用 Conversation Inbox 在 Route 分发前统一捕获，Route 4 不再订阅这些高频事件，也不为它们建立 wake job；首次 30 天历史发现由维护事件推进，窗口静默只治理本窗口新片段。
4. route job、history triage 与 Projection 的 due / claim 全部接受 scheduler 给出的 excluded origins；LLM 前后与 commit 前绑定 exact origin guard。某个窗口恢复时只释放该 origin 尚未提交的 claim，其它 origin 和 detached work 继续。
5. Projection effect 仍直接形成 Catalog Proposal 或 Work Package Contribution；不同窗口命中同一 Work Package 时不加本地 semantic merge 或双写。中央现有 actor / role / source-kind current status channel 与 `occurred_at` 顺序负责防止迟到旧窗口回退阶段、blocker、next action 和 completion，完整 Ledger 与 immutable Note revisions继续保留审计。
6. 不新增 schema 版本、中间状态、兼容读取、fallback、feature flag 或迁移器；旧的无条件 workspace reconcile、工作区级 claim、未知 Hook wake 吞掉以及 Projection 逐项释放路径直接删除。非最终订阅的残留 durable job 只会终态拒绝，不会重试或重新获得旧语义。专项测试必须覆盖 sibling window 继续、origin 恢复精确释放、相同 frozen cursor 幂等、no-slice no-op、workspace maintenance 与 silence 不串线、history generation 0 不误排除、文档 / outbox 不受窗口影响，以及迟到状态继续由中央正确收敛。

本轮自动化验收只覆盖 Route 4 及其直接公共契约：`test_public_project_work_progress_route.py` 100 项、`test_public_project_work_clean_cutover.py` 5 项，以及公共窗口分区 / Conversation Runtime / 中央跨窗口 current-state 的 10 项定向用例，共 115 项全部通过。Route 4 完整专项验证事件订阅、producer envelope、窗口幂等、exact / excluded selector、同 origin 部分完成后的精确释放、Hook 关闭下的 no-slice 闭环、history generation 0 detached、Projection effect / outbox 保留，以及生产 evidence / effect validator / Contribution builder / durable outbox / receipt replay；公共 Runtime 定向验证 frozen high-watermark、不可变 slice、原子 release 和 sibling lease；中央定向验证同一成员跨窗口状态前进与迟到旧窗口不回退。未运行全仓，也未运行 Route 2 / Route 3 完整测试。

这些自动化证明的是窗口边界与 Contribution 工程链路，不把手工 Runtime fake 或固定 LLM effect 误称为真实语义抽取质量。安装并重启新代码后仍应使用一个真实成员窗口完成一次黑盒验收：让窗口静默，确认真实 LLM 抽出正确的 progress、blocker、next action 与 source，中央形成 Contribution / Note，再由负责人通过 Progress MCP compact + exact read 看到同一结果；这项运行态结果应追加到本节，而不能由单元测试替代。

### 21.6 2026-07-31 真实负责人查询暴露的状态表达缺口

真实窗口在中央 9 条 Contribution、6 份 Work Package Note、9 个 Note revision 和 7 份 Feature Progress 已全部发布后，负责人仅通过 MCP 提问“任务进度路由这个功能做得怎么样了”。查询本身耗时约 4 分钟，最终却回答“设计与任务建模已展开，但代码实现尚未完成”。该答案与中央事实不符：至少 4 个 Work Package 已有 `completion_claim=true` 的 Agent 实现完成声明，只是尚无正式 Verification Attestation，准确结论应是“多项实现已报告完成，等待正式验证，同时仍有运行态缺陷”，而不是“尚未进入代码实现”。

本次错误由 Route 4 查询产品面共同造成，不归咎于模型措辞：

1. 对 Workstream 的 50 项查询实际命中了完整子树，但每个对象同时附带 Composer 专用授权句柄，单次 MCP 输出膨胀到约 8 万字符并在中间截断；AI随后只能拆成多个 formal status 查询。
2. `done / in_progress / blocked` 只表示正式状态。AI把 `done=0`、`verification=missing`、dependency blocked 合并推断成“代码未实现”，而返回结构没有提供机器可见的状态语义阻止该推断。
3. Work Package compact 的 summary 只有 Catalog `goal_and_boundary`；真实 Note 中的 observed stage、completion claim、最新 progress、当前 blocker 和 next action 必须再 exact read 才能看到。AI只读取了首个规划类 Work Package，并用其 `catalog current_stage=planning` 代表整个 Route。
4. 查询响应没有完整匹配集合聚合、分页 completeness 或 next cursor。被截断的一页和状态筛选的空结果看起来都像“全量事实”。

最终修复直接收口查询基座，不建立 UI 专用状态或兼容版本：

- Work Package projection compact 写入正交 `delivery_state`，明确 formal status、implementation status、completion claim provenance、verification、Catalog stage、observed stage 和 blocker reason type，并提供有界 latest progress / current blocker / next action。
- Feature compact 与顶层 `query_summary` 聚合直属或完整匹配 Work Package 的正式状态、实现完成声明、待验证、真实 blocker 和依赖 blocker数量。Workstream 精确过滤因而能在第一页直接回答整体状态。
- context query 使用 generation-fenced 签名 cursor，响应声明 `matched_total / returned_count / has_more / next_cursor`；旧 generation 或变化后的 query / filters / page size 必须 stale。
- 普通 Progress 查询默认不附带 Composer source handle；只有调用方显式请求时才为当前有界页生成。查询单页上限固定为 20，避免再次以 50 个完整 selector 和 handle 制造不可消费输出。
- `status_semantics` 明确要求 AI先回答“实现到了哪里、还缺什么、为何尚未正式 done”，禁止从缺少 Attestation、依赖 blocked 或 Catalog planning stage反推未实现。
- 专用查询索引保持唯一最终契约 `public_project_work_index.v1`，但 clean cutover 到 generation 内唯一的 `query-index` 派生形态。中央首次读取现有正式 generation 时只从 Control Store 与 current heads 重建同 generation 的当前索引并清理旧位置的派生文件；不改 Catalog、Contribution、Note、Attestation 或 selector 的业务事实，不读取旧 compact、不双写、不保留 fallback，也不为这次字段增加中间 schema 版本。

### 21.7 2026-07-31 使用端复核遗留项的 Route 4 归属与收敛

本轮结合中央正式数据、本机 Route 4 Control Store 和最终源码复核使用端代码 Review 的遗留项。`public_project_work_index.v1 / v2` 反馈已过时：当前唯一最终查询契约就是 `public_project_work_index.v1`，源码没有 v2；generation 内 `query-index` 是 v1 的唯一派生落盘形态，不新增 schema 版本或兼容读取。22 个 Work Package 由 gz1270 同时开发、测试和验收、Reviewer 为空，以及 Verification Policy 相似，均是负责人初始化 Catalog 时明确提交的业务数据，Route 不擅自强制职责分离。`bound_development_document_refs=[] / document_sources=0` 说明这轮黑盒测试只验证了聊天来源；绑定文档必须由 Catalog 显式授权，Route 不能自动扫描或猜测绑定任意本地文件。

真正属于 Route 4 的问题收敛为四项：

1. 本地 Catalog no-op preflight 过去按 workstream / feature / work package 三个字段全等寻找任何对象。真实 Work Package Proposal 的 target 只以 `feature_id + work_package_id` 定位，而 snapshot 候选还携带非空父 workstream，导致 32 条角色完全相同的 patch 没在本地过滤，中央才全部终结为 `no_op`。最终对象身份改为 Workstream=`workstream_id`、Feature=`feature_id`、Work Package=`feature_id + work_package_id`，随后才比较 resultant fields；中央 no-op 仍是最后一道权威防线。
2. 首次接管原顺序是“已有 Projection -> history triage -> outbox”。triage 新建的 history-preview Projection 必须等待下一轮，真实运行从 adoption boundary 到首条 Contribution 约 12 分钟、首份 Note 约 17 分钟。最终链路在 triage 产生新 Projection、预算和 deadline 仍允许时，同轮处理最多一个并立即 drain outbox；既有 Projection 仍优先，剩余历史仍 durable continuation。Progress provider 硬超时收紧到 110 秒，Route 完整启动 runway 为 115 秒，避免与约 125 秒维护窗口贴边。
3. 中央 Delta / query compact 已计算 `blocking_dependency_ids`，但正式 Note 只显示 `Overall status: blocked`。最终 Note 新增 Dependency status，列出声明依赖、当前未 done 依赖，并把 blocker 集合纳入 Note 输入；依赖状态变化会刷新下游 Note，即使下游 formal status 仍保持 blocked。
4. Note 的 `Current stage` 实际来自 maintainer Catalog，而非成员执行事实。最终正文改为 `Catalog planned stage (maintainer-authored)`，并明确它不是 observed execution stage；当前执行阶段继续只展示 Contribution current heads 的 `Observed stage facts`。

图中 Route 2 同时存在“进度状态治理 Route”和“公共项目工作进度 Route”两个 active 设计资产，不表示 Route 4 同时运行两套路由。前者是泛化旧方案，后者已明确收敛为公共项目专用最终方案；缺口属于 Route 2 canonical identity / supersedes 合并。本文件已声明唯一 design object key 与历史别名，Route 4 不修改 Route 2 代码、不直接编辑中央 generated 数据，也不增加旧 route scope 兼容层。

本轮只运行 Route 4 专项：`test_public_project_work_progress_route.py` 102 项、`test_public_project_work_control_store.py` 114 项、`test_public_project_work_application_api.py` 与 `test_public_project_work_clean_cutover.py` 合计 10 项，共 226 项全部通过；没有运行 Route 1–3 或全仓测试。回归直接覆盖真实四角色 no-op patch、triage 后同轮 Projection / outbox、110 / 115 秒预算、Note 阶段权威标签、依赖阻塞显示和依赖 done 后的下游 Note revision 更新。pytest 临时目录已在验收后删除，未修改现有 `shared-context.team.env`。

### 21.8 2026-08-04 Priority Entry Closure v2 与使用端 Work Facts

真实 R401 数据暴露了旧 `actionable root` 把依赖图入口和 formal actionability 混为一谈：唯一无未完成前置依赖的 Work Package 因 reported blocker 被排除，随后旧实现又按稳定 ID 选择一个与根证明无关的 active item。最终实现一次性 clean cutover 到 `public_work_query_closure.v2`：

- 只保留 `dependency_root_count / dependency_root_ids`；依赖根按“未完成、非终态、无未完成 Catalog 前置依赖”计算，formal blocked、reported blocker、权限和 Verification 不改变根资格。
- 删除 `actionable_root_*` 和 active-item fallback。零根或多根只返回 proof-bound 负结论与 0 正文；唯一根才返回一个 compact item 和完整 Exact Selector。
- Closure schema 进入 Focus / Work View fence，旧 v1 Token 不得通过 `not_modified` 复用。
- Assist transport 当前唯一契约为 request v6 / response v5、continuation v2 与 cursor payload v5；Cursor 必须带 `public_work_query_baseline.v1`，续页必须以 `baseline_mode=recheck` 携带同一 authority fences、完整 Query Baseline、单调 offset 和 rolling prefix，旧 request v5 / Cursor v4 不兼容读取。
- Route 4 的 `delivery_state / delivery_summary / query_summary` 由使用端分别编译成 Work Package、Feature 和聚合 typed Work Facts；缺字段、未知字段、非法类型、超长、超量或 Selector / digest / Token 不一致均 fail closed。
- Query Summary v2 只建立一个 source-bound aggregate Binding；普通状态问题与 Priority Entry 都由 Answer Closure 决定能否直接回答。pending、partial、invalid 或 authority / digest 不一致不能进入 `answer`；`exhaustive` 的 query page、Feature summary、notable references 或正文任一截断也必须保持 open。`bounded` 可以交付带 truncation 标记的代表项，但必须保留“代表项不能当作完整列表”的边界。
- `allowed_next_actions` 只表示权限能力，不能取第一项冒充 Next Best Action。最终文字、列表、表格或图示仍由 Agent 根据问题与 Host 能力决定，Route 4 不生成固定 UI 文案。
- 使用端 checkpoint 唯一接受 `assist_checkpoint.v6` 并只返回 `assist_checkpoint_result.v5`；`consumption_request.output_use` 与 `result_extent` 都是必填闭合枚举，任何非 v6 输入与关键词式 full-catalog 判定都不兼容。Priority Entry 为 `bounded`，只有最终答案逐项完整枚举授权匹配对象才是 `exhaustive`；`exhaustive` 下任何分页、子摘要、代表项或正文截断都必须 fail closed。`output_use` 只描述交付用途，不改变 Route 4 的查询范围、权威或完成门；它不进入 Intent / Binding applicability，但进入幂等 payload 与 Ledger / Usage Receipt 审计。Result v5 的 `active_modes / mode_updates` 必须继续保持“当前可用”和“显式状态变化”的分离。
- 直接后继同时返回 lifecycle、依赖门解除和实际可行动性；负结论绑定完整 authority fences。解除一条依赖不能被消费端概括成“立即解锁”，旧 closure selector/facts 也不能跨 clean cutover 复用。

上一轮在当时的 clean-cutover 上独立重跑 567 项相关确定性测试并全部通过；它覆盖的是历史 v5 / v2 / v4 transport、rolling prefix、Query Summary v2、三类 typed Work Facts、完整 authority selector、同 query-view reported blocker、successor gate、bounded 代表项、exhaustive fail-closed、Hook 低干扰、持久化和 MCP 交付契约，只保留为旧契约回归证据。

当前唯一 transport 已切换为 request v6 / response v5、continuation v2 与 Cursor payload v5。`R401-v6-final2-20260804 → R402-v6-final2-20260804 → B02-v6-final2-20260804` 已在同一 ephemeral session 依次通过：R401 恰好一次 Assist 且 0 普通 Catalog / 独立 Exact Read / 本地命令；R402 直接复用窗口记忆且 0 MCP；B02 恰好一次 `replan + watch_delta`，返回 `not_modified + satisfied_by_valid_binding`，0 Envelope、0 Application View、0 Exact Read 和 0 Ledger 增量。因此 R401、R402 与 B02 的无变化半场按当前契约为 `PASS`；B02 有变化 Delta、R403 语义准入、R404 混合状态聚合仍各自按使用端验收方案单独复验，不能由这组三轮倒推通过。

### 21.9 2026-08-06 使用端聚合交付复核

Feature 与 Query Summary 的消费投影已补齐并固定为正交事实：`implementation_reported_complete`、`verification_pending_after_completion_claim`、`implementation_in_progress`、`reported_blocker`、`waiting_on_dependency`、`verification_failed`、`no_progress_observed` 与 `formal_done` 可以同时成立，不能相加当作总数，也不能据此推导未定义的完成率。每个聚合摘要保留 observation coverage；Feature、Workstream 或 notable 列表发生分页裁剪时显式标记 `truncated`，`exhaustive` 未闭合前不得回答“完整列表”。一个 Query Summary 只产生一个聚合 Binding，代表项不各自制造 Binding。

使用端 Agent Delivery 只接收可组织成人话的 typed facts、动作和边界，隐藏 selector、token、proof、revision、完整 Binding 与内部诊断字段；最终表达形式仍由 Agent 自主选择，不在 Route 4 写死 UI。相关 Feature / Work Facts、Delivery Projection、聚合 Binding、MCP 与 Interaction Guidance 定向回归已通过；真实混合状态 Fixture 仍需补齐后再进行 R404 黑盒验收。
