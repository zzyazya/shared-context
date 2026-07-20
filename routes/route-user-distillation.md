# 用户蒸馏 Route

> route_scope：`user_distillation`
>
> 当前状态：工作知识准入、公共聊天治理、中央 canonical 收敛、Owner 控制链、Artifact 组件解析和 Handbook 查询链均使用本文契约
>
> 必读原则：`路由设计原则与落地清单.md`
>
> 事件事实源：`../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md`
>
> 实现位置：Route 为 `shared_context/plugin/user_distillation/`；中央卡片治理与 Handbook 为 `shared_context/central/user_knowledge.py`、`shared_context/central/user_handbook.py`；使用端入口为 `shared_context/plugin/sidecar.py` 与 `shared_context/mcp/server.py`

本文件只定义用户蒸馏 Route 收到已登记事件后的行为，不重新定义事件 payload、节流、生产器状态或跨 Route 订阅。本文中的订阅说明与代码保持一致，事件契约和订阅矩阵仍以 07 为唯一权威来源。

AI 协作方法只是证据来源和方法类型之一；本 Route 治理的是更完整的 owner-specific 工作知识。

跨 Agent 历史读取、当前窗口 Conversation Inbox、adoption / backfill / catch-up、Route 隔离游标、window triage / Route stage 基础设施、lease / retry 和长时静默生产器由公共 `ConversationGovernanceRuntime` 提供；其控制库 schema 固定为 `conversation_governance.v6`。Design 与本 Route 共享运行时，但分别使用明确的 projection profile：Design 保留可信对话角色；User 的证据正文仍只投影 authenticated owner 消息，同时以 `context_only` 保留有界 assistant final / summary，仅用于解释 owner 在回应或确认什么，绝不能独立成为 owner claim。公共 Runtime 只折叠有可信 opaque 会话身份关联的跨 surface 表示，并通过 durable logical-cluster repair 处理“先消费、后确认同一会话”的情况。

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

“不要把共享上下文用于绩效监控 / 人格画像”是在约束系统和协作者如何使用知识，属于可准入的专业安全边界；“根据聊天给成员评分、排名或推断人格”才是被禁止的人员评价。确定性扫描必须识别否定范围，不能因为边界文本出现“绩效 / 人格”字样就把正确的 Collaboration Protocol 拒绝。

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

“一次性”指语义只对当前任务 / 交付物成立，不是“只出现过一次”。owner 一次明确说出可复用定义、判断标准、方法或安全边界，可以进入 evidence / candidate；临时配置、当前任务动作即使重复出现也仍是 one-off。

“通用”也不等于“非个人”。公开或常见原则若被 owner 明确认领并用于自己的判断，它是 owner-specific adoption；没有 owner 认领的教程、Agent 建议和模板才属于 generic knowledge。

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
source_workspace_ids                    # 材料在哪里被观察到
work_domain                             # product | technology | art | production_collaboration
scope_applications[]:
  scope_ref
  scope_role: primary | applicable
  transfer_basis: current_work_application | repeated_cross_task | explicit_owner_transfer
  basis_evidence_refs / safety_generalization_hash
  expected_acl_version / observed_scope_lifecycle_epoch
~~~

`basis_evidence_refs` 只存在于本机。Proposal / canonical revision 使用 `scope_application_attestations[]`：保留 scope ref / role / transfer basis / safety-generalization hash、`expected_acl_version` 与 `observed_scope_lifecycle_epoch`，并把依据替换成 device-scoped coverage digest、count 和 mode；不得上传本机 claim id、workspace id 或 source ref。中央提交前必须逐 scope 调用 Directory 做 ACL version + lifecycle CAS；任一 scope stale / revoked 时整份 Proposal fail-closed 进入 review，不得只丢掉该 scope 后继续扩大卡片语义。

每个 scope ref 由工程 `Governed Scope Directory` 发放，至少包含 `scope_type / opaque_scope_id / parent refs / ACL version / binding source / lifecycle`：

| scope type | 合法事实源 |
|---|---|
| `owner_private_professional` | verified owner identity 派生的稳定私有 scope。 |
| `project` | 中央 ProjectRecord 的治理状态、maintainer / member 协作角色、独立 `access_principals` 与当前 lifecycle；协作角色不参与鉴权。 |
| `team` | Identity / 中央 team directory 中的有效 membership。 |
| `organization` | 中央 organization directory 和 membership；未配置时不可由 LLM 发明。 |
| `role_domain` | organization / team 明确登记的专业角色域和 ACL；普通 domain tag 不能冒充。 |
| `project_family` | 中央显式维护的项目组 / 产品族关系；repo 相似、同目录或主题相似均不算。 |

自动治理选择 scope 时优先使用当前 workspace 已投影且 caller 有权的 project scope。若 ProjectRecord 尚不存在，则使用 verified owner identity 派生的 `owner_private_professional` scope 作为 owner-only 的专业工作治理范围：它不证明内容属于某个项目，不进入项目索引，也不能产生 team/public grant；Work Scope Gate 仍必须从授权工作窗口的内容、未来用途和安全迁移证据判断。以后出现明确项目事实时，同一卡片可以增加 project application，但不能改写 owner-private 历史或扩大旧 revision 的 ACL。

Directory 是公共、确定性的 ACL read model，不是让 Route 自己拼字符串。最终 contract 必须同时提供：

~~~text
resolve_owner_private_scope(AuthenticatedPrincipal)
resolve_workspace_project_scope(AuthenticatedPrincipal, workspace_id)
get_governed_scope(scope_ref)
list_authorized_governed_scopes(AuthenticatedPrincipal, operation, cursor)
authorize_governed_scope(AuthenticatedPrincipal, scope_ref, operation, expected_acl_version)
resolve_scope_change_feed(cursor)

GovernedScopeRecord
  opaque_scope_id / scope_type / parent_refs
  identity_fact_refs / binding_source
  acl_ref / acl_version / lifecycle_epoch / lifecycle_status
  updated_at
~~~

事实来自现有 Identity、Team、Organization、Project 与显式 project-family / role-domain 记录；Directory 只做版本化解析和授权，不复制成员身份真相。Directory 可由这些当前事实重建且不清理 Identity / LocalPolicies。Directory 不可用、scope 已撤销、membership 过期或 ACL version 不匹配时必须 fail-closed：自动任务保持 deferred、不推进 cursor，Proposal / share / search 拒绝，后续 reconcile 通过 change feed 重试。仅仅缺少 workspace project scope 不属于 Directory 故障：此时走上面的 owner-private professional 路径，不得让整批历史永久 retryable。

Directory 尚未支持或 caller 无权的 scope 只能进入 `unbound_work_candidate`，不能先用字符串占位再上传。卡片 canonical identity 不由 scope 字符串生成；scope 扩大时保持 card identity，但必须有 owner 显式 transfer / 新应用证据、重新安全泛化并更新 ACL。若不同 scope 下含义、步骤或边界实质不同，应建立 `new_sense / method_variant`，不能把互相冲突的内容塞进一张卡。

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
~~~

设计规则：

~~~text
按问题只加载 top K 相关卡片，不把整份 Handbook 注入每次 Agent 上下文。
每张卡独立确认、修订、分享和撤回。
同一个人可以有多个领域；同一个词也可以有多个上下文义项。
卡片之间可以建立受控关系，但不能借关系推导人格或能力评分。
Handbook index 可由正式卡片重建，不是唯一事实源。
~~~

#### 4.1.1 Handbook 使用端最终接口

Handbook 查询已经固定为三种能力，不复用通用 Resource Search 猜测卡片 head，也不允许使用端提交可信身份：

| 能力 | 中央 HTTP（仅 central 路径） | Sidecar / MCP | 关键约束 |
|---|---|---|---|
| 查询卡片 | `POST /user-handbook/search` | `search_user_handbook` / `search_user_handbook_tool` | Sidecar 对当前 owner 同时查询本机 owner-only 索引与中央 Handbook，其他 owner 只查询中央；在排序 / reranker 前完成 principal、ACL、lifecycle、confirmation、maintenance 和 grant 过滤。 |
| 读取卡片 | `POST /user-handbook/read-exact` | `read_user_handbook_card` / `read_user_handbook_card_tool` | 必须原样回传搜索结果的 `user_handbook_read_selector.v1`。`source=central` 固定 canonical revision/hash/scope/grant，`source=local` 固定 local revision/hash；两种字段不能混用。 |
| 解析方法步骤 | `POST /user-handbook/resolve-step-components` | `resolve_user_handbook_step_components` / `resolve_user_handbook_step_components_tool` | 必须原样回传同一 Handbook selector，再指定一个 `step_key` 和 `operation=availability | summary | search | line_range | full_text`；`availability` 不读取正文，其余操作严格按组件自身 grant 和参数执行。Artifact 组件的 `max_read_bytes` 只是单次页面预算；`full_text` 必须固定 selector/hash 沿 `next_start_line` 续读，单页 `content_complete=false` 不得被称为完整组件原文。 |

身份边界：

~~~text
MCP / Sidecar 只发送查询意图，不发送 requester、actor 或 owner 身份事实。
HTTP transport 用 endpoint credential 注入 AuthenticatedPrincipal。
endpoint credential 在首次 setup 时自动建立：Sidecar 使用团队 deployment bearer 提交已确定的 user / team / local endpoint / endpoint secret，中央原子创建精确且不可重绑的 endpoint principal。精确重复登记幂等，owner、team 或 secret 冲突一律拒绝；后续 refresh 和所有业务请求只接受已登记 endpoint secret，请求正文不能覆盖 transport principal。普通用户不需要额外申请或复制登记凭证。
即使 body 伪造 _authenticated_principal、requester 或 requester_user_id，也不会改变 caller。
owner 可以读取自己的 inferred exact revision，但结果必须标记 inferred。
非 owner 只能发现 owner-confirmed + active grant 指向的 exact revision。
needs_refresh 不进入默认搜索，只允许显式 scope + grant + exact revision，并返回 stale warning。
withdrawn / inactive / deleted 一律不可读。
没有 owner-specific 证据时返回 unknown 和 1–3 个澄清问题，不调用 LLM 猜答案。
~~~

`user_handbook_read_selector.v1` 是闭合判别联合：中央形状只有 `owner + canonical id + exact revision + expected hash + scope/grant`，本机形状只有 `owner + local id + local revision + local hash`。Sidecar 会校验 selector 与候选字段逐项一致，Agent 不能从标题、display id 或 canonical link 自行拼接。

中央 read-exact 的领域失败也必须保留原义：权限或授权失败返回 `needs_permission`，revision/hash/head/grant 冲突返回 `stale`，资源不存在返回 `not_found`；只有 Broker transport 确实不可达或本机关闭团队 Broker 时才是 `owner_offline`。失败响应不能夹带正文，不能把 HTTP 权限/冲突统一误报为 owner 离线。

中央索引是 `user_collaboration_handbook_index.v8`，本机索引是 `local_user_handbook_index.v3`。两者共用每 document 64、每字段 16 的强关联稀疏词元契约；title / surface terms / domain / problem / question / future-use / lexical terms 进入 posting，summary 仅用于展示与二次排序。中央 term posting 与 permission partition 分表。本机 v3 document 必填当前卡片的 `governed_scope_refs`，指定 scope 的查询只能 exact 命中；旧 state 不读取，直接由维护入口重建。中央共享分区固定编码 `scope_ref + acl_version + lifecycle_epoch`，旧授权候选不会占用当前授权窗口。两者的 search 都只读已发布索引；缺失或 stale 时返回 index unavailable，不在查询中扫描正式 revision 或同步重建。启动、后台 maintenance、Owner command 与 sync 后维护负责失效和重建。任一来源不可用时融合结果为 `partial`，本机候选在中央不可用时标记中央新鲜度未核验，不能因仍有本机命中而返回 `ok`。

### 4.2 User Knowledge Card 基础契约

四类正式卡片共享以下基础字段：

~~~text
resource_type:
  user_lexicon_entry
  user_judgment_lens
  user_method_playbook
  user_collaboration_protocol

local_resource_id: 本机随机生成的 128-bit opaque id，创建后永久不变；唯一的本机卡片 identity
local_revision: 本机单调递增
parent_local_revision / parent_local_content_hash
canonical_resource_id: 可空；中央 receipt 接受后填写，不替换 local_resource_id
canonical_binding_status: local_only | pending | bound | conflict | rejected
based_on_canonical_resource_id / based_on_canonical_revision / based_on_canonical_content_hash: 可空
accepted_canonical_revision / accepted_canonical_content_hash: 可空；只由终态 receipt 写入
binding_proposal_id / binding_proposal_payload_hash / binding_receipt_cursor / binding_terminal_outcome
owner_user_id
title
summary
work_domain: product | technology | art | production_collaboration
scope_applications[]
source_workspace_ids
domain_tags
problem_types
question_types
future_use_questions
content_body
evidence_refs
relation_refs
claim_basis:
  explicit_owner_statement
  owner_authored
  observed_pattern
confirmation_state:
  inferred
  owner_confirmed
maintenance_state:
  clean
  conflict
  needs_refresh
lifecycle_status:
  active
  superseded
  revoked
  deleted_tombstone
publication_grants[]:
  grant_id / scope_ref / exact_revision / content_hash / acl_version / active | needs_refresh | withdrawn
extraction_confidence
last_confirmed_at
content_hash
updated_at
~~~

字段边界：

| 字段 | 含义 |
|---|---|
| `local_*` | 本机 durable identity 与 revision 时间线；允许离线形成正式本机卡，任何中央 receipt 都不重命名本机主键或历史目录。 |
| `canonical_*` | 中央 canonical identity、binding 和 accepted base；只由终态 Proposal receipt / sync 写入，queued 不能伪装成已持久化。 |
| `canonical_binding_status` | `bound` 同时覆盖中央新建与绑定已有 canonical resource；`conflict` 表示中央要求 owner review，`rejected` 表示本次 Proposal 已终止但未接受。 |
| `based_on_* / accepted_*` | 前者是本机生成 Proposal 时看到的中央 base，后者是中央最终接受结果；local revision 号永远不能写入这组字段。 |
| `content_body` | 可读的完整正式卡片正文；按 card type 使用不同模板。 |
| `work_domain` | 卡片服务的专业工作域，不允许使用 `life / personality / general_profile` 等开放值。 |
| `scope_applications` | 这张卡真正适用于哪些授权工作范围；每卡最多 20 个且 `scope_ref` 必须唯一。每个 scope 独立保存 role、transfer basis、依据与安全泛化 hash，不能由 source workspace 自动预填。 |
| `source_workspace_ids` | 只表示 evidence 从哪里被观察到，不代表卡片属于这些项目；默认只留本机 provenance / digest，不随共享卡暴露原始 workspace 标识。 |
| `future_use_questions` | 至少一个未来真实问题；无法提出问题的内容不形成正式卡。 |
| `claim_basis` | 这张卡来自明确陈述、owner 自己写的材料，还是多次观察形成的模式。 |
| `confirmation_state` | 只表示该 exact revision 是否被 owner 明确确认，不表示对 owner 本人的可信度评价。 |
| `maintenance_state` | 表示证据是否出现冲突或需要刷新；与历史确认事实正交。 |
| `extraction_confidence` | 只表示语义抽取、目标匹配和连续性判断置信度，不能作为人员评分。 |
| `evidence_refs` | 只保存本机 opaque claim id、mode 和 count；安全 claim summary 位于可删除的 Evidence Ledger，不嵌入不可变卡片正文。 |
| `publication_grants` | 每个 scope 对一个 exact revision 独立授权；每张卡独立控制，不允许用“分享 Handbook”一次暴露全部卡片。 |

以上字段是 API aggregate view，不是一个可原地改写的 JSON。存储必须拆开：

~~~text
UserKnowledgeContentRevision（不可变）
  resource_type / title / summary / work domain / scope applications（本机 refs）
  problem / question / future-use
  content_body / opaque evidence refs / relation refs / claim basis / content hash

UserKnowledgeRevisionControl（CAS + append-only audit）
  resource id + exact revision/hash
  confirmation_state / maintenance_state / last_confirmed_at / control_revision

UserKnowledgeResourceControl（CAS + append-only audit）
  local/canonical binding / lifecycle status + epoch
  named heads / publication grants / head generation
~~~

confirm、needs_refresh、share、unshare、revoke 不修改不可变正文；它们只更新 control record 并追加审计。正式卡片属于 LLM 生成且没有独立完整事实源的 Route 资产。本机每个 formal local revision 与中央每个正式 canonical revision 都必须保存不可变完整正文，不得只放在 cache、搜索摘要或 route hint 中。本机 formal card 与中央 canonical card 是两个状态维度：前者表示证据和内容门槛已经通过，后者表示跨 Agent / 跨设备身份与 revision 已由中央收敛。

中央 canonical revision 使用独立 contract：

~~~text
canonical_resource_id
canonical_revision / parent_canonical_revision / base_canonical_content_hash
完整 content_body / content_hash
accepted_proposal_ids / governance_run_id
evidence attestation（coverage digest / count / mode）/ safe relation refs / canonical scope application attestations
updated_at
~~~

相应 `UserKnowledgeRevisionControl / UserKnowledgeResourceControl` 使用上一段同一契约；不能把 grant 或 lifecycle 回写进历史 revision blob。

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
团队已确认的通用术语不应冒充个人术语；个人义项若被团队采纳，由另一条显式团队术语治理流程形成新资产，本 Route 只保留原个人义项与外部关系。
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

Playbook 是否进一步转成 skill / capability 属于另一条资产提升产品链。本 Route 不生成 promotion candidate，也不预留半实现 Effect；未来若建设，必须由 owner 和对应资产治理流程显式触发。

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
| `User Method Playbook` | 步骤、顺序、判断点、质量门、理由和适用边界。 | local head + 每个正式完整 revision。 | 它是本 Route 生成的新资产；权限允许时保存每个正式完整 canonical revision。 |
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

每个组件槽位使用以下闭合契约：

~~~text
component_ref_id: 工程生成的 opaque slot ref；创建后永久不变
playbook_resource_ref / playbook_revision_ref   # 显式携带 local_resource 或 canonical_resource kind
step_key / component_slot_key
local_artifact_id: 可空；unresolved slot 尚未绑定
canonical_artifact_resource_id: 可空；Artifact Registry 收到终态 binding receipt 后解析
local_artifact_view_id / local_artifact_view_revision: 可空；绑定后必须指向 user_distillation + owner-private scope 的 exact aview
canonical_artifact_view_id / canonical_view_revision: 可空；中央绑定后必须指向同一 User owner-private view 的 exact cview
route_scope: 绑定后固定为 user_distillation
governed_scope_ref: 绑定后固定为该 User view 自身的 owner-private scope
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
expected_local_artifact_record_revision
expected_canonical_artifact_record_revision / expected_full_content_digest
content_strategy: owner_read_through | local_only
availability_state: available | permission_required | owner_offline | missing | stale   # 读取时派生，不进入不可变 revision hash
access_policy_ref
last_verified_at                                                          # projection metadata
~~~

`component_ref_id` 标识 Playbook 中稳定的“组件槽位”，不由组件标题、路径、内容 hash 或尚未取得的 canonical ID 生成。某一步从 `learning-plan-v1.md` 换成另一份等价模板时，槽位仍可保持稳定，并随 Playbook 新 revision 更新目标 artifact。不可变 Playbook revision 永远保留当时的 local artifact base ref、User exact view ref 与 expected full hash；中央 binding 变化由 Registry resolver 解释，不能回写历史正文。`local_artifact_id / canonical_artifact_resource_id` 只表示基座身份，不能单独作为发现或读取授权；使用端必须解析并校验对应的 `aview / cview`。

`content_strategy` 的含义：

| 状态 | 含义 |
|---|---|
| `owner_read_through` | 中央只有 Manifest；调用时必须选择 exact User cview，并命中绑定 exact cart/cview revision、安装端 aview revision、source binding、operation 和授权 scope 的 Artifact grant，再经 Broker 回源 owner。 |
| `local_only` | 没有远程正文；组件 metadata 可能只在本机，也可能已有中央 Manifest。其他用户不能读取正文，共享 Playbook 只能提供组件契约或等价替代建议。 |

`availability_state` 是面向当前 caller 和当前时刻的动态结果，不能只根据 Manifest 静态推断。`owner_read_through + owner_offline`、没有 ACL、文件移动或 hash 过期都必须明确返回，不能降级成假装已经读取组件。

当前方法组件链不提供“中央组件全文”策略。组件即使被其它产品独立治理，也不会因此改变这里的两种 `content_strategy`，更不会由 Playbook 引用复制正文。

#### 4.5.3 Route 无关的 artifact identity

用户蒸馏不能依赖 Route 1 是否先发现或发布某个文件。公共 Registry 将“物理 Artifact 基座”和“Route / scope 解释与权限”拆成两层：同一外部资产复用一个本机 `lart_*` 基座和一个中央 `cart_*` 基座，但 Route 1 与 User 必须各自持有独立 view，不能仅靠追加 claim 共享权限。

~~~text
LocalArtifactRecord
  local_artifact_id: lart_*；Registry 随机发放的 128-bit opaque base ID，永久不变
  owner_user_id / source_kind / lifecycle_status / record_revision
  bindings[]:
    binding_id / resolver_kind / source_namespace_id
    local_locator                    # 只保存在本机 locator vault
    portable project / VCS scope + logical relative path（有证据时）
    active | missing | retired
  source_version:
    full_content_digest / bytes_hashed / file_size / mtime / stable_read_proof
  canonical_resource_id: 可空；绑定后的 cart_* base ID
  canonical_status / canonical_manifest_revision / canonical_base_hash
  route_claims{}

ArtifactRouteView
  artifact_view_id: aview_*
  local_artifact_id / route_scope / governed_scope_ref
  route-specific projection / discover principals / read principals
  view_revision / source_record_revision / full_content_digest / lifecycle_status

ArtifactCanonicalView
  canonical_view_id: cview_*
  canonical_resource_id: cart_* base ID
  artifact_view_id: 对应本机 aview_*
  route_scope / governed_scope_ref / visibility / ACL + lifecycle
  canonical_view_revision

route_claims:
  project_context_assets -> project_context_asset_ref
  user_distillation      -> method_component_ref

同一实际组件：
  Route 1 -> lart_* / cart_* base + project-scoped aview_* / cview_*
  User    -> 同一 lart_* / cart_* base + owner-private user_distillation aview_* / cview_*
~~~

身份规则：

~~~text
content hash、relative path、resource type、Route、visibility、space、标题和摘要都不是 artifact identity。
自动跨设备归并必须使用完整 digest 和确认过的 portable scope；只读前 N 字节的前缀 hash 不能证明同一版本。
本机绝对路径、盘符和用户名不能进入中央 Manifest。
同一客户端内所有 Route 必须调用 Registry 的 resolve_or_register / attach_route_claim / upsert_route_view，不能由 source_reader、Inbox 或 LLM 各自产生 resource_id 或 ACL。
Route claim 只说明某 Route 对基座有治理关系，不是 discover / read ACL，也不能替代 exact view。
Route 1 先登记：用户蒸馏复用其 lart base 和 binding，追加 method_component_ref claim，同时创建 user_distillation + owner-private aview；不得复用 Route 1 的 project aview。
用户蒸馏先登记：Route 1 后续复用同一 lart base 和 binding，追加 project claim，同时创建自己的 project-scoped aview；不得改写 User view。
中央归并后两个 Route 共享同一 cart base 与 source binding，但分别绑定 owner-private User cview 和 project-scoped Route 1 cview；一个 view 的 ACL、lifecycle、Manifest 或撤销不会传给另一个 view。
同一个 artifact 可以同时是 project workflow 和某个个人方法的组件，不复制物理 / canonical base，但必须保留两份隔离的治理 view。
任何发现、搜索或读取都必须选择 caller 有权的 exact aview / cview；base ID 在有多个 view 时不能被当作隐式授权选择器。owner read-through 的 capability 同时固定 `cart + canonical record revision + cview/revision + aview/revision + source binding/revision + route_scope + governed_scope_ref + grant_scope_ref + operation + digest`，任一项 stale 或缺失都拒绝读取。`governed_scope_ref` 表示 User view 自身的 owner-private scope，`grant_scope_ref` 表示本次授权给 caller 的 project / team scope；二者独立，不能互相覆盖。
无法确定是同一 artifact 时保留两个候选并进入维护，不允许仅凭标题或相似摘要强行合并。
换设备后无法解析个人本地 artifact 时，保留中央 resource_id 并标记 missing，等待 owner 显式 rebind；不能仅凭相同 content hash 自动绑定另一文件。
明确 move / rename、同一 file-id 或 VCS rename proof 才保留 identity；copy 即使 full hash 相同也默认是新 artifact。
一台设备 rename 不会使另一台旧 checkout 的 binding 失效；canonical 可以同时拥有多个受 ACL 约束的 endpoint binding。
~~~

Artifact Inbox 只是 Design 的 `.md/.mdc` 观察队列，不是 Registry；用户方法组件还可能是 Agent、workflow、skill、template 或其它文本资产。Registry 不扫描、不决定候选后缀，只接收各 Source Resolver 已通过 PolicyGate 的 typed observation。

#### 4.5.4 Route 1 已收录与未收录时的统一决策

| 组件现状 | 用户蒸馏行为 | 中央结果 |
|---|---|---|
| Route 1 已有中央 Manifest | 复用其 `cart_*` base 和 source binding；新增 Playbook → component 关系，并创建 / 解析 User 的 owner-private `aview_* / cview_*`。 | 不创建第二个 base、不上传正文；User 不能继承 Route 1 project cview 的 ACL。 |
| Route 1 只有本机 artifact / Manifest，但因“不属于项目上下文”未发布 | 复用本机 `lart_*` base；正式 Playbook 需要它时，按 User owner-private scope 创建独立 aview 并提交 metadata-only view Manifest。 | 后续归并到同一 cart base，但形成独立 owner-private User cview；正文仍留 owner。 |
| Route 1 从未见过，但聊天、owner-authored 方法或显式 teach 引用了该组件 | 用户蒸馏 SourceCollector 在授权边界内解析它，登记 lart base、method_component_ref claim、owner-private User aview 和本机 compact 索引。 | upload 允许且 metadata 安全时提交 metadata-only User view Manifest；否则 view 保持 `local_only`。 |
| Route 1 因 `upload_enabled=false` 或 `team_broker_enabled=false` 未发布 | 本 Route 不得绕过同一上传权限。 | Playbook 和组件都只留本机。 |
| Route 1 因 `share_enabled=false` 未对团队发布，但 upload / Broker 允许 | 本 Route 可以为 owner 自己提交 owner-private Playbook 和 metadata-only User view Manifest。 | 其他用户不可发现 User cview；组件对外读取仍需独立 view + Artifact grant，不能由 Playbook 分享自动扩大。 |
| Route 1 因敏感、越界、不可读或 ACL 阻断 | 本 Route 不得用“方法组件”名义绕过。 | 关系保留为 `permission_required` / `missing` 占位；不提交敏感标题、路径或摘要。 |
| 组件后来被其它产品独立治理 | 继续保留同一 artifact identity 与 User owner-private view；本 Route 不接管其正文策略。 | 方法组件关系仍只使用 `owner_read_through` 或 `local_only`，不会因引用复制中央全文。 |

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

`User Collaboration Protocol` 若要创建 project / team publication grant，必须经过 owner 对 exact 卡片正文的明确确认。多次独立观察达到证据门槛后可以形成 owner-private inferred formal local revision，但不能自动 confirmed 或 shared；未达门槛时仍只是 candidate。

### 4.7 明确排除 Derived Expertise Lens

“找谁擅长什么”、skill / capability promotion 和人员问题路由是独立产品，不属于本 User Distillation Route 的首次或后续隐含阶段。本方案不定义 `Expertise Lens` schema、索引、Detector、Effect 或空壳接口；需要时另立 Route 方案，并且只能基于 owner 明确发布的卡片，不得按聊天量、工具量、卡片量对人评分。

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

工程先按 owner、domain、term、problem type 和本机索引生成 top K relation candidates，并为每个候选提供 opaque `card_ref_id`；该引用由工程解析为 local asset 或 canonical binding。LLM 只能引用候选集内 `card_ref_id`。`method_uses_component` 的 artifact identity 必须由工程通过 Local Artifact Registry 解析，LLM 只能选择已提供的 artifact candidate 或输出 unresolved slot，不能自行发明路径、artifact_id 或 resource_id。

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

本地插件不能把每个 Agent、窗口或设备形成的卡片直接宣布为全局 canonical card。达到本机 formal card 门槛后，先保存完整 local revision；在上传策略允许时，再通过公共 Generated Proposal Engine 生成有界的 `User Knowledge Change Proposal`：

用户知识卡写入 generic catalog 的 Manifest 只承担本机检索 / 读取投影。generic `submit_context_resource/revoke_context_resource` 与 Team Broker ingress 必须拒绝 `generated_route_asset` 和 `local/canonical_generated_asset`；卡片提交、分享、撤回、删除只能分别走 Generated Proposal 与 Owner Control。

归并前先做“父卡片价值”判断：单次任务、一次措辞、某个案例或 artifact 只是 evidence / component / relation，不因内容完整就成为独立中央卡。只有能独立回答未来协作问题的稳定 term sense、decision lens、problem-class method 或 collaboration situation 才是 canonical card；局部证据应吸收到父卡 coverage、example、counterexample 或 relation 中。

~~~text
proposal_id
proposal_payload_hash
owner_user_id
authenticated origin endpoint（由 transport principal 注入）
local_resource_id / local_revision / local_content_hash
card_type
work_domain / scope_application_attestations[]
candidate_match_keys: term / aliases / problem class / situation / domain
change_kind: create | extend | correct | supersede
proposed_content_body / content_delta
claim_basis / proposed_maintenance_state          # 新 canonical revision 的 confirmation 强制 inferred
evidence_count / evidence_mode / coverage_digest
relation_refs / safe method component refs
base_canonical_resource_id / base_canonical_revision / base_canonical_content_hash
owner_action: none | teach | correct
confidence
~~~

Proposal 是中央治理输入，不是可推荐的 Context Resource。它只包含已经通过本机准入、安全检查和证据门槛的紧凑工作知识、完整候选卡正文或变化量，以及 device-scoped coverage digest / count / mode；不包含 source HMAC、raw chat、transcript locator、source range、完整 evidence summary、思维链、工具过程、绝对路径或外部项目标识。

Proposal 的 scope 只有一个事实源：`route_payload.manifest.governed_scope_applications[]` 定义卡片应用范围，`route_payload.scope_application_attestations[]` 为同一组 scope 提供 ACL / lifecycle CAS 证据。User wire envelope 不重复保存顶层 governed scope、ACL version 或 scope lifecycle epoch；hash、outbox 和中央校验都使用这一闭合 wire shape，避免两个 scope 副本漂移。

同一 Sidecar 只能合并 `local_resource_id` 相同、canonical base 相同且变化兼容的 pending Proposal；先把多个窗口 evidence 治理为该本机卡的新固定 local revision，再只提交这一 revision。不同 local identity / branch 即使 owner、card type、scope 或 semantic anchor 相同也不能合并成单 origin Proposal，否则终态 receipt 无法逐一建立 binding。中央先用工程索引按 `owner + card type + scope / domain + semantic anchors` 取得少量候选，再由 Central Steward 在候选内给出：

~~~text
new：没有已有对象，建立新的 canonical card。
evolve：同一 card 的兼容扩展、收窄或修正，生成下一 revision。
duplicate：已有 revision 已覆盖该变化，幂等 no-op。
new_sense：同一 owner 的相似 term / 表达在不同语境中是独立义项，建立新 card。
conflict：变化与当前义项或并发分支不兼容，保留候选，不覆盖 canonical state。
supersede：owner 明确替代旧方法或旧义项，保留旧历史并更新 lifecycle。
~~~

`supersede` 是工程受控的 owner lifecycle 动作：只有 transport 已验证 owner、材料带明确 correction / “不再采用”标记，且 Proposal 为 `owner_action=correct + change_kind=supersede` 时才能进入中央判断。自动 observation、重复模式或任一本地 / 中央 LLM 的独立建议最多把 exact revision 标为 `needs_refresh`，不能推进 `superseded`。

提交只返回 `proposal_submitted`，不能写 `centrally_persisted`。公共 Engine 完成不可变 canonical revision、timeline、named heads、Manifest、route catalog/change feed 的提交后，才写持久终态 receipt；User 不创建 Generated search generation：

~~~text
proposal_id / proposal_payload_hash
outcome: completed | review_required | rejected
engine_action: create_revision | bind_existing | noop | no_commit
route_decision_code: new | evolve | duplicate | new_sense | conflict | supersede
canonical_resource_id（可空）
accepted_canonical_revision / accepted_canonical_content_hash（可空）
binding_action: created | bound | unchanged
input_base / actual_committed_parent
reason / completed_at / receipt_cursor
~~~

`service_reconcile` 先让公共 Generated 层持久化 terminal receipt 与 canonical-link，再调用 Route 注册的 receipt projector。User projector 必须校验 route、owner、origin endpoint、Proposal payload hash、exact local revision / hash 和公共 binding；以 `receipt_cursor` 做 CAS，旧 cursor 不回退，同 cursor 异 payload 直接冲突。`card_controls` 只是可重建的 User 读模型：completed 才写 accepted base，review_required 写 `conflict`，rejected 写 `rejected`。若命中已有卡，新的 relation 使用同一个 canonical binding；不可变 local revision 与历史 card / component ref 不重写。Receipt 正文清理后仍必须持久支持恢复 binding，不能依赖发起进程内存或限长单文件。

`review_required` 不是无人可解的终点。复用公共 Generated Proposal review control plane：

~~~text
GeneratedProposalReviewCommand
  review_command_id / command_payload_hash
  proposal_id / proposal_payload_hash / expected_receipt_cursor
  AuthenticatedPrincipal（transport 注入）
  action: bind_existing | create_new_sense | submit_revised | discard
  target_canonical_resource_id / expected canonical revision/hash（按 action 必填）
  revised_proposal_id / revised_proposal_payload_hash（仅 submit_revised）

GeneratedProposalReviewReceipt
  review_command_id / outcome / resolved_action
  canonical binding（可空）/ new terminal proposal receipt ref（可空）
  completed_at / change_feed_cursor
~~~

原 `review_required` receipt 永久不可改写；resolve / discard 使用 principal + `proposal_payload_hash` + receipt cursor CAS，产生新的 review receipt / change。owner 必须能分页查询、解决和删除 review payload；删除 payload 不能删除原终态 receipt、binding 防重放信息或已提交 canonical revision。

这套归并只发生在同一 owner 内。不同 owner 即使使用同一词、同一方法或同一组件也保持独立卡片；跨 owner 相似性只能用于 ACL 过滤后的搜索、比较或维护建议。同一 owner 的同名词若 sense 不确定，返回 `review_required`，route decision 只能是 `new_sense / conflict`，且不建立 binding；不能为了减少卡片数强行合并。

中央自动归并只能形成 `inferred` 的 owner-private revision，并只推进 `latest_owner`。`owner_action=correct` 必须由工程验证确实来自 owner，其权重高于自动观察；中央可以为原正文分配 canonical identity 和 revision，但不能因 owner 提交过修正就把中央改写后的正文冒充 `owner_confirmed`。confirm 不进入 Proposal，必须由 Owner Knowledge Command 对 exact local / canonical revision + hash 执行；canonical confirm 才推进 `latest_owner_confirmed`，其后的显式 share 才写入指定 `latest_shared[grant_id]`。歧义、冲突或 stale command 进入 owner review，不阻塞已有 revision 的读取。

本机 `latest_local_confirmed` 不能跨身份时间线继承为 canonical confirmation：即使中央接受后的正文 hash 与已确认 local revision 相同，canonical revision 初始仍为 `inferred`。owner 必须在 binding receipt 应用后对 exact canonical resource / revision / hash 再执行 confirm；不能把 Proposal 中的 owner_action 或本机 confirmation 字段当作中央确认凭证。

自然语言 teach / correct 只产生待确认 draft；owner 直接编辑最终正文并对 exact hash 确认时才形成 confirmed revision。若 confirm 所依据的 canonical base 已过期，中央不能自动 rebase 后继续保留 confirmed 状态，必须返回 review_required，让 owner 审阅合并后的新正文。

### 4.10 状态轴与不变量

实现不能把 candidate、identity、confirmation、maintenance、lifecycle 和 publication 混成一个 `status`。六个状态轴独立；named heads 只是这些状态的派生索引，不是第七个状态：

```text
admission: unseen -> triaged -> admitted | unbound | rejected
binding: local_only -> pending -> bound | conflict | rejected
confirmation: inferred | owner_confirmed
maintenance: clean | conflict | needs_refresh
lifecycle:
  active -> superseded | revoked | deleted_tombstone
  superseded -> revoked | deleted_tombstone
  revoked -> deleted_tombstone
  deleted_tombstone -> terminal
publication_grants: none | active(grant_id, scope_ref, exact revision/hash) | needs_refresh | withdrawn
derived heads: latest_owner / latest_owner_confirmed / latest_shared{grant_id -> exact revision/hash}
```

不变量：

```text
rejected / unbound 不创建 formal local revision，也不提交 Proposal。
binding=`pending` 不等于 centrally_persisted；只有 completed receipt 才能推进为 `bound`，review_required / rejected 分别进入 `conflict / rejected`，且都不能伪造 accepted base。
owner_confirmed 总是绑定 exact revision + hash；任何正文变化都产生新 revision 并失去 confirmed 状态。
latest_owner_confirmed 只能指 owner_confirmed revision。
latest_local_confirmed / latest_owner_confirmed 始终指对应时间线上 revision number 最高的 confirmed revision；确认较早 revision 只记录历史确认，不允许 head 倒退。owner 想恢复旧正文时必须基于它创建并确认一个新的更高 revision。
latest_shared 的每个 grant entry 只能指 owner_confirmed 且具有该 grant publish record 的 revision；不同 project / team grant 可以安全地指向不同 exact revision。
confirmed revision 出现冲突或过期证据时，confirmation 仍保留为历史事实，只把 maintenance 改为 conflict / needs_refresh；自动观察不能伪造 owner 撤销确认。
duplicate / bind-existing 只把本机卡绑定到已有 canonical resource，不产生第二份 canonical 卡，也不修改 local_resource_id、local revision 或历史正文。
superseded 保留历史可解释性但退出默认召回；revoked / deleted 按权限和删除策略进一步收窄。
```

所有状态转换由工程 closed enum + CAS 执行并写审计；LLM 只能建议 `continuity / decision`，不能直接推进状态或 head。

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
| Collaboration Protocol | owner 明确 teach / owner-authored protocol，或多个独立协作语境达到门槛后，形成 owner-private `inferred` formal local revision；绝不自动确认。 | 必须 owner 对 exact revision 确认，不允许系统自行发布。 |

“两个窗口”不是所有卡片的统一真理。证据门槛按 claim 类型计算，工程层校验 source 独立性、窗口去重和 owner 身份；LLM 判断语义是否表达同一个 term / lens / method / protocol。

达到本机 formal card 门槛只说明系统已有足够证据维护一张稳定卡，不等于 owner 已审阅系统生成的措辞。只有显式 `confirm` 操作才能写 `confirmation_state=owner_confirmed`。

`explicit_owner_statement` 不再对四种卡统一绕过结构门槛。Admission v5 必须返回 `complete_card_types`；每条 Evidence 按具体 card type 保存 `structure_complete`。明确 owner 表达只有在该类卡所需的定义 / 信号与取舍 / 步骤与质量门 / 协作契约已经完整时，才能单条证据达到 formal threshold；否则必须保持 unbound / insufficient evidence，deep extraction 不得代替 owner 补全缺失的方法。

`candidate` 没有 formal revision，不能成为 `confirm` target。所有四类卡在达到各自门槛后都必须先写不可变、owner-private、`confirmation_state=inferred` 的 local revision；owner 随后才能确认 exact revision/hash。不能为 Collaboration Protocol 偷加一条“确认 candidate 时顺便 materialize”的隐式旁路。

### 5.3 Evidence 独立性

~~~text
同一 transcript 的连续多轮默认属于一个 evidence cluster。
同一真实会话同时被 Native Resolver 与 Hook Inbox 表示时，先由公共 Runtime 按可靠 transcript / session / window 关联折叠为同一个逻辑会话 cluster，不能算两份独立证据。
若可靠关联在 Evidence 已写入后才出现，公共 Runtime 产生 owner + workspace + Route 隔离的 durable repair；User Store 原子重映射 alias cluster、重新计算卡片门槛，并在不足时标记 needs_refresh。崩溃重放不得重复删除或重复计数 Evidence。
只折叠同一会话的跨 surface 表示，不做全局 content dedupe；相同表达在两个独立任务中再次出现仍保留为两次真实观察。
自动 occurrence 的幂等键是同 owner、同 workspace、同 logical cluster、同 content_digest；不能按全局正文或正文 hash 抹掉不同任务中的真实重复。
同一内容被多个 workspace 关联时只计一次。
同一个 artifact 被多条消息引用时只算一个 outcome source。
跨任务、跨时间或跨 workspace 的一致模式可以增加稳定性。
来自单一旧项目的大量相似消息不能靠数量绕过稳定性门槛。
来自无关项目的 evidence 必须共享同一 transfer_basis；只有项目名不同不能伪装成跨场景可迁移。
同一 source range 可以支持多类卡片，但每个具体 claim 只能计一次。
~~~

#### 5.3.1 Durable Evidence Ledger 与 claim subject

正式卡不能把唯一证据说明放在可清理 cache。每个通过 Work Knowledge Admission、需要跨窗口累计的 claim 都必须在推进 `evidence_committed_cursor` 前写入本机 durable Evidence Ledger；不必等到 formal card 门槛。Ledger entry 可以处于 `candidate | attached | contradicted | discarded`，到期清理规则由 admission / card 引用共同决定：

~~~text
claim_id / owner_user_id / card candidate ref
ledger_state / live_card_ref_count
safe claim summary / evidence mode / claim basis
distinct cluster count / task-time-workspace diversity
opaque source ref / range class / occurred_at
source_hmac_digest / projection version
source_availability: readable | pruned | missing | permission_lost
coverage / contradiction / correction refs
retention / created_at / updated_at
~~~

Ledger 不保存 raw chat、工具过程或大段引文。摘要必须足以让 owner 理解“系统依据了哪类工作事实”，同时不能泄露外部项目细节。源文本 hash 使用本机密钥 HMAC / opaque digest；短术语、短句和路径不能直接用裸 SHA256 后上传或长期保存为可字典反推标识。

HMAC contract 固定为：

~~~text
key：OS-protected secret store 中的 per-owner device key；Ledger 只存 key_id，不把 key 写进 state / log / backup。
canonical input：digest_schema_version + owner_user_id + source_ref_id + source_generation + normalized cursor range + projection_digest。
rotation：新 entry 使用新 key_id；source 仍可读时后台可重算，source 已清理时旧 digest 只保留本机去重能力，不跨 key 猜等价。
missing / locked key：自动 evidence commit fail-closed、任务 deferred、不推进 evidence cursor；不得退化为裸 hash。
central boundary：source_hmac_digest 永不上传；Proposal 只携带 device-scoped 随机 coverage_digest、计数和 mode。中央不得把不同 device coverage 直接相加跨越 evidence 门槛；它们只解释各自已在本机通过的 Proposal，跨设备归并依赖卡片语义与 owner identity。
reset：Ledger 与本插件 HMAC key namespace 一起清理，随后生成新 key；Identity、LocalPolicies、workspace 和原生 transcript 不受影响。
~~~

Conversation Inbox 14 天到期后，Ledger 仍然保留安全依据和 `source_availability=pruned`；不能把它称为“可由原文重建”。owner 明确要求删除卡片 / evidence 时按删除契约处理，不以 audit 名义无限保留可读语义。

工程确认消息 actor，不等于确认 claim subject。自动抽取还必须判断 owner 是否在表达自己的术语 / 判断 / 方法；粘贴、引用、转述同事、让 Agent分析他人观点或角色扮演内容不能成为 owner claim。无法区分时只留待核实 hint，不计正式 evidence。

### 5.4 修正、冲突和新鲜度

~~~text
owner 明确修正 -> 生成下一 revision，旧义项保留历史但停止作为当前解释。
新 evidence 扩大 / 缩小适用范围 -> 同一 card revision 演进。
同一 owner 在不同 domain 使用同一词 -> 建立多个 sense，并显式标注 context。
可信 evidence 冲突 -> 保留最近 owner-confirmed revision，maintenance_state=conflict。
只有自动观察、没有明确解释 -> confirmation_state=inferred。
长时间没有聊天 -> 不自动把卡片判为失效。
出现反例或领域变化 -> maintenance_state=needs_refresh；owner 明确表示“不再这样做”时才进入 superseded / revoked 命令流程。
~~~

---

## 6. 权限、隐私与正式内容持久化

### 6.1 复用现有 LocalPolicies

不新增个人权限字段：

| 权限 | 本 Route 的解释 |
|---|---|
| `route_enabled` | 关闭后不处理自动事件，也不创建新的 teach / correct draft；既有卡片仍可审阅，unshare / revoke / delete 永远保留为已认证安全控制面，不能用开关锁死隐私操作。 |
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
distill_enabled=true：允许本机后台蒸馏；新卡默认 local_only、无 publication grant。
upload_enabled=false：完整卡片 revision 只保存本机 durable resources，标记 local_only。
upload_enabled=true + team_broker_enabled=true：可提交 Proposal 并做 owner-private canonical 持久化，不要求 share_enabled。
share_enabled=false：其他用户不可发现或读取 owner-private 卡片。
project / team publication grant：必须由 owner 对具体 card revision 显式确认，并通过 Governed Scope Directory ACL 校验后创建。
撤回某张卡：只撤回该卡，不影响 Handbook 其它内容。
~~~

`distill_enabled` 只控制自动读取聊天和自动生成 inferred candidate；owner 主动 teach / correct / confirm 属于显式资源操作，在 `route_enabled=true` 时仍可使用。review / unshare / revoke / delete 面向既有数据，即使 `route_enabled=false` 也必须可用。

`distill_enabled` 必须带单调 `policy_revision / changed_at`，不能只在一次性的 `workspace_enabled` 时读取：

~~~text
首次 false -> true：service_reconcile 为每个仍启用 workspace 幂等创建 adoption epoch，boundary=max(policy_changed_at, workspace_enabled_at, runtime_bootstrap_at)，自动回补 boundary 前 30 天。
true -> false：立即 suspend adoption；新 claim 不再领取，运行中任务在读取 Source、调用 LLM 和提交 Effect 前再次校验 policy revision，失配则释放临时投影、安全退出且不推进 cursor。
再次 false -> true：对每个 workspace 创建新的 adoption epoch，仍按三者最大时间固定 boundary，视为 owner 再次授权最近 30 天；Evidence Ledger / projection digest 去重已治理区间，不重复计数。
policy 已开启后新启用 / 重新启用 workspace：workspace generation 变化触发独立 epoch，boundary 取新的 workspace_enabled_at，不复用其它 workspace boundary。
clean bootstrap 时 policy 已为 true：首次 service_reconcile 以 bootstrap_at 建立 epoch；不要求重新触发 workspace_enabled。
~~~

正式卡片、owner-private canonical 内容和显式命令能力不因关闭自动蒸馏而删除；删除必须走 Owner Knowledge Command。若产品不希望重开时读取禁用期，必须新增明确的策略选项，不能由实现自行猜测；本方案当前选择“重开即重新授权最近 30 天”。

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
在公共 Generated Asset Local Repository 中按 local_resource_id 保存每个不可变完整 local revision、local head 和 canonical link。
cache 只保存候选和可重建索引；正式 Evidence Ledger 也属于 durable data，不在 cache。
中央接受 Proposal 后，以 owner-private 方式保存每个完整 canonical revision、timeline 和 named heads。
每个正式 revision 保存完整 snapshot，不依赖 diff 链，也不退化成 latest + previous。
清理 cache 不得删除正式卡片。
新设备通过 `POST /generated/catalog` 分页同步自己的 User canonical catalog，再通过 `POST /generated/changes` 从 high watermark 继续单调 feed；两者都必须携带 `sync_contract=user_owner_sync.v1`。服务端只接受 closed request fields，`owner_user_id`、route scope 和资源类型由 endpoint 与契约固定，owner 只能从 `AuthenticatedPrincipal` 推导，不能由 body 自报。owner-sync catalog/feed 只返回 principal 自己的 owner-private User 资源；队友即使拥有共享 grant，也不能借这两个接口发现卡片，只能走 Handbook。一次分页遍历固定 `catalog_snapshot_id + reconciliation_high_watermark`，所有页属于同一快照；客户端完整遍历后才能对本机旧 binding 做差集清理，再从 high watermark 继续 change feed。客户端再按 canonical resource id 安装当前可读 exact revision；后续 local revision 显式记录 canonical base。不得通过关键词搜索、固定 limit、标题或 term 猜完整资源清单，也不得把 local revision 号当 canonical revision。
~~~

### 6.5 方法组件正文边界

组件文件属于有独立事实源的外部资产，与正式生成卡片使用不同持久化策略：

~~~text
Playbook content_body：本机 durable full revisions；权限允许且 Proposal 被中央接受时保存完整 canonical 生成正文。
组件 md / Agent / workflow 正文：留在原事实源；本 Route 默认只建立本机索引和中央 Manifest。
组件 compact summary / role / contract：可按 ACL 进入中央检索和关系索引。
组件本机绝对路径：永远不进入中央。
当前方法组件链不保存中央全文；其它产品的正文策略与本 Route 分离，不由 Playbook 引用触发。
~~~

分享 Playbook 时，组件 metadata 的可见范围取 `min(playbook ACL, component ACL)`。若组件标题、摘要或存在性本身敏感，团队只看到 `component_role + interface contract + restricted`，不能看到真实文件名、路径或可反推受限访问项目的信息。

当 learner 请求执行一个方法：

~~~text
owner_read_through：先校验 exact cart/cview/aview、两个 scope、grant 和 source binding，再回源 owner；不暴露 locator。
local_only / permission_required / owner_offline：继续返回 Playbook，但明确组件不可用。
replaceable：可以按 substitution_contract 创建临时等价组件，不冒充原文件。
required 且不可替换：停止该步骤，给出最小访问申请，不猜测组件正文。
~~~

### 6.6 Owner 控制面

后台蒸馏不能取代 owner 对自身知识的控制。产品需要提供不打断日常工作的显式操作：

~~~text
teach：主动提供术语、判断、方法或协作约定；自然语言输入先形成 draft，不自动 confirmed。
review：查看 inferred candidate、卡片正文、evidence 类型和 coverage。正文只在当前 submit / retry 响应中按 exact selector 临时读取；本机与中央 durable receipt 只保存 resource id、exact revision 和 content hash，status / list、SQLite、receipt JSON 与 immutable change feed 都不能保存 review 正文。
correct：修改定义、步骤、边界、例子或 scope；自然语言修正生成 draft，直接编辑最终正文仍需对 exact hash confirm。
confirm：确认 exact local / canonical resource + revision + content hash；local-only 推进 `latest_local_confirmed`，canonical 推进 `latest_owner_confirmed`。stale base 或中央改写后必须重新审阅。
share：只发布所选 owner-confirmed canonical revision，并选择一个已授权 project / team scope，创建 grant-specific latest_shared entry。
unshare：撤销指定 grant，停止该 scope 的默认发现和读取，不删除 owner-private 卡片或其它 grant；旧 publish record 保留审计。
bind component：把 unresolved slot 绑定到一个已登记 artifact，或声明只保留可替换接口。
grant component access：单独授权某个组件 read-through；不等于分享全部方法文件。
revoke：使卡片停止当前发现 / 推荐 / 默认读取，但保留 owner 可管理的 tombstone 与最小审计。
delete / forget：按删除策略移除 owner-private 正文与 durable evidence；只保留防重放 / 合规所需的不可读 tombstone，不能以 audit 名义永久保留可读个人语义。
~~~

这些操作使用独立的已认证命令闭环，不要求发明 Route 专用 ContextEvent：

`teach / correct` 是发起 endpoint 的本机起草操作，不是中央 Owner Command。自然语言和结构化 draft 只保存在本机命令库并由本机 LLM / 确定性 schema 形成完整 local revision；中央只接收随后产生的安全 `UserKnowledgeChangeProposal`。中央 Owner operation 的唯一集合是 `review / confirm / share / unshare / revoke / delete / delete_evidence / bind_component / grant_component_access`，请求按 operation 使用严格字段 allowlist；`teach`、`correct` 或任意多余 `structured_patch_or_owner_text` 必须在写中央 `control.db` 前拒绝，中央不存在 `pending_draft`。

对 canonical 卡执行 `correct` 时，endpoint 先通过 Handbook owner exact-read 读取指定 revision。响应只增加过滤后的 `revision_card_manifest + head_generation + lifecycle_epoch + latest_owner`，不返回 Evidence、聊天或本机引用。endpoint 必须同时核验 canonical id、exact revision/hash、当前 owner head generation、lifecycle epoch 和 `latest_owner`；任一不一致立即进入 review。已有同一 canonical binding 时复用原 local resource；新 PC 则从该 exact canonical 正文创建真实 base asset / immutable local base revision / canonical binding / card control，再复用同一条本机 `correct -> owner draft -> local revision -> UserKnowledgeChangeProposal` 链。canonical base attach 不是 Proposal receipt，不得伪造 proposal id、receipt cursor 或中央已接受状态。

`grant component access` 中，组件 `component_control.governed_scope_ref` 固定为 owner-private User cview 的 scope；命令顶层 `scope_ref` 是这次授权的 `grant_scope_ref`。前者回答“这个 view 属于哪里”，后者回答“谁在什么范围内可读取”，允许不同但都必须存在，任何一方都不能覆盖另一方。

~~~text
OwnerKnowledgeCommand（发起 endpoint 的本机 durable command）
  command_id / command_payload_hash
  operation: teach | correct | confirm | share | unshare | revoke | delete | delete_evidence | bind_component | grant_component_access
  principal / endpoint                    # transport 注入，请求 body 不得自报 owner
  target_resource_ref                     # teach 新建 / delete_evidence 可空；其它资源操作必填，kind 明确
  requested_resource_type                 # teach 新建时必填；repository 在事务中分配 local_resource_id
  expected_revision / expected_content_hash
  expected_head_generation / expected_lifecycle_epoch
  scope_ref / expected_acl_version（share 必填；unshare 由 grant 反查并复核）
  expected_grant_id（新 share 为空、更新 share / unshare 必填）
  structured_patch_or_owner_text（仅本机 teach / correct，可空；不得进入中央请求）
  card_evidence_mode: detach_only | delete_unreferenced（仅 delete）
  evidence_claim_ids[] / expected_ledger_revisions[]（仅 delete_evidence）
  affected_card_controls[]（仅 delete_evidence；唯一契约，不接受别名或旧字段）
    local_resource_id
    exact_local_revision / exact_local_content_hash
    expected_local_control_revision
    expected_local_head_generation / expected_local_lifecycle_epoch
    canonical_control（该 local card 已绑定中央卡时必填，否则省略）
      canonical_resource_id
      exact_canonical_revision / exact_canonical_content_hash
      expected_canonical_head_generation / expected_canonical_lifecycle_epoch
      revoked_attestation_refs[]（非空 exact attestation ref 集合）

CentralOwnerKnowledgeCommand（中央 transport allowlist）
  operation: review | confirm | share | unshare | revoke | delete | delete_evidence | bind_component | grant_component_access
  # teach / correct、structured_patch_or_owner_text 与任意 operation 外字段均在持久化前拒绝

OwnerKnowledgeCommandStatus（非终态）
  command_id / command_payload_hash
  phase: submitted | queued | pending_draft（仅本机 teach / correct）| deleting | retryable
  retry_at / status_cursor / updated_at

OwnerKnowledgeCommandReceipt（只在控制效果终态存在）
  command_id / command_payload_hash
  outcome: completed | review_required | rejected
  allocated_local_resource_id（teach 新建时可空）
  applied_revision / applied_content_hash
  applied_head_generation / lifecycle_epoch / grant_id
  reason / completed_at / change_feed_cursor

DeletionStatus（delete / delete_evidence 独立查询）
  central_control: committed
  central_content_purge: pending | completed | failed
  initiating_endpoint_purge: pending | completed | failed
  other_endpoint_purge: {endpoint_hash -> directive_pending | acknowledged | unreachable}
~~~

同 command id + 同 hash 幂等返回现有 status / receipt；同 id + 不同 hash 拒绝。所有命令都校验 principal；资源变更按 operation 校验 exact revision/hash、head generation 与 lifecycle epoch，share / unshare 额外校验 scope ACL version / grant，delete_evidence 校验 ledger revision 与全部 affected card control revision，不能要求无 scope 的命令伪造 scope version。grant id 由中央工程层分配；同一 canonical card + exact scope 同时最多存在一个 active grant。首次分享不携带 `expected_grant_id`；更新 active grant 或 unshare 必须携带并匹配 exact grant id。withdrawn grant 是永久历史事实，绝不重新激活；再次分享必须不携带旧 grant id，由中央创建新的 active grant，旧 grant 继续保持 withdrawn。shared 读取必须带请求 scope；caller 同时命中多个 scope 时返回带 scope 的多个候选，不擅自选一个 revision。系统不应在每次发现 candidate 时打断用户；未处理 candidate 留在本机 review queue，用户方便时统一审阅。

命令原子效果：

~~~text
confirm -> 只标记 exact revision 的 confirmation_state；仅当它比现 confirmed head 更新时才推进 latest_local_confirmed / latest_owner_confirmed，绝不倒退 head。
share -> 创建 / 更新指定 publish grant，并写 latest_shared[grant_id]；不同 scope 可以指向不同 confirmed revision。
unshare -> 撤销指定 grant、删除该 scope 的 search / Handbook 投影；其它 grant 和 owner-private 正文不变。
revoke -> 先提升 lifecycle_epoch、撤销所有默认 head / grant / search 入口，再保留 owner 可管理的不可推荐 tombstone。
delete -> 先 fail-closed 写 deleted_tombstone 并原子失效 heads、grants、search、Handbook 和 relations；Generated 正文 purge 完成后，必须在同一全局锁下物理删除 `indexes/user-handbook/state.json` 与全部 `generations/**`，成功后才允许写 `central_content_purge=completed`。文件占用或删除失败进入 retryable，不能只删 pointer 或提前完成；发起 endpoint 清除完成后 command 才返回 completed，且不能声称其它离线 endpoint 已物理清除。
delete_evidence -> 本机先对全部 claim、全部 affected local card 和本机 Generated Asset 做只读 CAS 预检；预检通过后才向中央提交完整 canonical control。中央把全部 canonical card 的 exact revision/hash、head generation、lifecycle、active attestation refs 连同各卡 manifest/head/revision access、catalog、feed、搜索指针和 receipts 合成一个 multi-object WAL commit；单一 control transaction 一次发布全部 active target pointers，任意一张卡在计划后发生竞争都使整个 commit 失败，零卡改变，不能预检后逐卡提交。canonical control 生效后同样必须物理删除全部 Handbook generations，成功后才能标记中央内容清除完成；失败保持 retryable。只有中央成功建立 purge directive 后，本机才删除 Ledger。中央冲突时本机 Evidence 仍保持可读。不可变卡片中的 opaque ref 继续存在，但只能在 purge 成功后解析到不可读 evidence tombstone。
~~~

一条 Evidence Ledger claim 可以被多张卡引用。删除卡片只删除自己的引用；`delete_unreferenced` 也只能清除无其它 live card / candidate 引用的 claim。执行 `delete_evidence` 前，本机必须从 durable relation index 计算完整 affected local / canonical control 集合。每个 local control 只使用 `exact_local_* / expected_local_*` 字段；已绑定中央卡的项必须携带完整嵌套 `canonical_control`，不能把 canonical id 或 attestation refs 放在顶层，也不能省略嵌套控制后让中央以空计划成功。中央删除 attestation 后按剩余 attestations 重新执行 evidence policy；各 endpoint 执行 purge directive 后也按剩余本机 evidence threshold 分别重算 `clean / needs_refresh`，不能无条件把所有受影响卡置为 `needs_refresh`。其它设备仍有独立 attestation 且门槛仍满足时保持 clean；不足时受影响 exact revision control 进入 `maintenance_state=needs_refresh`，其中 owner-confirmed revision 仍保留历史确认事实。retry 与崩溃恢复重放同一持久化计划、directive effect 和 terminal receipt，不二次撤销、不覆盖已回传的 endpoint acknowledgement。任一 delete purge 步骤失败时资源仍保持不可发现、不可读取并可重试，不能回滚成 active。中央按 canonical base 与当前卡片 lifecycle 校验晚到 Proposal，已 revoke / delete 的卡片不得被复活。离线设备通过 change feed 收到 command receipt、grant、head、lifecycle、tombstone 和本机 purge directive，清除本机 card / Ledger 后回传 endpoint acknowledgement；`DeletionStatus` 在其上线前如实显示 unreachable / pending。

显式操作通过 authenticated Owner Knowledge API / MCP 完成，不走通用事件 payload。每个写操作必须带 expected local / canonical revision 与 hash，使用 CAS；owner principal 由 transport 注入，不能相信请求 body 自报。`route_enabled=false` 拒绝新 teach / correct / confirm / share，但不能拒绝 review / unshare / revoke / delete / delete_evidence；`distill_enabled=false` 只关闭自动聊天观察。

publication grant 的读取矩阵固定如下，所有读取仍需当前 Directory ACL 通过：

| grant state | 默认发现 / search / Handbook | 显式 exact revision、summary、slice | 后续动作 |
|---|---|---|---|
| `active` | 允许，只解析该 grant 的 exact revision。 | 允许，必须显式携带 scope / grant，并校验该 revision publish record。 | share 可 CAS 更新到另一 confirmed revision。 |
| `needs_refresh` | 禁止，立即退出默认推荐和 search projection。 | 允许，但 caller 必须显式指定原 scope / grant / exact revision，并返回 stale 警告；不能借它解析 owner draft。 | owner 重新审阅后可 share 任一 confirmed revision 使其恢复 active，或 unshare。 |
| `withdrawn` | 禁止。 | 禁止；旧 publish record 只用于审计，绝不再充当授权。 | 再次分享创建新的 active grant / publish record，不复活旧授权。 |

owner 对已分享内容发出 correction 时，引用旧 revision 的 active grant 原子进入 `needs_refresh` 并退出默认推荐。新正文只有再次 confirm + 针对各 grant share 后才成为相应 scope 的团队默认版本；unshare 后 summary / slice / exact revision 都必须立即 fail-closed。

卡片内容继承来源的敏感边界：若正文仍能识别某个受限访问项目、客户或 artifact，publication grant 不得超过相关 evidence ACL。只有 owner 将内容安全泛化、去除受限细节并确认新 revision 后，才允许扩大分享范围。

---

## 7. 事件订阅（已实现）

本 Route 不要求新增事件名。以下全部引用 07 已登记事件；实现状态、生产 surface、payload 和节流以 07 为准。

| 事件 | Route 内部 action | Route 行为 |
|---|---|---|
| `workspace_enabled` | `adopt_owner_knowledge_history` | 仅当当时 `distill_enabled=true` 时快速建立 adoption；固定接管边界并枚举最近 30 天。它不是唯一入口，错过时由 policy-aware `service_reconcile` 补建。 |
| `agent_session_started` | `open_observation_window` | 建立或恢复 window runtime，只记录安全引用。 |
| `workspace_opened` | `bind_window_workspace_context` | 绑定 workspace 语境和已有来源，不生成用户卡片。 |
| `agent_user_input_observed` | `mark_owner_expression_delta` | 更新 owner 输入 cursor hint；事件本身不携带正文。 |
| `agent_response_observed` | `mark_agent_context_delta` | 只登记上下文边界；Agent 响应不能直接成为 owner evidence。 |
| `agent_turn_completed` | `enqueue_window_delta` | 合并未消费增量为后台候选，不在每轮同步调用 LLM。 |
| `agent_conversation_compacting` | `flush_window_delta` | 在压缩前把未消费增量加入后台队列。 |
| `agent_conversation_compacted` | `resume_compacted_window` | 登记压缩后的安全边界并继续使用同一 consumer cursor，不把 compact summary 当作 owner 原话。 |
| `agent_session_ended` | `flush_window_delta` | 会话结束时把剩余增量加入后台队列。 |
| `agent_window_long_silence_observed` | `reconcile_user_knowledge_queue` | 对账来源、logical cluster 和 evidence availability，将 pending window 保持为适合后台处理的 durable task；事件 Route 不 claim projection、不调用 User LLM。 |
| `service_reconcile` | `reconcile_user_knowledge_policy_and_tasks` | 先按 LocalPolicies revision 创建 / suspend / reopen adoption epoch，再恢复允许的 backfill、catch-up、incremental、Proposal 和 Owner Command 同步任务；只发现、排队和维护，不直接消费 Conversation LLM。 |
| `explicit_refresh` | `prioritize_pending_user_knowledge` | 用户明确要求更新 Handbook 时，提高已有候选和来源对账优先级，并允许事件 Route 直接有界处理；仍不绕过权限、证据门槛或执行 deadline。 |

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

### 7.2 已实现的生产与解析边界

| 事件 / 来源 | 已实现行为 |
|---|---|
| `workspace_enabled`、`workspace_opened`、`explicit_refresh`、`service_reconcile` | 已由 Sidecar / setup 入口生产；User Route 建立或恢复 adoption、登记 marker。自动 reconcile / long-silence 只建立与维护 durable 队列，Conversation LLM 由公共 durable dispatcher 消费；只有 explicit refresh 可在事件 Route 内直接有界处理。 |
| Agent lifecycle / turn / compact 事件 | 通用 Hook Adapter 已归一为事件目录中的安全 payload；User Route 只登记 opaque window / session marker。某 Agent 缺少某个 Hook surface 时，由已绑定 transcript Resolver 与 reconcile 补齐来源，不伪造事件。 |
| `agent_response_observed` | 已接入为 context marker；assistant final 可进入公共安全投影，但永远不能成为 owner claim evidence。 |
| `agent_window_long_silence_observed` | 通用窗口活动追踪器、claim / fence 和 Sidecar 生产器均已实现；本 Route 只订阅，不自建 timer。 |
| Conversation Inbox | Hook 事件节流前捕获真实 `user_authored` 输入、assistant final / compact summary，使用单调 cursor、14 天 retention、可信 attribution 和重复抑制；产品内部推荐词、系统注入、connector / agent 生成输入即使被 Hook 标成 user role，也在写入前按 `input_origin` 拒绝。Design / User 共享一次捕获并维护独立 consumer cursor。 |
| Codex / Claude Code / Cursor / Hook Inbox Resolver | 已位于公共 `conversation_sources.py`，实现确定性 workspace binding、安全投影、coverage、分页 history discovery 与 bound-source refresh；User 不依赖 `design_thinking` 私有 reader。 |

正式订阅直接复用公共层已经收口的 window / session hash、本机 opaque source ref 和 Resolver coverage；本 Route 不重新生成身份，也不持久化原始外部会话 ID。Resolver 缺失或只覆盖部分历史时明确写 coverage 且不推进未成功 cursor。

---

## 8. Source、Material 与增量

### 8.1 SourceRef

| SourceRef | 内容 | 正文边界 |
|---|---|---|
| `agent_history_snapshot_ref` | agent、稳定 opaque transcript ref、workspace binding evidence、`[adoption boundary - 30 天, adoption boundary]` 内窗口投影和 cursor range | `distill_enabled=true` 且 workspace 关联确定时读取；不以文件 mtime 猜测缺失时间戳。 |
| `agent_window_delta_ref` | window hash、opaque transcript ref、未消费 cursor range | 只读取当前 owner 的授权增量。 |
| `explicit_owner_assertion_ref` | owner 明确解释、修正或确认某张卡的安全引用 | 可读取该次显式提交内容；优先级高于自动观察。 |
| `owner_authored_knowledge_ref` | owner 已登记的术语表、方法文档、复盘、协作说明 | 按 workspace / artifact 权限读取必要片段。 |
| `work_artifact_evidence_ref` | 代码、测试、设计、评审或交付 artifact 的摘要引用 | 只支持方法 / 判断 claim，不能用于人员评价。 |
| `method_component_artifact_ref` | Playbook 步骤实际引用的 lart/cart base、User exact view、组件 kind、hash 和 Resolver 状态 | `artifact_index_enabled=true` 时按 owner-private aview/cview 与 active grant 读取识别角色与接口所需的最小片段；长期不复制正文。 |
| `existing_artifact_identity_ref` | 共享 Local Artifact Registry 或中央 Manifest 中的 lart/cart base 与 aview/cview 候选 | base 只用于跨 Route 身份复用和去重；读取必须另选授权 view，不能凭摘要或 Route 1 project ACL 扩权。 |
| `existing_user_card_revision_ref` | 当前 owner 已有卡片的 compact revision / durable content ref | 用于 continuity、relation 和 conflict 判断。 |

#### 8.1.1 复用公共 Conversation Governance Runtime

以下公共能力已按最终契约实现；表格只描述当前运行边界：

| 公共能力 | 当前实现边界 |
|---|---|
| `EventDefinitionRegistry` / `ContextEventDispatcher` / `RouteRegistry` | 只新增 Route 注册和订阅，不修改 Dispatcher 算法。 |
| 通用 Hook Adapter 与 Sidecar 事件入口 | 继续负责多 Agent Hook 归一、事件节流和安全 payload；不安装用户蒸馏专用 Hook。 |
| `ConversationInbox` | 一次捕获供多 Route 消费；user role 只有 `input_origin=user_authored` 才能落盘，产品内部推荐词、系统注入、connector / agent 生成内容在入口拒绝；保留 assistant final 和原生 compact summary，排除 reasoning、tool、patch 和过程播报。 |
| Codex / Claude Code / Cursor / HookInbox Resolver | 复用 workspace 绑定、原生 turn 投影、安全读取和 coverage；时间窗口由 consumer policy 注入，本 Route 为 30 天，Design 为 30 天。 |
| 跨 surface 会话归一 | Native history 与 Hook Inbox 若可由可靠 transcript / session / window 事实证明属于同一真实会话，只形成一个逻辑 cluster；无法证明时 fail-closed，不凭内容相似强并。projection 同时携带 canonical `cluster_id` 与 `cluster_alias_refs`；晚关联进入 durable `logical_cluster_repairs`，由 User Store 原子重映射 Evidence 并重算门槛。 |
| adoption / source inventory / backfill / catch-up / incremental | 复用固定 boundary、bootstrap cursor、live high watermark、失败不推进和接管期间不丢增量。 |

| 最终公共契约（已实现） | 已落地边界 |
|---|---|
| Source identity / locator vault / attribution-aware Inbox | 拆分 source / generation / projection / consumer identity；locator 只进 vault；新记录带可信 actor / endpoint / speaker / attribution。 |
| Conversation control plane | Route-isolated staged cursor、processing unit、batch、公平预算、可回收 lease、retry、WAL / Effect receipt；当前增量高于 catch-up，高于 backfill。 |
| Generated Route Asset Repository | local / canonical 双时间线、不可变完整 revision、named heads、revision 授权、WAL commit、change feed 和分页恢复；正文策略由 Route 注入。 |
| Generated Proposal Engine | 安全 envelope、durable outbox、proposal idempotency、canonical base CAS、terminal receipt / sync、冲突分支和 worker lease；User 策略注入 owner / sense / confirmation 规则。 |
| AuthenticatedPrincipal + Governed Scope Directory | Proposal、catalog、Owner Command、delete、share 与 Artifact grant 使用同一 principal；scope / membership / ACL version 由工程事实源解析。 |

最终代码已经抽到 Route 无关模块并由装配根强制注入：

~~~text
plugin/conversation_models.py
plugin/conversation_sources.py
plugin/conversation_runtime.py
plugin/generated_assets/
plugin/artifact_registry/
central/generated_assets.py
central/artifact_registry.py
contracts/governance.py
~~~

`design_thinking` 和 `user_distillation` 只依赖公共层；代码中不存在复制的 scheduler / reader，也不存在 `user_distillation -> design_thinking` 的反向依赖。

公共运行时遵循以下契约：

~~~text
source_ref_id / source_generation / projection_ref_id / consumer_binding_id 分离；lookback 和 projection version 不进入事实身份。
绝对 transcript locator 只进入 Source Catalog vault，不进入 Route runtime、Proposal、audit 或 LLM。
Conversation Inbox 写 actor_user_id / endpoint hash / speaker role / attribution status / input_origin；缺少可信 attribution 的记录不能进入自动 owner claim，非 `user_authored` 的 user-role 输入不能进入 Inbox，更不能形成 Route 2 / Route 3 source、task 或 evidence。
source inventory 与 projection digest 可以共享；processing unit、staged cursor、negative cache 和 outcome digest 必须按 Route 隔离。
running task 使用可回收 lease；Effect receipt 与 stage cursor 在 WAL / transaction 内提交，重放不新增 revision。
公共 scheduler 支持 projection batch；User triage 批量处理，Design 可保留自己的 batch policy。
~~~

User consumer partition 使用 `owner + workspace adoption`，不能只建立一个全局 owner boundary：后来启用的新 workspace 仍需独立接管自己的最近 30 天历史。跨 workspace 的 owner evidence 去重发生在 durable Evidence Ledger，不通过共享 adoption cursor 完成。

RouteRegistry 只装配公共 consumer 与完整 User Route；`service_reconcile` 从授权事实源建立和续接 adoption。公共 Runtime、Generated Repository、Artifact Registry、权限与中央治理必须同时可用，不能由 Route 私自维护第二套 scheduler、reader 或 writer。

User consumer 只接受 `projection_version=user-work-anchor.v3`：内容必须是经过可信 attribution 的 owner 用户消息锚点，不接受其它 projection version，也不在 Evidence 中保留版本 fallback。

设计演进对某个分片判定“不是设计活动”，不能证明其中没有个人术语或方法；不同 Route 只能共享来源和安全投影，不能共享语义 negative result。

Route 不扫描任意聊天目录，不枚举其他 owner 的历史，不按主题相似度扩大到用户全部对话。首次历史发现必须由 Agent 专用 Resolver 用 workspace root、记录 cwd、repo fingerprint 或 Agent project binding 等确定性证据绑定。

同样，Route 不扫描任意文件目录寻找“看起来像方法”的 md。只有已在材料中被实际引用、由 owner 通过 Artifact Registry 操作明确登记、由 Agent Resolver 提供稳定 artifact ref，或已在 Local Artifact Registry 中存在的文件，才能成为方法组件候选。旧 `discover-personal`、`ctx artifact` 和 generic file Manifest writer 已删除；个人根目录配置只授权 Resolver 回读，不会产生扫描任务。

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
  - lart/cart base / route claims / isolated aview/cview / hash / locator availability
  - 工程生成，LLM 不负责身份归一

ExistingUserCardBundle
  - verified owner + card type + governed scope / domain 内 top K compact canonical cards
  - canonical resource_id / latest_owner head ref / content hash
  - confirmation_state / maintenance_state / ACL-filtered latest_shared grant refs
  - known local -> canonical binding / terminal receipt / pending branch digest
  - candidate relation refs

UserKnowledgeEvidenceBundle
  - claim-specific evidence summaries
  - distinct evidence cluster count
  - time / task / workspace diversity
  - contradiction / correction refs
  - coverage
~~~

### 8.3 游标、hash 与幂等

每个 consumer binding 独立维护，主键不能只是 source：

~~~text
CursorKey = route_scope + owner_user_id + adoption_id + source_ref_id + source_generation
last_observed_cursor
last_queued_cursor
last_triaged_cursor
last_evidence_committed_cursor
deep_candidate_queue_ref
last_successful_material_hash
source_inventory_revision
coverage / source_unavailable_reason
updated_at
~~~

规则：

~~~text
重复事件只合并 marker，不重复排队同一 cursor range。
相同 source range + material hash + detector version 幂等 no-op。
同一 source 绑定多个 workspace / adoption epoch 时各自拥有 cursor，先消费的 binding 不能推进其它 binding；Evidence Ledger 再按 owner + source generation + native turn / range identity 跨 binding 只计一次。Native / Hook 两种 source 表示若属于同一逻辑会话 cluster，也只增加一次独立 cluster count。
source projection hash 可以跨 Route 共享；processed hash 和 negative cache 必须包含 route_scope / detector version。
没有可复用用户知识时写按 card type 区分的 negative cache。
正式 revision、candidate 或 negative cache 与 cursor advance 原子提交。
triage / evidence 已 durable 提交后推进对应 stage cursor；deep extraction 延迟时消费 deep candidate，不重新 triage 原聊天。
Source Resolver、LLM 或 Effect 失败时不推进游标。
多个高频事件合并为一个 pending window task。
owner correction 即使只出现一次，也不能被旧 cursor 的回补结果覆盖。
组件内容 hash 变化只更新 artifact revision；不能生成新的 artifact identity。
Playbook revision 必须固定当时的 component slot、target artifact 和 expected hash；组件后来变化不能静默改写旧 revision。
~~~

### 8.4 首次接管与跨 Agent 历史回补

~~~text
eligibility_at = max(distill policy epoch start, workspace enable generation time, runtime bootstrap time)
  -> adoption_boundary_at = eligibility_at（workspace_enabled 仅作快速调度机会）
  -> adoption_id = owner + workspace + policy_revision + workspace_generation + runtime_bootstrap_epoch
  -> history_window_start_at = adoption_boundary_at - 14 days
  -> 每个已支持 Agent Resolver 枚举当前 owner、与 workspace 确定关联的 transcript ref
  -> 按消息 / turn 真实时间戳排除 30 天窗口之前的记录；时间戳缺失不进入自动回补
  -> 复用 Agent 原生 summary + owner input + assistant final 形成窗口安全投影
  -> 登记 owner-authored knowledge / artifact source inventory
  -> 将实际引用的方法组件登记到共享 Local Artifact Registry，不要求 Route 1 已收录
  -> 固定每个来源的 bootstrap_end cursor / revision
  -> 按来源、时间和大小分片建立 backfill task
  -> 接入后的 Hook 继续推进 live_high_watermark
  -> backfill 完成后处理 catch-up range
  -> 追平后进入普通 incremental
~~~

历史发现不是一次无界扫描。每次 discovery 最多读取并解析 200 个 transcript 候选，游标由公共 Registry 按 Codex、Claude Code、Cursor 等 Resolver 的注册顺序持久推进；候选页未读完时，一小时后继续下一页，全部穷尽后才进入 24 小时低频发现周期。首次显式 reconcile 完成第一候选页后即可关闭 bootstrap 状态，后续普通 reconcile 只刷新已经绑定的 transcript 和 Hook Inbox，不会因任务重试反复重读全历史。候选文件的轻量枚举可以覆盖事实源目录，但 workspace binding、消息投影、Artifact observation 和正文解析只在当前有界页内执行。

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

30 天只限制首次自动回补的历史聊天窗口；14 天只限制本机 Conversation Inbox 正文 retention，两者都不限制卡片寿命。已经形成的正式卡片、candidate、evidence digest 和 revision 不因原始聊天超出回补或 retention 窗口而删除；更早历史只能通过 owner 显式 `teach`、显式导入或后续已授权专项操作进入，不能由后台静默扩窗。

Resolver 不可用、历史删除或只能读取部分区间时保存 `source_unavailable`、`workspace_binding_uncertain` 和 coverage，不要求用户逐窗口补录，也不声称已经完整理解这个人。

### 8.5 LLM 成本漏斗与可开关预算

“后台慢慢跑”只解决交互阻塞，不解决总成本。`task_batch_size`、消息分片和重试退避只能限制单轮吞吐；如果每个非空分片都调用一次 LLM，几千个唯一分片最终仍会形成几千次调用。因此本 Route 禁止直接复制设计演进当前的“一分片一治理 LLM”策略。

首次接管和稳态增量必须经过以下漏斗：

~~~text
最近 30 天历史窗口 / 当前 Conversation Inbox
  -> 公共安全投影：原生 summary + owner input + assistant final（0 LLM）
  -> 工程预检：ACL、owner attribution、空材料、时间边界、cursor、精确 hash、近似重复（0 LLM）
  -> owner turn 原子 anchor：一个 owner turn 保留一个未来问题边界，只绑定它之前最多两条有界 context-only 消息（0 LLM）
  -> 多窗口批量 Admission / Triage：单请求最多 8 个原子 anchor、工程估算 input 不超过 18K tokens；每轮最多两个互不重叠的 pack 并发调用，主线程按 reservation / operation key 串行提交。批量调用绝不把多个 anchor 语义合并
  -> rejected 写 negative cache；unbound 只留有 TTL 的本机最小候选
  -> admitted 才进入本机 evidence candidate ledger，累计独立窗口、任务和 workspace 证据
  -> 只有显式 owner 定义 / 修正、跨独立窗口重复、已有卡冲突或达到 card evidence 门槛时，进入深度抽取 LLM
  -> 生成 candidate / revision / negative cache，并原子推进该 Route cursor
~~~

成本漏斗始终生效；累计 calls / token 额度能力完整保留，但统一由 `llm_budget.enabled` 控制，默认 `false / unlimited`。不限额只是不因累计量拒绝请求，调用前 reservation、inflight、settlement、operation replay、receipt 和审计仍完整执行。单请求 timeout、后台/显式事件时限、每批窗口数、单请求最多 8 个 anchor / 18K input tokens、每轮最多两个并发 pack、cards 数量和字段长度等稳定性边界不受该开关影响。并发只覆盖 provider 请求；LLM effect、预算 settlement、Evidence 与卡片写入仍在主线程按现有事务和 CAS 串行提交。

两个 pack 只代表本轮有界吞吐，不代表整个 projection 必须在本轮结束。仍有未覆盖 anchor 时，已完成 pack 先保存为可重放 effect，processing unit 回到 `status=pending`，User journal 保存 `continuation_reason=admission_shards_remaining`，并在下一次维护机会立即续接；公共 queue 不写 `last_error`，它不属于 quota、provider 或 deadline failure，不累计失败退避，也不重复调用已经完成的 pack。

`ctx config llm-budget unlimited` 可实时关闭额度拒绝；`ctx config llm-budget limit [额度参数]` 按已保存值启用并可同时修改次数/token。运行中的 Sidecar 和 Broker 在调用前读取配置，不要求手工重启。启用后，“所有本机 Route 共享的外层预算”和“User Route 自己的语义预算”同时约束；通过任意一层都不能绕过另一层。

共享外层 `LocalLLMBudgetLedger` 在启用限额后的默认值为：

| 外层配置 | 默认 | 含义 |
|---|---:|---|
| endpoint 全 Route 调用总量 / UTC day | 128 | 同一 endpoint 上 Route 1、Design、User 及其它本机 Route 共用。 |
| workspace 全 Route 调用总量 / UTC day | 48 | 同一 workspace 的所有 Route 共用。 |
| endpoint 为 `explicit_refresh` 保留 | 16 | 后台最多先用 112 次；保留量只识别事件 action，不是 User 的 owner teach / correct 额度。 |
| workspace 为 `explicit_refresh` 保留 | 8 | 后台最多先用 40 次；不增加 48 的总上限。 |
| 单次后台 / 显式事件 LLM wall-clock deadline | 300 / 900 秒 | deadline 覆盖同一事件内所有 workspace / Route；User 单次 provider 默认超时 120 秒并取 deadline 剩余时间的较小值，耗尽后剩余任务 deferred。 |

外层账本始终按 UTC day、endpoint、workspace、route、event 和稳定 operation id 原子记账。启用限额后，User 的 triage、deep extraction 和需要 LLM 的 owner draft 都要先通过该外层；User 自己的 32/day 或 cycle 尚有余额，不代表可以突破 128 / 48。事件 wall-clock deadline 无论是否限额都不能突破。

User 自动蒸馏层使用以下有界配置：

~~~text
max_windows_per_triage_batch
max_triage_calls_per_cycle
max_deep_calls_per_cycle
max_llm_input_tokens_per_cycle
max_llm_output_tokens_per_cycle
max_background_llm_calls_per_owner_per_day
max_background_llm_input_tokens_per_owner_per_day
max_background_llm_output_tokens_per_owner_per_day
max_cards_per_deep_response
max_card_body_chars
explicit_owner_draft_calls_per_day
~~~

当前实现保留下列限额值；它们只在统一开关启用时参与累计额度拒绝，并允许通过 CLI / 部署配置覆盖：

| 配置 | 默认 |
|---|---:|
| `max_windows_per_triage_batch` | 3 |
| `max_triage_calls_per_cycle` | 2 |
| `max_deep_calls_per_cycle` | 2 |
| `max_llm_input_tokens_per_cycle` | 48,000 |
| `max_llm_output_tokens_per_cycle` | 12,000 |
| `max_background_llm_calls_per_owner_per_day` | 32 |
| `max_background_llm_input_tokens_per_owner_per_day` | 320,000 |
| `max_background_llm_output_tokens_per_owner_per_day` | 80,000 |
| `max_cards_per_deep_response` | 6 |
| `max_card_body_chars` | 12,000 |
| `explicit_owner_draft_calls_per_day` | 8（独立账本） |

`max_windows_per_triage_batch=3` 是当前 `cycle_batch_size` 的真实默认值，始终生效。一个 cycle 是后台 worker 对某个 owner consumer partition 的一次有界 claim / process / commit；同一 cycle id 重试复用原 reservation。启用限额时，User 本机自动预算固定使用持久化 UTC day key，不能因本机时区或进程重启重复发放额度。cards 数量、字段长度和单请求输出上限始终生效；模型返回超限时整次输出不进入正式资源，只允许一次受控 schema repair，仍超限则 retry / reject，不能静默截断正文。

预算必须在调用前原子 reservation，不能调用后再记账：

~~~text
reserve_llm_budget(llm_operation_id, owner_day, max_calls=1, max_input, max_output)
  -> 与并发 worker 共享同一 WAL transaction；启用限额且额度不足时不发请求
  -> 调用完成后 settle actual usage 并退还未使用 reservation
  -> 请求尚未发出即崩溃：lease expiry 可全额释放
  -> 已发出但结果未知：按预留上限计费，除非 provider request receipt 能证明未执行
  -> 同 llm_operation_id 重放只能读取原 reservation / settlement
~~~

启用限额时，插件侧自动 `per_owner_per_day=32` 是同一 Sidecar / device 内跨 Agent 共享的设备级上限，并且仍包含在共享外层的 endpoint / workspace 额度中；它不宣称跨设备全局。自然语言 teach / correct 的 `explicit_owner_draft_calls_per_day=8` 使用独立的 User owner-draft ledger（默认 input 320,000、output 32,000 token / UTC day），不会被自动历史蒸馏消耗；这 8 次也不是共享外层为 `explicit_refresh` 保留的 endpoint 16 / workspace 8。关闭限额后两类 ledger 仍独立登记，但都不因累计量拒绝。

中央 Steward 另有按 verified owner 聚合、跨 endpoint 共享的服务端预算，不能让多台设备分别领取完整额度：

| 中央配置 | 默认 |
|---|---:|
| `max_proposals_per_owner_batch` | 16 |
| `max_central_llm_calls_per_owner_per_day` | 32 |
| `max_central_llm_input_tokens_per_owner_per_day` | 320,000 |
| `max_central_llm_output_tokens_per_owner_per_day` | 80,000 |

中央 owner-day ledger 固定为 UTC day，使用调用前 reservation / settle，主键包含 verified owner + central operation id，所有 endpoint 共用。启用限额时，超额 Proposal 保持 durable `ProposalStatus.phase=retryable`，并用 `last_error=quota_deferred:*` 与普通 provider / schema / state retryable 区分；关闭限额后中央 maintenance 立即释放这类 Proposal 的 retry time，而不是等待原一小时退避。任务不丢弃、不阻塞已提交 canonical 卡读取。confirm / share / unshare / revoke / delete 等确定性 Owner Command 不调用中央 LLM，也不登记 LLM 调用。系统不再定义额度专用 phase。

confirm、share、unshare、revoke、delete 和 exact structured edit 的确定性部分不调用 LLM，也不受 LLM 日额度阻塞。自然语言 teach / correct 需要生成 draft 时始终建立 explicit reservation；启用限额且额度耗尽时保存安全显式输入为 owner-pending draft request，允许 owner 直接结构化编辑，不能丢失或冒充已完成。

只有解析完成后的 `llm_budget.enabled=false` 表示 unlimited；默认配置会明确补成 false。额度字段为 `0` 不表示 unlimited，格式错误则启动 / 配置失败，不能静默改语义。启用限额并达到预算后：

~~~text
本机 processing unit 进入 typed retryable：额度拒绝写 `failure_class=quota / failure_code=llm_quota_exceeded`，执行窗口耗尽写 `failure_class=deadline / failure_code=llm_deadline_exceeded`；两者不能混写。
不推进尚未完成当前 durable stage 的 cursor；已经提交的 triage / evidence stage 不回退。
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
  -> 工程预检完成 owner attribution、30 天边界、ACL、hash / 近似重复和 budget gate
  -> AdmissionMaterialBuilder 构建 WorkKnowledgeAdmissionMaterial 和授权 work scope candidates
  -> 批量 Admission / Triage 输出 admitted / unbound / rejected、work scope、future question、card type 和 candidate anchor
  -> SourceCollector 只为 admitted 或显式 owner 操作的候选解析 expression、artifact、component 和已有 card revision
  -> MaterialBuilder 构建 OwnerExpressionMaterial / MethodDemonstrationMaterial / MethodComponentMaterial / EvidenceBundle
  -> Detector 输出 lexicon / lens / playbook / protocol / component contract / relation / safety signal
  -> RouteRule 生成 candidate、本机 local revision、canonical-base Proposal、pending、negative cache 或 no-op
  -> Ability 只生成 ContextEffect
  -> EffectApplier 原子写 runtime / cache / durable resource / queue / audit
  -> 中央异步按同一 owner 的 top K canonical candidates 执行 new / evolve / duplicate / new_sense / conflict / supersede
  -> 客户端通过 receipt / sync 应用 local → canonical binding、terminal state 和 accepted base
~~~

事件快路径只登记安全 marker、cursor、source inventory 和 pending task。正文读取、批量 triage、语义抽取和卡片治理进入通用后台 worker；Route 不创建自己的计时器或轮询器。User 实现公共可选 `drain_due_work()`，由 Route-neutral durable dispatcher 在 Window / policy / lease fence 和 workspace 公平游标下恢复已准入到期任务；该调用不伪造 ContextEvent、不重跑历史 discovery、不写 event marker。通用非 LLM Route 默认单次时间片为 30 秒；User 与 Design 分别显式声明 150 秒，并要求启动前保有完整 150 秒 Route runway，覆盖最长 120 秒 provider 请求和后续 effect / budget / 数据库提交。剩余时间不足时不调用 provider，由持久 Route 公平游标留到下一轮。它们仍受后台总 300 秒 deadline、workspace / Route 持久公平游标和有界 batch 约束。provider / deadline 失败使用 15m、30m、1h、2h、4h、6h 封顶的持久化退避，不在短间隔内重复打 LLM。

---

## 10. Detector、Rule、Ability 与 Effect

### 10.1 Detector

| Detector | 输入 | Signal | AI / 工程分工 |
|---|---|---|---|
| `UserWorkKnowledgeAdmissionDetector` | 多个 WorkKnowledgeAdmissionMaterial | `admitted_work_candidate` / `unbound_work_candidate` / `rejected` | LLM 判断 work domain、owner specificity、future use、reuse horizon、actionability 和 transfer；工程校验 scope candidate、权限、枚举和 rejection reason。 |
| `UserKnowledgeBatchTriageDetector` | admitted admission results + compact existing card anchors | `candidate_anchor_found` / `needs_more_evidence` / `no_user_knowledge_signal` | 识别可能 card type 和 candidate anchor；不能生成正式卡、owner 定义或人格结论。当前与 Admission 共用一次 batch LLM 输出，不允许串行重复调用。 |
| `UserLexiconCandidateDetector` | OwnerExpressionMaterial | `lexicon_candidate_found` / `ambiguous_term_usage` | LLM 识别个人义项、例子和边界；工程固定 owner、surface form、source range。 |
| `UserJudgmentLensDetector` | expression + decisions / examples | `judgment_lens_candidate_found` | LLM 提取领域判断逻辑；禁止扩写人格和泛价值观。 |
| `UserMethodPlaybookDetector` | expression + demonstration + artifact evidence | `method_candidate_found` | LLM 提取步骤、分支、质量门和失败模式；工程验证 evidence refs。 |
| `UserMethodComponentDetector` | playbook step + MethodComponentMaterial | `method_component_found` / `unresolved_component_slot` | LLM 只判断组件角色和接口契约；工程解析 artifact identity、ACL、hash、content strategy 和可用性。 |
| `UserCollaborationProtocolDetector` | 多次协作 evidence | `protocol_candidate_found` | LLM 生成可执行约定；团队分享必须 owner 确认。 |
| `UserKnowledgeContinuityDetector` | candidate + owner / type 内本机卡与已同步 canonical anchors | `new` / `evolve` / `duplicate` / `conflict` / `new_sense` | 插件侧结果只用于形成 Proposal 和本机 local 关系，不能宣布全局 canonical；LLM 只能引用候选集内 opaque `card_ref_id`，工程管理两条身份 / revision 时间线。 |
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
| `llm_failure_to_typed_retryable` | 已启用额度达到上限，或共享执行 deadline 已耗尽 | quota 写 `failure_class=quota / llm_quota_exceeded`，deadline 写 `failure_class=deadline / llm_deadline_exceeded`；不调用额外 LLM、不推进尚未完成的当前 stage，已 durable 提交的 triage / evidence stage 不回退。默认 unlimited 不产生 quota，但 deadline 仍始终生效。 |
| `explicit_owner_claim_to_candidate` | owner 明确解释 / 修正一项已通过工作知识准入的内容 | 建立高优先级本机 candidate，保留 claim_basis；显式不代表可绕过生活 / 私人 / scope 安全边界。 |
| `single_observation_to_inferred_candidate` | 已准入但只有一次观察且无明确解释 | 本机 inferred candidate，不形成可分享卡。 |
| `sufficient_claim_to_card_proposal` | 达到该 card type 门槛、风险低 | 先追加本机正式完整 local revision；upload 允许时把该固定 revision 与最近 canonical base 组成 User Knowledge Change Proposal，不把本机判断直接发布为 canonical。 |
| `owner_confirmation_command` | authenticated owner 确认 exact local / canonical revision + hash | local_only 时 CAS 推进本机 confirmed ref；canonical 时走确定性 Owner Knowledge Command，原子更新 confirmation state 与 latest_owner_confirmed，不调用治理 LLM。 |
| `resolved_component_to_local_dependency` | 组件已由 Local Artifact Registry 精确解析 | 复用 ArtifactHandle，写 component ref 和方法依赖边。 |
| `unresolved_component_to_slot` | 只知道组件角色或名称，无法安全解析 artifact | 保留接口契约和 unresolved slot，不扫描整台设备、不伪造资源。 |
| `formal_playbook_component_to_manifest` | 正式 Playbook 引用组件、metadata 安全且 upload policy 允许 | 已有中央资源则只写关系；否则提交 metadata-only Method Component Manifest，绝不携带组件正文。 |
| `restricted_component_to_redacted_relation` | 组件敏感、越界、不可读或 ACL 小于 Playbook ACL | 不提交标题 / 路径 / 摘要；只保留受限角色、接口和 unavailable reason。 |
| `correction_to_revision_proposal` | owner 修正 term / lens / method / protocol | 本机生成高优先级 correction revision 和 Proposal，旧义项进入历史；中央不能被更旧自动观察覆盖。 |
| `conflict_to_pending` | 可信 evidence 冲突 | 保留最近 confirmed revision，写 `maintenance_state=conflict`。 |
| `canonical_receipt_to_identity_binding` | 中央 receipt 返回合法 engine action + User route decision | 原子写 local → canonical binding 和 accepted base；新关系使用 canonical binding，历史 local revision 不改写。 |
| `canonical_conflict_to_review` | 中央返回 identity / revision conflict | 保留本机分支与最近 canonical revision，进入 review，不静默覆盖。 |
| `no_reusable_knowledge_to_negative_cache` | 分片没有目标知识 | 按 source range + card type 写 negative cache。 |
| `profile_risk_to_reject` | 人格、心理、敏感属性、能力 / 效率评价 | 不建卡，写安全审计。 |
| `confirmed_card_to_share_hint` | owner-confirmed 且风险低 | 只写卡片级分享 hint，不自动扩大 ACL。 |
| `owner_share_command` | authenticated owner 指定 exact confirmed revision、scope、ACL version | CAS 创建 / 更新 grant 与 `latest_shared[grant_id]`，原子发布该 scope search / Handbook 投影。 |
| `owner_unshare_command` | authenticated owner 指定 active grant | CAS 撤销该 grant 和对应投影；不影响其它 grant 或 owner-private revision。 |
| `owner_revoke_or_delete_command` | authenticated owner + lifecycle epoch CAS | 先 fail-closed 失效 heads / grants / search / relations，再按 receipt 跟踪 revoke / purge；stale Proposal 不得复活。 |

### 10.3 Ability / Effect

| Ability | 主要 Effect |
|---|---|
| `UpdateUserObservationWindowAbility` | `UpsertObservationWindowRuntime`。 |
| `RegisterUserDistillationAdoptionAbility` | `UpsertAdoptionBoundary` / `UpsertSourceInventory` / `UpdateCoverage`。 |
| `EnqueueUserDistillationTaskAbility` | `UpsertPendingRouteTask`。 |
| `WriteUserDistillationBudgetAbility` | `ReserveGovernanceBudgetCAS` / `SettleGovernanceBudgetUsage` / `MarkBudgetDeferred` / `UpdateBudgetCoverage`；LLM 请求前预占，不能事后超扣。 |
| `WriteUserWorkAdmissionAbility` | `AppendAdmissionCheckpoint` / `UpsertExpiringUnboundCandidate` / `WriteAdmissionNegativeCache`。 |
| `WriteUserKnowledgeEvidenceAbility` | `AppendDurableEvidenceClaim` / `UpsertEvidenceIndex`；只写安全 summary、HMAC digest 和 coverage，不含 raw chat。 |
| `WriteUserKnowledgeCandidateAbility` | `UpsertLocalCandidate`。 |
| `CommitUserKnowledgeCardAbility` | `AppendLocalGeneratedRevision` / `SetLocalHead` / `UpsertLocalGeneratedAsset`；local ID 永久不变。 |
| `EnqueueUserKnowledgeProposalAbility` | `EnqueueGeneratedRouteProposal`；固定 local revision、canonical base、安全正文 / delta 和 evidence digest，不携带原始 evidence。 |
| `ApplyCanonicalCardReceiptAbility` | `ApplyCanonicalBinding` / `SetAcceptedCanonicalBase` / `ResolvePendingRelations`；只消费公共 Engine 终态 receipt。 |
| `ApplyOwnerKnowledgeCommandAbility` | `SetRevisionConfirmationCAS` / `UpsertOrWithdrawPublicationGrantCAS` / `AdvanceNamedHeadGeneration` / `AdvanceLifecycleEpoch` / `InvalidateSearchAndHandbook` / `AppendCommandReceiptAndChangeFeed` / `ScheduleDeletePurge`。 |
| `UpsertUserKnowledgeRelationAbility` | `UpsertTypedCardRelation`。 |
| `RegisterLocalMethodArtifactAbility` | `ResolveOrRegisterArtifact` / `AttachRouteClaimCAS`；locator 只进入公共 Registry vault。 |
| `UpsertMethodDependencyAbility` | `UpsertMethodComponentRef` / `UpsertMethodDependencyEdge` / `UpdateComponentIndex`。 |
| `EnqueueMethodComponentManifestAbility` | `EnqueueArtifactRegistryCommand(operation=publish_manifest)`；terminal receipt 应用 cart base + owner-private User cview binding 后再 `UpsertCentralMethodComponentRelationTask`，effect 不含组件正文。 |
| `RebuildUserHandbookIndexAbility` | `UpsertDerivedHandbookIndex`；只写 ACL-aware card refs。 |
| `WriteUserDistillationPendingAbility` | `AppendReviewHint` / `MarkRetryable`。 |
| `WriteUserDistillationNegativeCacheAbility` | `WriteNegativeCache`。 |
| `WriteCardShareHintAbility` | `AppendRouteHint`，不执行发布。 |
| `EnqueueUserCardBackupAbility` | local_only 模式切换为允许上传时，基于 durable revision 生成 Proposal；不能绕过 canonical 归并直接覆盖中央资源。 |
| `AdvanceUserDistillationCursorAbility` | `AdvanceProcessedCursor`；只在治理结果原子成功后提交。 |
| `WriteUserDistillationAuditAbility` | `AppendEventLog` / `AppendGovernanceLog`。 |

LLM 不能直接写资源、创建 canonical resource_id、增加 revision、推进 cursor、确认卡片、发布卡片、评价人员或创建团队 capability。插件侧 LLM 只能建议 candidate match；中央 canonical ID、revision 顺序、binding、grant 和 ACL 由工程层提交。

---

## 11. 本机状态

| 路径 | 内容 |
|---|---|
| `queue/conversation-inbox/{inbox_ref_id}.jsonl` | Hook 捕获的 user / assistant final / compact summary；多 Route 共用、仅本机、14 天 retention，禁止中央发布。 |
| `runtime/conversation-governance/source-catalog.vault` | 公共稳定 source_ref / generation、Agent、workspace binding、attribution 和受保护 locator；Route 只持 opaque ref。 |
| `runtime/conversation-governance/control.db` | `conversation_governance.v6`；WAL / transaction 管理 consumer adoption、window triage、Route stage、staged cursor、pending、lease、processing unit、Effect receipt、logical cluster alias / repair 和 commit。新 policy/adoption epoch 会原子取消旧任务；terminal、过期或取消时清空 projection / stage payload。 |
| `runtime/routes/user_distillation/state.db` | schema 13；Admission 记录只接受 `user_work_anchor_admission.v5`，并保存稳定 KnowledgeCandidate、闭合 missing gaps、User-specific marker、card-specific 结构完整性、90 天 expiring unbound candidate、confirmation / maintenance state、terminal receipt cursor / binding 投影、processing relation index 与有界 crash-replay 状态；不复制 Inbox 正文或 locator。 |
| `cache/conversation-governance/projection-index.json` | 可重建的 source hash、projection version、turn ranges、角色和大小索引；不保存投影正文。窗口安全投影只在处理期从原事实源 / Conversation Inbox 构建并供同一 worker batch 复用。 |
| `cache/user-distillation/admission-negative-cache.jsonl` | admission version、projection hash、rejection reason 和 scope digest；不保存生活 / 私人正文。 |
| `resources/user-distillation/evidence-ledger/{owner}/{claim_id}.json` | durable 的安全 claim summary、evidence mode、独立性、coverage、可回读状态和 HMAC source digest；不含 raw chat。原 Inbox 过期后仍可解释卡片依据。 |
| `cache/user-distillation/evidence-index.json` | 可由 durable Evidence Ledger 重建的 candidate / source / card 倒排，不是事实源。 |
| `cache/user-distillation/candidates/*.json` | inferred / insufficient / conflict candidates。 |
| `cache/user-distillation/negative-cache.jsonl` | 已检查但没有可复用知识或触发安全拒绝的 range。 |
| `cache/user-handbook-local/state.json` + `index.sqlite3` | `local_user_handbook_index.v3` 的 owner-only compact docs / sparse postings；只索引当前正式 local heads，每个 document 最多 64 个强关联词，document 必填 `governed_scope_refs`，不保存卡片正文。search 以 SQLite query-only 打开，指定 scope 时 exact 匹配，重建只发生在维护入口。 |
| `resources/generated/user_distillation/{local_resource_id}/canonical-link.json` | durable 的 local → canonical binding、binding action、accepted canonical revision / content hash 和 receipt cursor；不是 cache。 |
| `registry/artifacts.db`：`artifact_records / artifact_bindings / artifact_route_claims` | Route 无关的 `lart_*` base identity、locator vault binding、full source version 与 Route 关系；base 和 claim 本身不授予 discover / read。SQLite WAL 是唯一 Artifact 身份事实源。 |
| `registry/artifacts.db`：`artifact_route_views / artifact_canonical_views` | 按 `lart + route_scope + governed scope` 隔离的 `aview_*` 及其 `cview_*` terminal binding；User 必须拥有 owner-private view，不能继承 Route 1 project view 的 ACL。 |
| `registry/artifacts.db`：`artifact_scope_grants` | Artifact 级 owner read-through grant；固定 exact cart/cview、source endpoint aview、binding / version、view scope、grant scope、operation、ACL version 与 lifecycle，缺失或 stale 时 fail-closed。 |
| `registry/artifacts.db`：`artifact_commands / artifact_command_receipts / registry_meta` | 公共 Artifact Registry Command durable outbox、terminal receipt 和单调 sync cursor；User view Manifest 固定 record / view / full digest，不含正文。 |
| `cache/user-distillation/method-component-index.json` | 可重建的组件 kind、role、safe summary、content strategy、可用性和 artifact_id 索引，不保存组件正文。 |
| `cache/user-distillation/method-dependency-graph.json` | 可由正式 Playbook revision 重建的 method → component slot → artifact 关系图。 |
| `resources/generated/user_distillation/{local_resource_id}/revisions/{local_revision}-{content_hash}.md` | 每个本机不可变完整 local revision；canonical binding 不重命名或删除历史。 |
| `resources/generated/user_distillation/{local_resource_id}/heads.json` | 本机 `latest_local / latest_local_confirmed` exact refs；与中央 named heads 分离。 |
| `resources.local.json` | 本机卡片服务投影和可重建 Artifact base 投影；`lart_*` base 不可直接发现 / 读取，实际 Artifact 访问从 `artifacts.db` 物化 caller 有权的 `aview_*`。每条 ref 的 `identity_kind` 不是身份事实源。 |
| `queue/route-hints/user_distillation.jsonl` | owner 可审阅的卡片级分享候选。 |
| `queue/generated-proposals/user_distillation/{proposal_id}-{proposal_payload_hash}.json` | 固定 local revision 正文、canonical base、安全 Route payload、lease / retry；重试不读取后来 local head，不含 raw evidence。 |
| `queue/owner-commands/user_distillation/{command_id}-{command_payload_hash}.json` | authenticated Owner Knowledge Command durable outbox；固定 target revision/hash、head generation、lifecycle epoch、scope / ACL version。 |
| `runtime/routes/user_distillation/owner-command-status/{command_id}.json` | 非终态 `OwnerKnowledgeCommandStatus`；只记录 phase / retry / status cursor，不伪装成 receipt。 |
| `resources/user-distillation/command-receipts/{command_id}.json` | 本机已应用的 command terminal receipt / change-feed cursor；供离线重试和幂等恢复。 |
| `resources/user-distillation/deletion-status/{command_id}.json` | delete / delete_evidence 的 central、发起 endpoint 与其它 endpoint purge / acknowledgement 状态。 |
| `queue/review-hints/user_distillation.jsonl` | 冲突、隐私、证据不足和待确认卡片。 |
| `logs/user-distillation-events.jsonl` | 安全事件和治理审计。 |

本机索引分四层，职责不能混在 `resources.local.json` 一张表里：

~~~text
Identity Index
  -> “这是不是同一个文件 / Agent / workflow”
  -> lart/cart base、bindings、full source version、route claims、隔离的 aview/cview binding

Component Semantic Index
  -> “它在方法里能做什么”
  -> kind、role、safe summary、input / output / quality contract、可用性

Method Dependency Graph
  -> “哪张 Playbook 的哪一步依赖它，是否可替换”
  -> playbook local/canonical revision ref、step、slot、requiredness、expected full hash、substitution contract

Handbook Recall Index
  -> “当前 owner 的正式本机卡片里，哪些能回答这个问题”
  -> local exact revision/hash、compact facets、bounded postings、闭合 local selector
~~~

Route 1 是否发布只会改变 Identity Index 中是否已有 cart base 与 Route 1 project view，不会阻止 User 在本机建立 owner-private aview、组件语义索引和依赖图。即使复用同一 cart base，User 也必须发布 / 解析自己的 owner-private cview。组件全文继续由原文件或原 Agent / workflow 事实源提供，本机 compact index 不是正文副本。

除通用、14 天有界且禁止中央发布的 Conversation Inbox 外，本机 runtime / cache / Route queue / logs 禁止保存 raw prompt、raw response、reasoning、tool result、shell command 和完整聊天。Conversation Inbox 也只能保存受支持的 user、assistant final 和 compact summary，不保存 reasoning、tool、patch 或过程播报。正式卡片正文只保存治理后的工作知识，不保存生成过程或原始 evidence；方法组件正文继续留在原文件，不复制进 cache 或 publish queue。

LLM 结果和 deep-card payload 只为崩溃重放短暂存在：正式 admission / card effect 落盘后立即压缩为 `{}`，未闭合副本最多保留 14 天。删除 evidence、卡片或 owner draft 时，schema 13 的 durable relation index 会先取消命中的非终态 processing unit、压缩关联 LLM effect，再执行语义删除；安全 checkpoint 同时清理 SQLite 主库与 WAL 中的旧正文。后台维护会主动完成同样的 TTL 清理，不依赖下一次聊天事件。

---

## 12. 插件侧 LLM 契约

插件侧 LLM 分为批量 triage 和深度抽取两种任务。两者共享模型配置和预算账本，但 prompt、schema、输入规模和权限不同。

批量 triage 一次接收不超过配置上限的 compact window projections，输出：

~~~text
windows:
  - projection_ref_id（只能来自输入）
    anchors[]:
      - anchor_id（工程为本次 projection 预分配，不能由 LLM 发明）
        safe_slice_ref（只能引用输入投影中的有界 range class）
        admission_status: admitted_work_candidate | unbound_work_candidate | rejected
        rejection_reason:
          life_or_private | unrelated_external_context | one_off_content_production
          generic_knowledge | project_fact_or_progress | transient_state
          no_future_use | not_actionable | privacy_or_scope_risk | none
        work_domain: product | technology | art | production_collaboration | none
        scope_application_candidates[]:
          scope_ref（只能来自工程候选）
          scope_role: primary | applicable
          transfer_basis: current_work_application | repeated_cross_task | explicit_owner_transfer
        future_use_questions / missing_admission_evidence
        likely_card_types
        complete_card_types（OWNER_EVIDENCE 已完整包含该 card type 所需结构的 likely_card_types 子集；admitted 时必须与 likely_card_types 完全一致）
        disposition: deep_extract | accumulate_evidence | negative
        short_reason / risk_flags
    window_risk_flags
~~~

Triage 不能用一个 window-level admission 覆盖整个窗口，也不能为了减少调用把多个 owner turn 合成一个语义 anchor：同一窗口里的不同未来问题、工作方法、私人插话和一次性内容必须保持独立，批量只共享一次 provider 请求。只有 admitted anchor 的安全 slice 才能进入 Evidence Ledger / deep extraction。工程在 LLM 前预分配可引用 slice，LLM 不能输出任意 source offset；提交前再次做 actor、范围和敏感扫描。Triage 不能输出卡片正文、owner 定义、正式 relation、artifact identity 或分享建议。每个 `scope_application_candidate` 只能从工程提供的授权 scope 中选择，且 transfer basis 按 scope 记录；workspace binding 不能自动成为 governed scope。`complete_card_types` 只声明 owner evidence 已经提供的结构，不能用 assistant context 或模型补写来凑齐；不完整的 explicit owner claim 保持 unbound。`negative` 只对当前 anchor slice digest + admission / triage version + card type 生效。

深度抽取只处理已通过 Work Knowledge Admission，且通过 triage、达到 evidence 门槛或来自 owner 显式工作知识操作的本机授权 material，以及工程预筛的 top K cards。一个窗口可以同时包含术语、判断、方法和协作约定；一次 deep call 必须返回有界 `cards[]`，不能用单卡 schema 丢内容或为每个 anchor 串行重跑 LLM。`max_cards_per_deep_response=6`，超出只返回 deferred anchors：

~~~text
cards:
  - candidate_card_type
  - candidate_anchor_id（只能来自 triage anchors）
  - candidate_title / summary
  - admission_ref_id（只能来自 admitted 输入）
  - work_domain / scope_applications（只能复用工程确认的 scope + per-scope transfer basis）
  - domain_tags / problem_types / question_types / future_use_questions
  - claim_basis
  - matched_card_ref_id（只能来自该 anchor 的工程候选集，可空）
  - continuity_suggestion: new | evolve | duplicate | conflict | new_sense | supersede
  - proposed_change_kind: create | extend | correct | supersede
  - relation_candidates（只能引用工程候选）
  - evidence_claims
  - owner_confirmation_needed
  - extraction_confidence
  - typed_content
deferred_anchor_ids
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
每个 card 的 candidate_anchor_id 必须来自 triage；同一 anchor 可以支持 term / lens / method / protocol 多张不同类型卡。工程以 `(candidate_anchor_id, candidate_card_type, normalized candidate anchor)` 去重，拒绝同一 anchor 的同类重复卡；cards 数量和 deferred anchors 不超过工程上限。
matched_card_ref_id 和 relation refs 属于该 anchor 的传入 top K，且 card owner 必须与当前 verified owner 完全一致。
triage projection_ref_id 属于当前 batch；窗口数、输入 token、cycle budget 和 owner-day budget 均未越界。
admission status、work domain、rejection reason 和 transfer basis 属于闭合枚举；governed scope 来自工程候选且 caller 有权。
life / private、无未来问题、一次性内容和无 transfer basis 的外部项目材料不能 disposition=deep_extract。
只有 admitted 且 disposition=deep_extract、显式 owner 工作知识操作或已满足 evidence 门槛的候选可以进入深度抽取。显式操作可以跳过重复证据等待，但不能跳过 Work Scope、Safety 和权限闸门。
每个深度 card 的 admission_ref_id 必须指向 admitted input；work_domain / governed scope / transfer basis 不能被 LLM 扩大，future_use_questions 至少保留一个可执行问题。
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
local / canonical card identity、两条 revision 时间线、base / parent、binding、heads、publication grants 和权限由工程确定；插件侧 continuity 只是 Proposal 建议，不是 canonical 决议。
`continuity_suggestion / proposed_change_kind=supersede` 只有在 verified owner explicit correction marker 存在时才合法；其它输入一律降为 `needs_refresh` suggestion，LLM 输出不能直接推进 lifecycle。
组件 contract 不能摘录受限文件正文，也不能把本机路径写入共享 Playbook。
decision_summary 只能是短治理结论，不保存 LLM 思维链。
~~~

LLM 不可用时不使用关键词硬造个人术语或方法；任务保持 pending / retryable，cursor 不推进。

---

## 13. 中央持久化、分享与视图

### 13.1 本地 Proposal 与中央 canonical Card

中央服不监听聊天、不运行窗口定时器，也不接收本机 candidate ledger。它只接收本机已经通过 Work Knowledge Admission、Evidence Gate、安全校验和上传策略的 `User Knowledge Change Proposal`，再把同一 owner 从不同窗口、Codex / Cursor / Claude Code 和不同设备提交的兼容变化治理为统一 User Knowledge Card。没有 current / candidate 的第一张卡也必须经过 Central Steward 的闭合 `new` 决策；中央 LLM 不可用时 Proposal 保持 retryable，不生成 canonical revision 或 terminal receipt。

中央只接受 `admitted + formal` Proposal。`unbound_work_candidate`、`rejected`、证据不足 candidate 和生活 / 私人安全拒绝结果留在本机；中央不能把本机未准入内容重新解释成可共享知识，也不能依靠 source workspace 或主题相似度扩大 governed scope。

中央负责：

~~~text
按 verified owner + card type + governed work scope / domain 取得少量 canonical 候选。
判断 Proposal 是 new、evolve、duplicate、new_sense、conflict 还是 supersede。
跨窗口、Agent 和设备归并同一 owner 的兼容变化。
按 Proposal 声明的 canonical base、`proposal_payload_hash` 和 canonical head CAS 处理幂等、重放、乱序、rebase 和并发冲突。
为已接受的 canonical revision 保存完整不可变正文、timeline、三个 named heads 和按 head 生成的搜索视图。
写持久 receipt，供原始 endpoint 同步 canonical ID、accepted revision / hash、terminal action 和 binding；其它设备通过 owner canonical catalog / exact read 获得同一结果，不伪造原 endpoint 的 local identity。
按 User policy 只允许 automatic / confirm / share 分别推进 latest_owner / latest_owner_confirmed / latest_shared。
~~~

工程机制由公共 `Generated Route Asset Repository + Generated Proposal Engine` 负责；本 Route 只注册 `UserDistillationGeneratedRouteStrategy`，提供 owner partition、card candidate lookup、new sense / conflict / supersede 判断、卡片正文 renderer、head transition 和 Handbook projection fields。公共引擎不能理解个人术语或替 owner 确认，User strategy 也不能直接写 revision、head、receipt 或索引。

canonical 候选召回必须先由工程索引按 `owner_user_id + card type + authorized governed scopes / work domain + semantic anchors` 收窄。先取 exact scope，再补少量同 owner / type 的跨 scope 高精度候选，用于识别 scope expansion、new sense 或 method variant；不能因为 scope 改变就自动建重复卡。term、alias、problem type、question type、situation 和 summary 只用于候选召回，不能直接生成 resource_id，也不能扫描整个 Handbook 后把最相似卡片强行合并。

User Knowledge Card 的身份规则与 Design Evolution Note 不同：owner 是 canonical 身份的必要组成部分。不同 owner 的 Proposal 永不进入同一个 canonical card；只有 identity 服务确认是同一 owner 的不同 endpoint，才允许跨设备归并。同一 owner 的相似表达仍可能是 `new_sense`，置信度不足时保留分支或请求 owner review。

verified owner / endpoint 必须来自 transport 层 `AuthenticatedPrincipal`，不能来自请求 body 自报的 Identity；全局共享 Bearer token 不足以证明 owner。Proposal、confirm、share、delete 和 Artifact grant 都必须校验 principal 与 owner / endpoint registration 一致。

各层职责：

| 层级 | 可以看到什么 | 负责什么 | 不能做什么 |
|---|---|---|---|
| 本地插件 LLM | 当前 owner 授权的窗口安全投影、owner-authored artifact 必要片段、已有本机 / 已同步 card anchors | 工作知识准入、证据聚合、抽取安全候选正文和变化、形成 Proposal | 不能把本机结论宣布为跨设备 canonical，也不能读取未授权来源 |
| Central Steward LLM | 待治理 Proposal、当前 canonical revision、工程筛选的同 owner top K candidates、compact relation / component refs | 同卡连续性、new sense、兼容变化归并、冲突和 supersede 判断，生成 inferred owner-private revision；owner-confirmed 原文只做身份 / revision 治理 | 不能读取原始聊天 / evidence，不能跨 owner 合并，不能决定 ACL、替 owner 确认或改写后保留 confirmed 状态 |
| 工程层 | identity、owner、scope、ACL、proposal id、base revision、hash、时间和状态 | 幂等、顺序、binding、冲突保护、原子持久化、索引和审计 | 不能用关键词或 hash 猜个人含义 |

中央治理在后台运行，不阻塞 Agent。使用端只读取最近一次已经提交并建索引的 canonical revision；pending Proposal 只能提供“可能存在待治理变化”的新鲜度提示，不能在查询时同步触发全量蒸馏或 canonical 维护。中央不可用时，本机 local revision / 已知 canonical-base snapshot 继续可读，固定 Proposal 留 durable outbox 重试，不能静默覆盖中央当前状态。

owner 本机同时存在 `latest_local` 与更新后的 canonical head 时，读取规则固定为：`latest_local` 明确基于当前已同步 canonical base 且无 conflict 时，owner 默认看到 `latest_local` 并同时返回 base resource / revision / hash 与 pending 状态；base 已 stale 或存在 conflict 时，默认返回 `latest_owner` canonical 内容，把 local branch 作为独立待审 draft 展示。本机不定义第三个 working selector 或持久 head 名。其它设备和非 owner 永远不能读取尚未被中央接受的 local branch。

`sync_contract=user_owner_sync.v1` 的分页 catalog 负责 owner 初始安装，同一契约的单调 change feed 负责持续同步。每条 change 至少携带 canonical binding、accepted revision / hash、head generation、grant 变化、lifecycle epoch、tombstone、Proposal / Command receipt ref；客户端按 cursor 幂等应用。feed 可以越过其它 owner 的事件推进全局 cursor，但绝不返回其资源内容或标识。cursor gap 时必须重新读取一个包含当前 owner active records、bindings 与 tombstones 的一致 catalog snapshot，并以返回的 `reconciliation_high_watermark` 续订 feed；catalog 在 tombstone 防重放保留期内不得隐藏删除记录。不能通过搜索猜状态，也不能让离线设备的 stale Proposal 复活已撤销或删除的卡片。

### 13.2 Owner-private 持久化与团队分享分开

正式卡片是生成资产：

~~~text
upload_enabled=true + team_broker_enabled=true
  -> 本机提交 User Knowledge Change Proposal
  -> 中央接受后保存完整 canonical revision
  -> 默认 owner-private，只有 owner 可发现 / 读取
  -> 不要求 share_enabled

owner 明确确认某张 canonical card + share_enabled=true + ACL 通过
  -> 为指定 project / team scope 创建 publication grant
  -> grant 固定 exact revision；后续 revision 不自动继承可见范围
~~~

owner-private 当前版本和对外已发布版本使用不同 named heads：

~~~text
latest_owner：owner 当前可见的最新 canonical revision，可以是 inferred draft。
latest_owner_confirmed：owner 对 exact content hash 明确确认过的最新 revision。
latest_shared：`grant_id -> exact confirmed revision/hash + scope_ref + ACL version` 的映射。
自动观察 Proposal 只推进 latest_owner，不能推进 confirmed / shared。
owner 明确修正已分享卡片时，指向旧 revision 的 grant 标记 needs_refresh 并退出默认推荐；新 revision 经 confirm + 针对各 scope share 后再更新相应 entry。
~~~

读取 API 必须显式传 `requested_head` 或 `exact_revision`，不保留 `revision=0` / 通用 latest 魔法值。owner 默认解析 `latest_owner`；其他 caller 必须先由 Governed Scope Directory 和 publication grant 选中自己可用的 `latest_shared[grant_id]`。显式 exact revision 仍校验该 revision 自己的 publish record。当前 Manifest ACL 不能替代 revision 级授权，否则团队可能越过 shared grant 读取 owner draft。

中央 Proposal 接收字段：

~~~text
proposal_id / proposal_payload_hash / verified owner principal
local_resource_id / local_revision / local content hash
card type / work domain / canonical-safe scope application attestations
candidate match keys / change kind
proposed content body / content delta
base canonical resource id / revision / content hash
claim basis / proposed maintenance state / owner action（confirmation 强制 inferred）
evidence count / mode / coverage digest
safe relation refs / method component refs
transfer basis（不含外部项目细节）
updated_at
~~~

中央按 manifest applications 与 attestations 的 exact scope 集合逐项校验 Directory；envelope 没有第二份 scope authority。卡片自身的 lifecycle 由当前 canonical record 和提交事务管理，不借顶层 scope 字段表达。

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

中央入口必须区分生成卡 Proposal 与公共 Artifact Registry Command，不能用同一个“resource upload”模糊处理，也不能再定义 Route 专用组件 transport：

~~~text
user_knowledge_change_proposal
  -> User Method Playbook 等本机正式生成卡的安全 Proposal
  -> proposed content + base revision + evidence digest
  -> 中央治理后才形成 canonical Manifest + immutable full revision

artifact_registry_command(operation=publish_manifest)
  -> md / Agent / workflow / template 等外部事实资产
  -> 复用公共 Artifact Registry 的认证、CAS、receipt 和 binding
  -> Manifest + component contract only；User relation 等 terminal binding 后另写
  -> full_content 必须为空
~~~

若组件尚无中央资源，本 Route 可以在正式 Playbook 确实引用它、metadata 已脱敏且权限允许时，向公共 Registry 提交：

~~~text
command_id / command_payload_hash / operation=publish_manifest
local_artifact_id / local_binding_id / local_record_revision / full_content_digest
artifact_view_id / artifact_view_revision / route_scope=user_distillation / view_scope_ref=owner-private scope
authenticated principal / endpoint binding（transport 注入）
primary_resource_type（只用于 Manifest 展示 / 主索引，不参与 identity）
component_kind
resolver_kind
safe title / summary
full content digest / artifact record revision
content_strategy = owner_read_through | local_only
repo_fingerprint / relative_path（仅 repo 资产且既有策略允许）
route_claims.user_distillation.claim_type = method_component_ref
owner-private discover/read principals + ACL version + scope lifecycle epoch
last_verified_at
~~~

组件在本 Route 中使用 `route_claims.user_distillation.claim_type=method_component_ref`，不创建 `user_method_component` resource type；但 claim 不是权限。即使同一 Artifact 已有 Route 1 primary type 与 project cview，User 仍必须创建 / 更新 `user_distillation + owner-private scope` 的 aview，并由 terminal receipt 绑定独立 cview。中央 search 以 caller 有权的 view 建索引；owner / endpoint 由认证 transport 与 Artifact source binding 注入，不能信任 payload 自报，也不能把 Route 1 project ACL 复制到 User view。

本机 command 的 `view_scope_ref` 在中央 cview 与读取 capability 中规范化为 `governed_scope_ref`；它始终表示 view 自身范围，不是向 caller 授权时使用的 `grant_scope_ref`。

中央组件 Manifest 禁止包含：

~~~text
组件文件正文、全文片段或 embedding 原文恢复载荷。
本机绝对路径、盘符、用户目录、可直接访问的 locator。
从私有标题、路径或摘要中推断出的项目 / 客户信息。
为了让别人“顺便能学”而绕过组件自身 ACL 的 snapshot。
~~~

本机方法依赖图可以使用当前 endpoint 内的 `local_artifact_id`。中央方法关系必须使用带 kind 的 target，禁止保存裸 local ID：

~~~text
canonical_playbook_resource_id / canonical_playbook_revision
component_ref_id / component_slot_key / step_key
component_target:
  kind=canonical_artifact_view
  canonical_artifact_resource_id + canonical_artifact_view_id + canonical_view_revision
  route_scope=user_distillation + governed_scope_ref=owner-private User view scope
  | endpoint_scoped_binding_ref(principal_subject_hash, endpoint_id_hash, local_artifact_id)
  | unresolved_contract_ref
component_role / component_kind / requiredness
purpose / input / output / quality / substitution contract
expected_canonical_artifact_record_revision / expected_full_content_digest
content_strategy
availability inputs / last verified projection metadata
~~~

`endpoint_scoped_binding_ref` 只用于已经认证、可 read-through、尚待 canonical User view binding 的 endpoint；它不能参与跨设备 identity、搜索去重或被返回给 caller。收到 Registry terminal receipt 后关系 CAS 替换为 `cart base + exact owner-private cview/revision`；无法发布 / 绑定时使用 `unresolved_contract_ref`，不能把 bare `local_artifact_id`、bare `cart_*` 或 Route 1 cview 当作 User 读取授权。

中央 relation 不持久化某个 caller 的 `availability_state`；查询时依据当前 component ACL、binding、owner endpoint health 与 expected hash 派生。索引里的 availability 只能是带 generation / TTL 的可重建 projection，不能成为永久资源事实。

跨 Route 合并规则：

~~~text
中央已有 Route 1 canonical resource：公共 Registry 复用 cart base / source binding，增加 user_distillation claim、owner-private User cview 和 relation；绝不复用 Route 1 project cview。
中央没有、本机只有 local Artifact：提交公共 `ArtifactRegistryCommand(operation=publish_manifest)` 的 metadata-only User aview observation，terminal receipt 后建立 cart base + owner-private cview binding；不创建第二个 base identity，也不借 User Knowledge Proposal 处理。
用户蒸馏先登记后 Route 1 再识别：Route 1 复用同一 LocalArtifactRecord / cart base，追加 project claim并建立自己的 project aview / cview；不修改 User owner-private view。
公共 schema 同时支持多 route claims 和隔离 route/scope views；同基座不等于同可见性。
同一 canonical Artifact 的 full hash 更新：以 base record revision / hash 做 CAS，更新同一资源并把引用旧 hash 的 Playbook 标成 component_stale；stale base、不同 source / mirror 冲突不静默覆盖，也不重写历史 Playbook revision。
~~~

中央 relation 固定 exact `cart + owner-private User cview/revision`，但不把某个 endpoint 的 `aview` 写进跨设备关系。真正读取时，Artifact Registry 再从 active grant 解析出获授权 source binding 对应的 exact `aview/revision`，并连同 canonical record revision、full digest、route scope、view scope 和 grant scope 一起签入 capability。共享 Playbook 可以公开“这里需要一份学习计划模板”的接口契约，但只有 caller 可发现该 cview，且完整 exact chain 校验通过时，才能公开真实标题、摘要、view selector 或正文。

### 13.4 中央目录

复用现有顶层目录：

~~~text
resources/generated/{canonical_resource_id}/manifest.json
resources/generated/{canonical_resource_id}/revisions/{revision}-{content_hash}.md
resources/generated/{canonical_resource_id}/revisions/{revision}.json
resources/generated/{canonical_resource_id}/revision-access/{revision}.json
resources/generated/{canonical_resource_id}/heads.json
proposals/user_distillation/pending/{proposal_id}-{proposal_payload_hash}.json
proposals/user_distillation/status/{proposal_id}.json
proposals/user_distillation/review/{proposal_id}.json
proposals/user_distillation/receipts/{shard}/{proposal_id}.json
proposals/user_distillation/review-receipts/{command_id}.json
commands/user_distillation/control.db
commands/user_distillation/status/{command_id}.json
commands/user_distillation/receipts/{command_id}.json
commands/user_distillation/deletions/{command_id}.json
commands/user_distillation/purge-directives/{directive_id}.json
commands/generated/user_distillation/receipts/{command_id}.json
catalog/generated/user_distillation.json
timeline/generated-change-feed/user_distillation/state.json
timeline/generated-change-feed/user_distillation/changes/{cursor}.json
indexes/user-handbook/state.json
indexes/user-handbook/generations/{generation}/postings.sqlite3
timeline/resource_revisions/{canonical_resource_id}/{revision}.json
timeline/steward_actions/*
timeline/maintenance_jobs/*
~~~

`resources/generated/*` 同时保存 Generated Manifest、revision access、named heads 和 User Knowledge Card 的完整不可变 revision；旧的通用 `resources/{id}.json` 不属于 Generated 资产，也不存在兼容读取。metadata-only Method Component 不得创建 generated revision 正文；其它产品即使独立治理同一 Artifact，也不改变本 Route 的 `owner_read_through | local_only` 组件策略。

Handbook 搜索只使用 `user_collaboration_handbook_index.v8`：`indexes/user-handbook/state.json` 原子指向一个全局 immutable generation，实际候选文档与倒排位于 `indexes/user-handbook/generations/{generation}/postings.sqlite3`。generation 内每个当前可见 exact revision 是一个独立 document：`document_id=hdoc_<sha256(canonical_resource_id:revision)>`，保存 canonical id、owner、card type、indexed revision/hash、partition keys 和有界 revision projection。每个 document 最多 64 个强关联词，term posting 每个 document 只存一次，权限另存 `partition -> document`；新增共享 scope 不复制整套词元。只物化 `latest_owner`、`latest_owner_confirmed` 与 active `latest_shared` 当前引用的 revisions；历史、withdrawn 与已替换 grant revision 不进入索引，但 owner 仍可通过 `/user-handbook/read-exact` 读取未删除的历史 revision。不存在聚合全部历史的单卡大 JSON、per-owner JSON、旧 reader 或兼容 fallback。owner 私有查询只进入 `owner:<owner_user_id>`；共享查询只进入调用者当前获权的 `shared-owner-scope:<owner_user_id>:<scope_ref>:acl:<version>:lifecycle:<epoch>` 或 `shared-scope:<scope_ref>:acl:<version>:lifecycle:<epoch>` partition。卡片完整正文仍只存在 Generated revision 中，不另存 `cards/` 副本，也不写入通用 `indexes/search`。

Handbook query 与其它搜索入口共用最多 2000 字符、24 个工作词的闭合 query envelope，每次最多召回 256 个 revision document candidate，并回显 `candidate_scan_budget / candidate_scanned / candidate_total_hint / truncated / index_kind`。这些统计只从调用者当前获权且 ACL/lifecycle 版本一致的 partitions 计算，隐藏卡片与旧授权卡片既不占候选预算，也不进入 total hint 或截断信号。partition 只做有界召回，不是权限事实源；每个候选返回前都必须回到当前 canonical Manifest、heads、revision-access、publication grant 与 Governed Scope Directory，按 `AuthenticatedPrincipal` 逐项复核 indexed revision/hash 是否仍与当前授权 head exact 一致。持久倒排 schema 是 `user_collaboration_handbook_index.v8`，共用每 document 64、每字段 16 的强关联词元契约；中文只保留完整短词与 2/3/4-gram，不保存单字和任意长子串，summary 不进入 posting。为覆盖“心流是什么 / 他所说的心流指什么”这类自然改写，权限复核后的 in-memory relevance 继续对 query 与候选 title / summary 计算有界中文 2/3/4-gram，相似度只参与排序，不改变候选上界或 ACL。单个 resource 的坏 heads、metadata、access、UTF-8 body、hash、manifest projection 或超大 document 只跳过该 resource / revision，并在 rebuild 结果记录 skipped / oversized 计数，不能终止其它卡片的 generation。generation 不是按 caller 固化的“可见清单”，也不是中央“完整人格档案”。

`user_distillation` 不注册 Generated 主搜索，也不产生 `indexes/generated-route-search/user_distillation/` 的 docs、postings 或空 pointer。公共 Generated 提交与 Owner Control 只原子更新 canonical revision/heads、catalog、change feed 和 receipt；Handbook rebuild 再从这些权威事实整体生成新的 immutable postings generation 并切换 `state.json`。rebuild 的“读取权威事实 -> 构建 SQLite -> 切换 state”和物理 purge 使用同一全局锁；任一 owner mutation 失效 Handbook 时删除整个全局 generation，而不是尝试局部改一个 owner partition。Handbook 只保留当前与最近两个旧 generation；被 Windows reader 占用时延后到下次 rebuild 重试。Handbook index 不可用时只能重建或 fail-closed，不能 fallback 到 Design、generic search 或任何旧索引文件。

generation 内只保存 recall 所需的 compact revision projection；`method_component_refs` 只投影有界的 component / step / role selector，不保存组件正文、locator 或授权结果。当前授权复核必须发生在返回 term、domain、governed work scope、owner、组件存在性和摘要之前。组件 availability 在 `/user-handbook/resolve-step-components` 请求时依据当前授权、binding、owner endpoint health、显式 operation 与 expected hash 派生，不写成永久索引事实，也不能通过统计接口侧漏私有资源是否存在。

`proposals/user_distillation/*` 只保存已通过本机准入与脱敏的 Proposal，不是使用端资源，不进入普通搜索；终态后按 retention 清理 proposed content，但分片 receipt、binding record 和单调 change feed 持久保留 `proposal_payload_hash`、action、canonical binding、accepted revision、heads、publication grants、lifecycle epoch 与 tombstone，支持幂等、持续同步和离线设备追平。Conflict / review Proposal 必须有 owner 查询、解决和删除 API，不能无期限隐藏堆积。

`review_required` 的完整 Proposal 只允许暂存在 owner-only mutable open-review record，供解决冲突使用；immutable change feed 只保存 proposal id/hash、candidate selector、current ref、reason、status 与 cursor，不复制 Proposal 或 proposed decision。review 解决后 mutable record 必须清除 Proposal / decision。Owner Command 的 review receipt 同样只持久化 exact selector/hash；submit / retry 可临时 hydrate 正文，status / list 永不返回正文，已撤销或删除的 exact 内容也不能被 retry 复活。

中央治理预算只在 canonical commit 前保留可重放的 LLM result，commit 后立即压缩为 `{}`；异常未闭合副本最多保留 14 天。discard / delete 会按 durable owner、proposal、local / canonical resource relation 立即围栏并压缩命中的结果，随后执行 SQLite secure checkpoint，防止已删除语义从预算库或 WAL 重放。

### 13.5 revision、rebase、冲突与撤回

~~~text
同 proposal_id + 同 proposal_payload_hash
  -> 幂等返回原 receipt

同 proposal_id + 不同 payload hash
  -> receipt conflict，拒绝覆盖

canonical base 匹配且变化兼容，head CAS 成功
  -> 写不可变 revision
  -> 按 User policy 原子更新允许的 named head
  -> 更新 Manifest / head-specific search docs / user view
  -> 写 revision audit
  -> 最后写终态 receipt

Proposal 基于旧 revision，但与当前变化兼容
  -> 在当前 canonical revision 上 rebase
  -> 生成更高 revision，不复活已被替代的旧内容
  -> 若 Proposal 带 owner confirm，rebase 后只能形成 inferred draft，返回 review_required

Proposal 与当前义项不兼容，或同名表达属于不同语境
  -> conflict branch 或 new_sense candidate
  -> 不静默覆盖 canonical state

显式分享 confirmed revision
  -> CAS 校验 exact canonical revision / hash 的 confirmation control；不要求它等于 latest_owner_confirmed
  -> 原子创建 / 更新 exact scope grant 与 latest_shared[grant_id]
  -> 该 scope 的 search docs 才切换到该 revision

同 revision + 同 hash：幂等成功。
同 revision + 不同 hash：记录 conflict，不覆盖。
低 revision：忽略并审计 out-of-order update。
不同设备并发更新：保留分支候选，owner 或后续治理确认。
owner correction：优先形成下一 revision，不修改旧历史。
自动观察不能改写 owner-confirmed 语义；需要变化时生成 inferred draft / needs_refresh，等待 owner review。
组件目标或 expected hash 变化：生成新的 Playbook revision；旧 revision 的依赖图保持可审计。
unshare：撤回指定 latest_shared[grant_id] 的默认发现 / 读取，不删除 owner-private 正文或其它 grant。
revoked：停止当前发现、推荐和默认读取；保留最小 tombstone / audit。
delete / forget：删除 owner-private 正文和 durable evidence，保留不可读防重放 tombstone；具体合规保留由策略声明。
同一词在不同 owner 之间：不得合并。
~~~

客户端只有在 durable full revision、timeline、heads、Manifest、catalog/change feed 和终态 receipt 均成功后，才应用新的 accepted base。Handbook index 是随后可重建的派生投影，不进入 canonical commit 成功判定。新设备先分页同步 generated catalog、terminal receipts、bindings、change feed 和 heads，再把 `latest_owner` 解析为 exact revision 安装；按需审计时任一正式 revision 可读取完整正文。只安装当前 head 是下载策略，不等于中央删除历史。

### 13.6 Handbook 与项目 / 团队视图

~~~text
卡片首先进入 users 视图。
具有 project grant 的卡片可以在对应项目视图中建立引用，不复制成项目事实。
具有 team grant 的卡片可以参与该团队的方法搜索。
本 Route 不生成 Expertise Lens、人员排名或 capability / skill promotion suggestion。
~~~

---

## 14. Central Steward LLM

User 中央能力有两类独立任务，不能复用 Generic Steward prompt，也不能混成一次“读全库并回答”：

| 任务 | 输入 | 输出 |
|---|---|---|
| `user_knowledge_canonical_maintenance.v2` | 待治理 Proposal + 当前 canonical revision + 工程筛选的同 owner / ACL top K candidates | new / evolve / duplicate / new_sense / conflict / supersede、完整 canonical draft、observed target revision/hash |
| `user_handbook_bounded_rerank` | query + ACL 过滤后的 top K compact cards | 只重排输入候选；不产生治理 revision，不读取 evidence 或组件正文 |

canonical 维护在调用 LLM 前 exact hydrate 候选：最多两个候选提供完整正文，其余只提供有界 excerpt 并标记不完整。`evolve / supersede` 只能选择完整候选；`duplicate / bind_existing` 也必须记录工程实际观察到的 target revision/hash。提交前同时复核 Proposal base 和 `observed_target_revision/hash`，并发请求若已推进 target 就 durable retry，不能把基于旧正文的合并结果直接套到新 head。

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
提出 card merge / refresh maintenance suggestion。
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
自动改写 owner-confirmed 语义，或推进 latest_owner_confirmed / latest_shared head。
自动把个人 playbook 变成团队规范、skill 或 capability。
因为 Playbook 已共享就自动扩大组件 ACL、复制组件正文或把 `local_only` 改成可远程读取。
代表 owner 发言。
~~~

中央 LLM 只能在工程提供的候选 ID 中引用 existing card。响应使用闭合 schema；多余字段、越界 target、非完整 merge、owner/scope 不一致或 observed target 缺失都拒绝。`canonical_resource_id`、revision、parent、hash、binding、owner identity、ACL 和 named head 更新由工程层确定。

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
publication scope / confirmation / maintenance / updated_at requirement
~~~

当“他说的”无法确定指向哪个 owner 时，系统必须先澄清人物，不能从团队术语索引里任选一个人并代入。

### 15.2 工程候选召回

User 卡片的产品检索入口固定为 Sidecar `search_user_handbook`，不并入通用 `/resources/search`。对当前 owner，Sidecar 合并 `local_user_handbook_index.v3` 与中央 `/user-handbook/search`；指定 `governed_scope_ref` 时，本机与中央分支都只接受 exact scope 结果。对其他 owner 只接受中央授权结果。通用 Generated 分支只召回 `design_thinking`，`/resources/get` 和 `/generated/read` 都不能按裸 canonical id 补读 User 卡片。正文与组件解析固定消费搜索返回的 `user_handbook_read_selector.v1`：本机 selector 回到 exact local revision，中央 selector 才调用 `/user-handbook/read-exact` 并复核 canonical revision/hash/scope/grant。任一字段错配都丢弃正文并 fail-closed。

融合不是简单按更新时间拼接。绑定到同一 canonical exact revision/hash 的本机卡与中央卡合为一个结果，并优先使用本机 selector；中央当前 revision 已推进而本机仍基于旧 canonical base 时，中央结果为当前答案，本机分支只作为 pending local branch。中央不可用时，尚未上传的 local revision 或已知 canonical-base snapshot 仍可由 owner 搜索和读取，但不能冒充中央当前状态。

不同问题使用不同快路径：

~~~text
解释某人术语：
  ACL + owner_user_id + exact surface / alias + domain
  -> owner 自查只进入 owner:{owner_user_id}；查询他人只进入当前获权的 shared-owner-scope:{owner_user_id}:{scope_ref} exact postings
  -> 对最多 256 个候选逐项复核当前 canonical ACL 与 exact revision/hash
  -> top K exact card selectors
  -> 不能先用通用语义搜索替代个人定义

复用方法：
  ACL + domain + problem + desired outcome
  -> 从授权 partition 按 work_domain / problem_types / card type postings 过滤并评分
  -> 对最多 256 个候选逐项复核当前 canonical ACL 与 exact revision/hash
  -> top K playbooks + related judgment lenses / lexicon
  -> 对选中的 Playbook 再解析卡片 revision 内 ACL-filtered method_component_refs
  -> 不在第一轮批量回源所有组件正文

查找方法组件：
  ACL + selected playbook + component role / kind
  -> 精确读取选中 Playbook revision 内的 method_component_refs
  -> 按 component role / kind 过滤
  -> 先返回 contract / content strategy / availability
  -> 只有执行到该步骤且 caller 有权时，才发起 owner read-through

怎样和某人协作：
  ACL + owner + situation
  -> confirmed collaboration protocols + ambiguity-related lexicon

寻找团队经验：
  ACL + problem / domain
  -> 排序公开卡片
  -> owner 作为资源归属展示，不做人员能力排名
~~~

工程候选集必须先完成 ACL、confirmation_state 和 maintenance_state 过滤。中央 LLM 只能在 top K resource_id 中筛选、rerank 和选择受控内容读取。

owner 查询自己的 Handbook 时可以选择查看 inferred card，但必须带显著标记；其他用户只能检索 owner-confirmed 且已显式共享的 revision。

### 15.3 中央使用端 LLM

LLM 首轮只看到：

~~~text
resource_id / resource_type
owner_user_id
title / summary
surface terms / work domain / governed work scope / problem types
future use questions / transfer basis
confirmation_state / maintenance_state / publication grants
applicable boundaries
relation refs
method component roles / content strategy / availability summary
resolved_head / resolved_revision / content_hash / updated_at
~~~

必要时通过受控工具以 `selector=head | exact_revision` 读取候选内完整授权卡片；summary / search / line_range / full_text 都必须来自同一个 resolved revision，不能让历史或 shared-head 请求返回 owner latest 的 Manifest summary。不能读取 evidence 原文，也不能引入候选集外 card。方法组件必须二次经过 exact Artifact view + grant：card 可见不代表 component 可发现或可读，Route 1 project cview 也不能替代 User owner-private cview。中央 LLM 不能把 Manifest 摘要当作组件正文。

### 15.4 学习 / 执行方法时的组件解析

当 caller 选择一张 Playbook 后，使用端按步骤惰性解析组件：

~~~text
读取中央完整 Playbook revision
  -> 取得 method component slots 和接口契约
  -> 将 cart base 解析为 caller 有权的 exact cview/revision；没有唯一授权 view 则 fail-closed
  -> 对当前即将执行的 step 校验 cview lifecycle / ACL，并由 exact Artifact grant 解析 source endpoint 的 aview/revision（view scope、grant scope、operation、source binding、digest）
  -> owner_read_through：Broker 携带 exact cart/cview/aview、grant、两个 scope 和 source binding 请求 owner Sidecar，locator 只在 owner 本机解析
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
| identity / workspace 未就绪 | 自动任务保持 deferred 并记录 coverage，不推进 cursor；后续 reconcile 可重新发现，不影响 Agent。 |
| `distill_enabled=false` | 不新建 / 领取自动聊天任务，已有 adoption suspend，运行中任务提交前再次校验 policy；不读 transcript、不生成 inferred candidate、不推进 cursor。`route_enabled=true` 时 owner 显式命令仍可工作。 |
| policy 已开启后新启用 / 重新启用 workspace | 以新的 workspace generation 建独立 adoption epoch，boundary 取本轮 eligibility_at；不能复用其它 workspace cursor / boundary。 |
| Governed Scope Directory 不可用或 ACL version stale | fail-closed，自动任务 deferred、不推进 cursor；Proposal、share 和 search 拒绝，等待 change feed / reconcile。 |
| AuthenticatedPrincipal / endpoint registration 不可用 | 所有中央 Proposal、catalog、Owner Command、delete 和 Artifact grant 拒绝；不退化为全局 token或 body Identity。 |
| HMAC key 缺失或 secret store 锁定 | evidence commit deferred、不推进 evidence cursor；不生成裸 hash，也不把未落 ledger 的 claim 当作已处理。 |
| HMAC key rotation 后旧 source 已 pruned | 保留旧 claim 的本机 tombstone / 去重索引，不跨 key 猜等价；新 evidence 使用新 key_id，不能上传旧 / 新 digest。 |
| Hook / Adapter 缺失 | 接受覆盖不足，使用已授权 transcript Resolver、reconcile 或显式输入。 |
| 已实现的长时静默 producer 运行故障 / 暂时不可用 | 依赖 turn / session / service reconcile 继续合并后台任务并记录 coverage；producer 恢复后按公共 cursor 补发 / 对账，本 Route 不自建 timer。 |
| Source Resolver 不可用 | 标记 source_unavailable，不推进 cursor，不生成卡片。 |
| workspace binding 不确定 | 记录 coverage，跳过该来源，不按主题扩大扫描。 |
| 材料属于生活 / 私人或与工作无关 | 直接 admission rejected；不深度抽取、不生成卡片、不把私人摘要长期保存。 |
| 外部 / 无关项目方法缺少 transfer basis | 只留 90 天 TTL 的 unbound_work_candidate 或直接 rejected；不上传、不挂当前项目。 |
| 一次分享稿、汇报或文案被总结成“方法” | 以 one_off_content_production 拒绝；只有背后跨任务稳定的方法另建候选。 |
| unbound candidate 到期 | 无新 evidence、owner 确认或 scope 绑定时清理；不转成正式卡。 |
| 已启用的后台 LLM cycle / owner-day 额度耗尽 | processing unit 保持 retryable，并记录 `failure_class=quota / failure_code=llm_quota_exceeded`；不调用 LLM、不推进 cursor、不算 terminal failure。当前增量在下一周期优先，显式 owner 操作可使用预留额度；默认 unlimited 不产生 quota retryable。 |
| 本轮两个 Admission pack 后仍有未覆盖 anchor | 保存已完成 effect，processing unit 以 `status=pending + continuation_reason=admission_shards_remaining` 立即等待下一次维护机会；queue `last_error` 留空，Route 结果计入 `continuations` 而非 `deferred`，不把健康状态降为 partial，不记 quota / failure，不增加退避，不重复调用已完成 pack。 |
| 后台 LLM 执行 deadline 耗尽 | processing unit 保持 retryable，并记录 `failure_class=deadline / failure_code=llm_deadline_exceeded`；与 quota 分开统计，默认 unlimited 也不会绕过 300 秒后台 deadline。 |
| 30 天历史窗口外 | 自动接管明确跳过并记录 coverage，不按文件 mtime 或主题相似度扩窗；允许 owner 显式 teach / import。 |
| Route 1 未收录组件 | 不视为错误；本 Route 从实际引用建立 LocalArtifactRef 和本机组件索引，权限允许时独立提交 metadata-only Manifest。 |
| 组件 identity 无法解析 | 保留 unresolved slot 和接口契约，等待 owner bind；不扫描整台设备、不按同名文件猜测。 |
| 组件已移动、hash 过期或删除 | Playbook 仍可读，关系标记 stale / missing；不静默换成同名文件。 |
| 组件 ACL 小于 Playbook ACL | 返回 redacted component contract；不暴露标题、路径、摘要或存在性细节。 |
| 插件侧 LLM 不可用 | pending / retryable，不用关键词猜个人含义。 |
| Evidence 不足 | 留 inferred candidate；使用端回答“不足以确定”，不打扰用户。 |
| 新 evidence 与 confirmed 卡冲突 | 保留 confirmed revision，写 conflict / review hint。 |
| Effect 写入失败 | Evidence Ledger、revision、candidate、negative cache、budget receipt、Artifact relation、Proposal outbox 与 cursor 通过 processing unit / WAL 一致提交；任一失败都不产生部分成功，重放不重复副作用。 |
| 中央服不可用 | 本机 durable local revision 正常保存，固定 Proposal 留 durable outbox 重试；不能把本机分支静默宣布为中央当前状态。 |
| 已启用的中央 owner-day LLM 额度耗尽 | Proposal 保持 `phase=retryable + last_error=quota_deferred:*` 并进入 change feed，不丢失、不阻塞确定性 Owner Command 或已有 canonical revision 读取；默认 unlimited 时仍登记 reservation 但不额度拒绝，关闭限额后 maintenance 立即释放旧 quota retry。 |
| 中央找不到高置信 canonical match | 终态 receipt 为 `review_required`，route decision 为 `new_sense / conflict`，保留本机分支；owner 通过公共 review API 选择 bind existing / create new sense / submit revised / discard，不能以“最相似”卡强行归并。 |
| Proposal 基于旧 revision | 兼容变化在当前 canonical revision 上 rebase；不兼容变化保留 conflict branch，不覆盖。 |
| 两台设备创建同一张卡 | 中央选定或创建一个 canonical resource，receipt 分别返回 local → canonical binding；后续 relation 通过 binding resolver 引用 canonical，历史 local revision 不改写。 |
| 新设备尚未同步 generated catalog | 不凭 term / 标题直接创建全局新卡；本机可先形成 local card，catalog / receipt 同步后再提交 Proposal 归并。 |
| change-feed cursor gap | 丢弃不完整增量视图，读取包含 tombstone 的一致 catalog snapshot；完整分页并应用 reconciliation high watermark 后再续订 feed。 |
| upload 关闭 | 正式卡仅本机 durable，标记 local_only，不能声称跨设备恢复。 |
| share 关闭 | 仍可 owner-private 备份；其他用户不可发现或读取。 |
| owner 离线 | 已中央持久化且授权的完整卡片继续可读；`owner_read_through` 组件标记 owner_offline，按 substitution contract 降级，不读取 owner 原始 evidence。 |
| cache 被清理 | 搜索先明确返回本机 / 中央 index unavailable，不在请求内重建；启动或后台 maintenance 再从正式 revisions、heads、durable Evidence Ledger、Artifact Registry 和 receipts 重建。尚未写入 durable ledger 的短期 hint 允许丢失。 |
| 同名术语跨 owner 冲突 | 分开返回各自定义，不尝试选一个“正确的人”。 |
| 卡片 unshare / revoke / delete / delete_evidence 部分失败 | 先 fail-closed 提升对应 control generation / lifecycle epoch 并失效目标 grant、搜索、Handbook 与关系；purge / 投影清理通过 command status / deletion status 重试。不能恢复旧可见状态，也不能用一个含混状态代替四种语义。 |

---

## 17. 当前实现组成

`UserDistillationRoute` 的产品闭环由以下部分共同组成：

| 组成 | 当前能力 |
|---|---|
| A. Principal 与 Scope | `AuthenticatedPrincipal`、endpoint registration、Governed Scope Directory、ACL version / lifecycle change feed；scope attestation 固定 expected ACL version / observed lifecycle epoch 并逐 scope CAS；Proposal、catalog、Owner Command、delete 和 Artifact grant 使用同一认证边界。 |
| B. 公共 Conversation Runtime | `conversation_governance.v6` 提供 source catalog / locator vault、attribution-aware Inbox、Codex / Claude Code / Cursor / Hook Inbox Resolver、logical cluster alias / repair、projection、window triage、Route stage、policy-aware owner + workspace adoption、staged cursor、batch、task lease 和 WAL / Effect receipt；history discovery 每页最多 200 个候选，未穷尽 1 小时续页，穷尽后 24 小时 rediscovery，并保持 30 天 / 14 天 retention / backfill / catch-up / coverage 行为。 |
| C. 公共 Generated Asset / Proposal | local / canonical 双身份与双时间线、固定 Proposal outbox、canonical base CAS、不可变全文 revision、WAL commit、grant-aware named heads、revision ACL、terminal receipt / binding、review control plane、change feed 和包含 tombstone / reconciliation high watermark 的一致分页 catalog。 |
| D. 公共 Local Artifact Registry | 在 `registry/artifacts.db` 保存共享 lart/cart base、bindings、full digest、route claims，以及按 route + governed scope 隔离的 aview/cview、terminal view binding、CAS、artifact grant 和多 endpoint read-through failover；User owner-private view 与 Route 1 project view 不继承彼此 ACL。 |
| E. User 本机纵向链 | schema 13 的 User 状态库、`user_work_anchor_admission.v5`、稳定 KnowledgeCandidate、Work Knowledge Admission、四种 card type、policy enable/reopen 30 天接管、consumer-binding cursor、owner-turn 原子 anchor + multi-window batch triage、同 anchor 多类型 `cards[]` deep extraction、durable Evidence Ledger、HMAC key contract、candidate / negative cache、四类 inferred local full revisions、Method Component Ref、terminal receipt CAS 投影、关系化删除围栏与安全控制面。 |
| F. User 中央与 Owner 控制链 | 专用 `user_knowledge_canonical_maintenance.v2`、同 owner / ACL top K exact hydration、observed-target CAS、new / evolve / duplicate / new_sense / conflict / owner-explicit supersede、grant-aware heads、Owner Command 与删除闭环、中央完整 revisions、Handbook v8 和 change feed。 |
| G. User 使用端 | `local_user_handbook_index.v3` + 中央 Handbook v8 融合，闭合 `user_handbook_read_selector.v1`，中央当前版本优先，本机离线 exact read / step component resolve；本机 document 持久化 scope refs 并 exact 过滤，搜索只读，maintenance 重建；任一来源异常显式返回 partial。 |
| H. 安全与故障保护 | 人格 / 敏感 / 人效 / voice clone 拒绝、跨 owner 隔离、并发 CAS、worker lease 回收、reset / bootstrap 重试、revision / head / Artifact view 防泄露、HMAC / Directory fail-closed、始终生效的 300 秒事件时限，以及默认关闭但可实时启用的共享 128/48 + 16/8、User 自动 / 显式 owner / 中央额度。 |

Derived Expertise Lens 和 skill / capability promotion 不属于本 Route。

正式订阅已经同步到 07 权威矩阵；后续新增 Route 仍不得修改 Dispatcher 算法。

---

## 18. 验收清单

### 18.1 事件与增量

~~~text
只监听 07 已登记事件，不新增 Route 专用事件或 Hook。
复用通用 `agent_window_long_silence_observed` 生产器、Conversation Inbox 和 Agent Resolver；代码中不存在第二套用户蒸馏 Hook / inbox / transcript parser。
事件 payload 不包含正文、user_distillation、Route Action、Rule 或 Ability。
未监听事件 routes_executed=0。
高频事件只合并 marker / pending task，不同步运行完整 LLM。
首次开启 distill、workspace 已提前启用后再开启、关闭后重开、policy 已开启后新启用 / 重新启用 workspace 四种情况都由 policy revision + workspace generation + service_reconcile 幂等建立正确 adoption epoch；workspace_enabled 只提供一次快速调度机会。
每个新 epoch 只发现 boundary 前最近 30 天的跨 Agent 来源；更早记录和时间戳缺失记录不会自动进入，重复区间由 projection / Evidence Ledger 去重。
history discovery 每次最多处理 200 个 transcript 候选；未穷尽时持久化 Resolver 顺序 cursor 并在 1 小时后续页，穷尽后清 cursor 并在 24 小时后重新发现。
至少两个受支持 Agent 的 workspace 关联历史能够分片回补，并按 opaque source + range / hash 去重。
同一次 owner 消息同时出现在 native history 与 Hook Inbox 时，只有 `logical_conversation_identity_refs` 中可信的 opaque `native_transcript / session / window` ref 相等才计为一个逻辑会话 cluster；source metadata 固定保存 `logical_conversation_cluster_ref`、`logical_conversation_cluster_basis`、`logical_conversation_cross_surface_verified` 与 `logical_conversation_cluster_alias_refs`。User projection / evidence 的 `cluster_id` 只取 opaque canonical cluster，并携带 `cluster_alias_refs` 供晚关联修复，不暴露 raw identity 或 locator。两个独立任务即使文字相同也不能被全局内容去重抹掉。
同一 transcript 被多个 workspace 绑定时使用同一稳定 transcript_ref_id，owner evidence 只计一次。
同一 source 的不同 workspace / adoption epoch 使用不同 CursorKey；先完成的 consumer binding 不会推进其它 binding，跨 binding 只由 Evidence Ledger 去重计数。
backfill 期间的新增量最终由 catch-up 消费。
失败 / 重启不推进未成功 cursor，也不重复提交成功 range。
Resolver 缺失和部分历史会写 coverage。
triage 默认每批 3 个 projection；构造上千个唯一历史窗口时，300 秒后台 deadline 始终限制单次维护 pass，不会连续占用交互线程。每轮两个 pack 未覆盖完的 projection 形成无失败退避的 continuation；只有真实额度拒绝才形成 quota typed retryable，真实 deadline 才形成 deadline typed retryable。User / Design Conversation LLM 只由公共 durable dispatcher 自动消费，且 Route 启动前要求保有完整 150 秒时间片；每个实际 provider 请求还要逐次保有完整配置超时和 5 秒 effect / budget 提交余量，不足时在 charge 和 inflight 之前安全退出。长时静默和 service reconcile 只发现、排队与维护，不在残余短窗口内旁路启动 provider。显式刷新可直接有界处理。

`llm_start_window_insufficient` 是独立的正常 continuation，不复用 `LLMDeadlineExceeded`：前者表示网络请求从未启动，回到 pending 且不写 `last_error` / retry backoff；后者只表示已经获准执行的工作真正耗尽 deadline，才进入 typed retryable。
并发 worker 在调用 LLM 前原子 reservation；额度不足时 provider 收不到请求。请求前崩溃释放 reservation，请求结果未知按上限结算，同 operation 重放不二次领额度。
批量 triage 能一次处理多个窗口，只有显式 owner 操作、重复候选、冲突或达到 evidence 门槛的材料进入 deep extraction。
设计演进 Route 切到公共 runtime 后，原有 backfill、inbox retention、cross-agent dedupe 和长时静默测试继续通过；自动事件建立的首批 backfill 必须经过公共 durable dispatcher 的公平游标与 150 秒启动窗口，不再要求事件 Route 同轮直接消费。
User budget 耗尽或任务堆积不会消费 Design consumer 的 cursor、outcome 或保留预算，也不会阻塞 Design 当前增量。
~~~

### 18.2 证据与安全

~~~text
Agent 响应不能被当成 owner 的术语 / 方法 evidence。
Conversation Inbox / historical projection 的 owner_user_id、speaker_role 和当前 identity 必须由工程校验；不能只凭 role=user 归属 owner。
只有 product / technology / art / production_collaboration 工作域可以准入；生活、私人和一般人物信息没有兜底 domain。
source workspace 与 governed work scope 分离；在当前项目聊天中提到其它项目，不会自动挂到当前项目或当前组织。
每个 scope application attestation 携带 expected ACL version / observed lifecycle epoch；任一 scope 在提交前 stale / revoked 时整份 Proposal fail-closed，不静默删除 scope 后继续。
每卡的 scope applications 与一一对应的 attestations 均最多 20 个，重复 `scope_ref` 或超限在本机建卡 / 中央 pending 写入前拒绝。
每个 admitted candidate 都能给出至少一个 future use question；只能回答“那次聊了什么”的内容被拒绝。
Vibecoding 分享稿的案例编排和叙事修改被识别为 one_off_content_production；不会生成 Method Playbook。
同一材料若能证明背后方法跨独立任务稳定复用，可以另建方法候选，但不继承原分享稿正文和项目细节。
无关项目方法没有 current_work_application / repeated_cross_task / explicit_owner_transfer 时不能正式化或上传。
生活经验即使重复出现也不能靠次数绕过 Work Scope Gate；工作中的隐喻只保存工作义项，不保存生活细节。
unbound_work_candidate 在 90 天内没有新证据、owner 确认或 scope 绑定时自动清理。
route_enabled=false 时不处理自动事件或新建内容；distill_enabled=false 时不建 cursor、不读 transcript。无论开关状态，已认证 owner 都能 review / unshare / revoke / delete 既有数据。
route_enabled=false 时已认证 owner 仍能 delete_evidence；删除一条多卡共享 claim 会以 control CAS 重算全部 affected cards，不保留可读 evidence summary。
hook_observation_enabled=false 时 Hook 来源安全跳过，但 owner 显式 teach / correct / confirm 仍可工作。
artifact_index_enabled=false 时不读取 artifact 作为 evidence。
单次普通用词不能直接生成 owner 定义。
显式 owner 修正优先于旧观察 evidence。
同一 transcript 连续多轮不能伪装成多个独立证据。
同一会话的 native / Hook 双记录不能跨过“两独立语境”门槛；只有不同真实任务 / 会话的重复表达才能增加独立性。
同一窗口同时包含工作方法、私人插话和一次性内容时产生独立 anchors；只有 admitted anchor 的工程预分配 safe slice 进入 Ledger / deep extraction，LLM 不能发明 offset 或把整窗标为 admitted。
工具、提交、消息、Bug 数量不能生成能力或效率评价。
不输出人格、心理、敏感价值、强弱、排名或 voice clone。
“世界观”只有能落成 domain-scoped、可观察、可回答未来工作问题的 Judgment Lens 才能准入。
Collaboration Protocol 未经 owner 对 exact revision 确认，不能创建任何 team publication grant。
Collaboration Protocol 达到证据门槛后先形成 owner-private inferred formal local revision；owner 可以直接确认该 exact revision，不存在 confirm candidate 的隐式 materialize 旁路。
自动 observation / LLM suggestion 即使认为旧方法失效也只能 needs_refresh；只有 verified owner explicit correction 才能产生 supersede Proposal 并推进 lifecycle。
HMAC key locked 时 evidence cursor 不推进；key rotation 后新 claim 使用新 key_id，旧 pruned source 不跨 key 猜等价，source HMAC 永不上传。
不同 owner 的同名术语不能合并。
~~~

### 18.3 正式内容、版本与权限

~~~text
正式卡片完整正文和每个 revision 位于 durable resources，不在 cache。
正式卡片保存 work domain、governed work scope、future use questions 和 transfer basis；source workspace 不能替代 governed scope。
rejected / unbound candidate 不进入中央 resources、users view 或搜索索引。
本机 formal card 永久使用 local identity；completed receipt 前 canonical binding 为空，不能把 local ID 当作跨设备 canonical ID。
每个基于中央内容形成的 local revision 同时保存 based_on_canonical_resource_id / revision / hash；本机读取 selector 只使用 latest_local / latest_local_confirmed，不存在第三套 working head。
同一 owner 在 Codex、Cursor、Claude Code 和不同设备提交的兼容 Proposal 最终收敛到同一 canonical resource_id。
不同 owner 的卡片永不归并；endpoint identity 无法验证为同一 owner 时必须分开。
term、标题、summary 和相似度只用于候选召回，不能直接决定 canonical identity。
两台设备为同一知识对象生成不同 local ID 时，中央 receipt 分别绑定一个 canonical ID，不长期保留两份可搜索 canonical 卡，也不改写本机历史。
Sidecar 只合并同一 local_resource_id + 同一 canonical base 的兼容 pending Proposal；两个 local identity / branch 不因 semantic anchor 相似而丢失任一 binding。
同一 owner 的同名表达属于不同 domain / sense 时建立独立 card；歧义时进入 review，不能为了去重强行合并。
Playbook 正文与依赖组件正文能被明确区分；组件内容不会被嵌入生成卡的 publish payload。
同一 canonical card 演进保持固定 resource_id；不同 sense / 不同 owner 不因 surface form 相同而合并。
同一组件被 Route 1 和用户蒸馏识别时共享一个 lart/cart base 与 source binding，但分别拥有 project-scoped Route 1 aview/cview 和 owner-private User aview/cview；route claim / relation 不能替代隔离 view。
中央 method relation 只保存 `cart base + exact User cview/revision`、endpoint-scoped binding ref 或 unresolved contract；不存在 bare local_artifact_id，也不能用 bare cart 或 Route 1 cview 读取 User 组件。Artifact Manifest 只走公共 ArtifactRegistryCommand，User Route 不创建 Route 专用 Manifest transport 或 outbox。
删除 / 撤销 User claim 或 owner-private view 只收缩 User 投影与读取，不删除仍被 Route 1 使用的 lart/cart base、project view 或 source binding；反方向同理。
同一 caller 可见多个 Artifact view 时，bare lart/cart 读取必须因 selector 不唯一而 fail-closed；只有 exact aview/cview revision 加匹配 operation、view scope、grant scope、ACL/lifecycle、source binding 与 digest 的 active grant 才能读取组件正文。
Route 1 没有收录的实际方法组件仍可由本 Route 建立本机索引和 metadata-only Manifest。
Route 1 因权限、风险或不可读而阻断的组件不能被本 Route 绕过。
组件完整 content hash 变化不改变 artifact identity；旧 Playbook revision 仍固定旧 target / expected full hash。
清 cache 后可以从 durable local / canonical revisions、Evidence Ledger 和 Artifact Registry 重建索引。
upload=false 时 local_only；share=false 时可 owner-private 备份但不扩大 ACL。
card-level 显式分享只暴露被确认卡片，不暴露 Handbook 全部内容。
自动生成的新 revision 只推进 latest_owner；exact canonical confirm 推进 latest_owner_confirmed，显式 share 任一 confirmed revision 才写入对应 latest_shared[grant_id]。
local-only revision 被 owner 确认后再上传时，中央新 revision仍强制 inferred；只有 owner 对 exact canonical revision/hash 再确认才推进 latest_owner_confirmed。
确认较早 revision 只记录历史确认，不让 latest_local_confirmed / latest_owner_confirmed 倒退；恢复旧正文必须创建更高 revision。
基于较早 canonical revision 的 Proposal 只有在当前收敛规则判定可安全 rebase 时才能落到新 revision；发生语义冲突的并发分支不能静默覆盖。
owner correction / confirm 的优先级高于自动观察；中央不能自动改写 owner-confirmed 语义。
owner 可以 teach / review / correct / confirm / share / unshare / revoke / delete / delete_evidence；supersede、unshare、revoke、delete 与 delete_evidence 各有独立状态和副作用，不用一个含混 status 代替。
Owner Knowledge Command 的非终态 status、terminal receipt 与 deletion status 使用不同 schema / path；pending_draft / deleting 不能伪装成 terminal receipt，同 command id + 不同 payload hash 必须拒绝。
受限访问项目 evidence 生成的正文不能在未安全泛化和重新确认时扩大 ACL。
中央持久化完整生成卡正文，不持久化 raw chat、reasoning 或外部方法组件正文。
中央只接收通过本机准入和安全收窄的 Proposal；pending Proposal 不进入使用端搜索，也不在查询时同步触发治理。
组件 Manifest 不含绝对路径；Playbook ACL 不会自动扩大组件 view / grant。caller 即使能读取 Playbook，也必须对 exact cart/cview revision、source endpoint 的 aview revision、view scope、grant scope 和 operation-specific grant 重新鉴权。
owner 离线、组件无权限或组件缺失时，Playbook 仍可读并返回精确 availability；系统不会假装读取过组件。
local / canonical revision 分离；`proposal_payload_hash` 幂等、canonical base CAS、低 revision、并发分支和撤回都有确定语义。
owner 离线时，已中央持久化且授权的卡片仍可读取。
新设备通过 route-scoped 分页 catalog 恢复 canonical bindings、receipts、heads 和 current readable revision，再产生后续 Proposal；超过 100 张卡、标题不含检索词时也不会漏。
change-feed gap 后必须完整读取同一 catalog snapshot；snapshot 含 tombstone 与 reconciliation high watermark，删除资源不会因 gap 留在本机可读缓存。
每个 canonical revision 保存不可变完整正文；当前内容只从 named head 解析 exact revision，不创建 latest / previous 事实文件。
队友的 requested shared head / exact revision / summary / slice 均只能通过自己的 active publication grant 解析到 `latest_shared[grant_id]`，不会读到 owner draft 或其它 scope 的 revision。
grant active 时允许默认与 exact；needs_refresh 退出默认/search、只允许显式 scope+grant+exact 并返回 stale；withdrawn 对 summary/slice/exact 全部拒绝。两个 scope 可指不同 confirmed revision，任一 unshare 不影响另一 grant。
queued / leased Proposal 不写 centrally_persisted；revision、timeline、heads、Manifest、catalog/change feed 全部提交后才产生 completed receipt，User 不等待或生成 Generated search generation。
同一 deep extraction 可输出多个有界 cards；一个窗口同时出现 term + lens + method 时不会丢卡或串行重跑三次 LLM。
同一 admitted anchor 可以支持多 card type；工程只拒绝 `(anchor, card type, normalized candidate)` 同类重复，不把 anchor 全局唯一误当成单卡限制。
Conversation Inbox 原文过期后，durable Evidence Ledger 仍能显示安全依据和 source_availability=pruned；裸短文本 hash 不进入中央。
新 Inbox 缺少可信 actor / endpoint / speaker attribution 时不进入自动用户蒸馏；粘贴 / 引用他人内容不会变成 owner claim。
公共 Runtime worker 在 LLM / Effect 任一点崩溃后可 reclaim lease，重放 processing_unit 不重复卡片 revision 或错误推进 stage cursor。
Route 1 / Design / User 并发登记同一 Artifact 时 CAS 得到一个 lart/cart base、多个 claims 和彼此隔离的 route/scope aview/cview；rename 保持 base ID、copy 同 hash 产生新 base ID、前缀相同但尾部不同的大文件不被错误 mirror。
派生状态可从授权事实源、durable revisions、receipts、catalog 和 change feed 重建；Identity、LocalPolicies、workspace 和原生 transcript 不属于派生状态。
Route 1 的固定候选发现、manifest-only 发布、read-through grant、关系、full digest 和多 endpoint failover 继续使用同一公共 Registry；缺失 grant 默认 deny 并可重新授权。
AuthenticatedPrincipal、Governed Scope Directory 或 HMAC key 不可用 / 过期时 fail-closed、不推进对应 cursor，也不降级为 body 自报 owner、scope 字符串或裸 hash。
统一预算默认 `enabled=false / unlimited`；后台事件总 LLM 时间仍默认 300 秒。启用限额后，共享外层默认 endpoint 128 / UTC day、workspace 48 / UTC day，并分别为 `explicit_refresh` 保留 16 / 8 次；User 自动默认 32 calls / UTC owner-day 且另有 cycle/token 上限，显式 owner draft 独立为 8 calls / UTC day；三者不得互相冒充或绕过。
中央 owner-day 的 calls / input / output ledger 按 UTC day 跨设备聚合；启用限额后超额 Proposal deferred，不影响已提交卡片和确定性 Owner Command。不限额时 ledger、replay 和 settlement 仍执行。
同一张卡对两个 project grant 分享不同 confirmed revision，任一 unshare 只撤销目标 grant；搜索和 Handbook 不串 scope。
一台设备 revoke / delete 后，离线设备上线能从 change feed 收到 lifecycle epoch 与 tombstone；stale Proposal 无法复活卡片。
同一 Evidence Ledger claim 被多张卡引用时，删除一张卡不会误删其它卡的依据；显式删 evidence 会把所有依赖卡置为 needs_refresh。
delete / delete_evidence 的 terminal receipt 不冒充所有离线 endpoint 已物理清除；DeletionStatus 持续展示 pending / unreachable，endpoint 上线执行 purge directive 并 acknowledgement。
review_required Proposal 可分页查询，并通过 principal + `proposal_payload_hash` + receipt cursor CAS 选择 bind existing / create new sense / submit revised / discard；原终态 receipt 不改写，review payload 可按 retention 删除。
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
  -> learning-plan.md 已被 Route 1 收录时复用同一 lart/cart base，不创建基座副本；User 仍使用独立 owner-private aview/cview。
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

必须验证 ACL 预过滤发生在中央 LLM 前，LLM 只能引用 top K resource_id；返回结果正确展示 owner、card type、revision、confirmation_state、maintenance_state、scope、边界和未读取事实。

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

## 20. 已确认的最终决策

以下决策已经进入最终实现口径：

1. `user_distillation` 的核心从“AI 协作方法”扩展为“降低人与人协作摩擦的个人工作知识沉淀”；AI 只是来源和使用端之一。
2. 正式产物拆成 `User Lexicon Entry`、`User Judgment Lens`、`User Method Playbook`、`User Collaboration Protocol` 四类卡片。
3. `User Collaboration Handbook` 只是派生入口，不建立完整用户画像，也不默认全量加载。
4. “世界观”只收录为 domain-scoped Judgment Lens；不推断人格、心理、政治 / 私人价值观。
5. 不再使用“统一两个窗口”作为所有卡片门槛；不同 claim type 使用不同 evidence policy。
6. 团队可见卡片必须 owner-confirmed 并逐卡显式发布；`distill_enabled` 继续默认关闭并只控制自动聊天蒸馏，owner 显式 teach / correct / confirm 不依赖它。
7. 正式卡片是生成资产：本机保存完整 durable revisions；upload 允许时中央 owner-private 保存完整正文，share 只控制 ACL 扩大；这不适用于卡片引用的外部组件正文。
8. Expertise Lens、人员问题路由和能力排名不属于本 Route；不在本次 schema / Effect 中留下空壳。
9. Method Playbook 到 skill / capability 的提升属于另一条显式资产治理产品链，本 Route 不生成 promotion suggestion。
10. 本 Route 不新增事件名、不新增 Native Hook、不新增个人权限字段；原始聊天和 LLM reasoning 不进入正式卡片或中央服。
11. Playbook、Method Component、Method Component Ref 和 Evidence 是四层对象：中央保存完整 Playbook，但组件默认只保存 Manifest 和接口关系。
12. 用户蒸馏必须能独立发现和索引实际引用的方法组件，不能把 Route 1 是否收录当作前置条件，也不能因此扫描所有 md；发现后必须建立 user_distillation + owner-private exact view。
13. 所有 Route 复用同一个 Local Artifact Registry；同一外部资产共享一个 lart/cart base、source binding 和 full version，同时按 route + governed scope 建立隔离 aview/cview。本 Route 使用 `method_component_ref` claim 和 owner-private User view，不制造第二个 base identity，也不继承 Route 1 project view ACL；中央 relation 只用 `cart + exact User cview/revision`、endpoint-scoped 或 unresolved typed ref，不保存裸 local ID / bare cart。读取 capability 还必须固定 source endpoint 的 exact aview/revision，并分开携带 view scope 与 grant scope。
14. 共享方法不等于共享依赖文件；组件不可用时必须显示权限 / 在线 / stale 状态，并通过 substitution contract、访问申请或停止执行来降级。
15. 自动历史接管默认只读取 adoption boundary 之前最近 30 天；该边界只限制原始聊天，不限制正式卡片寿命，更早材料只能显式导入。
16. 用户蒸馏不重复实现 Hook、Conversation Inbox、跨 Agent Resolver、adoption、backfill / catch-up、logical cluster repair、长时静默或后台队列；这些能力由 `conversation_governance.v6` 统一提供。
17. 用户蒸馏必须使用“工程预检 -> 默认 3 个 projection 的 batch triage -> evidence ledger -> 有条件 deep extraction”的成本漏斗；后台 300 秒事件时限始终生效。共享 endpoint 128 / workspace 48、`explicit_refresh` 保留 16 / 8 与 User cycle / token / UTC owner-day 额度完整保留但默认关闭，可由统一 CLI 开关实时启用。
18. 来源身份跨 Route 共享，但处理结论按 Route 隔离：设计演进的 processed hash / negative cache 不能代替用户蒸馏证据和 cursor。
19. “能抽取”不等于“值得治理”：候选必须通过 Work Scope、Owner-specific、Future Use、Reuse Horizon、Actionability、Transfer & Safety 六道准入闸门。
20. 自动准入只接受 product / technology / art / production_collaboration 工作域；生活、私人、通用人物信息和抽象人生观不存在兜底类型。
21. source workspace 与 governed work scope 分离；无关项目经验必须具备 current-work application、跨任务重复或 owner 显式 transfer，且完成安全泛化，才能正式化。
22. 分享稿、汇报、文案、案例编排等一次性内容生产默认拒绝；只有其背后跨任务稳定的方法可以另建卡片候选。
23. 专业属性可能成立但 future use / scope / transfer 不足的材料只形成 90 天本机 unbound_work_candidate；到期无补证自动清理，永不上传。
24. 四类卡在本机达到各自证据门槛后都先形成 owner-private inferred durable local revision；candidate 不能被直接 confirm。local identity / revision 永久独立于 canonical identity / revision，中央只通过 User Knowledge Change Proposal + terminal receipt 建立 binding，不接受客户端直接覆盖中央当前版本。
25. canonical 归并只允许发生在 identity 服务确认的同一 owner 内；不同 owner 永不自动合并，owner 是 User Knowledge Card 身份边界的一部分。
26. 中央按 owner + card type + governed scope / domain + semantic anchors 取得 top K 候选，再判断 new / evolve / duplicate / new_sense / conflict；supersede 额外要求 verified owner explicit correction。语义字段只用于召回，不直接生成 resource_id 或 lifecycle 动作。
27. 中央 revision 维护依赖公共 Generated Asset Repository / Proposal Engine，不依赖 Design Route；复用 proposal idempotency、canonical base CAS、terminal receipt、review resolve / discard、change feed、完整 revision、并发分支和含 tombstone / high watermark 的分页恢复，同时由 User strategy 实现 `latest_owner`、`latest_owner_confirmed` 与 grant-scoped `latest_shared`。
28. Proposal 只携带经过准入和脱敏的候选卡正文 / delta、逐 scope ACL / lifecycle attestation、device-scoped coverage digest、count 和 mode；scope 唯一来自 manifest applications 与一一对应的 attestations，envelope 不重复 scope authority。raw chat、source HMAC、完整 evidence、source locator、rejected / unbound candidate 永不进入中央。
29. 每个正式 local / canonical revision 保存不可变完整正文；当前视图只由 local / canonical named head 解析，不创建 latest / previous 事实文件，也不能为控制存储增长删除正式历史。
30. User Route 依赖公共 Conversation Runtime、Generated Repository / Proposal Engine、Artifact Registry、中央治理、权限 heads、恢复和搜索；任一关键能力不可用时 Route fail-closed。
31. 正式 evidence 使用本机 durable Evidence Ledger 和 HMAC source digest；14 天原文清理后仍可解释依据，粘贴 / 引用他人内容不成为 owner claim。
32. governed work scope 只能引用工程 Governed Scope Directory 中有 ACL 事实源的 owner / project / team / organization / role / project-family scope；每个 attestation 固定 expected ACL version / observed lifecycle epoch 并逐 scope CAS，scope 缺失或 stale 时保持 unbound / review，不能让 LLM 发明字符串或静默丢 scope。
33. Reset 只处理本插件派生状态；Identity、LocalPolicies、workspace 和原生 transcript 保持不变。
34. User Knowledge Card 只有一个随机 `local_resource_id` 和一个可空 `canonical_resource_id`；外部 Artifact 只有一个 `local_artifact_id`，不再维护 card_id / 第二套本机 resource ID。
35. `latest_shared` 是按 publication grant 映射 exact revision 的 head map，不是单一全局指针；不同 project / team 可以安全分享不同 confirmed revision，active / needs_refresh / withdrawn 使用固定读取矩阵。
36. `distill_enabled` 首次开启、重开以及 policy 已开启后新启用 / 重启用 workspace 都由 policy revision + workspace generation + service_reconcile 建立独立 adoption epoch；本方案选择“重开即重新授权最近 30 天”，并通过 durable ledger 跨 binding 去重。
37. confirm / share / unshare / revoke / delete / delete_evidence 使用已认证、幂等、CAS 的 Owner Knowledge Command status + terminal receipt / deletion status / change feed，不借 Proposal LLM 或事件 payload 偷做控制面。
38. AuthenticatedPrincipal 与 Governed Scope Directory 是 Route 注册前的硬前置；全局 token、body 自报 owner、scope 字符串或 stale ACL 均 fail-closed。
39. 本机与中央 LLM 始终限制单请求 output、batch、cards 数和字段长度，并在调用前原子 reservation / 调用后 settle。累计 calls/input/output 额度由统一开关控制，默认 unlimited；启用后 User 自动蒸馏 32 calls / UTC owner-day、cycle/token 上限和显式 owner draft 独立 8 calls / UTC day 分账，共享外层仍统一计费。本机额度是 device-local，中央 owner-day 按 UTC 跨 endpoint 聚合。额度与 deadline 分别形成 quota / deadline typed retryable；中央 Proposal 永远使用 `phase=retryable`，没有额度专用 phase。
40. User `state.db` 使用 schema 13，Admission 只接受 `user_work_anchor_admission.v5`；processing relation index 将删除命令与非终态 replay 副本绑定，binding receipt cursor 负责无序回执 CAS。terminal / commit 后立即压缩语义 payload，异常副本最多保留 14 天，删除与 TTL 清理都执行 secure SQLite checkpoint。
