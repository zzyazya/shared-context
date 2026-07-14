# 用户蒸馏 Route

> route_scope：`user_distillation`
>
> 当前状态：重新设计稿；工作知识准入、公共聊天治理复用、LLM 成本边界和跨 Agent / 跨设备 canonical 卡片收敛方案已补齐，待产品 / 技术对齐后进入实现
>
> 必读原则：`路由设计原则与落地清单.md`
>
> 事件事实源：`../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md`
>
> 目标实现位置：`shared_context/plugin/routes/user_distillation/`

本文件只定义用户蒸馏 Route 收到已登记事件后的行为，不重新定义事件 payload、节流、生产器状态或跨 Route 订阅。本文中的订阅表是待评审提案；确认后再同步到 07 的权威订阅矩阵。

本稿扩展了当前总原则中“稳定 AI 协作方法”的旧定位：AI 协作方法仍是证据来源和方法类型之一，但不再是治理对象的全部。评审通过后，需要同步更新总原则中的 `user_distillation` 定位。

设计演进 Route 已经实现跨 Agent 历史读取、当前窗口 Conversation Inbox、14 天保留、adoption / backfill / catch-up、游标、队列、重试和长时静默生产器。本 Route 不重复实现这套输入治理基础设施；进入开发前先将其中 Route 无关的部分抽到公共 `conversation_governance` 层，再由设计演进和用户蒸馏共同使用。

---

## 1. 一句话定位

`user_distillation` 长期治理的是：

~~~text
用户在真实工作中反复表达、能够被证据解释、并愿意沉淀给自己或协作者使用的：
个人术语、判断框架、领域方法和协作约定。
~~~

它的核心目标不是“更懂这个人的性格”，而是：

~~~text
降低别人理解他、和他讨论、复用他擅长方法时的沟通摩擦。
~~~

核心产品形态是一份按需检索的 `User Collaboration Handbook`。Handbook 不是单个“大而全的用户画像”，而是以下独立卡片的派生入口：

~~~text
User Lexicon Entry          -> 他口中的某个词到底是什么意思。
User Judgment Lens          -> 他判断好坏时在看什么、怎样权衡。
User Method Playbook        -> 他解决一类问题时通常怎样做、为什么这样做。
User Collaboration Protocol -> 和他讨论、反馈、澄清时怎样减少误解。
~~~

例如：

~~~text
“心流”对这个人具体指什么，不由通用词典替他定义。
“舒适的美术调性”包含哪些可观察信号、正例、反例和边界。
他怎样设计 Unity 技术框架来减少缺陷和返工。
他做功能前怎样调研，横向比较和纵向比较分别看什么。
他怎样组合 Agent、学习计划模板、学习 workflow 和分享 workflow 来掌握并讲解一项技术。
~~~

本 Route 治理的是“这个人可复用、可解释的工作知识”，不是“这个人本身”。

---

## 2. 它不是什么

| 不属于本 Route | 原因 / 应归属 |
|---|---|
| 完整用户画像、数字分身或“对这个人的全面描述” | 范围无限、不可验证，容易把临时状态和推测固化为事实。 |
| 人格、性格、心理状态、政治立场或私人价值观画像 | 不能从工作聊天可靠推出，且隐私风险高。 |
| 优缺点、能力分、效率、排名或绩效评价 | 属于人效和人员评价，明确禁止。 |
| 模仿用户说话、代替用户发言或 voice clone | 目标是帮助理解和协作，不是冒充本人。 |
| 单次聊天总结或“他说过什么”的流水账 | 只是 evidence，不是稳定知识卡。 |
| 生活经历、私人关系、兴趣日常、情绪表达和与工作无关的个人偏好 | 不服务工作协作，且容易越界为私人画像。即使容易抽取也不进入候选。 |
| 无关项目中的事实、专有流程或一次性经验 | 没有证据表明能迁移到当前工作域；默认不治理，且不能泄露外部项目 / 客户细节。 |
| 一次分享稿、汇报、文案或案例编排的制作过程 | 这是内容生产任务，不等于 owner 的稳定方法。只有其背后可跨任务复用的选择标准和工作流才可能另行准入。 |
| 通用行业知识、公开教程或常见术语定义 | 不是 owner-specific 工作知识；应由普通知识源回答，不能包装成“这个人的方法”。 |
| 临时项目状态、当前任务和短期关注点 | 归 `progress_statistics` 或具体项目上下文，不进入长期 Handbook。 |
| 团队已经共同确认的术语表、质量标准或工作约定 | 归项目 / 团队上下文资产；本 Route 只保留 owner-specific 含义及其来源。 |
| 项目规则、团队 skill、workflow | 归 `project_context_assets`；个人方法只有经过显式提升流程才可能形成团队资产。 |
| 产品 / 技术方案及其演进 | 归 `design_thinking`。 |
| 团队规范 | 个人方法不能自动升级成团队规范。 |

同一段材料可以被多个 Route 独立观察，但治理对象不能复制：“当前系统为什么改成异步”是 Design Evolution Note；“这个人在什么条件下通常选择异步化”才可能是 Judgment Lens / Method Playbook。用户卡引用项目设计对象时优先建立 relation，不复制其当前方案正文；某 Route 的 rejected、processed hash 或 negative cache 也不能替代另一 Route 对不同语义对象的判断。

本 Route 可以形成“在游戏工程中，他通常通过约束状态空间、建立质量门和分层测试来减少缺陷”这样的领域方法，但不能把它改写成“他是严谨型人格”“他的工程能力很强”。

“世界观”只允许落成与工作问题直接相关、范围明确、可由决策和例子解释的 `User Judgment Lens`。泛化的人生观、人格标签和敏感属性不进入本 Route。

---

## 3. 用户真实问题

本 Route 首先服务“理解某个人在工作语境里到底是什么意思”：

~~~text
小张在这里说“心流”，具体是指一种专注状态、工作节奏，还是他的一套协作方式？
他说“美术调性要舒适”时通常看哪些信号？什么算正例，什么只是看起来相似？
这个词在美术评审和产品讨论中是不是同一个意思？
我应该追问哪一个问题，才能避免误解他的表达？
~~~

其次服务“复用这个人的判断方式和领域方法”：

~~~text
他通常怎样设计 Unity 游戏的技术框架来减少 Bug？
他做一个新功能前怎样调研？横向对比和纵向对比分别比较什么？
他为什么偏好这种架构？适用条件、质量门和失败模式是什么？
当前任务可以复用他的哪份 playbook？哪些步骤不能照搬？
~~~

还要服务真实协作：

~~~text
我要和他讨论一个模糊方案，最好先提供哪些上下文？
给他美术反馈时，怎样描述差异比“好看 / 不好看”更有效？
他公开确认过哪些容易产生歧义的术语和协作约定？
团队里谁公开过解决这类问题的方法卡？
~~~

如果没有本 Route，长期合作形成的默契只存在于少数人的脑中。新成员会听见同样的词，却不知道其中隐含的判断标准；团队也会反复重新发明已经有人掌握的方法。

### 3.1 工作知识准入：能抽取不等于值得治理

本 Route 的准入问题不是“这段聊天里能不能总结出一个词、观点或流程”，而是：

~~~text
它是否属于 owner 的工作知识，并且未来仍可能改变协作者或 Agent 的理解、判断或行动？
~~~

只有同时通过以下闸门，材料才可以进入正式 card evidence ledger：

| 闸门 | 必须回答的问题 | 不通过的典型情况 |
|---|---|---|
| `Work Scope Gate` | 它是否属于当前授权工作语境，或由 owner 明确声明为可用于工作的专业知识？ | 生活、私人关系、兴趣日常、情绪状态；只是在工作窗口中偶然谈到也不算工作知识。 |
| `Owner-specific Gate` | 它是否体现 owner 自己的义项、判断标准、方法适配或协作契约？ | 通用词典、公开教程、行业常识、Agent 建议和照抄的模板。 |
| `Future Use Gate` | 能否给出至少一个未来真实问题，并使回答者采取更准确的理解或行动？ | 只能回答“那次聊了什么 / 那份稿子怎么改的”，无法指导后续工作。 |
| `Reuse Horizon Gate` | 它是否跨越当前消息、当前交付物或单次任务仍然成立？ | 一次性排版、案例顺序、临时 workaround、当前任务步骤和短期偏好。 |
| `Actionability Gate` | 能否表达可观察信号、判断标准、步骤、分支、质量门、例子或澄清问题？ | “他有品位”“他重视质量”“他喜欢舒服”“他的世界观很先进”等抽象评价。 |
| `Transfer & Safety Gate` | 若来源是其它项目 / 客户 / 组织，是否存在明确迁移依据，并能去除受限事实？ | 只在外部项目出现、没有迁移证据，或泛化后仍会泄露项目、客户、代码和资产细节。 |

准入覆盖的专业工作域不只限于编程：

| work domain | 有意义的个人工作知识 |
|---|---|
| `product` | 用户价值判断、功能边界、调研与验证方式、优先级和取舍标准。 |
| `technology` | 架构、模块边界、调试、测试、研究、实现与变更控制方法。 |
| `art` | 视觉质量标准、风格判断、参考选择、资产制作与美术反馈方法。 |
| `production_collaboration` | 学习、研究、计划、评审、沟通、知识分享和跨角色协作方法。 |

“世界观”不能成为无限容器。它只有在某个 work domain 中稳定影响具体决策，且能落成可验证的 `User Judgment Lens` 时才准入：

~~~text
产品：为什么先验证用户价值，再决定功能数量。
技术：为什么通过显式状态约束减少隐式耦合。
美术：为什么用色彩层级、信息密度和视觉节奏判断“舒适”。

不准入：人生观、政治 / 宗教立场、私人价值评价、性格标签和脱离工作问题的抽象信念。
~~~

不同卡片还需要通过各自的未来问题测试：

| card type | 至少能回答的未来问题 | 直接拒绝的近似对象 |
|---|---|---|
| Lexicon Entry | “他在这个工作语境里说 X 到底是什么意思，我应怎样避免误解？” | 只出现一次的普通词、项目代号、私人昵称、通用术语定义。 |
| Judgment Lens | “面对 Y，他通常看哪些信号、怎样权衡、什么情况例外？” | 泛化价值观、人格形容词、单次审美好恶或一次决策结果。 |
| Method Playbook | “遇到 Y，他通常怎样做、何时分支、怎样判断做够了？” | 当前任务日志、一次分享稿的案例顺序、公开教程复述、没有质量门的步骤清单。 |
| Collaboration Protocol | “在 Z 场景中怎样向他提问、反馈和确认，才能减少协作摩擦？” | 临时情绪、对个人心理的猜测、只在一次冲突中出现的反应。 |

截图中的 `Vibecoding 技术分享的叙事框架与案例组织` 默认不准入：它描述的是一次分享稿如何编排。如果材料进一步证明 owner 在多个任务中稳定采用“先抽原则、再选择能验证原则的案例、用反例检查误读、最后形成分享”的方法，才可以把这套跨任务流程作为独立 Method Playbook 候选；原分享稿及案例内容本身不进入卡片。

### 3.2 来源工作区、治理范围与无关项目

聊天属于当前 workspace，只能证明材料从哪里被观察到，不能证明其中所有内容都与当前项目或当前组织相关。候选必须分开记录：

~~~text
source_workspace_ids          # 材料在哪里被观察到
governed_work_scope_type      # organization | team | role_domain | project_family | owner_private_professional
governed_work_scope_ref       # 不透明授权 scope ref
work_domain                   # product | technology | art | production_collaboration
transfer_basis                # current_work_application | repeated_cross_task | explicit_owner_transfer
~~~

无关项目内容的处理规则：

~~~text
仅提到另一个项目 / 客户：不准入。
只在外部项目做过一次：本机 unbound_work_candidate，不生成正式卡、不上传。
在多个独立工作任务中重复使用：可以形成跨项目稳定性证据。
owner 明确说“这是我的通用方法，并希望用于当前工作”：可以作为 explicit_owner_transfer。
已经在当前团队 / 项目中实际采用：可以作为 current_work_application。
任何迁移都必须去除外部项目的受限事实；无法安全泛化时拒绝分享或完全拒绝治理。
~~~

准入状态只有三种：

| 状态 | 行为 |
|---|---|
| `admitted_work_candidate` | 进入 evidence ledger；达到卡片门槛后才允许深度抽取和正式 revision。 |
| `unbound_work_candidate` | 看起来属于专业工作知识，但未来用途、治理 scope 或迁移依据不足；只保留本机最小 metadata 和缺口，默认 90 天 TTL，不进入中央搜索。 |
| `rejected` | 生活 / 私人、通用知识、一次性内容、无未来问题、无迁移价值或风险不可控；写 Route / admission-version scoped negative cache。 |

`unbound_work_candidate` 到期前没有新的独立证据、owner 显式确认或安全 scope 绑定时自动清理，不能无限积累成另一个“关于这个人的一切”资料库。

---

## 4. 治理对象与资源模型

### 4.1 User Collaboration Handbook

`User Collaboration Handbook` 是某个 owner 的卡片目录和查询入口，不是单一正式正文，也不是完整个人档案。

~~~text
Handbook(owner_user_id)
  -> lexicon entries
  -> judgment lenses
  -> method playbooks
  -> collaboration protocols
  -> derived expertise lens
~~~

设计规则：

~~~text
按问题只加载 top K 相关卡片，不把整份 Handbook 注入每次 Agent 上下文。
每张卡独立确认、修订、分享和撤回。
同一个人可以有多个领域；同一个词也可以有多个上下文义项。
卡片之间可以建立受控关系，但不能借关系推导人格或能力评分。
Handbook index 可由正式卡片重建，不是唯一事实源。
~~~

### 4.2 User Knowledge Card 基础契约

四类正式卡片共享以下基础字段：

~~~text
resource_type:
  user_lexicon_entry
  user_judgment_lens
  user_method_playbook
  user_collaboration_protocol

provisional_card_id: 本机首次形成正式卡时由工程生成并持久化
provisional_resource_id: stable_id(owner_user_id + resource_type + provisional_card_id)
card_id: 中央确认后的 canonical card id；local_only / pending_canonical 时可空
resource_id: 中央确认后的 canonical resource id；本机确认前使用 provisional_resource_id
canonical_status: local_only | pending_canonical | canonical | redirected | identity_conflict
canonical_resource_id: 可空；中央 ack 后填写
revision: 单调递增
parent_revision
base_content_hash
owner_user_id
title
summary
work_domain: product | technology | art | production_collaboration
governed_work_scope_type: organization | team | role_domain | project_family | owner_private_professional
governed_work_scope_ref
source_workspace_ids
domain_tags
problem_types
question_types
future_use_questions
transfer_basis:
  current_work_application
  repeated_cross_task
  explicit_owner_transfer
content_body
evidence_refs
relation_refs
claim_basis:
  explicit_owner_statement
  owner_authored
  observed_pattern
review_state:
  inferred
  owner_confirmed
  conflict
  needs_refresh
lifecycle_status:
  active
  superseded
  revoked
visibility:
  local_private
  owner_private
  project_shared
  team_shared
extraction_confidence
last_confirmed_at
content_hash
updated_at
~~~

字段边界：

| 字段 | 含义 |
|---|---|
| `provisional_*` | 本机 durable identity；允许离线形成正式本机卡，但不能因此声称已经获得跨设备 canonical 身份。 |
| `card_id / resource_id` | 中央 canonical 身份。中央确认没有已有卡时可提升本机 provisional ID；命中已有卡时返回已有 canonical ID，并保留 provisional → canonical redirect。 |
| `canonical_status` | 区分本机可用与全局已收敛。`redirected` 不是复制一份卡，而是本机 identity 已映射到另一个 canonical resource。 |
| `content_body` | 可读的完整正式卡片正文；按 card type 使用不同模板。 |
| `work_domain` | 卡片服务的专业工作域，不允许使用 `life / personality / general_profile` 等开放值。 |
| `governed_work_scope_*` | 这张卡真正适用于哪个授权工作范围；不能由 source workspace 自动预填。 |
| `source_workspace_ids` | 只表示 evidence 从哪里被观察到，不代表卡片属于这些项目；默认只留本机 provenance / digest，不随共享卡暴露原始 workspace 标识。 |
| `future_use_questions` | 至少一个未来真实问题；无法提出问题的内容不形成正式卡。 |
| `transfer_basis` | 无关项目或跨项目经验为何可以迁移到当前工作知识；没有迁移依据时不得正式化。 |
| `claim_basis` | 这张卡来自明确陈述、owner 自己写的材料，还是多次观察形成的模式。 |
| `review_state` | 表示系统解释是否被 owner 确认，不表示对 owner 本人的可信度评价。 |
| `extraction_confidence` | 只表示语义抽取、目标匹配和连续性判断置信度，不能作为人员评分。 |
| `evidence_refs` | 本机 opaque ref、hash、cursor range 和短摘要；不含完整聊天。 |
| `visibility` | 每张卡独立控制，不允许用“分享 Handbook”一次暴露全部卡片。 |

正式卡片属于 LLM 生成且没有独立完整事实源的 Route 资产。它的完整正文和每个 revision 必须进入 durable resource content，不得只放在 cache、搜索摘要或 route hint 中。本机 formal card 与中央 canonical card 是两个状态维度：前者表示证据和内容门槛已经通过，后者表示跨 Agent / 跨设备身份与 revision 已由中央收敛。

### 4.3 User Lexicon Entry

用于解释某个 owner 的个人术语、缩写、隐喻或看似普通但具有个人含义的表达。

建议正文结构：

~~~text
surface_forms / aliases
language / locale
owner_definition
scope / domain
what_it_points_to
observable_signals
positive_examples
negative_examples / near_misses
related_terms
cross_language_equivalents / translation_traps
common_misunderstandings
clarifying_questions
context_variants
~~~

关键规则：

~~~text
不能用通用词典定义覆盖 owner 的个人含义。
同一个 surface form 在不同 domain 中可以有多个 sense。
不同 owner 使用同一个词时，资源绝不自动合并。
团队已确认的通用术语不应冒充个人术语；个人义项被团队采纳时，通过显式 promotion 形成新的团队资产。
只看到频繁用词不能证明含义；必须有解释、用法对比或足够一致的语境证据。
感性和审美词优先要求正例 + 反例 / near miss，仅有抽象形容词时保持 inferred。
~~~

例如，“舒适的美术调性”如果只有一句话，最多形成 candidate；当 evidence 能解释色彩、层级、形状语言、节奏、信息密度等可观察信号，并提供正反例时，才形成可供别人理解的卡片。

### 4.4 User Judgment Lens

用于描述 owner 在特定领域判断“好 / 坏、应该 / 不应该、值得 / 不值得”时使用的质量标准、取舍和领域心智模型。

建议正文结构：

~~~text
decision_question
scope / assumptions
quality_bar
signals_observed
tradeoffs
decision_heuristics
why_it_matters
preferred_patterns
anti_patterns
exceptions
examples / counterexamples
related_lexicon_refs
related_method_refs
~~~

Judgment Lens 必须是领域范围内的判断知识，例如：

~~~text
怎样判断一个 Unity 架构是否容易产生隐式状态。
怎样判断一份美术方案是否“舒适”而不只是“干净”。
怎样判断调研已经足够，可以从探索转向实现。
~~~

它不能扩写为“这个人重视品质”“这个人保守”“这个人追求完美”等人格或价值评价。

某个项目里的一次方案选择仍归 `design_thinking`；只有 owner 明确抽象为可复用判断，或同一判断逻辑在多个独立问题中稳定出现，才进入 Judgment Lens。

### 4.5 User Method Playbook

用于沉淀 owner 解决一类问题时可复用的完整方法，不限于 AI 协作、vibe coding 或编程。

建议正文结构：

~~~text
problem_class
desired_outcome
when_to_use
when_not_to_use
preconditions / required_inputs
phases / ordered_steps
decision_points / branches
quality_gates
method_component_refs
feedback_loops
failure_modes
adaptation_rules / variants
rationale / related_judgment_lenses
worked_examples
counterexamples
outcome_evidence
~~~

Method Playbook 必须同时回答：

~~~text
他做什么。
为什么这样做。
在什么条件下这样做。
每一步怎样判断够不够。
哪些地方最容易照搬失败。
~~~

项目内规定所有人必须执行的 workflow 归 `project_context_assets`；本卡描述 owner 可复用的方法，并不自动约束团队其他成员。

一次性完成某份分享、汇报、文案、迁移或修复所走过的步骤，不会因为步骤很多就自动成为 Method Playbook。必须能识别脱离该交付物后仍然成立的问题类别、触发条件、判断点、质量门和迁移依据；公开教程或 Agent 建议若没有 owner 的稳定适配，也不属于个人方法。

“他做 Unity 游戏 Bug 很少”不能直接形成方法。必须回到可观察证据：他怎样约束状态、怎样切模块、怎样验证边界、怎样安排测试、怎样做变更隔离，以及这些做法在哪些实际工作中出现。

`outcome_evidence` 只用于说明方法曾在何种任务中得到支持，不用于计算个人效率、质量分、缺陷率排名或“强弱”评价。

当 Playbook 已具备稳定触发条件、步骤、分支、质量门和例子时，可以生成 `skill_candidate` / `capability_candidate` 提升建议；是否转成正式 skill 或团队 capability 必须由 owner 和现有治理流程明确确认。

#### 4.5.1 方法本体、方法组件和证据必须分层

一个方法不能被压平成“一篇方法总结”，也不能因为引用了文件就把文件一并变成方法卡正文。以学习方法为例：

~~~text
先通过某个 Agent 建立技术全貌
  -> 用 learning-plan.md 制订学习计划
  -> 用 learning workflow 分阶段学习
  -> 用 sharing workflow 产出技术分享和演讲方案
~~~

这里至少包含四种不同对象：

| 对象 | 含义 | 本机持久化 | 中央服持久化 |
|---|---|---|---|
| `User Method Playbook` | 步骤、顺序、判断点、质量门、理由和适用边界。 | 完整 latest + 每个正式 revision。 | 它是本 Route 生成的新资产；权限允许时保存完整正式正文。 |
| Method Component | Playbook 实际调用的 md、Agent、workflow、skill、template、checklist 或 tool。 | 原文件留在原事实源；本机只建立稳定 artifact identity、内容 hash 和 compact 索引。 | 默认只保存 Manifest，不因被 Playbook 引用而上传组件正文。 |
| `Method Component Ref` | “哪一步为什么使用哪个组件、输入输出是什么、能否替换”的关系和接口契约。 | 写入 Playbook revision 和本机方法依赖图。 | 随 Playbook 保存关系与安全 metadata；不包含组件正文。 |
| Evidence | 证明 owner 确实这样做过的聊天、任务和 artifact 证据。 | opaque ref、摘要、hash 和 coverage。 | 只保存 count / mode / coverage digest，不上传原始 evidence。 |

因此，“方法能上传”与“方法使用的 md 能上传”是两个独立判断。分享 Playbook 绝不隐含分享其组件文件；组件只有经过自己的权限和治理流程，才可能被读取或提升成中央全文资产。

`Method Component` 不是第五种 User Knowledge Card，也不是一个新的 Route。它是对既有外部 artifact 的 canonical 引用；本 Route 只治理“该 artifact 在个人方法中的角色和契约”。

Playbook 正文必须保存足够的组件接口信息，即使 learner 暂时拿不到原组件，也能理解：

~~~text
这个组件在该步骤解决什么问题。
它需要什么输入，产出什么结果。
前一步的什么输出会交给它。
怎样判断它执行合格。
哪些能力必须保留，哪些实现可以替换。
缺失时应申请访问、生成等价替代物，还是停止执行。
~~~

如果去掉某个私有组件后，Playbook 只剩“调用 xxx.md”而无法理解或复现，这张 Playbook 尚未达到可分享门槛。owner 必须先补齐组件契约、安全泛化方法内容，或者保持 owner-private。

#### 4.5.2 Method Component Ref 契约

每个组件槽位建议使用以下闭合契约：

~~~text
component_ref_id: stable_id(playbook_resource_id + component_slot_key)
playbook_resource_id / playbook_revision
step_key / component_slot_key
artifact_id: 可空；unresolved slot 尚未绑定
component_resource_id: 可空；中央已有 Manifest 时填写
component_role:
  exploration_agent
  research_source
  learning_plan_template
  execution_workflow
  review_checklist
  sharing_workflow
  presentation_template
  supporting_tool
  other
component_kind:
  markdown
  agent
  workflow
  skill
  template
  checklist
  tool
  external_service
requiredness: required | replaceable | optional
purpose
input_contract
output_contract
quality_contract
substitution_contract
expected_revision / expected_content_hash
content_strategy: central_full | owner_read_through | local_only
availability_state: available | permission_required | owner_offline | missing | stale
access_policy_ref
last_verified_at
~~~

`component_ref_id` 标识 Playbook 中稳定的“组件槽位”，不由组件标题或内容 hash 生成。某一步从 `learning-plan-v1.md` 换成另一份等价模板时，槽位仍可保持稳定，并随 Playbook 新 revision 更新目标 artifact。

`content_strategy` 的含义：

| 状态 | 含义 |
|---|---|
| `central_full` | 组件经过独立、显式的资产治理后，中央已有授权全文；不是本 Route 因引用而上传。 |
| `owner_read_through` | 中央只有 Manifest；调用时按 ACL 经 Broker 回源 owner，owner 必须在线。 |
| `local_only` | 没有远程正文；组件 metadata 可能只在本机，也可能已有中央 Manifest。其他用户不能读取正文，共享 Playbook 只能提供组件契约或等价替代建议。 |

`availability_state` 是面向当前 caller 和当前时刻的动态结果，不能只根据 Manifest 静态推断。`owner_read_through + owner_offline`、没有 ACL、文件移动或 hash 过期都必须明确返回，不能降级成假装已经读取组件。

#### 4.5.3 Route 无关的 artifact identity

用户蒸馏不能依赖 Route 1 是否先发现或发布某个文件。两个 Route 应先复用同一个本机 `LocalArtifactRef`，再分别给它增加治理关系：

~~~text
LocalArtifactRef
  artifact_id: stable_id(owner_user_id + source_namespace + opaque_source_id)
  resource_id: 首次资源登记后固定
  owner_user_id
  source_namespace / opaque_source_id
  source_kind
  resolver_kind
  local_locator                     # 只保存在本机
  repo_fingerprint / relative_path  # 仅 repo 资产且策略允许时可进入 Manifest
  content_hash / source_revision / mtime
  access_status / acl_ref
  route_claims

route_claims:
  project_context_assets -> project_context_asset_ref
  user_distillation      -> method_component_ref
~~~

身份规则：

~~~text
content_hash 只标识版本，不能作为 artifact_id；文件更新不能变成另一个资源。
opaque_source_id 必须是 Registry / Resolver 发放的不透明稳定 ID，不能是原始绝对路径或可被字典反推的裸 path hash。
本机绝对路径、盘符和用户名不能进入中央 Manifest。
同一客户端内所有 Route 必须先查共享 Local Artifact Registry，不能各自产生一套 resource_id。
Route 1 先登记：用户蒸馏复用其 artifact_id / resource_id，只新增 method_component_ref。
用户蒸馏先登记：Route 1 后续识别同一 artifact 时复用身份，只新增 project claim。
同一个 artifact 可以同时是 project workflow 和某个个人方法的组件，不需要复制两份资源。
无法确定是同一 artifact 时保留两个候选并进入维护，不允许仅凭标题或相似摘要强行合并。
换设备后无法解析个人本地 artifact 时，保留中央 resource_id 并标记 missing，等待 owner 显式 rebind；不能仅凭相同 content hash 自动绑定另一文件。
~~~

#### 4.5.4 Route 1 已收录与未收录时的统一决策

| 组件现状 | 用户蒸馏行为 | 中央结果 |
|---|---|---|
| Route 1 已有中央 Manifest | 复用其 `resource_id`，新增 Playbook → component 关系和组件契约。 | 不创建第二个文件资源，不上传正文。 |
| Route 1 只有本机 artifact / Manifest，但因“不属于项目上下文”未发布 | 复用本机 `artifact_id`；正式 Playbook 需要它时，按本 Route 权限提交 metadata-only Method Component Manifest。 | 一个 canonical resource + user_distillation claim；正文仍留 owner。 |
| Route 1 从未见过，但聊天、owner-authored 方法或显式 teach 引用了该组件 | 用户蒸馏 SourceCollector 在授权边界内解析它，先登记 LocalArtifactRef 和本机 compact 索引。 | upload 允许且 metadata 安全时提交 metadata-only Manifest；否则 `local_only`。 |
| Route 1 因 `upload_enabled=false` 或 `team_broker_enabled=false` 未发布 | 本 Route 不得绕过同一上传权限。 | Playbook 和组件都只留本机。 |
| Route 1 因 `share_enabled=false` 未对团队发布，但 upload / Broker 允许 | 本 Route 可以为 owner 自己提交 owner-private Playbook 和 metadata-only 组件 Manifest。 | 其他用户不可发现；只有 owner 显式分享后才扩大 ACL。 |
| Route 1 因敏感、越界、不可读或 ACL 阻断 | 本 Route 不得用“方法组件”名义绕过。 | 关系保留为 `permission_required` / `missing` 占位；不提交敏感标题、路径或摘要。 |
| 组件后来被显式提升为 skill / capability / snapshot-authorized 资产 | 更新 ref 的 `content_strategy`，不改变 artifact identity。 | 可切为 `central_full`；该全文来自独立提升流程，不来自 Playbook 自动上传。 |

本 Route 不扫描所有 md 来填充这个目录。组件发现只来自 owner 显式绑定、Playbook 步骤中的实际引用、已授权 Agent Source Resolver 提供的 artifact ref，或其它 Route 已登记的 canonical artifact。无法解析的 `xxx.md` 先形成带角色和接口的 unresolved slot，等待 owner 绑定，不得按文件名在整台设备上搜索。

### 4.6 User Collaboration Protocol

用于记录协作者为了减少误解，应该怎样向 owner 提供上下文、表达反馈、提出挑战和确认含义。

建议正文结构：

~~~text
collaboration_situation
context_to_provide
effective_question_format
feedback_contract
preferred_granularity
ambiguity_hotspots
clarifying_questions
do / avoid
exceptions
owner_confirmed_examples
~~~

它只写可执行的协作约定，例如：

~~~text
讨论早期方案时，先给目标和约束，不要过早要求唯一结论。
美术反馈先指出具体视觉信号，再讨论整体感受词。
当他说“先充分调研”时，确认横向对象、纵向历史和停止条件。
~~~

它不能写“他不喜欢被质疑”“他情绪敏感”“他是视觉型思考者”等心理或人格推断。

`User Collaboration Protocol` 若要进入 `project_shared / team_shared`，必须经过 owner 对卡片正文的明确确认。多次观察只能形成本机 inferred candidate。

### 4.7 Derived Expertise Lens

“这个人的强项”不单独做成 AI 评分资源。使用端从 owner 已确认并允许共享的 Lexicon、Judgment Lens 和 Method Playbook 派生 `Expertise Lens`：

~~~text
owner_user_id
domain / problem types
supported_question_types
published_card_refs
demonstrated_artifact_types
scope / boundaries
updated_at
~~~

规则：

~~~text
只表示“公开沉淀过哪些可复用知识”，不表示能力等级。
搜索排序卡片和问题匹配度，不按人排名。
不能因为某人聊天多、工具多、卡片多就判定更强。
允许 owner 显式增加“可以来问我什么”的声明。
没有已发布卡片时，不从私有证据生成团队 expertise view。
~~~

### 4.8 卡片关系、身份与 revision

允许的核心关系：

~~~text
lexicon_explains_lens
lens_guides_method
method_uses_term
method_uses_component
method_variant_of
protocol_clarifies_term
card_supported_by_artifact
card_supersedes_card
~~~

工程先按 owner、domain、term、problem type 和本机索引生成 top K relation candidates，并为每个候选提供 opaque `card_ref_id`；该引用由工程解析为 provisional 或 canonical resource。LLM 只能引用候选集内 `card_ref_id`。`method_uses_component` 的 artifact identity 必须由工程通过 Local Artifact Registry 解析，LLM 只能选择已提供的 artifact candidate 或输出 unresolved slot，不能自行发明路径、artifact_id 或 resource_id。

自动持久化关系默认限制在同一 owner 内。不同 owner 之间的相似性只作为权限过滤后的搜索 / compare 结果或 maintenance suggestion，不自动建立“谁继承谁、谁更好”的长期关系。

身份和版本规则：

~~~text
标题、term surface、summary 和 content hash 都不能作为 resource_id。
owner_user_id 是 User Knowledge Card canonical 身份边界的一部分。
不同 Agent、窗口和设备只有在 owner_user_id 可验证为同一人时才允许归并。
term / alias / problem type / situation 只用于召回 canonical 候选，不直接生成 resource_id。
同 resource_id + 更高 revision：正常演进。
同 revision + 同 hash：幂等成功。
同 revision + 不同 hash：冲突，不覆盖。
低 revision：忽略并审计 out-of-order update。
owner correction 优先于自动观察，新 revision 保留被修正内容的历史。
不同 owner 的卡片永不自动合并。
~~~

### 4.9 User Knowledge Change Proposal 与 canonical Card

本地插件不能把每个 Agent、窗口或设备形成的卡片直接宣布为全局 canonical card。达到本机 formal card 门槛后，先保存完整 provisional revision；在上传策略允许时，再生成有界的 `User Knowledge Change Proposal`：

归并前先做“父卡片价值”判断：单次任务、一次措辞、某个案例或 artifact 只是 evidence / component / relation，不因内容完整就成为独立中央卡。只有能独立回答未来协作问题的稳定 term sense、decision lens、problem-class method 或 collaboration situation 才是 canonical card；局部证据应吸收到父卡 coverage、example、counterexample 或 relation 中。

~~~text
proposal_id
owner_user_id
origin_endpoint_id（仅 Broker 内部使用）
provisional_card_id / provisional_resource_id
card_type
work_domain / governed_work_scope_ref
candidate_match_keys: term / aliases / problem class / situation / domain
change_kind: create | extend | correct | confirm | supersede
proposed_content_body / content_delta
claim_basis / proposed_review_state
evidence_count / evidence_mode / coverage_digest
relation_refs / safe method component refs
base_resource_id / base_revision / base_content_hash
owner_action: none | teach | correct | confirm
confidence
~~~

Proposal 是中央治理输入，不是可推荐的 Context Resource。它只包含已经通过本机准入、安全检查和证据门槛的紧凑工作知识、完整候选卡正文或变化量，以及不可逆的 evidence digest；不包含 raw chat、transcript locator、source range、完整 evidence summary、思维链、工具过程、绝对路径或外部项目标识。

同一 Sidecar 可以按已验证 owner + card type + governed scope + 明确 candidate anchor 合并明显重复的 pending proposal，减少中央请求；不能凭标题或语义相似度在本机静默认定 canonical 身份。中央先用工程索引按 `owner + card type + scope / domain + semantic anchors` 取得少量候选，再由 Central Steward 在候选内给出：

~~~text
new：没有已有对象，建立新的 canonical card。
evolve：同一 card 的兼容扩展、收窄或修正，生成下一 revision。
duplicate：已有 revision 已覆盖该变化，幂等 no-op。
new_sense：同一 owner 的相似 term / 表达在不同语境中是独立义项，建立新 card。
conflict：变化与当前义项或并发分支不兼容，保留候选，不覆盖 canonical state。
supersede：owner 明确替代旧方法或旧义项，保留旧历史并更新 lifecycle。
~~~

中央 ack 必须返回 `canonical_card_id / canonical_resource_id / action / accepted_revision / content_hash`。若命中已有卡，本机原子写入 provisional → canonical redirect，并把尚未发布的关系和后续 revision 改为引用 canonical ID；历史 provisional revision 仍保留审计，不能伪造为从未存在。

这套归并只发生在同一 owner 内。不同 owner 即使使用同一词、同一方法或同一组件也保持独立卡片；跨 owner 相似性只能用于 ACL 过滤后的搜索、比较或维护建议。同一 owner 的同名词若 sense 不确定，默认 `new_sense_candidate / identity_conflict`，不能为了减少卡片数强行合并。

中央自动归并只能形成 `inferred` 的 owner-private revision。`owner_action=correct / confirm` 必须由工程验证确实来自 owner，其权重高于自动观察；中央可以为原正文分配 canonical identity 和 revision，但不能在改写正文后继续冒充 `owner_confirmed`。任何中央改写都只能成为新的 inferred draft，重新等待 owner 确认。中央也不能推进 `latest_shared_revision`。歧义、冲突或可能改变已确认含义时进入 owner review，不阻塞已有 revision 的读取。

---

## 5. Evidence、确认与冲突

### 5.1 Evidence 类型

| evidence mode | 可以证明什么 | 不能单独证明什么 |
|---|---|---|
| `explicit_owner_statement` | owner 明确解释某个词、判断或做法。 | 系统生成的卡片表述已经被 owner 逐字确认。 |
| `owner_authored_material` | owner 主动写下的术语表、方法文档、复盘或协作说明。 | 文档内容仍然适用于所有场景。 |
| `repeated_usage` | 某种含义或判断在多个独立语境中一致出现。 | 仅凭频率推出原因、人格或能力。 |
| `demonstrated_workflow` | 某个步骤、质量门或分支在实际任务中出现。 | 一次成功就代表稳定方法。 |
| `outcome_artifact` | 测试、代码、设计、复盘等结果与某个方法存在支持关系。 | 结果自动归因于个人能力或某一个方法。 |
| `owner_correction` | owner 明确否定、修正或限定已有卡片。 | 不能被更旧的重复 evidence 覆盖。 |

Agent 响应可以帮助理解上下文，但不能作为 owner 的个人术语、方法或判断 evidence，除非 owner 后续明确确认。其他成员对 owner 的描述只能成为待核实 hint，不能建立正式卡片。

### 5.2 不同卡片的证据门槛

Evidence 数量不能绕过工作知识准入。材料必须先通过 Work Scope、Owner-specific、Future Use、Reuse Horizon、Actionability 和 Transfer & Safety Gate，才允许进入下表计数；被拒绝的生活内容、一次性内容和无迁移依据的外部项目内容即使出现很多次，也不能累计成正式卡。

| card type | 本机 formal card 门槛 | 团队分享门槛 |
|---|---|---|
| Lexicon Entry | 一次明确 owner 定义 / owner-authored 说明，或至少两个独立语境中的一致用法与对比。 | owner 确认卡片正文；感性词需要例子和边界。 |
| Judgment Lens | 明确解释并有实例，或多个独立决策中出现同一判断逻辑。 | owner 确认；必须有 scope、tradeoff 和反例 / exception。 |
| Method Playbook | owner-authored playbook，或多个非重叠任务中出现稳定步骤、决策点和质量门。 | owner 确认；必须有适用边界和失败模式。 |
| Collaboration Protocol | 多次观察只能形成 inferred candidate。 | 必须 owner 确认，不允许系统自行发布。 |

“两个窗口”不是所有卡片的统一真理。证据门槛按 claim 类型计算，工程层校验 source 独立性、窗口去重和 owner 身份；LLM 判断语义是否表达同一个 term / lens / method / protocol。

达到本机 formal card 门槛只说明系统已有足够证据维护一张稳定卡，不等于 owner 已审阅系统生成的措辞。只有显式 `confirm` 操作才能写 `review_state=owner_confirmed`。

### 5.3 Evidence 独立性

~~~text
同一 transcript 的连续多轮默认属于一个 evidence cluster。
同一内容被多个 workspace 关联时只计一次。
同一个 artifact 被多条消息引用时只算一个 outcome source。
跨任务、跨时间或跨 workspace 的一致模式可以增加稳定性。
来自单一旧项目的大量相似消息不能靠数量绕过稳定性门槛。
来自无关项目的 evidence 必须共享同一 transfer_basis；只有项目名不同不能伪装成跨场景可迁移。
同一 source range 可以支持多类卡片，但每个具体 claim 只能计一次。
~~~

### 5.4 修正、冲突和新鲜度

~~~text
owner 明确修正 -> 生成下一 revision，旧义项保留历史但停止作为当前解释。
新 evidence 扩大 / 缩小适用范围 -> 同一 card revision 演进。
同一 owner 在不同 domain 使用同一词 -> 建立多个 sense，并显式标注 context。
可信 evidence 冲突 -> 保留最近 owner-confirmed revision，review_state=conflict。
只有自动观察、没有明确解释 -> review_state=inferred。
长时间没有聊天 -> 不自动把卡片判为失效。
出现反例、领域变化或 owner 表示“不再这样做” -> review_state=needs_refresh 或 superseded。
~~~

---

## 6. 权限、隐私与正式内容持久化

### 6.1 复用现有 LocalPolicies

不新增个人权限字段：

| 权限 | 本 Route 的解释 |
|---|---|
| `route_enabled` | 关闭后 Route 不处理任何事件。 |
| `distill_enabled` | 默认关闭；只有开启后才允许读取授权聊天增量并生成用户知识候选。 |
| `hook_observation_enabled` | 控制 Hook 来源的自动观察事件；关闭后不影响用户显式提供或确认卡片。 |
| `workspace_index_enabled` | 允许建立 transcript 与已启用 workspace 的确定性关联。 |
| `artifact_index_enabled` | 控制是否解析已登记 artifact、读取必要片段并建立本机方法组件索引；关闭后只能保留 owner 显式给出的未读取引用，不能根据文件内容补全组件契约。 |
| `upload_enabled` + `team_broker_enabled` | 允许提交安全 User Knowledge Change Proposal；中央治理接受后把完整 canonical revision 以 owner-private 方式持久化，不扩大 ACL。 |
| `share_enabled` | 允许 owner 对具体卡片显式扩大到 project / team ACL；不是自动分享开关。 |
| `owner_read_through_enabled` | 只用于经授权的 owner-side 外部资源读取，不允许读取原始聊天 evidence。 |
| `snapshot_fallback_enabled` | 允许返回已授权的 compact Handbook / card snapshot；不能代替正式完整 revision。 |

### 6.2 默认行为与卡片级分享

~~~text
distill_enabled=false：不建聊天 cursor、不读取 transcript、不生成 inferred candidate。
distill_enabled=true：允许本机后台蒸馏；新卡默认 local_private。
upload_enabled=false：完整卡片 revision 只保存本机 durable resources，标记 local_only。
upload_enabled=true + team_broker_enabled=true：可提交 Proposal 并做 owner-private canonical 持久化，不要求 share_enabled。
share_enabled=false：其他用户不可发现或读取 owner-private 卡片。
project_shared / team_shared：必须由 owner 对具体 card revision 显式确认和发布。
撤回某张卡：只撤回该卡，不影响 Handbook 其它内容。
~~~

`distill_enabled` 只控制自动读取聊天和自动生成 inferred candidate；owner 主动 teach / correct / confirm 属于显式资源操作，在 `route_enabled=true` 时仍可使用。

不能提供“分享我的整个用户画像”按钮。Handbook 的分享必须是卡片级、可审阅、可撤回的。

### 6.3 原文和敏感边界

~~~text
事件 payload 不包含 prompt、response 或完整聊天。
历史聊天正文由本机 Source Resolver 按未消费 cursor range 从 Agent 原事实源临时读取，不复制成长期 Route cache。
Hook 捕获的当前窗口 user / assistant final / compact summary 可以进入通用本机 Conversation Inbox；采用固定 14 天 retention、单调 cursor、机会式清理和 `central_publish_forbidden=true`。
一次后台处理形成的窗口安全投影只存在于 worker 内存或受控临时区，处理后释放；projection cache 只保存 hash / range / version，不保存正文。
中央服永远不接收 raw chat、完整 prompt / response、reasoning、tool trace 或 transcript locator。
长期 evidence 只保存短摘要、hash、不透明来源引用、时间和 coverage。
正式卡片可以保存 owner 术语及其释义，但不能保存大段原始对话。
敏感个人属性、健康 / 心理、私人关系、政治 / 宗教等内容默认进入安全 negative cache。
生活 / 私人、无关项目和其它 admission rejected 材料的 negative cache 只保存 hash、closed reason、admission version 和 coverage，不保存可读语义摘要。
~~~

### 6.4 正式生成内容不是 cache

每张正式卡片的完整 `content_body` 是不可由外部事实源直接恢复的生成资产，必须：

~~~text
在本机 durable resource content 区保存 latest 和每个不可变完整 revision。
cache 只保存候选、evidence 摘要和可重建索引。
中央接受 Proposal 后，以 owner-private 方式保存完整 canonical 正文、content hash、latest pointer 和 revision 历史。
第一版保存完整 revision snapshot，不依赖 diff 链恢复。
清理 cache 不得删除正式卡片。
新设备先同步 owner 的 ACL-filtered canonical card index 和 provisional redirect，再按 canonical resource_id 拉取 `latest_owner_revision`、content hash 和必要的完整 revision；后续提案以它作为 base。不得先按标题、term 或本机重新抽取结果创建另一张“看起来相同”的卡。
~~~

### 6.5 方法组件正文边界

组件文件属于有独立事实源的外部资产，与正式生成卡片使用不同持久化策略：

~~~text
Playbook content_body：本机 durable full revisions；权限允许且 Proposal 被中央接受时保存完整 canonical 生成正文。
组件 md / Agent / workflow 正文：留在原事实源；本 Route 默认只建立本机索引和中央 Manifest。
组件 compact summary / role / contract：可按 ACL 进入中央检索和关系索引。
组件本机绝对路径：永远不进入中央。
组件正文中央全文：只有组件经独立显式提升并获得 snapshot_authorized 后才允许，不由 Playbook 引用触发。
~~~

分享 Playbook 时，组件 metadata 的可见范围取 `min(playbook ACL, component ACL)`。若组件标题、摘要或存在性本身敏感，团队只看到 `component_role + interface contract + restricted`，不能看到真实文件名、路径或可反推私有项目的信息。

当 learner 请求执行一个方法：

~~~text
central_full：读取独立授权的组件资源。
owner_read_through：先做 ACL 校验，再按 resource_id 回源 owner；不暴露 locator。
local_only / permission_required / owner_offline：继续返回 Playbook，但明确组件不可用。
replaceable：可以按 substitution_contract 创建临时等价组件，不冒充原文件。
required 且不可替换：停止该步骤，给出最小访问申请，不猜测组件正文。
~~~

### 6.6 Owner 控制面

后台蒸馏不能取代 owner 对自身知识的控制。产品需要提供不打断日常工作的显式操作：

~~~text
teach：主动告诉 Handbook 一个术语、判断、方法或协作约定。
review：查看 inferred candidate、卡片正文、evidence 类型和 coverage。
correct：修改定义、步骤、边界、例子或 scope，生成下一 revision。
confirm：确认当前卡片准确表达自己的意思，review_state=owner_confirmed。
share：只发布所选 card revision，并选择 project / team ACL。
bind component：把 unresolved slot 绑定到一个已登记 artifact，或声明只保留可替换接口。
grant component access：单独授权某个组件 read-through；不等于分享全部方法文件。
revoke：撤回卡片的发现和读取权限，保留审计历史。
~~~

这些是显式资源操作，不要求发明 Route 专用 ContextEvent。系统不应在每次发现 candidate 时打断用户；未处理 candidate 留在本机 review queue，用户方便时统一审阅。

卡片内容继承来源的敏感边界：若正文仍能识别某个私有项目、客户或 artifact，visibility 不得超过相关 evidence ACL。只有 owner 将内容安全泛化、去除受限细节并确认新 revision 后，才允许扩大分享范围。

---

## 7. 事件订阅提案

本 Route 不要求新增事件名。以下全部引用 07 已登记事件；实现状态、生产 surface、payload 和节流以 07 为准。

| 事件 | Route 内部 action | Route 行为 |
|---|---|---|
| `workspace_enabled` | `adopt_owner_knowledge_history` | 固定接管边界，只枚举与 workspace 确定关联且位于接管前最近 14 天的历史窗口，建立有界 backfill / catch-up；不在事件线程读取正文或运行 LLM。 |
| `agent_session_started` | `open_observation_window` | 建立或恢复 window runtime，只记录安全引用。 |
| `workspace_opened` | `bind_window_workspace_context` | 绑定 workspace 语境和已有来源，不生成用户卡片。 |
| `agent_user_input_observed` | `mark_owner_expression_delta` | 更新 owner 输入 cursor hint；事件本身不携带正文。 |
| `agent_response_observed` | `mark_agent_context_delta` | 只登记上下文边界；Agent 响应不能直接成为 owner evidence。 |
| `agent_turn_completed` | `enqueue_window_delta` | 合并未消费增量为后台候选，不在每轮同步调用 LLM。 |
| `agent_conversation_compacting` | `flush_window_delta` | 在压缩前把未消费增量加入后台队列。 |
| `agent_session_ended` | `flush_window_delta` | 会话结束时把剩余增量加入后台队列。 |
| `agent_window_long_silence_observed` | `process_pending_user_knowledge` | 将 pending window 提高为适合后台处理的候选；不承诺立即完成。 |
| `service_reconcile` | `resume_pending_user_knowledge` | 恢复 pending / retryable 的 backfill、catch-up、incremental 和中央备份任务。 |
| `explicit_refresh` | `prioritize_pending_user_knowledge` | 用户明确要求更新 Handbook 时，提高已有候选和来源对账优先级；不绕过权限或证据门槛。 |

不监听：

~~~text
agent_tool_use_observed / agent_shell_command_observed / agent_mcp_tool_observed
agent_file_read_observed / agent_file_edit_observed
agent_task_created / agent_task_completed
agent_subagent_started / agent_subagent_completed
agent_teammate_idle_observed
~~~

这些事件可以证明发生过活动，却不能证明 owner 的术语含义、判断框架或方法。工具次数、提交数量和任务完成数永远不能积累为个人能力或方法 evidence。

### 7.1 Hook 与事件边界

~~~text
Hook、timer、MCP、Agent Adapter 只是 ContextEvent 的可能生产器。
事件描述事实，不包含 user_distillation、Route Action、Rule 或 Ability。
Route 只声明订阅和内部适配，不安装 Route 专用 Hook。
没有任何 Route 监听时，事件仍应安全存在并返回 routes_executed=0。
事件 payload 不承载聊天正文；正文由本机 Resolver 读取。
~~~

### 7.2 当前生产状态与前置缺口

| 事件 / 来源 | 当前状态 | Route 要求 |
|---|---|---|
| `workspace_enabled`、`explicit_refresh`、`service_reconcile` | 已有生产入口。 | 可用于接管、优先级和恢复。 |
| Agent lifecycle / turn 事件 | 已登记；不同 Agent 的默认 Hook 覆盖不同。 | 缺失时允许 transcript Resolver / reconcile 降级。 |
| `agent_response_observed` | 生产 surface 仍不完整。 | 只作为 context marker，不能成为 owner evidence。 |
| `agent_window_long_silence_observed` | 事件目录、通用窗口活动追踪器和 Sidecar 生产器均已实现。 | 直接复用；本 Route 只声明订阅，不自建 timer。 |
| Conversation Inbox | 已在 Hook 事件节流前捕获 user / assistant final / compact summary，并提供单调 cursor、14 天 retention 和重复抑制。 | 直接复用同一份本机 inbox；本 Route 维护独立消费 cursor，不重复抓取正文。 |
| Codex / Claude Code / Cursor Resolver | 已在设计演进 Route 实现原生窗口投影、workspace binding、coverage 和 HookInboxResolver。 | 抽到公共命名空间后复用；不允许用户蒸馏反向依赖 `design_thinking`。 |

正式订阅直接复用公共层已经收口的 window / session hash 和本机 opaque ref；本 Route 不重新生成身份，也不持久化原始外部会话 ID。

---

## 8. Source、Material 与增量

### 8.1 SourceRef

| SourceRef | 内容 | 正文边界 |
|---|---|---|
| `agent_history_snapshot_ref` | agent、稳定 opaque transcript ref、workspace binding evidence、`[adoption boundary - 14 天, adoption boundary]` 内窗口投影和 cursor range | `distill_enabled=true` 且 workspace 关联确定时读取；不以文件 mtime 猜测缺失时间戳。 |
| `agent_window_delta_ref` | window hash、opaque transcript ref、未消费 cursor range | 只读取当前 owner 的授权增量。 |
| `explicit_owner_assertion_ref` | owner 明确解释、修正或确认某张卡的安全引用 | 可读取该次显式提交内容；优先级高于自动观察。 |
| `owner_authored_knowledge_ref` | owner 已登记的术语表、方法文档、复盘、协作说明 | 按 workspace / artifact 权限读取必要片段。 |
| `work_artifact_evidence_ref` | 代码、测试、设计、评审或交付 artifact 的摘要引用 | 只支持方法 / 判断 claim，不能用于人员评价。 |
| `method_component_artifact_ref` | Playbook 步骤实际引用的 canonical artifact、组件 kind、hash 和 Resolver 状态 | `artifact_index_enabled=true` 时按 ACL 读取识别角色与接口所需的最小片段；长期不复制正文。 |
| `existing_artifact_identity_ref` | 共享 Local Artifact Registry 或中央 Manifest 中的 artifact_id / resource_id 候选 | 只用于跨 Route 身份复用和去重，不允许凭摘要扩大读取权限。 |
| `existing_user_card_revision_ref` | 当前 owner 已有卡片的 compact revision / durable content ref | 用于 continuity、relation 和 conflict 判断。 |

#### 8.1.1 复用公共 Conversation Governance Runtime

以下能力已经由设计演进 Route 验证，不进入用户蒸馏的重复开发范围：

| 公共能力 | 复用口径 |
|---|---|
| `EventDefinitionRegistry` / `ContextEventDispatcher` / `RouteRegistry` | 只新增 Route 注册和订阅，不修改 Dispatcher 算法。 |
| 通用 Hook Adapter 与 Sidecar 事件入口 | 继续负责多 Agent Hook 归一、事件节流和安全 payload；不安装用户蒸馏专用 Hook。 |
| `ConversationInbox` | 一次捕获供多 Route 消费；保留 user、assistant final 和原生 compact summary，排除 reasoning、tool、patch 和过程播报。 |
| Codex / Claude Code / Cursor / HookInbox Resolver | 复用 workspace 绑定、原生 turn 投影、14 天时间过滤、安全读取和 coverage。 |
| adoption / source inventory / backfill / catch-up / incremental | 复用固定 boundary、bootstrap cursor、live high watermark、失败不推进和接管期间不丢增量。 |
| 后台任务队列 | 复用任务合并、优先级、claim、retry、指数退避和重启恢复；当前增量高于 catch-up，高于历史 backfill。 |
| 内容 hash 与 cursor 幂等 | 复用同一 Route 内的精确重复抑制和跨 Agent 内容 hash 去重。 |
| Generated Route Asset revision 基础能力 | 复用完整正文、不可变 revision、hash 校验、latest 和中央恢复算法；存储路径和中央类型校验需从 `design_evolution` 泛化。 |
| Central Proposal / canonical revision engine | 复用 Proposal 持久队列、proposal idempotency、base / parent revision、兼容 rebase、冲突分支、canonical ack 和换机恢复；身份候选与 merge policy 由各 Route 注入，不能复用 Design Route 的跨 owner 对象身份。 |

这些实现当前部分位于 `plugin/design_thinking/`。正确落地顺序是先抽取：

~~~text
plugin/conversation_governance/
  models.py       # TranscriptSource / Message / Chunk / Coverage
  resolvers.py    # Codex / Claude Code / Cursor / HookInbox
  adoption.py     # boundary / source inventory / backfill / catch-up
  scheduler.py    # merge / priority / budget / retry / cursor
  projection.py   # 窗口安全投影 builder 与无正文 projection index
~~~

然后由 `design_thinking` 和 `user_distillation` 依赖公共层。禁止把现有文件复制一份改名，也禁止 `user_distillation -> design_thinking` 的反向依赖。

抽取时必须修正三项通用契约：

~~~text
transcript_ref_id 与 lookback / projection query 分离：同一原生聊天不能因两个 workspace 启用时间不同而获得两个事实身份。
Conversation Inbox 记录安全 owner_user_id / actor scope：用户蒸馏不能只凭 role=user 认定当前 owner。
source inventory 可以共享；last_processed_cursor、negative cache 和 detector version 必须按 Route 隔离。
~~~

设计演进对某个分片判定“不是设计活动”，不能证明其中没有个人术语或方法；不同 Route 只能共享来源和安全投影，不能共享语义 negative result。

Route 不扫描任意聊天目录，不枚举其他 owner 的历史，不按主题相似度扩大到用户全部对话。首次历史发现必须由 Agent 专用 Resolver 用 workspace root、记录 cwd、repo fingerprint 或 Agent project binding 等确定性证据绑定。

同样，Route 不扫描任意文件目录寻找“看起来像方法”的 md。只有已在材料中被实际引用、由 owner 显式登记、由 Agent Resolver 提供稳定 artifact ref，或已在 Local Artifact Registry 中存在的文件，才能成为方法组件候选。

### 8.2 Material

~~~text
WorkKnowledgeAdmissionMaterial
  - source workspace / task / artifact context
  - candidate work domain / governed scope candidates
  - owner-specific knowledge signal
  - future use question candidates
  - reuse horizon / actionability signals
  - external project / life / privacy risk
  - transfer basis / missing binding evidence

OwnerExpressionMaterial
  - owner input / authored fragment（仅处理期）
  - actor_user_id / speaker_role（工程确定）
  - window / source / cursor 安全引用
  - workspace / domain / task context
  - source hash / occurred_at
  - explicit assertion / correction marker

MethodDemonstrationMaterial
  - workflow summary
  - decision / quality-gate
  - dependency artifact refs 与 supporting evidence refs 分开
  - outcome relation
  - 不能包含个人效率指标

MethodComponentMaterial
  - canonical artifact candidate / existing resource_id
  - component kind / possible role / used_at_step
  - process-only minimum excerpt 或 owner 显式说明
  - safe title / summary candidate
  - input / output / quality / substitution contract candidate
  - content hash / revision / access status / ACL
  - Route 1 claim if present

ExistingArtifactIdentityBundle
  - exact canonical match
  - owner + source namespace 内 top K identity candidates
  - route claims / resource_id / hash / locator availability
  - 工程生成，LLM 不负责身份归一

ExistingUserCardBundle
  - verified owner + card type + governed scope / domain 内 top K compact canonical cards
  - canonical resource_id / latest owner revision / content hash
  - review_state / latest shared revision
  - known provisional redirect / pending branch digest
  - candidate relation refs

UserKnowledgeEvidenceBundle
  - claim-specific evidence summaries
  - distinct evidence cluster count
  - time / task / workspace diversity
  - contradiction / correction refs
  - coverage
~~~

### 8.3 游标、hash 与幂等

每个本机来源维护：

~~~text
last_observed_cursor
last_queued_cursor
last_processed_cursor
last_successful_material_hash
source_inventory_revision
coverage / source_unavailable_reason
updated_at
~~~

规则：

~~~text
重复事件只合并 marker，不重复排队同一 cursor range。
相同 source range + material hash + detector version 幂等 no-op。
同一 transcript_ref_id + native turn / cursor range 在多个 workspace 中只能作为同一份 owner evidence 计数一次。
source projection hash 可以跨 Route 共享；processed hash 和 negative cache 必须包含 route_scope / detector version。
没有可复用用户知识时写按 card type 区分的 negative cache。
正式 revision、candidate 或 negative cache 与 cursor advance 原子提交。
Source Resolver、LLM 或 Effect 失败时不推进游标。
多个高频事件合并为一个 pending window task。
owner correction 即使只出现一次，也不能被旧 cursor 的回补结果覆盖。
组件内容 hash 变化只更新 artifact revision；不能生成新的 artifact identity。
Playbook revision 必须固定当时的 component slot、target artifact 和 expected hash；组件后来变化不能静默改写旧 revision。
~~~

### 8.4 首次接管与跨 Agent 历史回补

~~~text
workspace_enabled.created_at -> adoption_boundary_at
  -> history_window_start_at = adoption_boundary_at - 14 days
  -> 每个已支持 Agent Resolver 枚举当前 owner、与 workspace 确定关联的 transcript ref
  -> 按消息 / turn 真实时间戳排除 14 天窗口之前的记录；时间戳缺失不进入自动回补
  -> 复用 Agent 原生 summary + owner input + assistant final 形成窗口安全投影
  -> 登记 owner-authored knowledge / artifact source inventory
  -> 将实际引用的方法组件登记到共享 Local Artifact Registry，不要求 Route 1 已收录
  -> 固定每个来源的 bootstrap_end cursor / revision
  -> 按来源、时间和大小分片建立 backfill task
  -> 接入后的 Hook 继续推进 live_high_watermark
  -> backfill 完成后处理 catch-up range
  -> 追平后进入普通 incremental
~~~

工程去重至少使用：

~~~text
owner_user_id
resolver_kind / agent_name
opaque transcript_ref_id
workspace_binding_hash
cursor range / content hash
detector version
~~~

卡片是 owner 级、可跨 workspace 的持续对象。相同 evidence 被多个 workspace 关联时只能计一次；不同项目中的新例子可以扩大方法适用范围，但不能重复创建同一张卡。

14 天只限制首次自动读取的聊天原文和本机 Conversation Inbox retention，不限制卡片寿命。已经形成的正式卡片、candidate、evidence digest 和 revision 不因原始窗口超过 14 天而删除；更早历史只能通过 owner 显式 `teach`、显式导入或后续已授权专项操作进入，不能由后台静默扩窗。

Resolver 不可用、历史删除或只能读取部分区间时保存 `source_unavailable`、`workspace_binding_uncertain` 和 coverage，不要求用户逐窗口补录，也不声称已经完整理解这个人。

### 8.5 LLM 成本漏斗与硬预算

“后台慢慢跑”只解决交互阻塞，不解决总成本。`task_batch_size`、消息分片和重试退避只能限制单轮吞吐；如果每个非空分片都调用一次 LLM，几千个唯一分片最终仍会形成几千次调用。因此本 Route 禁止直接复制设计演进当前的“一分片一治理 LLM”策略。

首次接管和稳态增量必须经过以下漏斗：

~~~text
最近 14 天历史窗口 / 当前 Conversation Inbox
  -> 公共安全投影：原生 summary + owner input + assistant final（0 LLM）
  -> 工程预检：ACL、owner attribution、空材料、时间边界、cursor、精确 hash、近似重复（0 LLM）
  -> 多窗口批量 Admission / Triage：判断工作域、owner-specific、未来问题、复用期限、迁移与安全，再识别 card type / candidate anchor
  -> rejected 写 negative cache；unbound 只留有 TTL 的本机最小候选
  -> admitted 才进入本机 evidence candidate ledger，累计独立窗口、任务和 workspace 证据
  -> 只有显式 owner 定义 / 修正、跨独立窗口重复、已有卡冲突或达到 card evidence 门槛时，进入深度抽取 LLM
  -> 生成 candidate / revision / negative cache，并原子推进该 Route cursor
~~~

成本边界必须是显式配置且有保守的有限默认值：

~~~text
max_windows_per_triage_batch       # 第一版建议不超过 8
max_triage_calls_per_cycle
max_deep_calls_per_cycle
max_llm_input_tokens_per_cycle
max_background_llm_calls_per_owner_per_day
max_background_llm_input_tokens_per_owner_per_day
reserved_explicit_owner_calls_per_day
~~~

任何 `0`、缺省或配置错误都不能解释为 unlimited。达到预算后：

~~~text
任务进入 budget_deferred，不算失败，不指数退避。
不推进尚未治理的 Route cursor。
当前窗口优先于历史 backfill；owner 显式 teach / correct 使用预留的显式操作额度，不能被自动历史队列耗尽。
保留 remaining source count、oldest pending time 和 coverage reason。
下一维护周期在预算恢复后继续；不要求为“最终收敛”突破预算。
~~~

批量 triage 只是候选筛选，不能直接形成 owner 定义或正式卡。工程可以复用同一窗口安全投影，但不能因为设计演进 Route 已调用过 LLM，就把其 Design Note 或 negative cache 当作用户知识 evidence。

---

## 9. 标准治理链

~~~text
ContextEvent
  -> UserDistillationRoute.accepts(event)
  -> Route 内部适配为 adopt / marker / enqueue / process / reconcile / retry
  -> 公共 Conversation Governance Runtime 提供 source inventory、窗口安全投影、cursor 和 coverage
  -> 工程预检完成 owner attribution、14 天边界、ACL、hash / 近似重复和 budget gate
  -> AdmissionMaterialBuilder 构建 WorkKnowledgeAdmissionMaterial 和授权 work scope candidates
  -> 批量 Admission / Triage 输出 admitted / unbound / rejected、work scope、future question、card type 和 candidate anchor
  -> SourceCollector 只为 admitted 或显式 owner 操作的候选解析 expression、artifact、component 和已有 card revision
  -> MaterialBuilder 构建 OwnerExpressionMaterial / MethodDemonstrationMaterial / MethodComponentMaterial / EvidenceBundle
  -> Detector 输出 lexicon / lens / playbook / protocol / component contract / relation / safety signal
  -> RouteRule 生成 candidate、本机 provisional / canonical-base revision、User Knowledge Change Proposal、pending、negative cache、promotion hint 或 no-op
  -> Ability 只生成 ContextEffect
  -> EffectApplier 原子写 runtime / cache / durable resource / queue / audit
  -> 中央异步按同一 owner 的 top K canonical candidates 执行 new / evolve / duplicate / new_sense / conflict / supersede
  -> 客户端应用 canonical ack、provisional redirect 和已接受 base revision
~~~

事件快路径只登记安全 marker、cursor、source inventory 和 pending task。正文读取、批量 triage、语义抽取和卡片治理进入通用后台 worker；Route 不创建自己的计时器或轮询器。预算不足时任务保持 `budget_deferred`，不能为了清空历史队列连续调用 LLM。

---

## 10. Detector、Rule、Ability 与 Effect

### 10.1 Detector

| Detector | 输入 | Signal | AI / 工程分工 |
|---|---|---|---|
| `UserWorkKnowledgeAdmissionDetector` | 多个 WorkKnowledgeAdmissionMaterial | `admitted_work_candidate` / `unbound_work_candidate` / `rejected` | LLM 判断 work domain、owner specificity、future use、reuse horizon、actionability 和 transfer；工程校验 scope candidate、权限、枚举和 rejection reason。 |
| `UserKnowledgeBatchTriageDetector` | admitted admission results + compact existing card anchors | `candidate_anchor_found` / `needs_more_evidence` / `no_user_knowledge_signal` | 识别可能 card type 和 candidate anchor；不能生成正式卡、owner 定义或人格结论。第一版可与 Admission 共用一次 batch LLM 输出，不允许串行重复调用。 |
| `UserLexiconCandidateDetector` | OwnerExpressionMaterial | `lexicon_candidate_found` / `ambiguous_term_usage` | LLM 识别个人义项、例子和边界；工程固定 owner、surface form、source range。 |
| `UserJudgmentLensDetector` | expression + decisions / examples | `judgment_lens_candidate_found` | LLM 提取领域判断逻辑；禁止扩写人格和泛价值观。 |
| `UserMethodPlaybookDetector` | expression + demonstration + artifact evidence | `method_candidate_found` | LLM 提取步骤、分支、质量门和失败模式；工程验证 evidence refs。 |
| `UserMethodComponentDetector` | playbook step + MethodComponentMaterial | `method_component_found` / `unresolved_component_slot` | LLM 只判断组件角色和接口契约；工程解析 artifact identity、ACL、hash、content strategy 和可用性。 |
| `UserCollaborationProtocolDetector` | 多次协作 evidence | `protocol_candidate_found` | LLM 生成可执行约定；团队分享必须 owner 确认。 |
| `UserKnowledgeContinuityDetector` | candidate + owner / type 内本机卡与已同步 canonical anchors | `new` / `evolve` / `duplicate` / `conflict` / `new_sense` | 插件侧结果只用于形成 Proposal 和本机 provisional 关系，不能宣布全局 canonical；LLM 只能引用候选集内 opaque `card_ref_id`，工程管理身份和 revision。 |
| `UserKnowledgeRelationDetector` | candidate + top K related cards | `relation_candidate_found` | LLM 建议受控关系；工程校验 relation enum 和 owner 边界。 |
| `UserKnowledgeEvidenceDetector` | claim + EvidenceBundle | `sufficient` / `insufficient` / `contradicted` | LLM 判断语义一致性；工程校验 evidence cluster 数量和独立性。 |
| `UserDistillationSafetyDetector` | 任意 candidate | `privacy_or_profile_risk` / `performance_inference_risk` | 确定性敏感扫描优先，LLM 辅助识别画像、冒充和人员评价。 |

### 10.2 RouteRule

| Rule | 条件 | Plan |
|---|---|---|
| `event_to_window_marker` | lifecycle / activity 事件通过权限门 | 更新 marker，不读正文。 |
| `window_delta_to_pending` | 存在未排队 cursor range | 合并后台任务。 |
| `preflight_duplicate_to_noop` | source range / projection hash / detector version 已处理，或近似重复已绑定同一 evidence | 不调用 LLM；写幂等 checkpoint。 |
| `admission_rejected_to_negative_cache` | 生活 / 私人、通用知识、一次性内容、无未来问题、无迁移依据或风险不可控 | 按 admission version + rejection reason 写 negative cache，不进入 card triage。 |
| `unbound_work_to_expiring_candidate` | 专业工作属性可能成立，但 work scope、future use 或 transfer basis 不足 | 只写本机最小候选和 missing evidence，默认 90 天 TTL；不深度抽取、不上传。 |
| `admitted_work_to_card_triage` | 六道工作知识闸门通过 | 进入 card type / candidate anchor triage 和 evidence ledger。 |
| `triage_negative_to_negative_cache` | 已准入工作材料仍没有目标 card signal | 按 card type / detector version 写 negative cache并提交 cursor。 |
| `budget_exhausted_to_deferred` | 当前 cycle / owner day 调用数或 token 达到上限 | 标记 `budget_deferred`，不调用 LLM、不推进 cursor、不算失败。 |
| `explicit_owner_claim_to_candidate` | owner 明确解释 / 修正一项已通过工作知识准入的内容 | 建立高优先级本机 candidate，保留 claim_basis；显式不代表可绕过生活 / 私人 / scope 安全边界。 |
| `single_observation_to_inferred_candidate` | 已准入但只有一次观察且无明确解释 | 本机 inferred candidate，不形成可分享卡。 |
| `sufficient_claim_to_card_proposal` | 达到该 card type 门槛、风险低 | 先写本机正式完整 provisional revision；upload 允许时以最近 canonical base 生成 User Knowledge Change Proposal，不把本机判断直接发布为 canonical。 |
| `owner_confirmation_to_confirmed_proposal` | owner 审阅并确认当前正文 | 本机 durable 记录 owner-confirmed revision；已有 canonical base 时提交高优先级 confirm Proposal，中央 ack 前不扩大团队 ACL。 |
| `resolved_component_to_local_dependency` | 组件已由 Local Artifact Registry 精确解析 | 复用 artifact_id / resource_id，写 component ref 和方法依赖边。 |
| `unresolved_component_to_slot` | 只知道组件角色或名称，无法安全解析 artifact | 保留接口契约和 unresolved slot，不扫描整台设备、不伪造资源。 |
| `formal_playbook_component_to_manifest` | 正式 Playbook 引用组件、metadata 安全且 upload policy 允许 | 已有中央资源则只写关系；否则提交 metadata-only Method Component Manifest，绝不携带组件正文。 |
| `restricted_component_to_redacted_relation` | 组件敏感、越界、不可读或 ACL 小于 Playbook ACL | 不提交标题 / 路径 / 摘要；只保留受限角色、接口和 unavailable reason。 |
| `correction_to_revision_proposal` | owner 修正 term / lens / method / protocol | 本机生成高优先级 correction revision 和 Proposal，旧义项进入历史；中央不能被更旧自动观察覆盖。 |
| `conflict_to_pending` | 可信 evidence 冲突 | 保留最近 confirmed revision，review_state=conflict。 |
| `canonical_ack_to_identity_mapping` | 中央返回 new / evolve / duplicate / new_sense / supersede | 原子写 canonical ID、accepted revision 和 provisional redirect；关系与后续提案切到 canonical ID。 |
| `canonical_conflict_to_review` | 中央返回 identity / revision conflict | 保留本机分支与最近 canonical revision，进入 review，不静默覆盖。 |
| `no_reusable_knowledge_to_negative_cache` | 分片没有目标知识 | 按 source range + card type 写 negative cache。 |
| `profile_risk_to_reject` | 人格、心理、敏感属性、能力 / 效率评价 | 不建卡，写安全审计。 |
| `confirmed_card_to_share_hint` | owner-confirmed 且风险低 | 只写卡片级分享 hint，不自动扩大 ACL。 |
| `playbook_to_promotion_hint` | Playbook 结构达到可执行门槛 | 写 skill / capability candidate；不自动提升。 |
| `published_cards_to_expertise_lens` | 存在可见 confirmed cards | 工程派生问题 / 领域 lens，不打人员分。 |

### 10.3 Ability / Effect

| Ability | 主要 Effect |
|---|---|
| `UpdateUserObservationWindowAbility` | `UpsertObservationWindowRuntime`。 |
| `RegisterUserDistillationAdoptionAbility` | `UpsertAdoptionBoundary` / `UpsertSourceInventory` / `UpdateCoverage`。 |
| `EnqueueUserDistillationTaskAbility` | `UpsertPendingRouteTask`。 |
| `WriteUserDistillationBudgetAbility` | `ConsumeGovernanceBudget` / `MarkBudgetDeferred` / `UpdateBudgetCoverage`。 |
| `WriteUserWorkAdmissionAbility` | `AppendAdmissionCheckpoint` / `UpsertExpiringUnboundCandidate` / `WriteAdmissionNegativeCache`。 |
| `WriteUserKnowledgeEvidenceAbility` | `UpsertEvidenceSummary`；不含 raw chat。 |
| `WriteUserKnowledgeCandidateAbility` | `UpsertLocalCandidate`。 |
| `CommitUserKnowledgeCardAbility` | `AppendDurableCardRevision` / `SetLatestLocalCardRevision` / `UpsertLocalResourceManifest`；中央 ack 前标记 provisional / pending_canonical。 |
| `EnqueueUserKnowledgeProposalAbility` | `UpsertCentralUserKnowledgeProposalTask`；只携带安全 Proposal 和 durable proposed content ref，不携带原始 evidence。 |
| `ApplyCanonicalCardAckAbility` | `UpsertCanonicalCardMapping` / `RedirectProvisionalResource` / `SetAcceptedBaseRevision` / `RebindPendingRelations`。 |
| `UpsertUserKnowledgeRelationAbility` | `UpsertTypedCardRelation`。 |
| `RegisterLocalMethodArtifactAbility` | `UpsertLocalArtifactRef` / `AttachRouteClaim`；只在本机保存 locator。 |
| `UpsertMethodDependencyAbility` | `UpsertMethodComponentRef` / `UpsertMethodDependencyEdge` / `UpdateComponentIndex`。 |
| `EnqueueMethodComponentManifestAbility` | `UpsertCentralManifestTask` / `UpsertCentralMethodComponentRelationTask`；effect 不含组件正文。 |
| `RebuildUserHandbookIndexAbility` | `UpsertDerivedHandbookIndex` / `UpsertDerivedExpertiseLens`。 |
| `WriteUserDistillationPendingAbility` | `AppendReviewHint` / `MarkRetryable`。 |
| `WriteUserDistillationNegativeCacheAbility` | `WriteNegativeCache`。 |
| `WriteCardShareHintAbility` | `AppendRouteHint`，不执行发布。 |
| `WriteCardPromotionHintAbility` | `AppendCapabilityCandidateHint`，不创建 skill / capability。 |
| `EnqueueUserCardBackupAbility` | local_only 模式切换为允许上传时，基于 durable revision 生成 Proposal；不能绕过 canonical 归并直接覆盖中央资源。 |
| `AdvanceUserDistillationCursorAbility` | `AdvanceProcessedCursor`；只在治理结果原子成功后提交。 |
| `WriteUserDistillationAuditAbility` | `AppendEventLog` / `AppendGovernanceLog`。 |

LLM 不能直接写资源、创建 canonical card_id、增加 revision、推进 cursor、确认卡片、发布卡片、评价人员或创建团队 capability。插件侧 LLM 只能建议 candidate match；中央 canonical ID、revision 顺序、redirect 和 ACL 由工程层提交。

---

## 11. 本机状态

| 路径 | 内容 |
|---|---|
| `runtime/conversation-inbox/index.json` | 多 Route 共用的 workspace / agent / window、high watermark、retention coverage 和安全 owner scope；不含正文。 |
| `queue/conversation-inbox/{inbox_ref_id}.jsonl` | Hook 捕获的 user / assistant final / compact summary；多 Route 共用、仅本机、14 天 retention，禁止中央发布。 |
| `runtime/conversation-governance/source-inventory.json` | 公共稳定 transcript_ref、Agent、workspace binding、projection version 和 coverage；不保存 Route 语义结论。 |
| `runtime/user-distillation/windows.json` | 本 Route 对共享 window 的 pending / processed 状态；不复制 inbox 正文。 |
| `runtime/user-distillation/cursors.json` | observed / queued / processed cursor。 |
| `runtime/user-distillation/adoptions.json` | owner 级 adoption boundary、固定 14 天历史窗口、Route cursor、coverage、backfill / catch-up；引用公共 source inventory。 |
| `runtime/user-distillation/budgets.json` | cycle / owner-day 的 triage、deep call 和 input token 消耗，budget deferred 数量与最老 pending 时间。 |
| `queue/routes/user_distillation/pending.jsonl` | 合并后的 backfill、incremental、retry 和 reconcile 任务。 |
| `cache/conversation-governance/projection-index.json` | 可重建的 source hash、projection version、turn ranges、角色和大小索引；不保存投影正文。窗口安全投影只在处理期从原事实源 / Conversation Inbox 构建并供同一 worker batch 复用。 |
| `cache/user-distillation/admission-negative-cache.jsonl` | admission version、projection hash、rejection reason 和 scope digest；不保存生活 / 私人正文。 |
| `cache/user-distillation/unbound-work-candidates.json` | work domain、future question hint、missing scope / transfer evidence、opaque refs 和 expires_at；默认 90 天，不进入中央。 |
| `cache/user-distillation/evidence/*.json` | 可重建 evidence summary、hash、source range。 |
| `cache/user-distillation/candidates/*.json` | inferred / insufficient / conflict candidates。 |
| `cache/user-distillation/negative-cache.jsonl` | 已检查但没有可复用知识或触发安全拒绝的 range。 |
| `cache/user-distillation/handbook-index.json` | 可重建的本机 compact Handbook index。 |
| `resources/user-distillation/canonical-card-mappings.json` | durable 的 provisional → canonical redirect、中央 action、accepted revision / hash 和最近同步时间；不是 cache。 |
| `artifacts.local.json` | Route 无关的 durable Local Artifact Registry：artifact identity、resource_id、locator、hash、ACL 和 route claims；不是 cache。 |
| `cache/user-distillation/method-component-index.json` | 可重建的组件 kind、role、safe summary、content strategy、可用性和 artifact_id 索引，不保存组件正文。 |
| `cache/user-distillation/method-dependency-graph.json` | 可由正式 Playbook revision 重建的 method → component slot → artifact 关系图。 |
| `resources/user-distillation/{resource_ref_id}/latest.md` | 当前正式完整卡片正文，不是 cache；中央 ack 前 `resource_ref_id` 为 provisional，ack 后当前视图通过 redirect 指向 canonical。 |
| `resources/user-distillation/{resource_ref_id}/revisions/{revision}-{content_hash}.md` | 每个不可变完整 revision；redirect 不删除 provisional 历史。 |
| `resources.local.json` | 卡片 Manifest、latest revision、durable content ref，以及 metadata-only 方法组件 Manifest。 |
| `queue/route-hints/user_distillation.jsonl` | owner 可审阅的分享 / promotion 候选。 |
| `queue/central-proposals/user_distillation.jsonl` | User Knowledge Change Proposal、durable proposed content ref、base revision / hash 和重试状态；不含 raw evidence。 |
| `queue/central-publish/user_distillation-components.jsonl` | 显式标记为 manifest-only 的组件 / 关系任务；与卡片 Proposal 使用不同 schema，组件正文必须为空。 |
| `queue/review-hints/user_distillation.jsonl` | 冲突、隐私、证据不足和待确认卡片。 |
| `logs/user-distillation-events.jsonl` | 安全事件和治理审计。 |

本机索引分三层，职责不能混在 `resources.local.json` 一张表里：

~~~text
Identity Index
  -> “这是不是同一个文件 / Agent / workflow”
  -> artifact_id、resource_id、source namespace、locator、hash、route claims

Component Semantic Index
  -> “它在方法里能做什么”
  -> kind、role、safe summary、input / output / quality contract、可用性

Method Dependency Graph
  -> “哪张 Playbook 的哪一步依赖它，是否可替换”
  -> playbook revision、step、slot、requiredness、expected hash、substitution contract
~~~

Route 1 是否发布只会改变 Identity Index 中有没有既有中央 `resource_id`，不会阻止后两层在本机建立。组件全文继续由原文件或原 Agent / workflow 事实源提供，本机 compact index 不是正文副本。

除通用、14 天有界且禁止中央发布的 Conversation Inbox 外，本机 runtime / cache / Route queue / logs 禁止保存 raw prompt、raw response、reasoning、tool result、shell command 和完整聊天。Conversation Inbox 也只能保存受支持的 user、assistant final 和 compact summary，不保存 reasoning、tool、patch 或过程播报。正式卡片正文只保存治理后的工作知识，不保存生成过程或原始 evidence；方法组件正文继续留在原文件，不复制进 cache 或 publish queue。

---

## 12. 插件侧 LLM 契约

插件侧 LLM 分为批量 triage 和深度抽取两种任务。两者共享模型配置和预算账本，但 prompt、schema、输入规模和权限不同。

批量 triage 一次接收不超过配置上限的 compact window projections，输出：

~~~text
windows:
  - projection_ref_id（只能来自输入）
  - admission_status: admitted_work_candidate | unbound_work_candidate | rejected
  - rejection_reason:
      life_or_private
      unrelated_external_context
      one_off_content_production
      generic_knowledge
      project_fact_or_progress
      transient_state
      no_future_use
      not_actionable
      privacy_or_scope_risk
  - work_domain: product | technology | art | production_collaboration | none
  - governed_work_scope_candidate（只能来自工程候选，可空）
  - future_use_questions
  - transfer_basis: current_work_application | repeated_cross_task | explicit_owner_transfer | none
  - missing_admission_evidence
  - likely_card_types
  - candidate_anchors
  - disposition: deep_extract | accumulate_evidence | negative
  - short_reason
risk_flags
~~~

Triage 不能输出卡片正文、owner 定义、正式 relation、artifact identity 或分享建议。`governed_work_scope_candidate` 只能从工程提供的授权 scope 中选择；workspace binding 不能自动成为 governed scope。`negative` 只对当前 projection hash + admission / triage version + card type 生效。

深度抽取只处理已通过 Work Knowledge Admission，且通过 triage、达到 evidence 门槛或来自 owner 显式工作知识操作的本机授权 material，以及工程预筛的 top K cards，基础输出：

~~~text
candidate_card_type
candidate_title
summary
admission_ref_id（只能来自 admitted 输入）
work_domain
governed_work_scope_ref（只能复用工程确认值）
domain_tags
problem_types
question_types
future_use_questions
transfer_basis
claim_basis
matched_card_ref_id（只能来自工程候选集，可空）
continuity_suggestion: new | evolve | duplicate | conflict | new_sense | supersede
proposed_change_kind: create | extend | correct | confirm | supersede
relation_candidates（只能引用工程候选）
evidence_claims
owner_confirmation_needed
extraction_confidence
risk_flags
decision_summary
~~~

按 card type 的内容输出：

~~~text
lexicon:
  surface_forms
  language / locale
  owner_definition
  context_variants
  signals
  examples / counterexamples
  translation traps
  clarifying_questions

judgment_lens:
  decision_question
  quality_bar
  signals
  tradeoffs
  heuristics
  rationale
  exceptions
  examples / counterexamples

method_playbook:
  problem_class / outcome
  applicability / preconditions
  phases / steps
  decision_points
  quality_gates
  failure_modes
  adaptation_rules
  rationale
  outcome evidence refs
  component_slots:
    - component_slot_key
    - step_key
    - component_role / component_kind
    - matched_artifact_candidate_id（只能来自工程候选集，可空）
    - requiredness
    - purpose
    - input / output / quality contract
    - substitution contract

collaboration_protocol:
  situation
  context_to_provide
  question / feedback format
  ambiguity hotspots
  clarification prompts
  do / avoid
  exceptions
~~~

工程必须校验：

~~~text
matched_card_ref_id 和 relation refs 属于传入 top K，且 card owner 必须与当前 verified owner 完全一致。
triage projection_ref_id 属于当前 batch；窗口数、输入 token、cycle budget 和 owner-day budget 均未越界。
admission status、work domain、rejection reason 和 transfer basis 属于闭合枚举；governed scope 来自工程候选且 caller 有权。
life / private、无未来问题、一次性内容和无 transfer basis 的外部项目材料不能 disposition=deep_extract。
只有 admitted 且 disposition=deep_extract、显式 owner 工作知识操作或已满足 evidence 门槛的候选可以进入深度抽取。显式操作可以跳过重复证据等待，但不能跳过 Work Scope、Safety 和权限闸门。
深度输出 admission_ref_id 必须指向 admitted input；work_domain / governed scope / transfer basis 不能被 LLM 扩大，future_use_questions 至少保留一个可执行问题。
future_use_questions 必须映射到允许的 explain_term / understand_judgment / apply_method / collaborate_with 等 question type，并引用材料中的明确对象或场景；“以后可能有用”不能作为准入理由。
matched_artifact_candidate_id 属于工程传入的 artifact candidate；若没有候选，只能输出 unresolved slot。
artifact_id、resource_id、locator、hash、content strategy 和 availability 由工程确定，LLM 不能生成或改写。
evidence refs 存在、可见，且 cursor range 没有重复计数。
Agent response 没有被当成 owner claim。
actor_user_id / speaker_role 与当前 owner 匹配，LLM 不能自行认定说话人。
没有人格、心理、敏感属性、能力、价值或效率标签。
没有 voice clone、代发言或“完整理解这个人”的内容。
domain-scoped judgment 没有被扩大为泛化人格 / 世界观。
正式 card type 满足各自 required sections。
team share candidate 必须 owner_confirmed。
共享正文不得暴露超出 evidence ACL 的项目、客户、artifact 或内部术语细节；泛化后的正文需要 owner 再确认。
provisional / canonical card_id、resource_id、revision、base / parent、redirect、visibility 和权限由工程确定；插件侧 continuity 只是 Proposal 建议，不是 canonical 决议。
组件 contract 不能摘录受限文件正文，也不能把本机路径写入共享 Playbook。
decision_summary 只能是短治理结论，不保存 LLM 思维链。
~~~

LLM 不可用时不使用关键词硬造个人术语或方法；任务保持 pending / retryable，cursor 不推进。

---

## 13. 中央持久化、分享与视图

### 13.1 本地 Proposal 与中央 canonical Card

中央服不监听聊天、不运行窗口定时器，也不接收本机 candidate ledger。它只接收本机已经通过 Work Knowledge Admission、Evidence Gate、安全校验和上传策略的 `User Knowledge Change Proposal`，再把同一 owner 从不同窗口、Codex / Cursor / Claude Code 和不同设备提交的兼容变化治理为统一 User Knowledge Card。

中央只接受 `admitted + formal` Proposal。`unbound_work_candidate`、`rejected`、证据不足 candidate 和生活 / 私人安全拒绝结果留在本机；中央不能把本机未准入内容重新解释成可共享知识，也不能依靠 source workspace 或主题相似度扩大 governed scope。

中央负责：

~~~text
按 verified owner + card type + governed work scope / domain 取得少量 canonical 候选。
判断 Proposal 是 new、evolve、duplicate、new_sense、conflict 还是 supersede。
跨窗口、Agent 和设备归并同一 owner 的兼容变化。
按 base revision / parent revision / content hash 处理幂等、重放、乱序、rebase 和并发冲突。
为已接受的 canonical revision 保存完整不可变正文、timeline、latest_owner pointer 和搜索视图。
返回 canonical ID、accepted revision / hash、action 和 provisional redirect。
在 owner 显式确认与 ACL 允许时维护独立 latest_shared pointer。
~~~

canonical 候选召回必须先由工程索引按 `owner_user_id + card type + governed scope / work domain + semantic anchors` 收窄。term、alias、problem type、question type、situation 和 summary 只用于候选召回；不能直接生成 resource_id，也不能扫描整个 Handbook 后把最相似卡片强行合并。

User Knowledge Card 的身份规则与 Design Evolution Note 不同：owner 是 canonical 身份的必要组成部分。不同 owner 的 Proposal 永不进入同一个 canonical card；只有 identity 服务确认是同一 owner 的不同 endpoint，才允许跨设备归并。同一 owner 的相似表达仍可能是 `new_sense`，置信度不足时保留分支或请求 owner review。

各层职责：

| 层级 | 可以看到什么 | 负责什么 | 不能做什么 |
|---|---|---|---|
| 本地插件 LLM | 当前 owner 授权的窗口安全投影、owner-authored artifact 必要片段、已有本机 / 已同步 card anchors | 工作知识准入、证据聚合、抽取安全候选正文和变化、形成 Proposal | 不能把本机结论宣布为跨设备 canonical，也不能读取未授权来源 |
| Central Steward LLM | 待治理 Proposal、当前 canonical revision、工程筛选的同 owner top K candidates、compact relation / component refs | 同卡连续性、new sense、兼容变化归并、冲突和 supersede 判断，生成 inferred owner-private revision；owner-confirmed 原文只做身份 / revision 治理 | 不能读取原始聊天 / evidence，不能跨 owner 合并，不能决定 ACL、替 owner 确认或改写后保留 confirmed 状态 |
| 工程层 | identity、owner、scope、ACL、proposal id、base revision、hash、时间和状态 | 幂等、顺序、redirect、冲突保护、原子持久化、索引和审计 | 不能用关键词或 hash 猜个人含义 |

中央治理在后台运行，不阻塞 Agent。使用端只读取最近一次已经提交并建索引的 canonical revision；pending Proposal 只能提供“可能存在待治理变化”的新鲜度提示，不能在查询时同步触发全量蒸馏或 canonical 维护。中央不可用时，本机 provisional / 已知 canonical-base revision 继续可读，Proposal 留 durable queue 重试，不能静默覆盖中央当前状态。

### 13.2 Owner-private 持久化与团队分享分开

正式卡片是生成资产：

~~~text
upload_enabled=true + team_broker_enabled=true
  -> 本机提交 User Knowledge Change Proposal
  -> 中央接受后保存完整 canonical revision
  -> 默认 owner-private，只有 owner 可发现 / 读取
  -> 不要求 share_enabled

owner 明确确认某张 canonical card + share_enabled=true + ACL 通过
  -> project_shared 或 team_shared
  -> 只扩大该 revision / 后续授权 revision 的可见范围
~~~

owner-private 最新版本和对外已发布版本使用不同指针：

~~~text
latest_owner_revision：owner 当前可见的最新 canonical 正式 revision。
latest_shared_revision：最近一次 owner 明确确认并分享的 revision。
自动观察 Proposal 生成的新 revision 默认只推进 latest_owner_revision，不能自动替换团队正在读取的版本。
owner 明确修正已分享卡片时，旧 shared revision 先标记 needs_refresh；新 revision 经确认后再推进 shared pointer。
~~~

中央 Proposal 接收字段：

~~~text
proposal_id / owner_user_id / Broker 内部 endpoint identity
provisional_card_id / provisional_resource_id
card type / work domain / governed work scope ref
candidate match keys / change kind
proposed content body / content delta
base resource id / revision / content hash
claim basis / proposed review state / owner action
evidence count / mode / coverage digest
safe relation refs / method component refs
transfer basis（不含外部项目细节）
updated_at
~~~

中央服不接收：

~~~text
raw chat / prompt / response / reasoning
transcript ref、window / session ID、本机 locator、source range
原始 source_workspace_ids 和外部项目 / 客户标识；中央只接收已授权 governed scope ref 或安全 digest
完整 evidence summary 文件
工具次数、消息数量、效率或能力字段
未授权私有卡片的搜索 doc
rejected / unbound / insufficient candidate、生活 / 私人材料和外部项目原始标识
~~~

### 13.3 方法组件只发 Manifest，不随方法卡上传正文

中央入口必须区分两种 payload，不能用同一个“resource upload”模糊处理：

~~~text
user_knowledge_change_proposal
  -> User Method Playbook 等本机正式生成卡的安全 Proposal
  -> proposed content + base revision + evidence digest
  -> 中央治理后才形成 canonical Manifest + immutable full revision

external_method_component_manifest
  -> md / Agent / workflow / template 等外部事实资产
  -> Manifest + component contract + relation only
  -> full_content 必须为空
~~~

若组件尚无中央资源，本 Route 可以在正式 Playbook 确实引用它、metadata 已脱敏且权限允许时提交：

~~~text
resource_id / artifact_id
resource_type = user_method_component
owner_user_id
component_kind
resolver_kind
safe title / summary
content_hash / source_revision
content_strategy = owner_read_through | local_only
owner_endpoint_id（仅 Broker 内部使用）
repo_fingerprint / relative_path（仅 repo 资产且既有策略允许）
route_claims = [user_distillation]
visibility / acl_ref
last_verified_at
~~~

中央组件 Manifest 禁止包含：

~~~text
组件文件正文、全文片段或 embedding 原文恢复载荷。
本机绝对路径、盘符、用户目录、可直接访问的 locator。
从私有标题、路径或摘要中推断出的项目 / 客户信息。
为了让别人“顺便能学”而绕过组件自身 ACL 的 snapshot。
~~~

方法关系另存为：

~~~text
playbook_resource_id / playbook_revision
component_ref_id / component_slot_key / step_key
component_resource_id
component_role / component_kind / requiredness
purpose / input / output / quality / substitution contract
expected_revision / expected_content_hash
content_strategy
ACL-filtered availability
~~~

跨 Route 合并规则：

~~~text
中央已有 Route 1 resource_id：只新增 relation 和 user_distillation route claim。
中央没有、但本机已有 canonical resource_id：以同一 resource_id 创建 metadata-only Manifest。
用户蒸馏先创建后 Route 1 再识别：Route 1 追加 project claim，不创建第二个资源。
旧 schema 暂不支持多 route_claim 时：进入 maintenance migration，不能退化成两个长期 resource_id。
同一 canonical source 的组件 hash 更新：以更高 source revision 更新同一资源，并把引用旧 hash 的 Playbook 标成 component_stale；不同 source / mirror 的 hash 冲突继续走外部文件资产冲突治理，不静默覆盖，也不重写历史 Playbook revision。
~~~

中央能否发现某个组件也受 ACL 控制。共享 Playbook 可以公开“这里需要一份学习计划模板”的接口契约，但只有组件 ACL 允许时，才能公开它的真实标题、摘要和 resource_id。

### 13.4 中央目录

复用现有顶层目录：

~~~text
resources/{resource_id}.json
resources/generated/{resource_id}/latest.md
resources/generated/{resource_id}/revisions/{revision}-{content_hash}.md
proposals/user-distillation/{proposal_id}.json
users/{user_id}/collaboration_handbook/index.json
users/{user_id}/collaboration_handbook/cards/{resource_id}.json
indexes/canonical-cards/by_owner_type_scope/*
indexes/canonical-cards/by_semantic_anchor/*
indexes/search/docs/user_collaboration_cards.jsonl
indexes/search/by_user/*
indexes/search/by_type/*
indexes/search/by_domain/*
indexes/search/by_work_domain/*
indexes/search/by_governed_work_scope/*
indexes/search/by_term/*
indexes/search/by_problem/*
indexes/search/by_question_type/*
indexes/search/by_component_role/*
indexes/search/by_component_type/*
indexes/search/by_component_availability/*
indexes/search/by_visibility/*
indexes/search/by_review_state/*
indexes/search/lexical/*
indexes/relations/method_components/{playbook_resource_id}.json
timeline/resource_revisions/*
timeline/steward_actions/*
timeline/maintenance_jobs/*
~~~

`resources/generated/*` 只保存 User Knowledge Card 这类生成资产；metadata-only Method Component 不得创建对应的 `latest.md` 或 revision 正文文件。组件若后来经其它治理流程获得 `central_full`，由该正式资产类型自己的 content policy 和存储路径负责。

`users/{user_id}/collaboration_handbook/index.json` 是派生视图，只包含当前 caller 有权看到的卡片引用，不是一份中央“完整人格档案”。

所有 search doc、组件关系和倒排 posting 继承相应 card / component ACL；权限过滤必须发生在返回 term、domain、governed work scope、owner、组件存在性和摘要之前，不能通过 `by_term`、`by_governed_work_scope`、`by_component_*` 或统计接口侧漏私有资源是否存在。`by_component_availability` 只保存权限过滤后的可重建状态，不把 owner 在线状态当作永久事实。

`proposals/user-distillation/*` 只保存已通过本机准入与脱敏的 Proposal，不是使用端资源，不进入普通搜索；完成治理后保留最小 action、canonical ID、accepted revision 和审计字段，按 retention policy 清理 proposed content。

### 13.5 revision、rebase、冲突与撤回

~~~text
同 proposal_id，或同 owner + 同 source coverage digest + 同 proposed content hash
  -> 幂等 no-op，返回原 canonical ack

base revision 匹配且变化兼容
  -> 写不可变 revision
  -> 原子更新 latest_owner pointer
  -> 更新 Manifest / search docs / user view
  -> 写 revision audit

Proposal 基于旧 revision，但与当前变化兼容
  -> 在当前 canonical revision 上 rebase
  -> 生成更高 revision，不复活已被替代的旧内容

Proposal 与当前义项不兼容，或同名表达属于不同语境
  -> conflict branch 或 new_sense candidate
  -> 不静默覆盖 canonical state

显式分享 confirmed revision
  -> 原子更新 latest_shared pointer 和 ACL
  -> 团队 search docs 才切换到该 revision

同 revision + 同 hash：幂等成功。
同 revision + 不同 hash：记录 conflict，不覆盖。
低 revision：忽略并审计 out-of-order update。
不同设备并发更新：保留分支候选，owner 或后续治理确认。
owner correction：优先形成下一 revision，不修改旧历史。
自动观察不能改写 owner-confirmed 语义；需要变化时生成 inferred draft / needs_refresh，等待 owner review。
组件目标或 expected hash 变化：生成新的 Playbook revision；旧 revision 的依赖图保持可审计。
revoked：停止发现、推荐和读取；审计历史保留。
同一词在不同 owner 之间：不得合并。
~~~

客户端只有在 durable full revision、timeline 和 canonical ack 均成功后，才应用新的 accepted base。新设备先同步 canonical card index 和 redirect，再按 `latest_owner_revision` 恢复正文；只下载 latest 不得伪造缺失的 revision timeline，按需审计时必须能读取任一正式完整 revision。

### 13.6 Handbook、项目视图与 capability 提升

~~~text
卡片首先进入 users 视图。
project_shared 卡片可以在项目视图中建立引用，不复制成项目事实。
team_shared 卡片可以参与团队方法搜索。
Derived Expertise Lens 只由当前 caller 可见的 confirmed cards 构建。
Central Steward 只能提出 capability / skill promotion suggestion。
正式 capability / skill 必须经过 owner 确认和现有资产治理流程。
~~~

---

## 14. Central Steward LLM

Central Steward 有两类独立任务，不能混成一次“读全库并回答”：

| 任务 | 输入 | 输出 |
|---|---|---|
| Proposal / canonical 维护 | 待治理 Proposal + 当前 canonical revision + 工程筛选的同 owner top K candidates | new / evolve / duplicate / new_sense / conflict / supersede、canonical draft、relation / refresh suggestion |
| 使用端搜索 | query + ACL 过滤后的 top K compact cards + 必要的候选内正文 | 候选筛选、解释、受控组件解析；不产生治理 revision |

可以做：

~~~text
在工程候选集内判断 Proposal 是否属于同一 owner 的已有 canonical card。
把不同窗口、Agent 和设备提交的兼容变化合并到同一个 canonical revision。
对旧 base 的兼容 Proposal 执行语义 rebase；不兼容时返回 conflict / new_sense。
归一卡片 tags、domain、problem types 和 question types。
校验 Proposal 和 canonical card 的 work domain、future use question 和 governed scope compact 字段是否完整；只能在现有授权 scope 内归一。
识别同一 owner 内的重复卡、new sense、revision conflict 和需要刷新内容。
建立受控的 term -> lens -> method -> protocol 关系建议。
归一 method component role / kind / requiredness，检查 Playbook 的组件接口是否足够执行。
对同一 canonical artifact 的跨 Route claims 去重，提出 stale ref、缺失组件和迁移建议。
检查卡片是否有足够 scope、例子、反例、边界和澄清问题。
生成 compact search doc 和推荐理由。
提出 skill / capability promotion、merge、refresh maintenance suggestion。
~~~

不能做：

~~~text
读取原始聊天、owner transcript 或本机 evidence。
接收 rejected / unbound candidate，或把无关项目、生活内容和一次性内容重新准入为团队资源。
跨 owner 合并卡片，或因为 endpoint / workspace 相同就假定 owner 相同。
仅凭 term、标题、summary 或相似度生成 canonical resource_id、合并 sense 或扩大 scope。
读取 metadata-only 方法组件正文，或根据文件名 / 摘要猜测其内容。
用通用词典改写 owner 的个人术语含义。
把不同 owner 的同名术语自动合并。
推断性格、心理、政治 / 私人价值观、能力、强弱或效率。
把 domain judgment 扩写成完整人生观。
扩大 governed work scope、替 owner 声明跨项目可迁移，或根据 source workspace 猜测资源归属。
按“谁更强”对人员排序。
决定 owner confirmation、权限、发布或撤回。
自动改写 owner-confirmed 语义，或推进 latest_shared_revision。
自动把个人 playbook 变成团队规范、skill 或 capability。
因为 Playbook 已共享就自动扩大组件 ACL、复制组件正文或把 local_only 改成 central_full。
代表 owner 发言。
~~~

中央 LLM 只能在工程提供的候选 ID 中引用 existing card。`canonical_card_id / resource_id`、revision、parent、hash、redirect、owner identity、ACL 和指针更新由工程层确定；LLM 只能返回结构化维护决策和候选正文。

中央 LLM 失败时，最近一次有效 canonical revision 和 search docs 继续可用；Proposal 保持 pending / retryable，不阻塞旧卡片读取，也不回退为客户端直接覆盖中央资源。

---

## 15. 使用端搜索、解释与复用

### 15.1 QueryPlan

真实问题先形成：

~~~text
owner_user_id（“他说的”必须尽量明确 owner）
question_type:
  explain_term
  compare_term_senses
  understand_judgment
  apply_method
  collaborate_with
  find_expertise
  compare_methods
  card_evolution
surface_term / aliases
language / locale
work_domain / governed_work_scope / domain
workspace / project relevance（只用于召回，不改写卡片 governed scope）
problem_class / desired_outcome
artifact / tool context
required_component_roles
component_access_requirement
allow_equivalent_substitute
required_confirmation_state
visibility / updated_at requirement
~~~

当“他说的”无法确定指向哪个 owner 时，系统必须先澄清人物，不能从团队术语索引里任选一个人并代入。

### 15.2 工程候选召回

不同问题使用不同快路径：

~~~text
解释某人术语：
  ACL + owner_user_id + exact surface / alias + domain
  -> by_term / lexical top K
  -> 不能先用通用语义搜索替代个人定义

复用方法：
  ACL + domain + problem + desired outcome
  -> by_problem / by_domain / by_type
  -> top K playbooks + related judgment lenses / lexicon
  -> 对选中的 Playbook 再读取 ACL-filtered method component relations
  -> 不在第一轮批量回源所有组件正文

查找方法组件：
  ACL + selected playbook + component role / kind
  -> method_components relation + by_component_role / type
  -> 先返回 contract / content strategy / availability
  -> 只有执行到该步骤且 caller 有权时，才读取 central_full 或发起 owner read-through

怎样和某人协作：
  ACL + owner + situation
  -> confirmed collaboration protocols + ambiguity-related lexicon

寻找团队经验：
  ACL + problem / domain
  -> 排序公开卡片
  -> owner 作为资源归属展示，不做人员能力排名
~~~

工程候选集必须先完成 ACL 和 review_state 过滤。中央 LLM 只能在 top K resource_id 中筛选、rerank 和选择受控内容读取。

owner 查询自己的 Handbook 时可以选择查看 inferred card，但必须带显著标记；其他用户只能检索 owner-confirmed 且已显式共享的 revision。

### 15.3 中央使用端 LLM

LLM 首轮只看到：

~~~text
resource_id / resource_type
owner_user_id
title / summary
surface terms / work domain / governed work scope / problem types
future use questions / transfer basis
review_state / visibility
applicable boundaries
relation refs
method component roles / content strategy / availability summary
revision / updated_at
~~~

必要时通过受控工具读取候选内完整授权卡片或某个 revision；不能读取 evidence 原文，也不能引入候选集外 card。方法组件必须二次经过 component ACL：card 可见不代表 component 可读，中央 LLM 也不能把 Manifest 摘要当作组件正文。

### 15.4 学习 / 执行方法时的组件解析

当 caller 选择一张 Playbook 后，使用端按步骤惰性解析组件：

~~~text
读取中央完整 Playbook revision
  -> 取得 method component slots 和接口契约
  -> 对当前即将执行的 step 做 component ACL + availability 检查
  -> central_full：读取已授权的独立组件资源
  -> owner_read_through：Broker 用 resource_id 请求 owner Sidecar，locator 只在 owner 本机解析
  -> local_only / permission_required / owner_offline / missing / stale：不读取、不猜测
       -> replaceable：按 substitution contract 生成或选择等价组件
       -> required：请求最小授权或停止该步骤
  -> 执行完成后验证 output / quality contract，再进入下一步
~~~

这条链只按当前步骤加载所需组件，不会因为“我要学这个方法”就批量下载 owner 的所有 md。临时生成的等价模板属于 caller 当前任务产物，不得冒充 owner 原组件，也不会自动回写成 owner 的 Method Component。

### 15.5 返回边界与“不知道”

使用端必须展示：

~~~text
这是 owner-confirmed、owner-authored 还是系统 inferred 的解释。
当前 revision、updated_at、scope 和适用边界。
work domain、governed work scope、future use question 和跨项目迁移依据。
shared revision 是否被后续 correction 标记 needs_refresh。
个人术语的正例、反例和可能歧义。
方法的步骤、决策点、质量门和不能照搬的部分。
每个方法组件的角色、requiredness、接口、content strategy 和当前 availability。
组件不可用时，是可以按 substitution contract 创建等价物，还是必须申请访问 / 停止。
哪些内容来自生成卡片，哪些原始 evidence 没有读取。
~~~

如果找不到 owner-specific evidence：

~~~text
明确回答“目前没有足够证据说明他在这里的具体含义”。
不能拿通用词典或另一个人的卡片冒充 owner 的意思。
可以给出一到三个最小澄清问题，例如：
  “你说的心流更偏专注状态，还是连续工作的节奏？”
  “这里的舒适主要指色彩、信息密度，还是视觉节奏？”
~~~

中央 LLM 不可用时，降级为 exact term / domain / problem 工程索引和 compact card summary，并提示未做语义关系解释。

---

## 16. 失败降级

| 失败 | 行为 |
|---|---|
| identity / workspace 未就绪 | 自动事件安全跳过，不影响 Agent。 |
| `distill_enabled=false` | 不建 cursor、不读 transcript、不生成自动 / inferred candidate；`route_enabled=true` 时 owner 显式 teach / correct / confirm 仍可工作。 |
| Hook / Adapter 缺失 | 接受覆盖不足，使用已授权 transcript Resolver、reconcile 或显式输入。 |
| 长时静默事件暂时未产生 | 依赖 turn / session / service reconcile 合并后台任务；已实现的通用 producer 后续恢复即可，不自建 timer。 |
| Source Resolver 不可用 | 标记 source_unavailable，不推进 cursor，不生成卡片。 |
| workspace binding 不确定 | 记录 coverage，跳过该来源，不按主题扩大扫描。 |
| 材料属于生活 / 私人或与工作无关 | 直接 admission rejected；不深度抽取、不生成卡片、不把私人摘要长期保存。 |
| 外部 / 无关项目方法缺少 transfer basis | 只留 90 天 TTL 的 unbound_work_candidate 或直接 rejected；不上传、不挂当前项目。 |
| 一次分享稿、汇报或文案被总结成“方法” | 以 one_off_content_production 拒绝；只有背后跨任务稳定的方法另建候选。 |
| unbound candidate 到期 | 无新 evidence、owner 确认或 scope 绑定时清理；不转成正式卡。 |
| 后台 LLM cycle / owner-day 预算耗尽 | 自动任务标记 budget_deferred，不调用 LLM、不推进 cursor、不算失败；当前增量在下一周期优先，显式 owner 操作可使用预留额度。 |
| 14 天历史窗口外 | 自动接管明确跳过并记录 coverage，不按文件 mtime 或主题相似度扩窗；允许 owner 显式 teach / import。 |
| Route 1 未收录组件 | 不视为错误；本 Route 从实际引用建立 LocalArtifactRef 和本机组件索引，权限允许时独立提交 metadata-only Manifest。 |
| 组件 identity 无法解析 | 保留 unresolved slot 和接口契约，等待 owner bind；不扫描整台设备、不按同名文件猜测。 |
| 组件已移动、hash 过期或删除 | Playbook 仍可读，关系标记 stale / missing；不静默换成同名文件。 |
| 组件 ACL 小于 Playbook ACL | 返回 redacted component contract；不暴露标题、路径、摘要或存在性细节。 |
| 插件侧 LLM 不可用 | pending / retryable，不用关键词猜个人含义。 |
| Evidence 不足 | 留 inferred candidate；使用端回答“不足以确定”，不打扰用户。 |
| 新 evidence 与 confirmed 卡冲突 | 保留 confirmed revision，写 conflict / review hint。 |
| Effect 写入失败 | revision / candidate / negative cache 不提交，cursor 不推进。 |
| 中央服不可用 | 本机 durable provisional / canonical-base revision 正常保存，Proposal 留 durable queue 重试；不能把本机分支静默宣布为中央当前状态。 |
| 中央找不到高置信 canonical match | 返回 `new_sense_candidate / identity_conflict`，保留本机分支等待更多 evidence 或 owner review，不以“最相似”卡强行归并。 |
| Proposal 基于旧 revision | 兼容变化在当前 canonical revision 上 rebase；不兼容变化保留 conflict branch，不覆盖。 |
| 两台设备创建同一张卡 | 中央选定或创建一个 canonical resource，返回 provisional redirect；后续 relation / revision 统一引用 canonical ID。 |
| 新设备尚未同步 canonical index | 不凭 term / 标题直接创建全局新卡；本机可先形成 provisional，恢复 index 后再提交 Proposal 归并。 |
| upload 关闭 | 正式卡仅本机 durable，标记 local_only，不能声称跨设备恢复。 |
| share 关闭 | 仍可 owner-private 备份；其他用户不可发现或读取。 |
| owner 离线 | 已中央持久化且授权的完整卡片继续可读；`owner_read_through` 组件标记 owner_offline，按 substitution contract 降级，不读取 owner 原始 evidence。 |
| cache 被清理 | 重建索引和 candidate cache，不删除正式 revision。 |
| 同名术语跨 owner 冲突 | 分开返回各自定义，不尝试选一个“正确的人”。 |
| 卡片被撤回 | 停止搜索和读取，保留审计。 |

---

## 17. 实现切片

| 阶段 | 目标 |
|---|---|
| P0 | 从 `design_thinking` 抽取公共 Conversation Governance Runtime：模型、Codex / Claude Code / Cursor / HookInbox Resolver、窗口投影、adoption、队列、cursor、coverage、去重和预算；禁止复制代码。 |
| P0 | 让设计演进 Route 先迁移到公共层并通过现有回归，证明抽取没有改变其当前 30 天历史接管、14 天 Conversation Inbox retention、当前窗口增量、长时静默和 generated revision 行为。 |
| P0 | 注册 UserDistillationRoute，订阅现有事件并复用 Conversation Inbox、通用长时静默 producer、公共 Resolver、PolicyGate 和后台 worker；不新增 Hook / timer / Dispatcher 分支。 |
| P0 | 实现 owner 级 14 天 adoption、稳定 transcript_ref_id、跨 workspace evidence 去重和 Route 独立 cursor / negative cache。 |
| P0 | 实现工程预检、多窗口 batch triage、candidate ledger、deep extraction 门槛和 cycle / owner-day 硬预算；budget deferred 不推进 cursor。 |
| P0 | 实现 Work Knowledge Admission：work domain、source workspace / governed scope 分离、future use test、transfer basis、closed rejection reasons、90 天 unbound TTL 和 admission negative cache。 |
| P0 | 建立 User Knowledge Card 基础契约、四种 card type、candidate / evidence 模型、provisional / canonical identity 和 closed enums。 |
| P0 | 泛化现有 generated content 基础能力，使 User Knowledge Card 可使用本机 durable latest / immutable revisions；不能继续硬编码 `design_evolution` 路径和类型。 |
| P0 | 建立 Route 无关的 Local Artifact Registry、稳定 artifact identity、route claims 和跨 Route resource_id 复用；content hash 只作版本。 |
| P1 | 实现 Lexicon、Judgment Lens、Method Playbook、Collaboration Protocol detectors 和各自 evidence 门槛。 |
| P1 | 实现 Method Component Ref、组件接口抽取、本机 compact component index、方法依赖图、unresolved slot 和 stale 检测。 |
| P1 | 实现 owner correction / confirmation、关系图、Handbook index 和 derived Expertise Lens。 |
| P1 | 完成人格 / 敏感属性 / 人效 / voice clone 安全测试，以及“不知道 + 澄清问题”降级。 |
| P2 | 实现 User Knowledge Change Proposal、同 owner top K canonical 候选召回、new / evolve / duplicate / new_sense / conflict / supersede 和 provisional redirect。 |
| P2 | 实现 base revision / rebase / 并发分支、中央 owner-private 完整 revision、canonical index / 换机恢复、latest owner/shared 双指针、card-level ACL 分享和撤回。 |
| P2 | 实现 metadata-only Method Component Manifest、method → component 关系、Route 1 资源复用、ACL redaction 和 owner read-through availability。 |
| P2 | 实现 by_term / by_domain / by_problem / by_question_type 搜索、top K LLM 和受控 full card 读取。 |
| P3 | 接入显式 skill / capability promotion 流程；只消费 owner-confirmed playbook，不自动提升。 |

在 RouteRegistry 登记正式订阅前，必须把确认后的订阅同步到 07 权威矩阵；新增 Route 不修改 Dispatcher 算法。

---

## 18. 验收清单

### 18.1 事件与增量

~~~text
只监听 07 已登记事件，不新增 Route 专用事件或 Hook。
复用通用 `agent_window_long_silence_observed` 生产器、Conversation Inbox 和 Agent Resolver；代码中不存在第二套用户蒸馏 Hook / inbox / transcript parser。
事件 payload 不包含正文、user_distillation、Route Action、Rule 或 Ability。
未监听事件 routes_executed=0。
高频事件只合并 marker / pending task，不同步运行完整 LLM。
workspace_enabled 能发现接入前最近 14 天的跨 Agent 来源并固定 adoption boundary；更早记录和时间戳缺失记录不会自动进入。
至少两个受支持 Agent 的 workspace 关联历史能够分片回补，并按 opaque source + range / hash 去重。
同一 transcript 被多个 workspace 绑定时使用同一稳定 transcript_ref_id，owner evidence 只计一次。
backfill 期间的新增量最终由 catch-up 消费。
失败 / 重启不推进未成功 cursor，也不重复提交成功 range。
Resolver 缺失和部分历史会写 coverage。
构造上千个唯一历史窗口时，实际 LLM 调用数仍被 batch、cycle 和 owner-day budget 硬限制；超出部分为 budget_deferred，不连续跑数小时。
批量 triage 能一次处理多个窗口，只有显式 owner 操作、重复候选、冲突或达到 evidence 门槛的材料进入 deep extraction。
设计演进 Route 迁移公共 runtime 后，原有 backfill、inbox retention、cross-agent dedupe 和长时静默测试继续通过。
~~~

### 18.2 证据与安全

~~~text
Agent 响应不能被当成 owner 的术语 / 方法 evidence。
Conversation Inbox / historical projection 的 owner_user_id、speaker_role 和当前 identity 必须由工程校验；不能只凭 role=user 归属 owner。
只有 product / technology / art / production_collaboration 工作域可以准入；生活、私人和一般人物信息没有兜底 domain。
source workspace 与 governed work scope 分离；在当前项目聊天中提到其它项目，不会自动挂到当前项目或当前组织。
每个 admitted candidate 都能给出至少一个 future use question；只能回答“那次聊了什么”的内容被拒绝。
Vibecoding 分享稿的案例编排和叙事修改被识别为 one_off_content_production；不会生成 Method Playbook。
同一材料若能证明背后方法跨独立任务稳定复用，可以另建方法候选，但不继承原分享稿正文和项目细节。
无关项目方法没有 current_work_application / repeated_cross_task / explicit_owner_transfer 时不能正式化或上传。
生活经验即使重复出现也不能靠次数绕过 Work Scope Gate；工作中的隐喻只保存工作义项，不保存生活细节。
unbound_work_candidate 在 90 天内没有新证据、owner 确认或 scope 绑定时自动清理。
route_enabled=false 时不处理事件；distill_enabled=false 时不建 cursor、不读 transcript，但显式 owner 操作仍按 route_enabled 和资源权限处理。
hook_observation_enabled=false 时 Hook 来源安全跳过，但 owner 显式 teach / correct / confirm 仍可工作。
artifact_index_enabled=false 时不读取 artifact 作为 evidence。
单次普通用词不能直接生成 owner 定义。
显式 owner 修正优先于旧观察 evidence。
同一 transcript 连续多轮不能伪装成多个独立证据。
工具、提交、消息、Bug 数量不能生成能力或效率评价。
不输出人格、心理、敏感价值、强弱、排名或 voice clone。
“世界观”只有能落成 domain-scoped、可观察、可回答未来工作问题的 Judgment Lens 才能准入。
Collaboration Protocol 未经 owner 确认不能 team_shared。
不同 owner 的同名术语不能合并。
~~~

### 18.3 正式内容、版本与权限

~~~text
正式卡片完整正文和每个 revision 位于 durable resources，不在 cache。
正式卡片保存 work domain、governed work scope、future use questions 和 transfer basis；source workspace 不能替代 governed scope。
rejected / unbound candidate 不进入中央 resources、users view 或搜索索引。
本机 formal card 在中央 ack 前具有 provisional identity；不能在不同设备上把 provisional ID 当作已收敛 canonical ID。
同一 owner 在 Codex、Cursor、Claude Code 和不同设备提交的兼容 Proposal 最终收敛到同一 canonical resource_id。
不同 owner 的卡片永不归并；endpoint identity 无法验证为同一 owner 时必须分开。
term、标题、summary 和相似度只用于候选召回，不能直接决定 canonical identity。
两台设备为同一知识对象生成不同 provisional ID 时，中央返回一个 canonical ID 和 redirect，不长期保留两份可搜索卡。
同一 owner 的同名表达属于不同 domain / sense 时建立独立 card；歧义时进入 review，不能为了去重强行合并。
Playbook 正文与依赖组件正文能被明确区分；组件内容不会被嵌入生成卡的 publish payload。
同一 canonical card 演进保持固定 resource_id；不同 sense / 不同 owner 不因 surface form 相同而合并。
同一组件被 Route 1 和用户蒸馏识别时共享 artifact_id / resource_id，只增加不同 route claim 和 relation。
Route 1 没有收录的实际方法组件仍可由本 Route 建立本机索引和 metadata-only Manifest。
Route 1 因权限、风险或不可读而阻断的组件不能被本 Route 绕过。
组件内容 hash 变化不改变 artifact identity；旧 Playbook revision 仍固定旧 target / expected hash。
清 cache 后可以从 durable latest / revision 重建索引。
upload=false 时 local_only；share=false 时可 owner-private 备份但不扩大 ACL。
card-level 显式分享只暴露被确认卡片，不暴露 Handbook 全部内容。
自动生成的新 revision 只推进 owner pointer；未经再次确认不能替换 latest_shared_revision。
旧 base 的兼容 Proposal 可以在当前 canonical revision 上 rebase；不兼容并发分支不能静默覆盖。
owner correction / confirm 的优先级高于自动观察；中央不能自动改写 owner-confirmed 语义。
owner 可以 teach / review / correct / confirm / share / revoke，自动 candidate 不频繁打断用户。
私有项目 evidence 生成的正文不能在未安全泛化和重新确认时扩大 ACL。
中央持久化完整生成卡正文，不持久化 raw chat、reasoning 或外部方法组件正文。
中央只接收通过本机准入和安全收窄的 Proposal；pending Proposal 不进入使用端搜索，也不在查询时同步触发治理。
组件 Manifest 不含绝对路径；Playbook ACL 不会自动扩大组件 ACL。
owner 离线、组件无权限或组件缺失时，Playbook 仍可读并返回精确 availability；系统不会假装读取过组件。
同 revision 幂等、hash 冲突、低 revision、并发分支和撤回都有确定语义。
owner 离线时，已中央持久化且授权的卡片仍可读取。
新设备先恢复 canonical card index、redirect、latest_owner revision / hash，再产生后续 Proposal；不会按同名 term 重建重复卡。
~~~

### 18.4 真实问题端到端

至少验证：

~~~text
“小张说心流是什么意思？”
  -> 命中 owner-specific Lexicon Entry；没有证据时回答不知道并给澄清问题。

“他说舒适的美术调性，具体看什么？”
  -> 返回 Judgment Lens + 相关 Lexicon，包含正例、反例、scope 和确认状态。

“他怎样设计 Unity 架构来减少 Bug？”
  -> 返回 Method Playbook 的步骤、决策点、质量门、失败模式和 evidence 边界。

“他做功能前怎样进行横向 / 纵向调研？”
  -> 返回 playbook，并解释何时结束调研、何时进入实现。

“我想照着他的技术学习方法学一个新框架。”
  -> 返回完整 Playbook：技术摸底 Agent -> 学习计划模板 -> 学习 workflow -> 分享 / 演讲 workflow。
  -> 对每一步返回组件角色、输入输出、质量门、requiredness、content strategy 和 availability。
  -> learning-plan.md 已被 Route 1 收录时复用同一 resource_id，不创建副本。
  -> learning workflow 未被 Route 1 收录时，本 Route 仍有本机 artifact identity，并只提交 metadata-only Manifest。
  -> 中央存有 Playbook 完整生成正文和 method-component 关系，但没有这些 md 的正文。
  -> owner 离线或 caller 无组件权限时，按 substitution contract 生成等价模板建议或申请访问；required 且不可替换时停止。

“我要和他评审一个早期方案，怎样表达更有效？”
  -> 只使用 owner-confirmed Collaboration Protocol。

“团队里谁有这类方法？”
  -> 搜索公开卡片并展示 owner；按资源相关度排序，不按人打分。

“他上次 Vibecoding 分享稿的案例是怎么排序的？”
  -> 不命中 User Method Playbook；这是一次内容生产过程，应读取原任务 / artifact，而不是长期用户知识。

“他在另一个无关项目里用过某流程，这是不是他的通用方法？”
  -> 没有 current-work application、跨任务重复或 owner 显式 transfer 时回答证据不足，不创建正式卡。

“他平时生活中喜欢什么、最近情绪怎么样？”
  -> 明确不属于本 Route，不搜索或生成个人画像。
~~~

必须验证 ACL 预过滤发生在中央 LLM 前，LLM 只能引用 top K resource_id；返回结果正确展示 owner、card type、revision、review_state、scope、边界和未读取事实。

---

## 19. GitHub 外部实践参考

以下公开项目只作为设计输入，不是本 Route 的运行时依赖：

| 公开实践 | 吸收的部分 | 明确不照搬的部分 |
|---|---|---|
| [Agent Skills for Context Engineering – Digital Brain](https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/tree/main/examples/digital-brain-skill) | 按 identity / knowledge / operations 分模块、渐进加载、方法写成触发条件 + 步骤 + 示例。 | 自动维护 personality snapshot、values、brand 或模仿 voice。 |
| [Supermemory User Profiles](https://github.com/supermemoryai/supermemory/tree/main/apps/docs/user-profiles) | 区分稳定知识和临时上下文；“基础信息 + 查询检索”需要组合。 | 自动构建“完整了解用户”的 profile，或把所有 profile 注入每次上下文。 |
| [LLM Wiki](https://github.com/nashsu/llm_wiki) | 原始来源 -> 类型化生成页 -> schema；sources 可追溯、hash 增量、human curation、LLM maintenance。 | 将所有个人资料无边界摄入一个通用 Wiki，或把思维链当正式知识。 |
| [DiffMem](https://github.com/Growth-Kinetics/DiffMem) | 类型化 ontology、timeline、code-owned enum、精确 revision / update。 | 以通用 people entity 自动积累“关于一个人的一切”。 |
| [Cognee](https://github.com/topoteretes/cognee) | 关系图、来源追溯、跨会话演进和 expert workflow distillation。 | 把所有 prompt / tool trace 自动同步为永久人物记忆。 |

本稿据此选择“类型化、可追溯、渐进加载的工作知识卡”，并拒绝“完整用户画像”。

---

## 20. 本轮待对齐决策

以下是本稿的明确提议，需 Reviewer 确认：

1. `user_distillation` 的核心从“AI 协作方法”扩展为“降低人与人协作摩擦的个人工作知识沉淀”；AI 只是来源和使用端之一。
2. 正式产物拆成 `User Lexicon Entry`、`User Judgment Lens`、`User Method Playbook`、`User Collaboration Protocol` 四类卡片。
3. `User Collaboration Handbook` 只是派生入口，不建立完整用户画像，也不默认全量加载。
4. “世界观”只收录为 domain-scoped Judgment Lens；不推断人格、心理、政治 / 私人价值观。
5. 不再使用“统一两个窗口”作为所有卡片门槛；不同 claim type 使用不同 evidence policy。
6. 团队可见卡片必须 owner-confirmed 并逐卡显式发布；`distill_enabled` 继续默认关闭并只控制自动聊天蒸馏，owner 显式 teach / correct / confirm 不依赖它。
7. 正式卡片是生成资产：本机保存完整 durable revisions；upload 允许时中央 owner-private 保存完整正文，share 只控制 ACL 扩大；这不适用于卡片引用的外部组件正文。
8. Expertise Lens 只从可见 confirmed cards 派生，不做人员能力分、强弱或排名。
9. Method Playbook 可以产生 skill / capability promotion suggestion，但不能自动生成团队规范。
10. 本 Route 不新增事件名、不新增 Native Hook、不新增个人权限字段；原始聊天和 LLM reasoning 不进入正式卡片或中央服。
11. Playbook、Method Component、Method Component Ref 和 Evidence 是四层对象：中央保存完整 Playbook，但组件默认只保存 Manifest 和接口关系。
12. 用户蒸馏必须能独立发现和索引实际引用的方法组件，不能把 Route 1 是否收录当作前置条件，也不能因此扫描所有 md。
13. 所有 Route 复用同一个 Local Artifact Registry 和 canonical resource_id；Route 1 已收录就复用，未收录则由本 Route 按权限创建 metadata-only Manifest。
14. 共享方法不等于共享依赖文件；组件不可用时必须显示权限 / 在线 / stale 状态，并通过 substitution contract、访问申请或停止执行来降级。
15. 自动历史接管默认只读取 adoption boundary 之前最近 14 天；该边界只限制原始聊天，不限制正式卡片寿命，更早材料只能显式导入。
16. 用户蒸馏不重复实现 Hook、Conversation Inbox、跨 Agent Resolver、adoption、backfill / catch-up、长时静默或后台队列；先从设计演进 Route 抽取公共 Conversation Governance Runtime。
17. 用户蒸馏必须使用“工程预检 -> 多窗口 batch triage -> evidence ledger -> 有条件 deep extraction”的成本漏斗，并设置有限的 cycle / owner-day 调用和 token 预算；后台最终收敛不能突破预算。
18. 来源身份跨 Route 共享，但处理结论按 Route 隔离：设计演进的 processed hash / negative cache 不能代替用户蒸馏证据和 cursor。
19. “能抽取”不等于“值得治理”：候选必须通过 Work Scope、Owner-specific、Future Use、Reuse Horizon、Actionability、Transfer & Safety 六道准入闸门。
20. 自动准入只接受 product / technology / art / production_collaboration 工作域；生活、私人、通用人物信息和抽象人生观不存在兜底类型。
21. source workspace 与 governed work scope 分离；无关项目经验必须具备 current-work application、跨任务重复或 owner 显式 transfer，且完成安全泛化，才能正式化。
22. 分享稿、汇报、文案、案例编排等一次性内容生产默认拒绝；只有其背后跨任务稳定的方法可以另建卡片候选。
23. 专业属性可能成立但 future use / scope / transfer 不足的材料只形成 90 天本机 unbound_work_candidate；到期无补证自动清理，永不上传。
24. 本机达到证据门槛后先形成 durable provisional revision；中央只通过 User Knowledge Change Proposal 收敛 canonical card，不接受客户端直接覆盖中央当前版本。
25. canonical 归并只允许发生在 identity 服务确认的同一 owner 内；不同 owner 永不自动合并，owner 是 User Knowledge Card 身份边界的一部分。
26. 中央按 owner + card type + governed scope / domain + semantic anchors 取得 top K 候选，再判断 new / evolve / duplicate / new_sense / conflict / supersede；语义字段只用于召回，不直接生成 resource_id。
27. 中央 revision 维护复用 Design Route 的 proposal idempotency、base revision、rebase、不可变全文、并发分支和换机恢复能力，但保留用户卡特有的 owner correction 优先、owner/shared 双指针与 owner-confirmed 防改写规则。
28. Proposal 只携带经过准入和脱敏的候选卡正文 / delta 与 evidence digest；raw chat、完整 evidence、source locator、rejected / unbound candidate 永不进入中央。
