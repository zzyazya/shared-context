# 公共项目任务进度 Route

> route_scope：`public_project_task_progress`
>
> 当前状态：全新设计稿，待产品 / 技术 Review
>
> 必读原则：`路由设计原则与落地清单.md`
>
> 事件事实源：`../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md`
>
> 目标实现位置：`shared_context/plugin/routes/public_project_task_progress/`

本 Route 只治理公共项目中已经进入项目关注范围的具体协作任务。它不治理私人项目，不发现或监听任意任务，也不从个人活动量推断进度。

本文只定义 Route 如何理解和治理已登记事件。事件名、payload、节流、生产器状态和正式订阅矩阵仍以 07 为唯一事实源；本稿中的订阅在 Review 通过后再同步到 07 和代码级 `EventDefinitionRegistry / RouteRegistry`。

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
| 低心智 | 成员正常聊天、开发和维护既有任务文档，不要求每次主动填报或维护结构化字段。 |
| 低感知 | Hook 只捕获安全引用和增量；抽取与合并在后台异步完成，不阻塞 Agent，不频繁询问成员。 |
| 统一跨 Agent 入口 | 不安装个人 Rule / Skill；后台 Resolver 保底提取，统一 MCP 给当前 AI 提供项目工作上下文和最小澄清。 |
| 治理最终收敛 | 前台事件只登记新游标、文档 revision 或证据引用；后台按空闲、容量和维护周期逐步治理。 |
| 使用端快速且准确 | 工程先按 public project、feature_id、work_package_id、人员、里程碑和依赖筛选，LLM 只处理 top K 候选，不扫描全部功能。 |
| AI 优先 | AI 理解自然语言中的任务归属、阶段变化、阻塞和下一步；工程控制项目身份、任务集合、人员、权限、revision 和完成门。 |
| 窗口级处理 | 聊天窗口是历史治理和稳态增量的处理单元，优先使用 Agent 原生摘要、用户输入和 turn 最终回答，不机械回放每条消息。 |
| 有界回补 | 公共项目首次接管只回补 adoption boundary 之前滚动最近 30 天、且能确定绑定到当前公共项目和相关 Work Package 的材料；更早内容不自动治理。 |
| 增量处理 | 稳态只处理上次成功游标之后的聊天增量和绑定任务文档的新 revision，不重复分析整个窗口或文档。 |
| 内容自然表达 | 核心进展、阻塞和下一步保留为简洁自然语言；只把身份、关系、状态、验证门、版本和权限结构化。 |
| 本机先行 | 原始聊天、任务文档和测试材料只在本机授权范围内读取；中央只接收治理后的任务贡献和安全证据摘要。 |
| 具体责任准入 | 只治理 Work Catalog 中的 Work Package。页面、文件、代码步骤和 Agent 待办默认留在 Execution Plan，不能自动膨胀成公共任务。 |
| 检索价值与生命周期 | 只有会影响团队同步、协作、测试或决策的变化才形成正式进度；普通实现噪音不入库。 |
| 来源与对象分离 | 聊天属于某 workspace 只证明可以读取，不证明内容属于某个 Feature / Work Package；归属必须有独立 binding evidence。 |
| 生命周期与关注分离 | 静默只降低 freshness 和本地 attention，不改变完成、取消或替代等业务事实。 |
| 成本与对象数解耦 | 单 Route + Attention Index + top K；禁止为每个任务建立 watcher、timer 或独立 LLM 流程。 |

---

## 3. 上游前提与权威事实

### 3.1 两条处理分支的前提

整个 Route 的共同硬前提只有一个：项目已经由负责人显式确认为 public project。通过后再按 actor 和材料进入两条分支：

```text
catalog_governance
  - actor 是当前 public project maintainer；
  - 可以从负责人自然交互建立或更新 Work Catalog Proposal；
  - 不要求已有非空 Attention Set，也允许从 catalog revision 0 开始。

work_progress_governance
  - Work Catalog 已经可用；
  - 当前用户存在 hot 且 contribute / verify 的 Local Attention Set；
  - 只治理这些 Work Package 的内容和进度。
```

不满足对应分支时返回 no-op 并记录安全原因：

```text
not_public_project
work_catalog_unavailable
no_relevant_work_packages_for_current_user
actor_not_project_maintainer
```

Route 不把 private project 自动提升为 public project，不从普通成员聊天中直接创建 Feature / Work Package，也不为了产生内容扩大关注范围。普通成员没有 Attention Set 时完全不治理；maintainer 即使暂时没有具体 Work Package，也可以通过 catalog_governance 分支自然建立项目工作结构。

### 3.2 Public Project Work Catalog 不是总览文档

Work Catalog 是本 Route 的上游权威索引，不是一份需要把全部功能平铺出来的 Markdown 总览。它优先来自：

1. 已授权任务系统中的项目任务和 revision。
2. 项目负责人登记的官方排期 / 任务计划。
3. 官方里程碑、人员分工和测试 / 验收计划。
4. 负责人在自然聊天或项目流程中明确提出的功能、责任分工和临时协作任务。

项目负责人只需要登记官方来源，或在日常协作中明确功能和分工，不需要维护复杂表单。AI 可以从官方排期和负责人明确表达中理解 Feature、Work Package、阶段和人员；工程必须校验来源身份、稳定引用和 revision。无法稳定识别的条目留在目录治理 pending，不下发本地监听。

Catalog 只保存用于检索、订阅和绑定的薄条目：

```text
标识、标题、目标和边界
里程碑 / 版本 / 模块 / 时间窗口
负责人、参与人、reviewer、tester
依赖、状态、新鲜度和最近变化时间
绑定任务文档和 Verification Policy 引用
catalog revision 和 lifecycle
```

负责人默认看到的是由 Catalog 派生的活跃总览，例如活跃 Feature、阻塞、待测、测试失败和本周变化。大项目不一次加载全部功能；使用端按里程碑、模块、负责人、状态、时间窗口和最近变化查询。已关闭 Feature 进入历史索引，除非查询否则不进入默认上下文。

Catalog 随官方计划增量演进，每周新增功能或多个功能并行只产生新的 catalog revision，不要求重写全项目总览。

### 3.3 Workstream 与 Feature

Workstream 是可选目录分组，用于大项目按产品域、版本或工作流组织并行 Feature。它没有成员 Contribution、完成百分比或独立进度 Note；其状态完全由子 Feature 派生。

Feature 表示团队共同关注的功能或交付目标。每个 Feature 至少包含：

```text
project_id
workstream_id             # 可选目录分组
feature_id                 # 外部稳定 ID 优先；没有时由 Catalog 层生成并持久化
title
goal_and_boundary
area / milestone / release
planned_start / planned_end
coordinator_user_id
participant_user_ids[]
work_package_refs[]
dependencies[]
feature_verification_policy
catalog_revision
lifecycle: active | paused | completed | cancelled | superseded | archived
```

Feature 的粒度不由标题决定。一个对象只有能够独立说明交付目标、协作边界和验收条件，才适合作为 Feature。例如“AIMC2 开发”如果包含多个可独立交付和测试的能力，它只是 Workstream，下面应继续拆成多个 Feature；如果本身就是一个边界清晰的交付，则可以直接作为 Feature，不强制额外增加 Workstream。

### 3.4 Work Package

Work Package 是 Feature 下可独立交付和验证的责任边界。每个 Work Package 至少包含：

```text
project_id / feature_id / work_package_id
title
goal_and_boundary
primary_owner_user_id
contributor_user_ids[]
reviewer_user_ids[] / tester_user_ids[]
planned_start / planned_end
stages[]
dependencies[]
bound_development_document_refs[]
verification_policy
catalog_revision
lifecycle: active | paused | completed | cancelled | superseded | archived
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

普通成员的候选不能直接扩张公共 Catalog。负责人明确表达或官方计划更新可以在 AI 抽取和工程校验后形成 Catalog revision；普通成员发现的新范围进入低打扰候选，等待负责人流程或后续官方计划吸收。

### 3.6 来源优先级

| 事实 | 权威来源 |
|---|---|
| Feature 的目标、范围、优先级和排期 | 项目负责人、官方计划或任务系统。 |
| Work Package 的责任边界和人员 | 官方分工、负责人明确表达或任务系统。 |
| 具体实现内容、Execution Plan 和当前开发进展 | 对应成员的本机 AI 交互和绑定开发任务文档。 |
| 评审结果 | Catalog 指定的 reviewer。 |
| 测试 / 验收是否通过 | tester、CI 或授权 Verification Resolver。 |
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
统一 shared-context MCP
统一 user_id 和项目角色
public project identity
中央 Work Catalog revision
各 Agent 本机 opaque SourceRef、cursor 和 content hash
```

Rule / Skill 不作为主入口，原因是它们需要逐用户、逐 Agent 安装和升级，而且不能保证旧窗口、后台 Agent 或其它客户端始终加载。MCP Tool Description 可以提示当前 AI 使用项目工作上下文，但也不能保证每次都被调用，因此正式产品采用双链路：

```text
后台观察与抽取：保证负责人在任意 Agent 的自然表达不会因为没有调用 MCP 而丢失。
前台 MCP 上下文与澄清：让当前 AI 及时获得 Catalog、完成明确更新并只追问真正缺失的信息。
```

### 3.9 后台 Maintainer Conversation Extractor

负责人在 public project workspace 中的自然交互可以成为 Catalog 权威输入。Hook / Resolver 只捕获本机安全窗口增量；后台 `MaintainerConversationExtractor` 在工程确认 actor 是项目 maintainer 后，识别：

```text
新增或拆分 Workstream / Feature。
Feature 目标、边界、优先级、排期和依赖变化。
Work Package 的责任边界、primary owner、协作者、reviewer 和 tester。
暂停、恢复、取消、替代或范围调整。
测试 / 验收要求和项目级决策引用。
```

输出是带来源的 `WorkCatalogProposal`，而不是由 LLM 直接写 Catalog：

```text
proposal_id
project_id / base_catalog_revision
actor_user_id / actor_project_role
source_ref / cursor_range / source_hash / occurred_at
change_kind
target_workstream_id / feature_id / work_package_id
proposed_patch
explicitness: explicit | inferred
missing_critical_facts[]
risk_flags[]
```

同一 `source_ref + cursor_range + source_hash` 幂等。工程校验角色、项目、base revision、对象身份和字段范围；中央按 proposal identity 和对象 revision 去重、合并和审计。原始聊天不上传中央。

### 3.10 MCP 前台交互入口

计划增加两个统一 MCP 工具，不要求用户理解或填写字段：

| MCP 工具 | 作用 |
|---|---|
| `get_public_project_work_context_tool` | 只读返回当前项目身份、用户角色、相关 top K Workstream / Feature / Work Package、最近 Catalog revision、pending proposal 和当前最关键的澄清事项。 |
| `submit_public_project_work_observation_tool` | 当前 AI 将本轮已经明确表达的功能、分工、范围或生命周期事实提交为结构化 observation；只形成 Proposal，仍经过工程 Policy / revision / binding 校验。 |

`get_public_project_work_context_tool` 建议返回：

```text
project / maintainer role
catalog_revision
relevant_work_items[]
pending_catalog_proposals[]
pending_clarifications[]
assistant_action: continue | ask_one_question | submit_explicit_observation
missing_critical_fact
suggested_question
must_not_ask_fields[]
```

MCP Tool Description 统一提示各 Agent：在 public project 中讨论计划、分工、范围、暂停、恢复、取消、测试或完成时，优先读取项目工作上下文。即使当前 AI 没有调用工具，后台 Extractor 仍会最终处理窗口增量。

### 3.11 渐进完整，不要求负责人离线整理

系统只在缺失事实会阻止当前正确动作时提问，不要求负责人一次补齐完整任务：

| 阶段 | 最低需要的信息 | 暂时不要求 |
|---|---|---|
| 建立 Feature candidate | 公共项目归属、大致目标、可靠来源 | 完整排期、全部成员、完整测试计划 |
| 进入 active Catalog | 可区分的 Feature 边界、负责人或至少一个 Work Package | 所有 Execution Plan 细节 |
| 下发成员 Attention Set | 成员身份和责任边界 | 成员具体技术方案 |
| 进入 `ready_for_verification` | Work Package Verification Policy 或明确待补标记 | 项目负责人重复描述开发细节 |
| 进入 `done` | 授权测试 / 验收结果 | 额外人工状态确认 |

澄清规则：

```text
一次相关交互最多追问一个当前最关键问题。
能从官方计划、已有 Catalog、成员 Note 或验证来源得到的信息不问用户。
非阻塞字段留在 pending，等待后续自然交互补齐。
多个相似 Feature、责任边界不明、重新分配语义不清时才询问。
不得把字段列表、表单或离线整理任务交给负责人。
```

`PendingClarification` 以 `project_id + target object + missing fact` 去重，可由任意 Agent 的下一次相关 MCP 上下文读取并自然询问；过期、已由其它来源补齐或对象离开 active lifecycle 后自动关闭。

### 3.12 明确表达与变更权限

负责人本轮自然语言已经明确表达的内容，本身就是 Catalog 变更的授权来源，不再要求二次点击确认：

```text
新增 Feature 或 Work Package。
明确某成员负责某个责任范围。
调整优先级、计划阶段或依赖。
暂停、恢复、取消或声明被其它对象替代。
```

以下情况只保留 Proposal 并由当前或后续 Agent 追问：

```text
存在多个同名或高度相似对象。
无法判断是在讨论假设还是实际安排。
只提到某成员，但没有可区分的责任边界。
重新分配、取消或替代的目标不明确。
普通成员提出超出自身 Work Package 的新范围。
```

负责人说“做完了”“应该结束了”只能形成 completion claim；没有满足 Verification Policy 时仍不能进入 `done`。负责人明确“不做了”可以进入 `cancelled`，明确“由新功能替代”可以进入 `superseded`，二者不伪装成完成。

### 3.13 跨 Agent 最终收敛

```text
任一 Agent 窗口产生安全增量
  -> 本机 Extractor 形成 WorkCatalogProposal / PendingClarification
  -> 权限允许时提交中央并生成新的 catalog revision
  -> 同设备其它 Agent 共享本机 runtime；其它设备和 Agent 拉取中央 revision
  -> 下一次 workspace open、MCP context 或 service reconcile 获得最新 Catalog
  -> 相同 proposal 按 source hash、proposal identity 和对象 ID 去重
```

跨 Agent 共享治理后的 Catalog、Proposal、澄清事项和 Work Package Note，不共享原始聊天。某个 Agent 没有前台调用 MCP 只影响交互及时性，不影响后台最终收敛。

---

## 4. 任务关注与本地订阅

### 4.1 Local Attention Index 与 Set

每个成员只接收与自己相关的 Work Package 薄切片。`Local Attention Index` 保存相关对象的最小身份、别名、中央 revision pointer 和关注状态；其中 `attention_state=hot` 的条目组成实际进入本机治理的 `Local Attention Set`。

每个切片项同时标记 `attention_mode`：

```text
contribute   # 本人可能提供开发、协作或协调的一手进展
verify       # 本人负责 review、test 或 acceptance
query        # 只需看到团队公开摘要，不读取本机来源形成贡献
```

来源包括：

```text
本人负责的 Work Package 或阶段。
本人作为 contributor 参与的 Work Package。
等待本人 review / test / acceptance 的 Work Package。
会直接阻塞本人工作的上游 Work Package 摘要。
项目负责人或协调人按角色需要看到的活跃 Feature 摘要。
本人或项目配置显式关注的重点 Feature / Work Package。
```

Attention Index / Set 由工程根据 Work Catalog、人员身份、依赖关系、项目角色和 lifecycle 确定，LLM 不能扩大。它们随 `catalog_revision` 增量更新；Work Package 关闭、人员移除、关注取消或进入 cold 后停止新的本地观察，并保留薄索引、必要审计和中央历史。

### 4.2 观察范围与查询范围分离

本地观察范围只包含 `attention_state=hot` 且 `attention_mode=contribute | verify` 的 Work Package。`query` 项只消费中央公开摘要，不触发本机聊天或文档治理；warm / cold 条目也不会参与日常窗口 LLM 匹配。成员可以在使用端查询依赖任务、Feature 和项目公开摘要，但“能够查询”不等于本机可以读取或分析其他成员的聊天和文档。

### 4.3 Work Package Binding Gate

聊天或文档进入治理前，必须从当前 Attention Set 中完成有界匹配：

```text
稳定 work_package_id / issue ID / bound document ref 精确命中；或
当前窗口已有已确认的 active work package binding；或
feature、分支、排期阶段、责任边界和人员关系提供组合证据，LLM 只能在工程给出的 top K 内选择。
```

只有 workspace 相同、主题相似、文件相邻或某人参与聊天都不足以建立 Work Package 绑定。无法区分相邻责任任务时保存短期本机 pending candidate，不更新公共状态，也不要求用户立即澄清。

---

## 5. Work Package Note 与向上聚合

### 5.1 Work Package Note

每个 `project_id + feature_id + work_package_id` 只有一份中央正式 Note 及不可变 revision：

```text
resource_type: public_project_work_package_progress
resource_id: stable_id(project_id + feature_id + work_package_id)
catalog_revision
note_revision
primary_owner_user_id
business_lifecycle
current_stage_id
overall_status
goal_and_boundary
current_understanding
technical_approach_summary
execution_plan
completed_work
current_work
remaining_work
blockers
dependencies
pending_decisions
next_actions
verification_summary
contribution_refs
evidence_refs
freshness
review_state
updated_at
```

`goal_and_boundary / current_understanding / technical_approach_summary / execution_plan / progress / blockers / next_actions` 以自然语言为主，用来保留成员真实开发细节。工程只结构化对象身份、人员、关系、状态、阶段、完成门、revision、来源和权限。

Execution Plan 可以随着成员与 Agent 的交互持续变化，但它是 Note 的内部内容。新增一个开发步骤不会自动增加 Catalog 条目或公共资源数量。

### 5.2 通用状态

Work Package 的具体阶段来自排期、责任分工和开发文档；跨项目只保留以下通用状态：

```text
not_started
in_progress
blocked
ready_for_verification
verifying
verification_failed
done
```

规则：

```text
开发者说“完成 / 写完 / 已提交”最多进入 ready_for_verification。
开发任务文档勾选完成最多进入 ready_for_verification。
Agent 回合、内部 Task、文件修改、构建成功都不能直接进入 done。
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

### 5.4 Feature Progress 与项目总览

Feature 不复制每个成员的完整 Note，只保存薄的派生状态：

```text
feature_id / catalog_revision / feature_progress_revision
business_lifecycle
goal_and_boundary
active_work_packages
status_by_work_package
current_stage_summary
key_blockers / cross_member_dependencies
ready_for_verification_items
feature_verification_summary
recent_material_changes
freshness / review_state / updated_at
```

Feature 状态由 Work Package 状态和 Feature Verification Policy 派生，不能用聊天活跃度或简单平均值计算。项目负责人默认读取 Feature 总览；需要细节时再展开相关 Work Package Note。项目总览继续按 Feature 派生，不重复保存另一套人工维护状态。

---

## 6. 完成门：测完才算完成

### 6.1 Verification Policy

每个开发 Work Package 必须具有完成门：

```text
verification_kind: automated_test | manual_test | integration_test | acceptance
required_checks[]
verification_owner_user_ids[] 或 verification_role
authorized_result_sources[]
pass_condition
```

开发 Work Package 必须有实际测试结果。非代码交付如果不存在自动化测试，也必须使用 Work Catalog 明确规定的验收方式，不能因为“没有测试”而自动完成。

Work Package 缺少完成门时：

```text
Work Package 可以正常展示开发进展；
最高只能到 ready_for_verification；
Route 标记 verification_policy_missing；
不能生成 done。
```

如果验证工作本身需要多人协作、跨多个周期或有独立交付物，可以在同一 Feature 下建立 `verification Work Package`；但“测试工作被创建或执行”仍不等于被测 Work Package 已通过。

### 6.2 可接受的 Work Package 完成证据

| 证据 | 能否产生 done |
|---|---|
| 与 work_package_id 精确绑定、覆盖 required checks 的 CI / 测试报告通过 | 可以，由工程验证来源、revision 和结果。 |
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
  -> 验证任务开始：verifying
  -> required checks 失败：verification_failed
  -> required checks 全部通过：done
```

后续发现验证结果被撤回、覆盖不足或对应 revision 已过期时，工程按 verification revision 重新打开到 `ready_for_verification / verification_failed`，记录原因，不能静默保留 done。

### 6.4 Feature 完成门

Feature 只有同时满足以下条件才能 `done`：

```text
Catalog 标记为 required 的 Work Package 全部 done。
没有未解决的阻断性交接或依赖。
Feature Verification Policy 要求的集成测试 / 端到端测试 / 验收全部通过。
验证结果绑定当前 Feature 和当前交付 revision。
```

某个成员 Work Package 完成，只表示该责任边界完成，不代表整个 Feature 完成。Feature 没有独立验证策略时，即使所有成员都声称完成，也最高停在 `ready_for_verification`。

---

## 7. 来源与材料

### 7.1 SourceRef

| SourceRef | 内容 | 边界 |
|---|---|---|
| `public_work_catalog_ref` | 公共项目 Feature、Work Package、排期、人员、依赖和验证策略 revision | 中央权威 compact 数据；本地不能改写。 |
| `maintainer_conversation_ref` | public project maintainer 的本机窗口 opaque ref、cursor range、actor role evidence | 只读取窗口级安全投影和未处理增量，用于 Catalog Proposal；不要求先绑定现有 Work Package。 |
| `work_package_bound_conversation_ref` | 当前用户本机窗口 opaque ref、cursor range、work package binding evidence | 只读取有界窗口投影和未处理增量。 |
| `bound_development_document_ref` | Catalog 明确绑定到 Work Package / participant 的开发任务文档 | 只读取新 revision 的相关片段，不监听任意文档。 |
| `verification_result_ref` | CI、测试报告、人工测试记录或验收记录 | 只通过授权 Resolver 读取完成门所需字段和摘要。 |
| `registered_design_decision_ref` | 已治理设计决策摘要 | 只作为 Feature / Work Package 范围、方案变化或阻塞依据。 |
| `registered_delivery_artifact_ref` | 与 work_package_id / feature_id 稳定绑定的交付物摘要 | 只能证明交付线索，不能替代验证。 |

### 7.2 Material

```text
WorkCatalogMaterial
  - 当前用户 Attention Set
  - feature / work package top K、责任边界、人员、依赖、完成门和 catalog revision

MaintainerCatalogMaterial
  - maintainer role evidence、窗口级安全增量和 base catalog revision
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
  - required check、result、tested revision、tester / system identity
  - authorized source、occurred_at、coverage

ExistingWorkPackageNoteMaterial
  - 当前 note revision、Feature compact state
  - 本次相关的有界 contribution、execution plan 和 evidence
```

原始聊天、完整文档、完整命令输出、diff 和测试日志不进入 ContextEvent，也不上传中央服。处理完成后只保留授权摘要、opaque ref、hash、revision 和 coverage。

---

## 8. 事件订阅提案

第一版不新增 Route 专用事件，复用现有通用事实事件。Review 确认后在 07 登记以下计划订阅：

| 已登记事件 | Route 内部行为 |
|---|---|
| `workspace_enabled` | 仅当 workspace 可确定匹配 public project 时固定 30 天接管边界；maintainer 可建立 catalog_governance 来源，普通成员只拉取自己的 hot Attention Set 和绑定开发文档。private project 直接 no-op。 |
| `workspace_opened` | 刷新 public project binding、用户项目角色、Work Catalog revision、PendingClarification 和本地 Attention Index / Set；恢复未处理增量。 |
| `agent_session_started` | 建立窗口来源绑定；maintainer 窗口可以进入 Catalog Proposal 候选，成员进度只在当前 hot Attention Set 中匹配 Work Package。 |
| `agent_user_input_observed` | HookCollector 先捕获本机 user delta；Route 登记新 cursor，分别供 maintainer Catalog 抽取和成员 work package top K 匹配。 |
| `agent_response_observed` | 捕获 Agent 最终回答增量；负责人分支提取功能、分工、范围和生命周期候选，成员分支提取任务理解、技术方案、Execution Plan、进展、阻塞、下一步和测试声明。 |
| `agent_turn_completed` | 标记窗口存在可治理增量，不因回合完成改变 Work Package 状态。 |
| `agent_conversation_compacting / compacted` | 优先保存和消费 Agent 原生摘要，避免机械回放长窗口。 |
| `agent_session_ended` | 将窗口剩余增量加入后台队列。 |
| `agent_document_candidate_changed` | 仅当相对路径命中 Work Catalog 中绑定的开发任务文档时登记新 revision；其它文档对本 Route no-op。当前默认 surface 只覆盖受支持的 Agent 修改 `.md / .mdc`，其它已绑定来源由低频 reconcile 按 revision 发现，不扩成文件系统监听。 |
| `agent_window_long_silence_observed` | 为 pending Catalog Proposal、Clarification 和 Work Package 材料提供低干扰治理机会；静默本身不改变业务 lifecycle。 |
| `service_reconcile` | 刷新 Work Catalog、项目角色、PendingClarification、Attention State、验证结果、归档 / tombstone 和失败任务；不扫描任意聊天或文件。 |
| `explicit_refresh` | 提高已绑定 Proposal、Work Package 材料、Note 和 Feature 聚合优先级，不扩大对象范围。 |

明确不监听：

```text
agent_task_created / agent_task_completed
agent_subagent_started / agent_subagent_completed
agent_tool_use_observed / agent_shell_command_observed / agent_mcp_tool_observed
agent_file_read_observed / agent_file_edit_observed / workspace_file_change_hint
agent_teammate_idle_observed
```

这些事件不能证明公共项目 Work Package 发生进展。测试结果通过授权 Verification Resolver 或已登记 artifact catalog 获取，而不是通过监听 shell、工具次数或文件变化推断。

---

## 9. 有界接管与稳态增量

### 9.1 首次接管

```text
确认 public project identity
  -> 拉取项目角色、Work Catalog revision、PendingClarification 和 Attention Index / Set
  -> 固定 adoption boundary、每个相关来源 bootstrap end 和 live high watermark
  -> 只枚举最近 30 天且能确定绑定到项目的 Agent 窗口
  -> maintainer 窗口进入有界 Catalog Proposal 回补，不要求先绑定 Work Package
  -> 普通成员窗口只在 hot Attention Set top K 内判断 work package binding
  -> 只枚举 hot Work Package 明确绑定的开发任务文档和验证来源
  -> 分片 backfill，历史结论只形成带 occurred_at 的贡献候选
  -> 消费接管期间增长的 catch-up range
  -> 追平后关闭全历史 inventory，进入稳态增量
```

30 天窗口不因材料稀少自动扩大。Work Package 已开始超过 30 天时，当前权威状态优先来自任务系统、绑定开发文档和已有中央 Note revision；更早聊天不静默回放。

### 9.2 稳态增量

```text
聊天：只消费 last_processed_cursor 之后的安全窗口增量。
绑定开发文档：只消费 last_processed_revision 之后的新 revision 或相关片段 hash。
验证来源：只消费新的 result revision。
Work Catalog：只处理 catalog revision 中与当前用户 Attention Set 有关的增删改。
负责人 Catalog Proposal：只消费 maintainer 窗口新 cursor；相同 source range / hash 不重复治理。
关注状态：只在 catalog / milestone / role / dependency / material-change revision 改变时重算，不为每个对象启动 timer。
```

同一来源区间 / revision / hash 成功提交一次。失败不推进游标；Work Package 移出 Attention Set 后停止新消费；新加入 Attention Set 的 Work Package 只按该对象的接管边界做有界回补。

---

## 10. 标准治理链

```text
ContextEvent
  -> PublicProjectTaskProgressRoute.accepts(event)
  -> PublicProjectGate：确认 public project
  -> GovernanceBranchGate
       catalog_governance：校验 maintainer role，读取窗口增量和 base Catalog
         -> MaintainerCatalogChangeDetector
         -> MissingCriticalFactDetector
         -> WorkCatalogProposalRule
       work_progress_governance：取得当前用户 hot Work Package top K
         -> SourceCollector：解析窗口、绑定开发文档、验证结果和已有 Work Package Note
         -> WorkPackageBindingDetector
         -> WorkPackageContentDeltaDetector
         -> TeamSyncValueDetector / ExecutionPlanPromotionDetector / VerificationDetector
         -> WorkPackageProgressRule
  -> LifecycleAttentionRule：处理 lifecycle、hot / warm / cold、retire / reactivate
  -> RouteRule：生成 catalog proposal / clarification / note contribution / rollup / verification / pending / no-op plan
  -> Ability：只产生 ContextEffect
  -> EffectApplier：原子写本机游标、候选、队列、审计并提交中央
  -> Central Work Progress Steward：提交 Catalog revision、按 work_package_id 合并 Note，并按 feature_id 生成派生进度
```

事件线程只登记引用、revision 和 durable pending marker。Source Resolver、LLM 抽取、验证和中央合并由通用后台 worker 周期 claim，Route 不创建自己的定时器、跨进程 wake 协议或 Hook 系统。

---

## 11. Detector、Rule、Ability 与 Effect

### 11.1 Detector

| Detector | 输出 | 边界 |
|---|---|---|
| `PublicProjectGateDetector` | `public_project_matched / rejected` | 工程根据 Project Registry 和 repo fingerprint 判断。 |
| `GovernanceBranchDetector` | `catalog_governance / work_progress_governance / no_op` | 工程根据项目角色、Attention Set 和材料类型选择。 |
| `MaintainerCatalogChangeDetector` | Feature / Work Package 新增、范围、分工、计划、依赖和 lifecycle proposal | 只处理工程确认的 maintainer 窗口；LLM 不直接写 Catalog。 |
| `MissingCriticalFactDetector` | `complete_enough / clarification_needed` | 只标记阻止当前正确动作的事实；非阻塞字段不追问。 |
| `WorkAttentionDetector` | `attention_set_ready / no_relevant_work_package` | 工程根据 Feature、人员、依赖和角色生成。 |
| `WorkPackageBindingDetector` | `work_package_matched / ambiguous / unrelated` | 精确 ref 工程匹配；LLM 只能选 top K work_package_id。 |
| `WorkPackageContentDeltaDetector` | 理解、方案、Execution Plan、阶段、进展、阻塞、下一步和完成声明 | LLM 理解自然语言，不评价个人表现。 |
| `TeamSyncValueDetector` | `note_only / feature_rollup / project_attention / execution_noise` | 任务细节可以更新 Note；只有影响协作、测试或决策的变化才上卷。 |
| `ExecutionPlanPromotionDetector` | `stay_in_note / new_work_package_candidate / scope_change_candidate` | 只能产生候选，不能直接扩张 Catalog。 |
| `VerificationDetector` | `pending / running / passed / failed / insufficient` | 工程先校验 policy、来源和 revision，LLM 只解释授权摘要。 |
| `LifecycleAttentionDetector` | lifecycle proposal、`hot / warm / cold`、retire / reactivate | lifecycle 依赖权威事实；attention state 由工程确定性计算。 |
| `ContributionConflictDetector` | `consistent / conflict / out_of_order` | 工程比较 work package、role、time 和 revision；LLM解释语义差异。 |

### 11.2 RouteRule

| 条件 | Plan |
|---|---|
| 非公共项目 | no-op，不建立任何进度状态。 |
| maintainer 没有 Attention Set，但窗口包含项目计划或分工 | 走 catalog_governance，允许建立 WorkCatalogProposal。 |
| 普通成员当前 hot Attention Set 为空 | no-op，不接管聊天或文档。 |
| 负责人明确表达且对象、人员和变更目标足够清楚 | 生成 explicit WorkCatalogProposal；工程校验后可提交，不二次要求确认。 |
| 负责人表达存在关键歧义 | 写去重 PendingClarification；本轮最多建议一个问题，不猜 Catalog 变更。 |
| 普通成员提出超出责任范围的新工作 | 只写 scope / new work package candidate，不直接改 Catalog。 |
| 材料无法绑定具体 Work Package | 短期本机 pending 或 negative cache，不进入中央。 |
| 材料只包含工具、文件或 Agent 行为 | execution-noise no-op。 |
| 材料改变任务理解、方案或执行计划，但不影响团队协作 | 更新 Work Package Note，不进入 Feature 最近变化。 |
| 材料包含进展、阻塞、依赖、交接或测试变化 | 生成带来源的 Work Package Contribution，并标记 Feature rollup。 |
| Execution Plan 项仍在当前责任边界内 | 留在 Note，不创建 Catalog 条目。 |
| Execution Plan 项跨人员、跨边界或需独立验证 | 写 new_work_package / scope_change candidate，等待负责人来源确认。 |
| 开发者声明完成但无验证结果 | 更新到 `ready_for_verification`，不能 done。 |
| 验证开始或失败 | 更新 `verifying / verification_failed` 和对应下一步。 |
| 所有 required checks 通过 | 生成 done candidate，经工程验证后提交。 |
| 不同角色或来源冲突 | 保留全部贡献，标记 review_state=conflict，不静默覆盖。 |
| 同 source revision + 同 hash | 幂等 no-op。 |
| Work Catalog revision 改变 | 重算 Attention Set 和阶段映射，不把旧 Note 内容自动挂到新的 Work Package。 |
| 长时间无实质变化且没有当前里程碑 / 活跃依赖 | 只把 attention `hot -> warm -> cold` 和 freshness 标记 stale；不改变 business lifecycle。 |
| `completed / cancelled / superseded` 已由中央确认 | 退出 hot Set，停止来源治理，写最小 tombstone 并清理可重建本机状态。 |
| cold / archived 对象被权威事实重新激活 | 按当前 principal、ACL 和项目 grant 解析可读 named head，恢复 exact Note / Catalog revision，再建立 reactivation boundary；不回放全部旧聊天。 |

### 11.3 Ability / Effect

| Ability | Effect |
|---|---|
| `BuildWorkCatalogProposalAbility` | `AppendWorkCatalogProposal / EnqueueCentralCatalogProposal`。 |
| `WritePendingClarificationAbility` | `UpsertPendingClarification / ResolvePendingClarification`。 |
| `CommitWorkCatalogRevisionAbility` | 中央 `AppendWorkCatalogRevision / SetCurrentCatalogRevision`。 |
| `SyncWorkAttentionAbility` | `SetAttentionSlice / RetireAttentionWorkPackage`。 |
| `TransitionAttentionStateAbility` | `SetHot / SetWarm / SetCold`。 |
| `RegisterWorkSourceAbility` | `UpsertWorkSourceCursor / UpdateCoverage`。 |
| `WriteWorkCandidateAbility` | `UpsertLocalWorkCandidate / WriteNegativeCache`。 |
| `BuildWorkPackageContributionAbility` | `AppendWorkPackageContribution`。 |
| `ProposeWorkPackagePromotionAbility` | `AppendScopeChangeCandidate / AppendNewWorkPackageCandidate`。 |
| `ValidateWorkCompletionAbility` | `AttachVerificationEvidence / SetVerificationResult`。 |
| `SubmitWorkContributionAbility` | `EnqueueCentralWorkContribution`。 |
| `CommitWorkPackageNoteRevisionAbility` | 中央 `AppendWorkPackageNoteRevision / SetCurrentRevision`。 |
| `RefreshFeatureProgressAbility` | 中央 `UpsertDerivedFeatureProgress`。 |
| `RetireLocalWorkStateAbility` | `StopSourceGovernance / PruneRebuildableState / UpsertLocalTombstone`。 |
| `ReactivateWorkStateAbility` | `ResolveReadableHead / RecoverExactRevision / SetReactivationBoundary / RebuildHotAttention`。 |
| `WriteWorkConflictAbility` | `AppendWorkConflict / MarkReviewState`。 |
| `AdvanceWorkSourceAbility` | 成功后 `AdvanceCursor / AdvanceRevision`。 |
| `WriteWorkProgressAuditAbility` | `AppendGovernanceAudit`。 |

LLM 不能创建公共项目、冒充 maintainer、扩展 Attention Set、直接生成人员关系、改 feature_id / work_package_id、直接提升 Execution Plan、决定权限、伪造验证结果、根据静默关闭对象、直接写 done、推进游标或覆盖中央 revision。

---

## 12. 本机 LLM 契约

### 12.1 Maintainer Catalog Extractor

只看到：

```text
工程确认后的 public project 和 maintainer role
当前窗口的有限 user / assistant final 增量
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

LLM 只能输出 Proposal。工程负责确认 actor role、解析成员身份、生成稳定 ID、校验 base Catalog revision 和提交变更。

### 12.2 Work Package Content Extractor

只看到：

```text
当前窗口或绑定文档的有限增量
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

### 12.3 共同工程校验

工程必须拒绝：

```text
候选集外 feature_id / work_package_id。
根据聊天参与者推断任务负责人。
普通成员创建 Feature / Work Package 或改变他人分工。
maintainer 的模糊讨论被写成明确安排。
根据文件数、工具数、消息数或耗时推断完成度。
没有 verification evidence 的 done。
根据静默推断 completed / cancelled / resolved。
把普通 Execution Plan 步骤扩成公共 Work Package。
把其它成员、其它项目或 private project 内容挂入当前 Work Package。
```

LLM 不可用时不使用关键词把自然语言硬判成 Catalog 变更或正式进度。精确 Work Package ref、结构化任务系统 revision、负责人通过 MCP 提交的合法结构化 observation 和结构化验证结果可以由工程确定性处理，其余保持 pending。

---

## 13. 权限、隐私与自动提交

### 13.1 复用 LocalPolicies

| 权限 | 本 Route 的解释 |
|---|---|
| `route_enabled` | 关闭后完全不运行 Route。 |
| `hook_observation_enabled` | 控制是否从本机 Agent 窗口捕获进度增量。 |
| `workspace_index_enabled` | 控制是否绑定 public project checkout、开发任务文档和 workspace 来源。 |
| `artifact_index_enabled` | 控制是否读取已登记测试 / 验收 artifact 摘要。 |
| `upload_enabled / share_enabled / team_broker_enabled` | 三者允许且项目、人员、Work Package binding 通过后，治理完成的有界 contribution 可以后台自动提交，不逐条要求用户确认。 |
| `owner_read_through_enabled / snapshot_fallback_enabled` | 只用于现有授权读取降级，不允许中央读取本机原始聊天或完整任务文档。 |

本 Route 不复用 `distill_enabled`，也不新增个人权限字段。MCP 工具只是现有权限下的统一 AI 入口，不给调用它的 Agent 额外项目角色；maintainer 身份必须由中央 Project Registry 和 PolicyGate 校验。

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

自动提交的前提是用户已有共享权限、项目已公开、当前用户属于 Work Package 人员关系且对象绑定明确。它是对已授权公共项目协作的低心智同步，不扩大 ACL。任一共享权限关闭时只保留本机临时候选和游标，不更新团队视图，并在使用端明确该成员贡献可能缺失。

maintainer 明确表达形成的 Catalog Proposal 还必须通过 `project_maintainer` PolicyGate。明确表达已经构成业务授权时不要求第二次确认；模糊推断、普通成员 observation 和高风险对象冲突只保留 pending，不扩大 Catalog。

---

## 14. 中央 Work Package 与 Feature 治理

### 14.1 合并规则

中央先处理带 base revision 的 WorkCatalogProposal，再按 `project_id + feature_id + work_package_id` 合并 Work Package Note，最后按 feature_id 派生 Feature Progress：

```text
maintainer explicit proposal + PolicyGate + schema / base revision 通过
  -> 创建新的不可变 Catalog revision
ambiguous / inferred / object conflict
  -> pending proposal + 去重 PendingClarification
普通成员超范围 observation
  -> scope / new work package candidate，不直接修改 Catalog
```

Catalog revision 成功后向各 Agent 提供最新对象、lifecycle、角色、依赖和 Attention 计算输入。旧 revision 不被覆盖；同 proposal ID + 同 hash 幂等，同 base revision 的冲突 patch 进入 conflict。

Work Package Note 合并规则：

```text
主要责任人贡献任务理解、技术方案、Execution Plan、实现阶段和阻塞。
协作者贡献自己负责部分的进展、依赖和交接。
reviewer 贡献评审结果。
tester / verification system 贡献验证状态。
coordinator / maintainer 贡献范围调整和项目决策引用。
角色权限来自 Work Catalog，不由 LLM猜测。
```

同一成员的新 source revision 可以取代自己的旧贡献，但历史保留。不同人员或不同角色贡献并存；时间更新不自动意味着更权威。主要责任人对实现细节最有解释权，但不能覆盖 reviewer / tester 的职责事实；`done` 只由 Verification Policy 决定，maintainer 的普通进度陈述也不能绕过完成门。

### 14.2 Central Steward LLM

可以：

```text
在工程候选集内归一 WorkCatalogProposal、发现重复对象和解释 Catalog 冲突。
合并同一 Work Package 的授权自然语言理解、方案、执行计划和进展。
维护 Work Package Note 的当前内容和演进 revision。
从多个 Work Package 生成 Feature 当前阶段、近期变化、阻塞和下一步摘要。
识别跨成员依赖、交接和需要负责人关注的范围变化。
解释不同贡献的冲突和影响。
按人员角色生成不同关注视图。
关联已登记设计决策和交付 evidence summary。
```

不能：

```text
伪造 maintainer 授权或把 inferred proposal 当成 explicit。
扫描 Work Catalog 之外的对象或成员私有材料。
决定项目是否 public、谁是负责人或谁应该承担任务。
把 Execution Plan 步骤直接提升成公共 Work Package。
以成员活跃度判断进展。
在验证条件不足时生成 done。
在冲突中擅自评价谁更可信、谁工作更好。
```

工程负责 feature / work package identity、Catalog revision、角色、权限、提升门、验证门、幂等、乱序、revision 和落盘。

### 14.3 中央落盘

复用现有顶层目录，不新增独立中央顶层仓库：

```text
resources/generated/{canonical_resource_id}/manifest.json
resources/generated/{canonical_resource_id}/revisions/{revision}-{content_hash}.md
resources/generated/{canonical_resource_id}/revisions/{revision}.json
resources/generated/{canonical_resource_id}/revision-access/{revision}.json
resources/generated/{canonical_resource_id}/heads.json
timeline/resource_revisions/{canonical_resource_id}/{revision}.json
projects/{project_id}/work/catalog.json
projects/{project_id}/work/catalog-revisions/*
projects/{project_id}/work/proposals/pending/*
projects/{project_id}/work/clarifications/pending/*
projects/{project_id}/work/features/{feature_id}/current.json                      # 可重建 Feature 投影
projects/{project_id}/work/features/{feature_id}/revisions/*
projects/{project_id}/work/features/{feature_id}/packages/{work_package_id}/note/current.json  # 可重建 exact revision ref，不含 Note 正文
projects/{project_id}/work/features/{feature_id}/packages/{work_package_id}/note/contributions/*
indexes/search/by_project/*
indexes/search/by_feature/*
indexes/search/by_work_package/*
indexes/search/by_milestone/*
indexes/search/by_owner/*
indexes/search/by_status/*
indexes/search/by_lifecycle/*
indexes/search/by_role/*
indexes/search/by_freshness/*
indexes/search/by_question_type/*
timeline/steward_actions/*
```

正式 `Work Package Note` 是中央持久化的生成型资源，每个 canonical revision 保存完整 Markdown 正文和 revision metadata；读取必须先解析 `requested_head` 或指定 `exact_revision`。Feature `current.json` 与 Note `current.json` 只保存可重建视图和 exact revision ref，不是生成正文事实源。Feature Progress 是可追溯的派生 revision，保留其输入 Work Package revision 集；compact search doc 同样可重建。

---

## 15. 使用端

### 15.1 用户真实问题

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

### 15.2 角色化视图

| 使用者 | 默认关注内容 |
|---|---|
| 开发者 | 本人 Work Package Note、Execution Plan、当前阶段、直接依赖、阻塞和待验证项。 |
| reviewer | 等待评审的 Work Package、方案 / 变更摘要和评审依据。 |
| tester | `ready_for_verification / verifying / verification_failed` Work Package 及 required checks。 |
| coordinator / maintainer | 活跃 Feature 总览、成员责任切片、过期、冲突、依赖和待决策事项。 |
| 普通项目成员 | 权限内的 Feature 和 Work Package 公开摘要，不读取其他成员原始来源。 |

### 15.3 查询链

```text
public project + current user role
  -> milestone / feature_id / work_package_id / owner / status / dependency / freshness 工程过滤
  -> top K compact Feature Progress / Work Package Note
  -> 精确问题直接返回结构化结果
  -> 歧义、变化原因和跨 Work Package / Feature 汇总由中央 LLM 解释
  -> 必要时只读取候选对象内的授权 Note revision 或 evidence summary
```

回答必须展示 `feature_id、work_package_id（展开成员细节时）、catalog_revision、note / feature_progress revision、updated_at、freshness、verification_state`，并区分正式状态、成员声明、pending、conflict 和未读取证据。

---

## 16. 生命周期、关注成本与清理

### 16.1 三类状态必须分离

同一个 Feature / Work Package 同时维护三类正交状态：

```text
business lifecycle：对象在项目业务上是否仍存在、完成、取消或被替代。
attention state：本地 Route 当前投入多少观察和治理成本。
freshness：最近一次可信事实距离现在多久。
```

不能用其中一类替代另一类。尤其是：

```text
长时间静默不能把业务状态改成 completed / cancelled。
stale 不表示成员懈怠、延期或失败。
cold 只表示停止主动治理，不表示对象已经结束。
archived 不表示删除中央历史。
```

### 16.2 Business Lifecycle

```text
active
paused
completed
cancelled
superseded
archived
```

| 迁移 | 允许的事实 |
|---|---|
| `active -> paused` | 负责人明确暂停，或官方计划标记暂停。 |
| `paused -> active` | 负责人明确恢复，或新 Catalog revision 重新进入当前计划。 |
| `active / paused -> completed` | Work Package / Feature 满足对应 Verification Policy。单纯声明完成不可以。 |
| `active / paused -> cancelled` | 负责人明确不再做，或官方计划明确取消。无需伪造测试完成。 |
| `active / paused -> superseded` | 负责人或官方计划明确指出由哪个 Feature / Work Package 替代。 |
| `completed / cancelled / superseded -> archived` | 对象超过项目配置的历史保留窗口，且没有活跃反向依赖；只移出默认活跃视图。 |
| `completed -> active` | 测试失败、验收撤回或新交付 revision 使旧验证失效。 |
| `cancelled / superseded / archived -> active` | 负责人或官方计划明确恢复原对象；superseded 对象默认优先引导到替代对象。 |

`completed / cancelled / superseded` 是三种不同结论，不能统一写成 done。历史 revision、原因和替代关系必须保留。

### 16.3 Local Attention State

```text
hot
warm
cold
```

| 状态 | 进入条件 | 本机行为 |
|---|---|---|
| `hot` | 当前里程碑；当前用户负责、协作、review 或 test；直接阻塞活跃工作；明确置顶。 | 进入 Attention top K；处理新窗口增量；低频检查绑定文档和验证 revision。 |
| `warm` | business lifecycle 仍 active / paused，但不在当前工作面；近期可能恢复或仍有弱依赖。 | 不主动读取聊天；只有精确提及、Catalog 变化、依赖变化或显式刷新时进入候选。 |
| `cold` | 长期无实质变化、已离开当前里程碑、没有活跃依赖和当前责任动作，或 business lifecycle 已进入 completed / cancelled / superseded / archived。 | 停止日常语义聊天匹配、绑定文档 reconcile 和 LLM 调用；只保留薄索引、中央 revision pointer 和 tombstone，允许稳定 ID / 唯一别名的廉价精确唤醒。 |

Attention State 由工程根据 Catalog lifecycle、里程碑、人员关系、依赖、最近实质变化和项目配置阈值计算，不由 LLM 根据“看起来没人做”自由判断。

阈值使用团队默认策略并允许公共项目覆盖，不要求每名用户配置：

```text
hot_inactivity_days
cold_inactivity_days
closed_local_retention_days
archive_after_days
```

通用后台 `service_reconcile` 按批次比较时间戳和 Catalog revision；不为每个对象启动计时器。当前里程碑、直接责任、待测试或活跃阻塞优先保持 hot，即使超过普通静默阈值也不能被错误降冷。

静默只允许：

```text
fresh -> stale
hot -> warm -> cold
```

静默绝不允许：

```text
active -> completed
active -> cancelled
blocked -> resolved
ready_for_verification -> done
```

### 16.4 只有一个 Route，不为每个任务创建监听器

实现上始终只有一个 `public_project_task_progress` Route 和一个轻量 Attention Index：

```text
新窗口增量
  -> public project / actor role 工程过滤
  -> 稳定 ID / 唯一别名先在全量薄 Attention Index 做廉价精确匹配，可唤醒 warm / cold
  -> 其余内容只在当前用户 hot Attention Index 做 lexical + identity 召回
  -> 缩小为有上限的 feature / work package top K
  -> LLM 只判断 top K
```

禁止实现为“每个 Work Package 一个 watcher / timer / Hook / LLM 任务”。本地成本应近似：

```text
新增窗口增量数量 × 有上限的 top K
```

而不是：

```text
本地历史任务总数 × 所有窗口
```

绑定开发文档也不创建永久文件 watcher：

```text
hot：低频比较已绑定文档 hash / revision；未变化不调用 LLM。
warm：只在精确提及、Catalog 或依赖变化时检查。
cold：停止检查。
```

### 16.5 本机退出与中央归档

Work Package 进入 `completed / cancelled / superseded` 并由中央确认 revision 后：

```text
立即退出 hot Attention Set。
停止新的窗口匹配和绑定文档 reconcile。
未决本机 Proposal / Clarification 按对象状态关闭或迁移。
按既有 retention 清理原始 conversation inbox 和临时文档片段。
删除可重建 candidate、negative cache 和临时 LLM 输入。
保留最小 local tombstone，防止旧聊天或旧文档被重新识别成新对象。
```

最小 tombstone 只包含：

```text
project_id / workstream_id / feature_id / work_package_id
aliases / stable external refs
final lifecycle / exact catalog revision / canonical Note resource id + exact revision + content hash
superseded_by_ref（如果存在）
retired_at / archived_at
```

完整 Work Package Note、Feature Progress、Contribution 和不可变 revision 保存在中央授权资源中。本机 cache 清理或成员换设备不能删除团队历史。

### 16.6 Cold / Archived 对象恢复

以下事实可以重新激活对象：

```text
负责人明确说“恢复 / 重新开始”。
官方排期把对象重新放入当前里程碑。
新的 active Feature / Work Package 建立了对它的直接依赖。
相关成员精确提到 stable feature_id / work_package_id 或唯一别名。
测试失败、验收撤回或当前交付 revision 使已完成对象需要重新打开。
中央 Catalog revision 把 lifecycle 改回 active。
```

重新激活时先认证 principal，并按项目 grant 与 revision publish record 解析可读 named head，恢复其 exact Note revision 和权威 exact Catalog revision；不得读到 owner draft 或其它 grant 的 revision。随后建立新的 `reactivation_boundary`，只消费边界之后的新增量，不重新扫描全部旧聊天。若命中 tombstone 的 `superseded_by_ref`，默认引导到新对象，不复活旧对象。

### 16.7 新鲜度与冲突

`freshness` 由 Work Package 最近实质变化、计划阶段和来源能力确定性计算，只表示团队视图多久没有新的可信事实。

```text
不同成员对同一 Work Package 的实现状态陈述冲突：并存 contribution，Note 和 Feature 状态标记 conflict。
开发者称完成、tester 报告失败：正式状态为 verification_failed。
旧验证结果对应旧代码 / 旧交付 revision：不能证明当前 revision 完成。
Work Catalog 拆分或合并 Feature / Work Package：旧贡献留在旧对象 revision，等待工程迁移规则，不由 LLM自由搬运。
```

### 16.8 失败降级

| 失败 | 行为 |
|---|---|
| 当前 Agent 没有调用项目工作 MCP | 后台 Extractor 继续最终处理；只降低交互及时性。 |
| workspace 不是 public project | Route no-op。 |
| Work Catalog 暂时不可用或 revision 不一致 | 成员进度分支不读取新材料；maintainer 明确表达可以形成本机 Proposal 并等待 base revision 恢复，不能直接覆盖中央。catalog revision 0 的新项目仍允许正常建立首版 Proposal。 |
| 当前用户没有相关 hot Work Package | 不建立主动来源任务，不运行治理 LLM；精确对象提及时可从薄索引恢复。 |
| 聊天无法绑定具体 Work Package | 本机 pending / negative cache，不进入中央。 |
| Maintainer 表达存在关键歧义 | 写 PendingClarification；不猜对象、人员或生命周期。 |
| Agent Resolver 不可用 | 保存 coverage，不推进 cursor，不假装已读取。 |
| 绑定开发任务文档被删除或不可读 | 保存 unavailable reason，已有 Note 继续但降低 freshness。 |
| LLM 不可用 | 结构化 Work Catalog / verification 事实可确定性处理，自然语言保持 pending。 |
| 验证来源不可用 | 最高停在 ready_for_verification。 |
| Broker 不可用 | 本机 contribution / Catalog Proposal 排队，团队继续显示最近正式 revision和更新时间。 |
| Central Steward 不可用 | 新 contribution / Proposal 等待合并，使用端返回最近正式 revision并说明 pending。 |
| Effect 写入失败 | 不推进 source cursor / revision。 |

---

## 17. 本机状态

```text
runtime/public-project-task-progress/project-binding.json
runtime/public-project-task-progress/maintainer-role.json
runtime/public-project-task-progress/attention-index.json
runtime/public-project-task-progress/attention-set.json
runtime/public-project-task-progress/attention-states.json
runtime/public-project-task-progress/source-cursors.json
runtime/public-project-task-progress/coverage.json
queue/routes/public-project-task-progress/pending.jsonl
queue/routes/public-project-task-progress/catalog-proposals.jsonl
queue/routes/public-project-task-progress/pending-clarifications.jsonl
queue/routes/public-project-task-progress/central-submit.jsonl
cache/public-project-task-progress/work-package-candidates.jsonl
cache/public-project-task-progress/negative-cache.jsonl
cache/public-project-task-progress/local-tombstones.jsonl
resources/generated/public_project_task_progress/{local_resource_id}/asset.json
resources/generated/public_project_task_progress/{local_resource_id}/heads.json
resources/generated/public_project_task_progress/{local_resource_id}/revisions/*
logs/public-project-task-progress-audit.jsonl
```

本机正式 Work Package contribution 未来若实现，必须复用公共 Local Generated Repository 的 `route_scope/local_resource_id` 最终目录，不得自建 `work-package-contributions` 特例或兼容 reader；cache 只保存可重建候选、negative cache 和最小 tombstone。退出 hot Attention Set 后停止主动治理；进入 completed / cancelled / superseded / archived 后按 retention 清理原始 inbox、临时候选和文档片段，但不能删除已经提交的正式 contribution revision、Catalog / Note 中央指针或审计。

---

## 18. 实现切片

| 阶段 | 目标 |
|---|---|
| P0 | 建立 Public Project Work Catalog：用薄索引表达可选 Workstream、Feature、Work Package、人员、依赖和双层 Verification Policy；没有目录时 Route 不运行。 |
| P0 | 实现 Catalog 的活跃 / 历史切片、增量 revision 和负责人默认总览，不一次加载大项目全部功能。 |
| P0 | 实现 maintainer role gate、后台 Maintainer Conversation Extractor、WorkCatalogProposal、PendingClarification 和 Catalog revision 幂等提交。 |
| P0 | 增加统一 `get_public_project_work_context_tool / submit_public_project_work_observation_tool`，用 Tool Description 引导各 Agent；不安装个人 Rule / Skill。 |
| P0 | 实现渐进完整和单问题澄清：明确 maintainer 表达可直接提交 Proposal，模糊表达不猜、不要求离线填表。 |
| P0 | 实现按用户、角色和依赖生成 Local Attention Set，并完成 public project / work package / attention 三层工程 Gate。 |
| P0 | 实现 Local Attention Index、`hot / warm / cold` 确定性计算和 top K 召回；禁止每 Work Package 独立 watcher / timer。 |
| P0 | 注册 `public_project_task_progress` Route，复用现有窗口、文档和维护事件；同步更新 07 的订阅矩阵，不修改 Dispatcher。 |
| P1 | 实现 30 天有界窗口接管、当前窗口增量、绑定开发文档 revision 和本机 top K Work Package Binding。 |
| P1 | 实现自然语言 Work Package Note：吸收成员任务理解、技术方案、Execution Plan、进展、阻塞、测试计划和下一步。 |
| P1 | 实现 Execution Plan stay-in-note / promotion candidate Gate、幂等游标、中央自动提交和低价值 no-op。 |
| P1 | 实现 Verification Resolver、Work Package 完成门和 `ready_for_verification -> done` 状态机。 |
| P1 | 实现 `completed / cancelled / superseded` 退出热关注、可重建状态清理、最小 tombstone 和 cold / archived reactivation boundary。 |
| P2 | 实现中央按 work_package_id 合并完整 Note revision，并按 feature_id 派生 Feature Progress、跨成员依赖和 Feature 完成门。 |
| P2 | 实现 milestone / feature / work package / owner / status / role 索引、top K LLM 解释和真实大项目验收。 |

P0 的验证重点不是历史回补，而是证明“公共项目 Work Catalog → Feature / Work Package 正确粒度 → 当前成员 Attention Set → 只关注正确责任任务”的范围闭环。没有这个闭环，不进入聊天抽取开发。

---

## 19. 验收清单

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
不为负责人或成员安装个人 Rule / Skill；Cursor、Codex、Claude Code 复用统一 MCP 和中央 Catalog。
负责人在任意 Agent 自然表达功能、分工、暂停、恢复、取消或替代时，后台 Extractor 即使没有 MCP 调用也能形成幂等 Proposal。
当前 AI 调用 MCP 后能看到 role-aware top K Catalog、pending proposal 和最关键 PendingClarification。
明确 maintainer 表达经过工程 Policy / revision 校验后可更新 Catalog，不要求第二次填表或确认。
模糊表达一次最多追问一个关键问题，非阻塞字段等待后续自然补齐。
普通成员超出责任范围的表达只形成 candidate，不能直接创建 Feature / Work Package 或分配他人。
同一负责人内容经多个 Agent 观察不会重复创建对象；相同 source / hash / proposal identity 幂等。
一个 Agent 产生的新 Catalog revision 能被其它 Agent 在 workspace open、MCP context 或 reconcile 后读取。
```

### 19.3 生命周期与成本

```text
business lifecycle、attention state 和 freshness 三者独立。
长时间静默只能 stale 和 hot -> warm -> cold，不能 completed / cancelled / resolved。
completed 必须通过验证；cancelled / superseded 必须来自负责人或官方计划的明确事实。
cold Work Package 不进入日常窗口 top K，不检查绑定文档，不调用治理 LLM。
实现中只有一个 Route 和 Attention Index，不为每个 Work Package 创建 watcher、timer、Hook 或独立 LLM 任务。
hot 文档只比较 hash / revision，内容未变化不调用 LLM；warm / cold 按规则进一步降级。
completed / cancelled / superseded / archived 对象退出热关注并清理可重建本机状态，中央完整 Note / Catalog revision 不删除。
最小 tombstone 能阻止旧聊天和旧文档把关闭对象重新创建成新任务。
恢复对象先读取中央 latest 并建立 reactivation boundary，不回放全部旧聊天。
```

### 19.4 低心智与增量

```text
成员不填写结构化日报也能从自然聊天和既有开发任务文档维护 Work Package Note。
成员与 AI 形成的任务理解、技术方案、Execution Plan、进展和测试计划能够增量进入 Note。
Hook 线程不运行 LLM，不阻塞 Agent。
首次回补严格限制最近 30 天和当前 Attention Set，更早历史不自动扩窗。
窗口使用 Agent 原生摘要、用户输入和最终回答，不机械回放工具、reasoning 和过程消息。
聊天只消费新 cursor，绑定开发文档和验证结果只消费新 revision。
失败不推进游标，重启可恢复，成功区间不重复提交。
```

### 19.5 完成门

```text
开发者说“完成”、Agent Task 完成、文件修改或开发文档勾选都不能生成 done。
Work Package 没有 Verification Policy 时最高只能到 ready_for_verification。
测试结果必须绑定正确 work_package_id、required checks 和被测 revision。
测试失败进入 verification_failed，并保留失败事实和下一步。
全部 required checks 通过后才能 done。
过期或撤回的验证结果会重新打开任务，不静默保留 done。
Feature 必须等 required Work Package 全部完成且 Feature 集成 / 验收门通过后才能 done。
```

### 19.6 人员与聚合

```text
Feature / Work Package 人员关系来自 Work Catalog，不从聊天参与者推断。
开发者、reviewer、tester 和 maintainer 得到不同 Attention / Query View。
主要责任人的实现细节进入 Work Package Note；reviewer / tester 的职责事实不被其覆盖。
不同成员贡献按 work_package_id 汇聚但保留来源，不相互覆盖。
Feature Progress 能由相关 Work Package 和验证门重建，不依赖负责人手工重复维护。
Central LLM 不能越过角色、权限和验证门。
不得生成个人速度、效率、工作量、排名或责任评价。
```

### 19.7 隐私和中央服

```text
原始聊天、完整任务文档、命令、diff、测试日志和本机绝对路径不上传中央。
共享权限关闭时不提交 contribution，团队视图明确可能缺失。
中央正式 Work Package Note 每个 revision 保存完整正文，Feature 派生 revision 可追溯，compact index 可重建。
权限过滤和 Attention / Query 候选筛选发生在中央 LLM 前。
LLM 只能引用 top K feature_id / work_package_id 和候选内 evidence ref。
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
```

---

## 20. 本轮 Review 需要确认

1. Route 只服务负责人确认的 public project，private project 完全不运行。
2. Work Catalog 是 Feature / Work Package 的可检索薄索引；负责人总览是派生视图，不是一份平铺全部功能的文档。
3. Feature 是团队共同关注的交付目标；Work Package 是可交付、可验证的成员责任边界，也是 Route 的正式治理对象。
4. 成员与 Agent 形成的任务理解、技术方案、执行任务和测试计划进入 Work Package Note，不要求负责人掌握或重录全部细节。
5. Agent Execution Plan 默认留在 Note；只有跨人员、跨边界、独立交付 / 验证或负责人明确关注时才产生公共 Work Package 候选。
6. Feature / Work Package 边界、人员和完成门来自官方排期、任务系统或负责人明确表达，不由普通成员聊天直接创建。
7. 本地成员进度只观察当前用户 hot Attention Set，不监听公共项目全部 Feature / Work Package；maintainer 另有有界 catalog_governance 分支处理项目计划表达。
8. 主要内容来源是自然聊天和绑定开发任务文档，不要求成员逐条显式填报。
9. Work Package 开发完成声明最高进入 `ready_for_verification`；测试通过才能完成，Feature 还需全部 required Work Package 和 Feature 验收门通过。
10. 权限允许时，治理后的有界 contribution 自动提交公共项目，不逐条要求用户确认；它可以保留完成 Work Package Note 所需的任务细节，但原始材料永不上传。
11. 第一版复用现有窗口、文档和维护事件，不新增显式状态填报事件，也不监听 Agent Task、工具、shell 和任意文件事件。
12. 首次聊天回补严格限制最近 30 天、当前 Attention Set 和确定性 Work Package 绑定，稳态只做增量。
13. 中央按 work_package_id 形成正式 Work Package Note，再按 feature_id 派生 Feature Progress，保留各角色贡献和验证证据。
14. 不向负责人或普通成员安装个人 Rule / Skill；后台 Extractor 负责最终不漏，统一 MCP 负责当前 Agent 的上下文与自然澄清。
15. 增加只读项目工作上下文和 observation 提交两个 MCP 工具；当前 AI 不调用 MCP 时后台链仍可收敛。
16. Catalog 渐进完整，一次最多询问一个阻塞当前动作的关键事实，不要求负责人离线整理完整表格。
17. maintainer 的明确自然语言表达就是 Catalog 变更授权来源；工程校验后无需二次确认，模糊表达和普通成员越界表达只留 Proposal / Clarification。
18. business lifecycle、`hot / warm / cold` attention state 和 freshness 正交；静默只能降关注和标 stale，不能完成或取消任务。
19. cold 或 completed / cancelled / superseded / archived 对象停止主动监听并清理可重建本机状态，中央完整历史不删除；本机保留 tombstone，恢复时从新 reactivation boundary 增量继续。
20. 实现始终只有一个 Route 和 Attention Index，不为每个 Work Package 创建 watcher / timer / Hook；窗口和文档都先做工程索引与 hash 过滤，再对 top K 调用 LLM。
