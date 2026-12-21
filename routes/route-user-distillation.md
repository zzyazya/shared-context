# 用户蒸馏 Route

> `route_scope=user_distillation`
>
> 当前实现：`shared-context/src/shared_context/plugin/user_distillation/`
>
> 中央治理：`shared-context/src/shared_context/central/user_knowledge.py`、`user_handbook.py`
>
> 事件与历史公共底座：`确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md`

本文只定义 Route 3 的治理对象、抽取门槛、权限和消费方式。事件生产、跨 Agent 历史发现、游标、window governance slice、lease、retry、长时静默和后台调度由公共 `ConversationGovernanceRuntime` 负责，Route 3 不重复实现。

## 1. 产品目标

Route 3 把 owner 在真实工作中形成的隐性知识，沉淀成可检索的 `User Collaboration Handbook`。它不是“从 owner 聊天中收集技术观点”，也不是项目知识、完整人格画像或基础模型已经掌握的通用教程。

它提供两类产品能力：

1. **人物语义解释器**：当协作者或 Agent 遇到 owner 的特殊词语、判断、话术或行为信号时，能够解释“他在这个语境中想表达什么、为什么、接下来应该怎样做”。`Lexicon / Judgment / Protocol` 服务于这一能力。
2. **个人能力复用器**：把 owner 真正掌握并稳定使用的方法，沉淀成别人能够执行的步骤、分支、质量门和失败处理。`Method Playbook` 服务于这一能力。

它只回答四类问题：

| 卡片 | 灵魂问题 |
|---|---|
| `User Lexicon Entry` | 他口中那些词典解释不足、跨领域借用或被重新定义的表达，在工作语境中具体是什么意思？ |
| `User Judgment Lens` | 他判断产品、技术或美术方案好坏时看什么信号，如何权衡，什么情况例外？ |
| `User Method Playbook` | 他解决一类问题时通常怎样做，何时分支，怎样判断已经做够？ |
| `User Collaboration Protocol` | 和他提问、反馈、澄清和确认时，怎样减少误解和返工？ |

系统追求低心智下尽可能高的有效覆盖，不要求每张卡逐字代表 owner。只要证据足够，系统可以自动形成标记为 `inferred` 的正式卡，并在后续证据、修正和冲突中持续收敛。

## 2. Route 2 / Route 3 边界

Route 2 围绕**持久设计对象**组织当前方案和演进原因；Route 3 围绕**人**组织沟通解释和可复用能力。材料来自 owner 的聊天，不代表内容就属于人物蒸馏。

必须执行两个反事实判断：

1. **替换人物**：把当前 owner 换成另一个项目成员，这条信息是否仍然成立？如果仍成立，它通常是项目方案、团队规范或通用知识，应进入 Route 1/2 或留给基础模型。
2. **替换项目**：把“共享上下文”换成另一个产品或任务，这条信息是否仍能帮助别人理解、预测或复用这个 owner？如果能，才可能进入 Route 3。

| 材料 | 归属 |
|---|---|
| “事件源不应和 Route 耦合” | Route 2：当前系统的架构原则。 |
| “当前 Route 为什么改成长时静默事件” | Route 2：设计演进和修改原因。 |
| “他说文档没有‘心流’/‘呼吸感’/‘工程味’是什么意思” | Route 3 Lexicon：人物特有表达。 |
| “他判断后台能力时如何权衡及时性和交互干扰” | Route 3 Judgment：跨场景判断顺序。 |
| “共享上下文怎样提取跨 Agent 任务” | Route 2：产品能力设计。 |
| “他通常怎样梳理一个复杂功能的开发任务” | Route 3 Method：人物可复用方法。 |

Route 3 可以保存 Route 2 Artifact/Note 的 exact ref 作为来源案例，但不能复制当前方案正文。一个项目细节只有在跨 episode 聚类后能够证明人物具有稳定、可迁移的特殊含义、判断、做法或协作信号时，才允许升维为人物卡。

`User Lexicon Entry` 尤其不能变成技术名词纠错表。“事件”与“钩子”的区别如果只是当前方案的小范围技术边界，同事不会为了理解某个人而查询它，应由 Route 2 解释。Lexicon 的典型目标是“心流”“呼吸感”“工程味”这类跨项目、跨语境、词典释义不足以代替 owner 含义的表达。

## 3. 什么值得抽取

一条画像只有在未来能改变协作者或 Agent 的理解、判断或行动时才有价值。

优先抽取：

- owner 特有的术语含义、观察信号、正反例和误解边界；
- owner 反复使用但词典释义不足的短语、隐喻和工作话术，例如技术里的“工程味”、美术里的“呼吸感”、产品里的“顺”、协作里的“心流”；例子不是白名单；
- owner 的纠偏句式和边界句式，例如“不是 X，是 Y”“不要让某角色做，另一个角色应该做”“旧的不用就删”“先停一下”；这些要抽象为术语、判断、协议或方法，而不是因为发生在当前项目里就全部丢弃；
- 面对某类问题时稳定使用的判断标准、取舍方式和例外条件；
- 可复用的动作顺序、比较方法、决策分支、停止条件和质量门；
- 会改变协作者提问、反馈、暂停、继续、授权修改或确认方式的稳定约定；
- owner 没有明确总结，但在完整工作过程中实际展示出来的方法；
- 在多个独立工作片段中重复出现的相似流程或习惯。

三个沟通类卡片必须能够转换成真实使用动作：

- Lexicon：听到这个词后，怎样按当前语境解释，应该检查或修改什么，何时需要澄清；
- Judgment：看到哪些信号可以预测 owner 的判断，信号如何排序，什么情况允许例外；
- Protocol：听到某种话术或观察到某种协作信号后，应该继续、暂停、只解释、直接执行还是先澄清。

Method 必须能够被别人拿来执行，而不是只总结一个正确观点。它可以来自单次完整展示，也可以来自多个 episode 的重复行为，但必须说明问题类型、步骤、分支、质量门、失败处理和停止条件。

直接拒绝：

- “重视质量”“喜欢优化”“做事认真”等空泛标签；
- 人格、心理、政治、私人生活、情绪、能力评分、效率和绩效判断；
- 当前任务状态、一次性交付、临时 workaround 和聊天流水账；
- 通用教程、行业常识、Agent 自己提出但 owner 未采用的建议；
- 只是在当前项目中成立的技术原则、局部设计细节、团队规范和文件正文；它们分别属于 Route 1/2 或 Artifact；
- 删掉用户名后只剩普通技术常识，且没有 owner 特有阈值、顺序、例外或做法的内容；
- 找不到一个自然的未来查询，只能生造“某人如何看待某个项目小细节”的内容；
- 只对无关项目成立、无法安全泛化或没有未来迁移价值的内容。

“只出现一次”不等于“一次性”。一次完整展示的稳定工作方法可以有价值；重复出现的临时任务动作仍然没有价值。

### 3.1 Lexicon 的标准形态

Lexicon 的核心判断不是“这个词是否技术上特殊”，而是“同事听到 owner 这句话时是否会自然问：他到底想表达什么，我接下来应该怎么做”。一张 Lexicon 可以只有一个语境义项，也可以包含多个语境义项；多个义项必须共享同一个 owner-specific 核心含义。下面用“心流”展示卡片形态，但工程不依赖这个固定词：

| 语境 | owner 含义 | 转换成行动 |
|---|---|---|
| 技术设计文档 | 阅读路径连续、结构有推导、不跳跃，读者不用反复回看才能连接上下文。 | 检查章节顺序、概念前置、转场和局部信息是否打断整体理解。 |
| 产品页面 | 用户进入后能自然理解当前状态、可执行动作和下一步，不因信息或操作断点迷失。 | 检查信息层级、默认路径、反馈、操作中断和不必要确认。 |
| Agent 协作 | 工作过程连续，不被重复提问、重复验证、无关配置和上下文重建打断。 | 优先复用已确认事实，只在风险、权限或关键歧义处提问。 |

卡片还必须说明：常见误解、近似但不等价的表达、正反例、语境选择信号，以及必要时应问的澄清问题。不能把“心流”简化成“流畅”“好看”或“简洁”。

当前工程口径：

- 如果 owner 明确解释某个词、短语或话术的个人含义、误解边界或行动翻译，单 episode 可以形成 `User Lexicon Entry`；
- 如果只是当前方案里的技术边界纠正，例如“事件”和“钩子”的局部定义差异，默认归 Route 2；
- 如果短语同时带有质量判断，优先建 Lexicon，再在 `action_implications` 中描述它如何影响文档、产品、代码或协作动作；
- 如果只是普通形容词，没有 owner-specific 核心含义、行动翻译或澄清价值，则拒绝。

## 4. 准入闸门

候选必须通过以下闸门。`Real Query / Person Difference / Action Delta / Route Non-duplication` 是正式卡硬门，不能由高置信度补偿。

| 闸门 | 判断问题 |
|---|---|
| Work Scope | 是否属于产品、技术、美术或生产协作的专业工作？ |
| Real Query | 能否写出至少一个同事会自然提出、且目的是理解或复用这个人的未来问题？ |
| Person Difference | 是否体现 owner 特有的含义、信号优先级、阈值、顺序、适配、例外或做法，而不只是正确常识？ |
| Cross-context Value | 脱离当前消息和当前项目对象后，是否仍能帮助理解或复用 owner？ |
| Action Delta | 知道它以后，协作者或 Agent 的解释、判断、执行、澄清或反馈是否会发生具体变化？ |
| Route Non-duplication | 它是否不能被 Route 1/2 的项目事实、当前方案、演进说明或基础模型常识完整替代？ |
| Useful Structure | 是否具备所属卡片要求的语境、信号、步骤、分支、质量门、停止条件、例子或澄清问题？ |
| Transfer & Safety | 是否能去除受限项目事实，并明确适用边界？ |

结果只有三种：

- `admitted_work_candidate`：进入 Evidence Ledger，达到门槛后生成正式卡；
- `unbound_work_candidate`：像工作知识，但用途、范围或迁移依据不足，只在本机暂存并自动过期；
- `rejected`：不进入画像，写入版本化 negative cache，避免重复花费 LLM。

工程规则只负责安全边界和明显噪音，不用固定词表决定最终语义。历史预筛必须保留低置信但可能有价值的材料给 LLM，避免因不同人的表达习惯而大面积漏召回。

正式化前还要执行一个简单的删除测试：**删掉 owner 名字后，如果卡片只剩普通教程或当前项目设计说明，则不发布为人物卡。** Method 可以是领域专用能力，但仍必须有可靠的个人归属和可执行增量。

## 5. 来源与公共历史能力

首次启用 workspace 后，公共 Runtime 自动发现当前设备上能够确定关联到该 workspace 的不同 Agent 历史。Route 3 与 Design Route 都使用 30 天 lookback，但各自拥有独立 triage、projection、cursor 和治理结果。每个 safe Projection 成功 commit 后，Runtime 沿同一个冻结 window slice 立即续接下一页；它只复用已绑定 Source / locator，不重新扫描 Agent 历史，也不等待低频 reconcile。源快照瞬态异常只延后后续页，不回滚已经写入的 Evidence 或卡片 Effect。

Route 3 不应只依赖聊天中的明确自述，还可以使用两类受控证据：

- 对话证据：owner 指令、纠正、取舍、跨 turn 工作顺序，以及多 episode 重复出现的行为；
- 工作产物证据：能够可靠归属为 owner authored/maintained 的技术文档、任务材料、方案、变更记录和受治理 Artifact。

工作产物只能证明“owner 创建或维护了这套内容”，不能自动证明其中所有团队规则、Skill 或项目流程都是个人习惯。项目强制规范默认属于 Route 1/2；只有 owner 主动选择、反复采用、改造或加入个人质量门的部分，才成为 Route 3 候选。

证据规则：

- 只有 authenticated owner 消息可以成为主证据；
- assistant final、summary 和有限上下文只能解释 owner 在回应什么，不能独立证明 owner 的方法；
- 粘贴、引用同事、角色扮演和分析他人观点不能冒充 owner claim；
- Artifact 必须有可靠 author/maintainer 或 owner 行为归属；仅位于 owner 当前 workspace 不构成个人归属；
- 原始聊天正文不上传中央，中央只接收安全卡片正文和有界 evidence attestation；
- 同一会话在 Codex、Cursor 或 Hook 中出现多份表示时，公共逻辑集群负责去重；
- 同一长会话可以按可靠活动周期形成多个 durable `work episode` 边界，不能因为属于同一个聊天窗口就永远只算一次证据；该边界是工程上可审计的近似，不声称已经完成工作阶段的语义切分。

公共 `window_governance_slice` 与 Route 3 `work episode` 是两层身份。若长静默事件声明 `conversation_slice_available=false`，本 Route 只保留 no-op / coverage，不扫描 sibling window，也不把一次空静默计作 Evidence：

```text
window governance slice = 权威窗口 / source / logical cluster + activity generation + 冻结 cursor range
work episode             = canonical logical cluster + durable episode boundary ref
episode slice ref        = work episode 内部为控制输入大小形成的工程 safe slice
```

window slice 只决定某窗口这次可读取到哪里；它不能直接证明一次独立人物行为。一个 window slice 内的多个 safe slice 仍是同一个 work episode，同一 cursor 的重复静默也不能增加 Evidence 独立性。当前 Runtime 以可靠窗口的 activity generation + silence period 作为在线 episode 边界；历史回补则以 canonical logical cluster + source generation 作为保守边界。Route 3 在这些 episode 之上做候选和卡片的语义聚合，不自行按 chunk 重写 episode 身份。逻辑集群后续发生 alias repair 时必须用 durable boundary ref 重算，不能把同一次工作虚增成多份证据。

可靠窗口恢复活跃时，只归还该窗口尚未提交的 Projection；已经提交到 Evidence Ledger 的 claim 永不删除。其他静默窗口继续抽取，已经脱离窗口原文的 candidate/card 聚合也继续。匿名 unknown 无法归窗时才对 workspace fail-closed。

## 6. 证据门槛

owner 明确自述不是必要条件。正式化规则如下：

| 卡片 | 证据门槛 |
|---|---|
| Lexicon | 明确解释可以单 episode 正式化；否则至少跨两个独立语境出现，并能抽出稳定核心含义和语境义项。一次项目术语纠正不能自动成为人物词典。 |
| Judgment | 明确表达了信号、权衡和例外时可以单 episode 正式化；否则需要多个独立判断 episode 证明稳定优先级。 |
| Method | 一个完整 demonstrated workflow 已包含步骤、分支/失败点、质量门和停止条件时可以正式化；不完整动作需要跨 episode 聚类补齐。 |
| Protocol | owner 明确说明协作含义时可以单 episode 正式化；否则需要重复出现的话术/行为信号和 owner correction，证明推荐响应不是一次性任务指令。 |

`observed_pattern` 不能被工程层自动改写为 `demonstrated_workflow`。证据不足时保留候选或返回 unknown，不为提高产量制造空壳画像。

跨窗口聚类必须发生在“这是一次性任务”终局拒绝之前。单条“先对齐”“先停”“我只是问原因”可以暂存为低成本协作信号；多个独立 episode 出现相同含义后，再形成 Protocol。不能因为每条消息单独看都像当前指令，就永远失去人物模式。

## 7. 深度抽取与有用性门槛

Admission 只决定“值得继续看什么”；Deep Extraction 负责生成卡片。每张卡还要通过自己的结构门槛：

| 卡片 | 最低有用结构 |
|---|---|
| Lexicon | owner 表达 + 跨语境核心含义 + 语境义项/选择信号 + 正反例/常见误解 + 行动翻译 + 澄清问题 |
| Judgment | 决策问题 + 已排序判断信号 + 权衡方式 + 例外条件 + 正反案例 + 对协作者行动的影响 |
| Method | 问题类型/目标 + 适用与不适用条件 + 有序步骤 + 决策分支 + 质量门 + 失败模式 + 停止条件 + 个人归属依据 |
| Protocol | 话术/行为触发信号 + owner 在该语境中的意图 + 推荐响应 + 不应做什么 + 失效条件/澄清方式 |

禁止用“需要 owner 进一步解释”“暂无，等待更多证据”之类占位文本补齐正式卡。一个批次中单张卡不合格时只过滤该卡，保留同批其它有效卡；整批为空是正常治理结果，不为凑产物重复调用 LLM。

Deep 为每个 Admission 生成卡片或返回带 `admission_alias` 的明确拒绝原因。工程层只提交有卡片或被明确拒绝的 anchor，遗漏项进入后续独立 Deep 子任务。多个 Admission 合并为同一张卡时，每个有依据的 Admission 都算已处理。

正文必须区分 `transferable_application_contexts` 与 `origin_examples`：

- `transferable_application_contexts` 用于 Handbook 搜索，描述脱离当前项目后仍适用的领域、问题和工作场景；
- `origin_examples` 保存“共享上下文”“用户蒸馏 Route”等来源案例和 exact ref，只用于解释证据与边界，不进入一级搜索词，不能主导人物卡标题、摘要和召回。

当前实现已经 clean cutover：卡片、Proposal、中央 revision 和本机/中央索引只使用 `transferable_application_contexts` 与 `origin_examples`，不再读取、双写或迁移旧 `application_contexts`。来源项目词不能因为频率高就主导人物卡搜索投影。

近重复候选只有在 work domain 相同、card type 有交集，并且 label / semantic terms 足够相似，或“未来同事问题”具有稳定语义重叠时才收敛。身份比较的是未来问题和会改变的行动类型，不是某次 LLM 取的标题；不同方法、不同义项或不同适用边界不能为了减少卡片数量而宽泛合并。

### 7.1 本机正式卡与中央发布门

Deep Extraction 采用召回优先：结构完整但证据仍偏窄的卡可以形成本机 formal revision，供 owner 使用并继续累计；这不等于它已经值得进入团队中央 Handbook。提交 Proposal 前必须再经过独立发布门：

| 卡片 | 中央发布条件 |
|---|---|
| Lexicon | 个人化含义有完整显式证据，或在至少两个独立逻辑会话/工作语境中稳定出现。 |
| Judgment | 默认要求至少两个独立逻辑会话中的相同判断模式；只有高置信、结构完整且明确跨场景的显式原则可以单次发布。 |
| Method | 至少一个完整的 owner 明确方法或 demonstrated workflow，并具有脱离来源项目仍成立的应用场景；残缺动作继续本机累计。 |
| Protocol | 明确长期协作契约，或至少两个独立逻辑会话中出现相同触发和推荐响应。 |

共同硬门槛包括：真实自然查询、人物差异、可描述的行动增量、不能被 Route 2/current spec 完整替代、迁移安全、`clean + active` 和最低置信度。`person_difference / cross_context_value / useful_structure` 可以被后续重复证据补齐；`real_query / action_delta / route_non_duplication / transfer_safety` 不能被“低心智自动放行”绕过。

自动抽取分别记录材料来源 `claim_basis` 和复用依据 `reuse_basis`。后者默认为 `single_case`。单次发布必须有与卡片类型匹配的证据，分别为本人界定的 `personal_meaning`、明确的 `explicit_principle` 或可独立迁移的 `complete_workflow`。用户同意当次方案、持有材料或模型列出多个假设场景都不足以单独证明长期适用。独立会话按合并别名后的 logical conversation cluster 计算。同一聊天的多个片段只计一次。

缺少个人差异、跨场景价值或结构的候选先积累证据。再次提炼时，最多比较三个其他独立会话中已授权的候选关键词和未来问题。历史信息只用于比对，不回读原始聊天。缺少真实问题、行动增量、知识归属或迁移安全的片段不能靠重复累加放行。

每个自动版本记录 `central_publication_gate` 的版本、结果、原因、独立会话数和假设场景数。质量未达标的卡片进入 `quality_hold`，保留本机内容和证据，等待新材料形成下一版本。`local_only` 用于暂未启用上传的版本。后台补传自动卡时检查原版本、当前清单和有效证据，旧版审核未通过的记录也会转入 `quality_hold`。本人主动教授或更正的版本沿用显式操作流程。升级不会撤销或重写已经发布的历史版本。

## 8. 标准治理链

```text
授权的 Agent 历史 / 当前窗口增量 / 可归属工作产物
  -> 公共历史预筛或签名 window governance slice
  -> 不越过冻结 high-watermark 的安全投影
  -> 低成本人物信号暂存
  -> 本机跨窗口、跨 Agent、跨 work episode Evidence 语义聚类
  -> Route 1/2 / 通用知识 / 人物知识归属判断
  -> Route 3 人物价值闸门
  -> 本机 Evidence Ledger + work episode
  -> 按 owner + candidate/card identity 串行集合并集、达到证据门槛
  -> Deep Extraction
  -> 卡片结构、真实查询、行动增量与安全门槛
  -> 本机不可变 formal revision
  -> 中央发布价值门（不通过则 quality_hold 继续累计）
  -> User Knowledge Change Proposal
  -> 中央同 owner canonical 归并与跨项目人物抽象
  -> 自动发布到 owner-team Handbook scope
  -> 本机 / 中央 Handbook 索引
  -> 权限过滤、候选召回、rerank
  -> exact selector 读取
```

本机先在同一个 `owner_user_id` 内归并本 endpoint 的不同 Agent、窗口和 work episode Evidence。Evidence refs 必须在同一事务做集合并集；同一 candidate/card identity 使用 durable keyed lease，重新读取完整 Evidence 后再 Deep / CAS 写 revision，避免两个窗口并发时最后写入者丢掉另一份证据。不同 candidate 可以并发。

中央只归并不同 endpoint 提交的同 owner 兼容候选，不替代上述本机聚合。不同 owner 永不自动合并。中央 LLM 负责 `new / evolve / duplicate / new_sense / conflict / supersede / reclassify` 语义判断，并在不丢失证据边界的前提下把多个项目案例收敛为人物的稳定含义、判断、方法或协议；工程层负责 owner、Scope、revision、hash、CAS、幂等和 ACL。

中央审核在一次模型请求中给出另一个可用任务、行动变化和适用边界。审核内容仅供本次判断，不作为实际发生过的证据。缺少审核字段或个人知识投影不完整时保留提案，按退避时间重试。中央还会执行三项检查。

1. **Route 重复复核**：如果候选只是在复述项目设计或团队规范，拒绝人物发布，并保留 Route 1/2 exact ref；
2. **跨项目升维**：把项目名、Route 名和局部实现降为来源案例，标题、摘要和搜索投影表达可迁移的人物知识；
3. **人物增量复核**：如果合并后只剩基础模型已经知道的正确常识，且没有 owner 的特殊阈值、顺序、例外或做法，则不进入 Handbook。

## 9. 默认共享与 Route 权限

Route 3 的正式画像默认团队共享，不按项目的 private/public 治理状态决定访问权，也不要求逐卡 share 或 owner 确认。

中央为每个 owner 建立唯一 `owner_team_handbook` Scope：

```text
primary scope type: owner_team_handbook
transfer basis: route_team_publication
access principal: team:{team_id}
subject: owner_user_id
```

`distill_enabled` 同时是 Route 3 的低心智总开关：

| 状态 | 自动治理 | 非 owner 搜索和精确读取 | owner 自己 |
|---|---|---|---|
| `true` | 允许发现、蒸馏和提交；clean 正式卡自动获得团队 Handbook grant | 允许 | 可搜索、读取、修正和删除 |
| `false` | 不领取新的自动聊天治理任务 | 立即拒绝；已经拿到的旧 selector 也失效 | 历史卡仍可读取和管理 |

重新开启后不要求逐卡重新分享，原团队卡和 selector 恢复可消费。Sidecar 注册 owner endpoint 时会把本机当前开关重放到中央，避免中央重启后权限状态丢失。

`route_enabled` 是整个 Route 框架的运行开关，不是 Route 3 的对外可见性开关。`upload_enabled + team_broker_enabled` 仍控制是否能够把正式卡提交中央；中央不可用时本机卡可以供 owner 使用，但不能伪装成团队已共享。

项目治理状态 `private/public` 只描述项目状态和 Route 行为，不等于访问权限。真正的访问边界由 authenticated identity、team membership、Route 3 开关和 Governed Scope Directory 决定。

## 10. 方法卡与外部文件的边界

Method Playbook 可以描述一个完整方法，并引用学习计划、workflow、模板或工具，但卡片默认共享不等于这些文件正文也共享。

```text
Playbook：上传安全泛化后的步骤、分支、质量门和组件接口。
Artifact：只登记独立 identity、摘要、digest、view 和授权状态。
文件正文：保留在 owner 设备，除非 Artifact 自己取得独立授权。
```

Route 1 已登记该文件时复用同一个 `lart/cart` base 和 source binding；未登记时 Route 3 可以从真实引用建立 Artifact，但不能扫描整台设备寻找同名 Markdown。Route 3 卡片使用团队 Handbook Scope，组件 Artifact 仍使用自己的隔离 view 和 grant，两者权限不得取并集。

使用端解析方法步骤时，必须明确返回：

- 组件可用且有权：返回 exact selector；
- owner 在线但无权：`needs_permission`；
- owner 离线：`owner_offline`；
- 未绑定或缺失：返回组件契约和替代要求，不猜文件内容。

## 11. 卡片状态与 Owner 控制

卡片正文采用不可变 revision。以下状态彼此独立：

```text
confirmation: inferred | owner_confirmed
maintenance: clean | conflict | needs_refresh
lifecycle: active | superseded | revoked | deleted_tombstone
central binding: quality_hold | local_only | pending | bound | conflict | rejected
```

普通产品流程不需要 owner 确认；`owner_confirmed` 即使存在也只是某个 exact revision 曾被审阅的审计事实，不参与正式化、上传、团队共享或消费门槛。

Owner 可以自然语言 teach/correct，也可以 review、revoke、delete 或删除 evidence。修正产生新 revision，不覆盖旧正文；删除 evidence 会把所有依赖卡置为 `needs_refresh`。Route 3 不对外提供逐卡 share/unshare 产品流程，团队可见性统一由 `distill_enabled` 控制。

## 12. 搜索与消费

中央 Handbook 使用 `user_collaboration_handbook_index.v11`，本机 Handbook 使用 `local_user_handbook_index.v6`。索引只保存有界召回字段，不复制完整卡片正文；完整正文始终从 exact Generated revision 读取。

搜索顺序：

```text
当前权限分区过滤
  -> owner / card type / domain / problem / question / application context 召回
  -> 有界候选 rerank
  -> 当前 Route 权限、grant、revision/hash 和 lifecycle 复核
  -> 返回闭合 user_handbook_read_selector.v1
```

Agent 不能根据标题或 resource id 自行拼读取参数。中央不可用时 owner 可以消费本机正式卡，但结果必须标记 `partial / central_freshness_unverified`；队友不能把 owner 本机卡当成已经中央共享。

Handbook 消费的默认产品不是“把卡片原文展示出来”，而是结合用户当前提供的话术、行为和问题，完成四类受控解释：

| query intent | 应返回什么 |
|---|---|
| `interpret_expression` | 当前表达最可能的 owner-specific 含义、语境选择依据、常见误解、建议行动和必要澄清；不能脱离证据模仿 owner 发言。 |
| `understand_judgment` | owner 会优先观察的信号、权衡顺序、例外和当前材料尚不能证明的部分。 |
| `apply_method` | 可执行步骤、分支、质量门、失败处理、停止条件，以及依赖组件的 exact selector/缺失状态。 |
| `collaborate_with` | 当前话术或行为信号代表的协作意图、推荐响应、不应采取的动作和失效条件。 |

这四项是 Handbook 数据面的 query intent。使用端顶层 Consumption capability 与其不是一一同名映射，而是由 Adapter 根据当前交付目标选择一个有界的 intent 组合：

| Consumption capability | 生命周期与结果 |
|---|---|
| `explain` | 一次性解释术语、判断、方法或协作约定。 |
| `apply` | 一次性把成员方法落实到当前计划或实现。 |
| `review_against` | 一次性依据成员方法检查当前方案、代码或沟通材料。 |
| `generate_from` | 一次性生成 Checklist、模板或其它派生产物。 |
| `activate_lens` | 仅在用户明确要求跨后续回合持续使用时建立任务级 Professional Lens。 |

前四项形成一次性 Evidence Binding 和 Consumption Envelope，不创建 Mode；`activate_lens` 必须与唯一合法的 Professional Lens `activate` command 同时出现。Route 3 使用端把完整任务解释与 Handbook 检索输入分开，并在每个 Checkpoint 提交一个闭合对象。以下是一次合法的 `broad` 查询：

```json
{
  "schema": "assist_team_method_focus.v3",
  "focus_mode": "broad",
  "identity_value": "",
  "retrieval_query": "Review 清单：目标覆盖、证据与结论对应、安全回退"
}
```

每个涉及 Route 3 的 Checkpoint 只处理一个具体成员和一个 focus：

| focus mode | 使用语义 |
|---|---|
| `none` | 本轮不发起新的 Route 3 查询，或只复用 Aggregate 中已经绑定且对当前用途有效的 Lens；`identity_value / retrieval_query` 都必须为空。 |
| `broad` | 用户需要某位具体成员已分享的方法、判断、术语或协作建议，但没有点名具体 Handbook 项；只允许一次性消费，`identity_value` 必须为空，`retrieval_query` 必须是非空、紧凑的实际 Artifact、Decision 或 Checklist 主题。 |
| `named` | 用户明确点名一个正式方法卡标题；`identity_value` 只保留该逐字标题并存在于当前 goal，`retrieval_query` 必须为空。 |

`broad.retrieval_query` 只描述用户真正要处理的产物、决策或清单主题，不携带成员 ID、“已分享的方法”、一次性/不扮演/不改代码等元约束。中央召回只能使用该字段；完整 goal 继续保存任务目标与安全边界，并在 Exact Card 闭合后用于解释卡片怎样服务当前交付，禁止在 query 缺失或无候选时回退为检索词。无法形成非空紧凑主题时必须 fail closed，不能用完整 goal 猜测。

`named` 只以 `identity_value` 定位候选，且该值必须来自用户明确给出的正式卡片标题；完整 goal 同样只用于解释 Exact Card 如何服务当前问题。候选正式 title 经 NFKC、空白归一化和 casefold 后必须与 identity 精确相等；没有精确 title 就返回 unresolved，不能读取或应用相似卡。普通引号、任务标题、Work Package、Design、模块、Feature 和输出名称都不能自动生成方法身份；不存在引号扫描或其它补词 fallback。

`broad` 永远不能创建持久状态。Professional Lens 的 `activate / pause / close` 都必须使用 `named` 精确定位；其中 activate 声明新的 `team_methods` 依赖，pause / close 只做本地精确状态转换，不发起新查询。同一成员可以同时拥有多个 Lens，唯一身份为 `(member, normalized focus)`，因此关闭方法 A 不会关闭方法 B。内部持久 payload / Consumption view 只有 `professional_lens_mode_payload.v2 / professional_lens_view.v3`；Agent 交付只使用 `assist_professional_lens.v3 / assist_active_mode.v3 / assist_mode_update.v2`，并始终保留 focus。

使用端通过 Handbook 专用消费入口一次完成权限过滤搜索、精确 title 闭合、exact selector 读取和 intent-specific 投影。结果只返回对应的含义、信号、动作、步骤、边界与澄清问题，不返回整张 Markdown，也不读取原始聊天 evidence。候选搜索与 exact read 工具仍只服务显式浏览、诊断和渐进读取，不能成为 typed focus 未闭合时的绕行路径。

每张正式卡在建索引前必须生成至少一个自然的 `future_use_question`。问题必须像同事真实会问的话，而不是为了让卡片通过而拼出的“某人如何看待某个项目细节”。搜索 rerank 优先考虑问题匹配、人物差异和行动增量，项目来源词只能作为弱证据。

真实验收问题至少包括：

1. “他说这个技术文档‘没有心流/呼吸感/工程味’，具体是哪里有问题，我应该怎样改？”
2. “他说产品页面要有‘心流’，这里和文档心流是同一个意思吗？”
3. “他说‘我只是想知道原因，不是说实现有问题’，现在应该解释还是修改代码？”
4. “他说‘先对齐，晚点开发’时，当前应该产出什么、不应该做什么？”
5. “他做新功能前如何调研、比较和决定停止？”
6. “他怎样设计 Unity 技术框架来减少 Bug？”
7. “给他产品、技术或美术反馈时，怎样组织信息更有效？”
8. “他有哪些能在其它项目复用的方法，而不是当前共享上下文的方案说明？”

以下问题不能由 Route 3 抢答：

- “共享上下文为什么区分事件和钩子？”
- “Route 1 为什么监听长时静默事件？”
- “当前跨 Agent 任务提取链路如何实现？”

它们应交给 Route 2 的设计对象、当前摘要和演进正文。只有当前解释或动作明确依赖某个具体 owner 已分享、可迁移的方法、术语、判断或协作约定时，Route 3 才参与。

如果没有足够 owner-specific 证据，必须返回 unknown 和缺失信息，不能用通用知识、项目设计稿或别人的画像补答案。

## 13. 成本与失败语义

- 30 天历史先做工程 inventory 和批量语义 triage，不逐消息调用 LLM；
- 默认预算不限额，但调用账本、单请求硬上限、后台 deadline 和 endpoint provider 并发上限始终生效；关闭额度后，旧的 cycle token 配置不再暗中充当单请求打包限制；
- 历史 owner 长消息和可靠归属的 owner-authored Artifact excerpt 都无损切成总长不超过 3,200 字符的 Admission 子片；单次 pack 最多容纳 32 个 anchors / 64K 保守 input units，并只携带最多 8 个语义最相关的既有人物候选；
- 模型选择 exact existing candidate 时，候选 identity、label 与 work domain 以本机既有事实为准；新 episode 的粗领域分类不能把同一人物候选分叉，也不会触发整批 schema retry；
- Deep 的 `relation_refs` 只是可选增强，只能引用本次输入 `existing_card_candidates` 中的 exact `card_ref_id`；模型发明、遗漏或越界的关系由工程层局部丢弃，不能让已经合格的卡片整批失败并重复消耗 LLM；
- Admission 使用稀疏正例契约：每个输入 window 必须回显，但只输出 admitted / unbound 人物知识候选，负例和未达到人物知识门槛的 anchor 由工程层按省略项确定性记为 rejected，不再要求 LLM 为大量负例生成完整对象；本机全候选匹配和中央 canonical 合并不因此缩小；
- Admission 可按不同窗口 slice 批量并发；同一 candidate/card identity 的 Evidence 集合并集、Deep、revision 与 Proposal 由 keyed lease 串行并重新读取最新集合，不同候选才可并发；
- 已提交部分 Deep 分片但仍有剩余属于立即 continuation，不得伪装成 quota 并进入分钟级退避；
- 单个 Admission / Deep 子片连空候选请求都超过输入契约属于 `internal:llm_input_contract_exceeded`，保留具体 detail code，不得伪装成额度耗尽；
- quota、deadline、provider、schema、permission、stale 和 central unavailable 使用不同失败码；
- 本机 User Admission / Deep 单次 provider 默认允许 180 秒；durable dispatcher 给 Route 3 一个 240 秒时间片，并只在至少剩余 185 秒时启动新的 User LLM 阶段；
- Route 3 与其它声明并发安全的 durable Route 同波启动，wave 上限直接使用 endpoint Provider 槽数；当前 4 槽、三条长 Route 时按公平顺序分配 `2/1/1`，总并发不放大，也不再让第三条 Route 因前两条占满时间片而整轮延期；
- 不限额时 Deep 默认允许 8,000 output tokens，以容纳最多 6 张 strict 多卡结果；启用额度时按 cycle 输出池为 Admission 和配置的 Deep 调用数预留份额，避免单次预约反过来使调用次数配置失效；
- Admission 和 Deep 都可能各自占满一次完整 provider 窗口，因此不要求它们在同一个 240 秒 pass 内连跑。Admission 已提交而 Deep 尚未启动时保留为无错误 continuation，由下一次公平时间片继续，不创建注定取消的预算预约；
- 中央 Design / User canonical 长内容请求默认允许 180 秒；Proposal 审计记录每次 attempt duration、最近错误和完成/失败时间，避免只看到 `TimeoutError` 而不知道实际等待多久；
- 本机卡片正文、Generated revision / Manifest、中央 Proposal 和中央 Decision 共用文本质量门；不可逆乱码、非法控制字符和 surrogate 不得进入 Handbook 正文或索引；
- 中央 Provider 不可用、超时、非法模型响应和模型生成正文质量错误始终保持 durable retryable，并使用有上限指数退避；确定性的 Proposal schema、权限、身份或状态错误才 terminal。Schema 冲突、无效 JSON 或中央拒绝不能静默当作“没有画像”；HTTP 状态、URL 错误类型、strict length / content filter / refusal 等只记录无正文的稳定 detail code，不再全部压成 `provider unavailable`；
- 中央最终卡片正文 hash 等于当前 write head 时，默认绑定现有 exact revision，只刷新 evidence / binding metadata、Manifest、catalog / feed 与 Handbook 投影，不制造同正文 revision；但如果策略明确判定不可变的结构化语义材料发生变化（例如 Method Component 的 exact target、版本或替代契约升级），即使正文 hash 不变，也必须创建 metadata-only exact revision，不能被正文哈希短路吞掉；
- Route 3 的中央同步只有在所有 Generated Proposal 已取得终态且没有 terminal failure 时才 `converged`；pending、failed 或缺失 Generated 收敛事实都必须显式返回；
- `distill_enabled=false`、没有新材料和整批安全过滤为空属于正常 no-op，不重试 LLM。

## 14. 当前实现与下一次验收

- [x] 30 天跨 Agent 历史、当前窗口增量和 Route 独立游标。
- [x] authenticated owner 主证据、assistant context-only 和跨 surface 逻辑去重。
- [x] window governance slice 与 work episode / safe slice 分层；证据门槛按 durable boundary ref 计数，alias repair 不按工程 chunk 虚增 episode。
- [x] 隐性 demonstrated workflow 不要求 owner 明确自述。
- [x] 四类卡片专用 usefulness gate，拒绝空泛画像和占位卡。
- [x] 本机 formal revision 与中央发布资格分离；窄场景卡保留本机，中央发布门按卡片类型、独立逻辑会话、行动增量和 Route 2 非重复复核。
- [x] `transferable_application_contexts / origin_examples / person_specific_delta` 从本机卡贯通 Proposal、中央 revision 和本机/中央索引。
- [x] 同 owner 跨端 canonical 收敛，不同 owner 隔离。
- [x] `owner_team_handbook + route_team_publication` 默认团队发布。
- [x] Route 关闭后非 owner 搜索与旧 selector exact-read 立即失效；重开恢复。
- [x] Playbook 与引用 Artifact 独立授权，卡片共享不泄露 Markdown 正文。
- [x] 中央 Schema 闭合校验、Structured Output、重试、预算和定向自动化测试。
- [x] Deep Admission 逐项闭合：卡片、明确语义拒绝或 durable continuation 三选一；部分模型结果不再吞掉遗漏项。
- [x] 公共文本质量门覆盖本机卡、Proposal、中央 Decision 和索引；瞬态中央生成失败持续 retryable。
- [x] 同正文 hash 绑定现有 canonical revision 并刷新证据/索引；Generated Proposal 未终态时不报告中央收敛。
- [x] 窗口级 admission：A 活跃只归还 A 未提交 Projection，B 静默继续；同 generation / high-watermark 幂等，已提交 Evidence 保留。
- [x] 同一 candidate/card identity 使用本机 keyed lease + Evidence 集合并集 + revision CAS；中央只负责跨 endpoint canonical 归并。

本次开发状态如下；代码完成不等于旧中央数据自动符合新模型，Demo 必须 reset 后重新生成并用真实问题验收：

- [x] 在 Admission 前建立低成本人物信号暂存和跨 episode 聚类，避免把重复出现的协作模式逐条当成一次性指令拒绝。
- [x] 增加“替换人物 / 替换项目 / 删除用户名”反事实判断和 Route 1/2 重复复核。
- [x] Lexicon 支持一个词的跨语境义项、语境选择信号、行动翻译和澄清问题；以“心流”为首个验收样本。
- [x] Judgment 必须包含 owner 特有的信号优先级、阈值、权衡和例外，拒绝只有正确常识的卡。
- [x] Protocol 从 owner correction 和重复话术/行为中推断，不要求 owner 明确宣布协作协议。
- [x] Method 引入可靠归属的 authored/maintained 工作产物，但区分个人方法与项目规则、团队 Skill。
- [x] owner-authored Artifact 使用 3,200 字符独立子片和 offset/hash identity；Admission 按 Projection 预检隔离，单个异常输入不牵连同批任务。
- [x] schema clean cutover：拆分 `transferable_application_contexts` 与 `origin_examples`，不保留兼容双写或旧字段读取。
- [x] 中央合并从“近重复文本归并”升级为 Route 归属复核、跨项目人物抽象和人物增量复核。
- [x] 近义候选匹配除 label / semantic terms 外，加入未来问题语义重叠；重复证据更新既有候选，不按新标题分叉。
- [ ] 清理或重新治理当前 canonical 卡：项目方案卡移回 Route 2，人物卡按新结构重新生成；Demo 数据直接 reset 后重建，不做迁移兼容。
- [x] 使用端以 `interpret_expression / understand_judgment / apply_method / collaborate_with` 提供有界 Handbook 投影；`assist_team_method_focus.v3` 已 clean cutover 为单成员、单 focus：`none` 的 identity/query 都为空，`broad` 以非空紧凑 `retrieval_query` 做一次性消费，`named` 只保留用户明确给出的正式标题且 query 为空；完整 goal 不作为检索 fallback，持久 `activate / pause / close` 只接受 `named`。
- [x] Professional Lens 身份已收敛为 `(member, normalized focus)`，同成员多 Lens 可并存；内部只使用 `professional_lens_mode_payload.v2 / professional_lens_view.v3`，Agent 只接收 `assist_professional_lens.v3 / assist_active_mode.v3 / assist_mode_update.v2`，不存在焦点列表、引号扫描或旧 schema 读取路径。对应 Assist Store / Runtime contract 为 v13 / v14。

下一次 `reset_all -> install_or_update -> 重新启用项目` 后，以中央 canonical 卡和真实查询共同验收：

1. “事件与钩子”等当前项目小细节不再进入人物 Handbook，Route 2 仍能完整回答；
2. “心流”能够跨文档、产品页面和 Agent 协作语境解释，并给出不同的行动翻译；
3. “先停”“先对齐”“只问原因”“继续”等重复协作信号能够形成有失效条件的 Protocol，而不是碎片卡；
4. Method 能像真实技术工作流一样给出步骤、分支、质量门、失败处理和停止条件；
5. 每张卡都能对应自然的同事问题，知道答案后会改变行动，并且不能被 Route 2 或基础模型完整替代；
6. 宁可只保留少量高价值人物卡，也不以卡片数量证明抽取成功。
