# shared-context

正式共享上下文与能力推荐插件工程。工程根目录名、Python 包名、MCP 服务名、用户显式触发命令统一使用 `shared-context`。

在新 Windows 电脑上运行单机开发环境，请先看[本机启动说明](docs/local_start.md)，使用 `scripts/windows/local_dev.bat`。该入口使用项目虚拟环境、SDK 2.x 和独立本机配置。

## 1. 定位

| 项 | 当前口径 |
|---|---|
| 工程根目录名 | `shared-context` |
| MCP 服务名 | `shared-context` |
| 用户显式触发命令 | `@shared-context` |
| 日常入口 | Cursor / Codex / Claude Code 通过 MCP 调用 |
| 管理入口 | `ctx` / `shared-context` CLI、Windows 一键脚本 |
| 正式工程目录 | `D:\aiapp\main\governance\agents\共享上下文能力推荐插件\shared-context` |

## 2. 已确认决策

| 主题 | 当前选择 | 工程状态 |
|---|---|---|
| Team Broker | 内网 HTTP 服务；产品接口统一聚合 Generic、Artifact 与 Generated 三个隔离数据面 | 已提供 `shared-context-broker` / `ctx serve broker`；Artifact 的 base、Route / Scope view、命令、grant、receipt、搜索与 Steward 投影只在 Artifact SQLite；Generated 正文走不可变对象 + SQLite commit control；Generic 才使用 `overview / resources / projects / users / capabilities / timeline / indexes` 文件视图 |
| 身份输入 | 手填 user_id，但普通用户在 Agent 对话中完成；Windows prompt 仅作为 CLI fallback | MCP 返回 `agent_setup_flow`；user_id 会规范化和校验 |
| Read-through | 同机原生文件能力 + 跨设备 owner-side read-through + 授权摘要快照 | 同一 endpoint 的已登记工作区返回经授权校验的绝对路径，由 Agent 原生文件工具处理；只有其它电脑的文件才由 Broker 通过 HTTP Owner Endpoint 读取，owner 不在线或不可达时走授权摘要快照 |
| 安装分发 | 团队 git / svn 拉取后，一键安装、写入中央服默认配置、注册 Cursor / Codex / Claude Code MCP，并默认注册 Cursor / Codex 通用 hook adapter | 已支持 `install_or_update.ps1 -Target all` 和 `ctx mcp install --target all` |
| 云文档 | 方案未定，当前未实现 | 仅保留文档冻结说明，无代码入口 |
| LLM | 插件侧 LLM 服务本机抽取，中央服 Central Steward LLM 服务团队仓库治理 | 两侧独立配置模型和地址。中央服可显式复用主机上保存的个人 Key。插件侧负责本机准入与抽取，中央侧只治理已收窄的 Proposal 和 Manifest |
| 公共治理底座 | Conversation Governance Runtime、Generated Asset Repository / Proposal Engine、Artifact Registry、Governed Scope Directory 和 Commit Coordinator 使用统一契约 | Conversation 控制库使用 `conversation_governance.v8`；各 Route 只注册自己的 policy、`history_triage_kind` 与 processor |
| 识别与抽取路由 | 必须使用 `ContextEvent -> SourceCollector -> MaterialBundle -> SignalDetector -> RouteRule -> Ability -> EffectApplier` 分层框架 | Route 1 按 `routes/route-1-project-context-assets.md` 治理项目上下文资产，不按触发时机定义 |
| 设计演进 Route | 只治理具有长期价值且有明确 governed object binding 的产品、技术、美术设计对象 | 使用公共 Conversation / Generated / Artifact 能力 |
| 用户蒸馏 Route | 沉淀 owner-specific 工作术语、判断框架、领域方法和协作约定，不建立人格画像 | User 状态库使用 schema 17、Admission 使用 `user_work_anchor_admission.v5`；work episode 支持从完整展示和重复行为中发现隐性方法，四类卡各有 usefulness gate；中央复核人物/项目/通用知识归属并治理人物搜索投影；正式卡默认发布到 owner-team Handbook，`distill_enabled=false` 时非 owner 消费立即失效；直接人物问题通过解释型消费入口读取 exact 卡片，不返回整张 Markdown |
| 项目视图 / 公共项目 | `projects/` 表示项目维度视图，public / private 是项目治理状态；公共项目不是文件缓存 | 普通 workspace 启用后，中央可用时自动建立默认团队可访问、治理状态为 private 的 project / scope；公开、成员角色、访问限制和 official resource 都是独立操作 |
| 公共任务 / 进度 | Public Project Work 的 Catalog、Contribution、Verification、Participation、后台抽取与 Assist Work Pulse 使用同一最终契约 | 已提供六个 Application MCP 工具、中央 HTTP Application 面和 Route 4 Consumption Adapter；Catalog 整批原子提交，Assist 只读消费不能旁路写入 |
| 使用端 Assist Runtime | Hook 只创建任务检查点，Agent 以 `plan / replan / verify` 提交有界声明，四个 Route 通过统一 Consumption Kernel 消费 | `assist_task_aggregate.v6` / `assist_runtime_local.v9` 原子保存 Binding、Lease、Mode、Cursor、Ledger 与 Receipt；Route 1～3 使用持久 Verification Sweep 分批终检，Route 4 普通 Delta 可续页，但 Completion Gate 必须在一个冻结快照和最终 token barrier 内闭合 |
| 表现层 | 先保持 CLI + MCP，不做设置页 UI | 当前仅提供命令和 MCP |

## 3. 工程结构

```text
shared-context
├── src/shared_context
│   ├── contracts           # 共享协议、Manifest 数据结构、PolicyGate、路径、JSON 存储、HTTP/serde 工具
│   ├── plugin              # Local Sidecar、本机状态、资源发现、extraction 路由、Owner Endpoint、Broker HTTP Client、Context Pack
│   ├── mcp                 # MCP stdio 适配层，服务名 shared-context
│   ├── central             # Team Broker、Central Registry、Central Steward LLM、Broker HTTP 服务
│   ├── cli.py              # ctx / shared-context CLI，调用 plugin / central 的正式入口
│   ├── hook_adapter.py     # Agent Hook 基础设施入口，转交本机 Hook 归一化
│   ├── installer.py        # Cursor / Codex / Claude Code MCP 配置写入
│   ├── service_manager.py  # Sidecar / Broker 服务生命周期与状态管理
│   └── version.py          # 版本号
├── tests                   # 正式回归测试
├── scripts/windows         # Windows 安装、诊断、启用、清理脚本
├── shared-context.config.json # 团队默认中央服配置
└── docs                    # 实现 Review 与验收记录
```

## 4. 快速使用

开发安装：

```powershell
python -m pip install -e .
```

源码开发安装使用“团队 git / SVN 工作副本 + editable 安装”。面向 Windows 成员的独立程序使用 [成员客户端与 Unity 分发](docs/member_distribution.md)：由开发侧构建，随 Unity 工具资源包交付，通过 `Tools/mcp服务` 统一登记 MCP/Hook 和更新 Sidecar，不需要成员拉取源码。普通 wheel / non-editable `pip install .` 仍不是独立分发物。

一键安装并注册 Cursor / Codex / Claude Code MCP：

```powershell
.\scripts\windows\install_or_update.ps1 -Target all -WorkspacePath .
```

这一步会把仓库里的 `shared-context.config.json` 写入本机 `~/.shared-context/config.json`，同时注册 shared-context MCP 和 Cursor / Codex 的用户级 hook adapter，默认启动本机 owner Sidecar。只有当配置里的 central URL 指向本机时，脚本才会同时启动中央 Broker；普通成员机器不会各自启动一套中央服。

Windows 一键安装要求 Python 3.11 或更高版本。脚本始终使用同一个 Python 解释器执行版本检查、`ensurepip`、项目与 `jsonschema / mcp / orjson` 依赖安装、依赖验证和后续 CLI；任一步失败都会立即停止，不会在缺依赖时继续注册 MCP 或启动服务。机器存在多套 Python 时可将 `SHARED_CONTEXT_PYTHON` 指向明确的 `python.exe`，无需手工逐个安装依赖。

### 在 CodeMaker CLI 或 Antigravity 中使用

已安装 shared-context 的成员可以任选一个目标登记到用户级配置。重开 Agent，在目标工作目录的聊天里输入 `@shared-context 共享当前项目`。在同一个会话里继续讨论，准备交接时可以说「把我们刚聊的加载问题整理成工作意图，交给 gz10001」。Agent 从当前窗口归纳问题、依据和验证方式，再通过 MCP 保存、交接。接收人可以在自己的 Agent 里说「查看交给我的工作意图」。

```powershell
ctx mcp install --target codemaker
ctx mcp install --target antigravity
```

首次从源码安装时可以运行 `scripts/windows/install_or_update.bat -Target codemaker`，或将目标换为 `antigravity`。`ctx mcp uninstall --target codemaker` 和 `ctx mcp uninstall --target antigravity` 可移除对应登记。CodeMaker 使用 `~/.config/codemaker/codemaker.jsonc`，其中含注释或尾随逗号时安装器保留原文件并返回错误。Antigravity 使用 `~/.gemini/config/mcp_config.json` 和同目录的 `hooks.json`。两个目标均需要显式安装。

- **CodeMaker CLI** 通过本地插件观察用户提交和会话进入空闲的事件，从当前会话读取用户文字和可见助手回复。Hub 自带的 Pi Agent 使用另一套接入协议。
- **Antigravity** 在 `PreInvocation` 注入会话指引，由 Agent 判断当前问题是否需要通过 MCP 查阅团队资料。本机记录已注入的会话，避免在工具循环或后续回合重复追加。`Stop` 在回合结束后读取用户输入及本地记录中可确认的助手答复。[钩子文档](https://antigravity.google/docs/hooks/)

自动抽取需要已启用的工作区、运行中的本地 Sidecar 和相应路由授权。新适配从安装后的回合收集增量，旧会话可以在原窗口发起显式交接。原始聊天文本进入现有本机队列，中央交接接收的是经确认的结构化工作意图。

安装更新会在改动 Agent 配置或停止服务前，只读校验 Progress 本机中央控制库的最终 schema。schema 已是当前形态时继续安装；随后先认证停止 Broker / Sidecar，本机派生 schema 不兼容时才重建可派生状态。普通 `install_or_update` 没有中央删除能力：本机中央 schema 不兼容时会停止安装，中央、本机派生状态、运行中的服务以及 MCP / Hook 配置都保持原样。只有独立的显式中央重置流程才可能删除中央数据。成功安装仍按原有产品契约用团队默认配置刷新 shared-context 自己的运行配置，中央检查使用的正是刷新后将连接的地址；它不会修改 Agent 账号、模型参数或其它 MCP 配置。该流程不做 migration、双写或旧结构兼容，并保留 Identity、Device、Workspace 登记、LocalPolicies、凭据和业务工作区文件。

或直接使用 CLI：

```powershell
ctx mcp install --target all --workspace-path .
```

注意：`ctx mcp install` 只写入本机运行配置并注册默认用户级 hook，不负责启动 HTTP 服务；需要一键启动时使用 Windows `install_or_update.ps1`，或手动运行 `ctx service start all`。Claude Code 的用户级 hook 不在 `--target all` 默认安装中写入，因为 Cursor 会读取 Claude user hooks 并显示为 `Claude User config`；需要时可显式使用 `ctx mcp install --target claude-code`。

首次共享当前项目时，在 Agent 中输入：

```text
@shared-context 共享当前项目
@shared-context 帮我加载当前项目规则
```

首次使用时，Agent 会在聊天里询问成员编号，然后调用 `setup_workspace_tool` 完成接入。

四个常用自然语言入口的动作边界不同：

| 入口 | 实际闭环 |
|---|---|
| `@shared-context 加载当前项目规则` | endpoint 登记 -> team-access project / scope 收敛 -> Route 1 索引 -> 对本轮精确 command 集合执行有界 receipt / grant 收敛屏障 -> 搜索当前 workspace -> exact-selector Context Pack。屏障未闭合时保留 `partial / retry_required`，不把旧上下文标成最新。 |
| `@shared-context 刷新当前项目上下文` | 执行同一前置收敛、Route 1 index 与有界收敛屏障，但不加载正文；不会顺带运行 Design / User 治理。 |
| `@shared-context 总结一下当前方案` | 显式治理当前 Design 材料，完成 sync 后搜索当前 workspace 的 Design 资源并生成 Context Pack。 |
| `@shared-context 记录这次方案调整` | 显式治理并同步当前 Design 变化；不把“记录”偷换成普通项目文件重扫。 |

「共享当前项目」将当前 Agent 打开的目录接入 shared-context，完成身份登记、工作区初始化和本机索引。项目上下文按现有权限处理。

个人权限优先在 Agent 里用自然语言设置，例如：

```text
@shared-context 关闭团队分享，只保留本机推荐
@shared-context 恢复默认权限
@shared-context 允许团队共享
```

Agent 会先调用路由器识别个人权限意图，再预览 `changed_fields` 并请求用户确认，确认后才调用 `set_personal_permissions_tool` 写入本机 `LocalPolicies`。这个入口只控制本机是否参与路由、索引、发布、团队 Broker、owner read-through、个人资产发现等能力，不授予团队角色、不设置项目负责人，也不修改中央服资源 ACL。

CLI fallback：

```powershell
ctx setup --workspace-path . --prompt-user-id
```

诊断：

```powershell
ctx service status all
ctx doctor --workspace-path .
ctx doctor --workspace-path . --check-llm
```

`ctx doctor` 会先校验当前端口上的 Broker / Sidecar service、build、包版本和完整 wire schema map；缺少当前 Design member、Generated exact read、Handbook 或 User inspect 契约的旧进程会返回 `restart_required`，不能因为端口可连通就显示 ready。默认只在真实 Broker 进程内检查中央 LLM 配置，只有 `--check-llm` 才由 Broker 发起一次最长 15 秒的 provider 连通性探测；Sidecar 不在本机冒充“中央检查”。

本机产品冒烟测试建议先测这一条链路：

```powershell
ctx service start broker --host 0.0.0.0 --broker-port 8766 --token <central-token>
ctx service start sidecar --host 0.0.0.0 --sidecar-port 8765
# Sidecar 优先使用 8765；若被占用会自动改用 18765-18865 中的空闲端口，并写回本机 config.json
ctx service status all
ctx mcp install --target all --workspace-path .
```

然后重启目标 Agent，在 Agent 里输入 `@shared-context 帮我加载当前项目规则`，按返回的 `agent_setup_flow` 填写 `gz####` user_id 并确认启用。跑完后停止和重置：

```powershell
ctx service stop all
ctx dev reset --yes --all --allow-central-reset --remove-mcp --workspace-path .
```

启动 MCP：

```powershell
shared-context-mcp
```

启动内网 HTTP Sidecar / Broker：

```powershell
shared-context-sidecar --host 0.0.0.0 --port 8765 --token <owner-token>
shared-context-broker --host 0.0.0.0 --port 8766 --token <central-token>
```

`ctx serve sidecar/broker` 或上面的脚本入口适合前台开发调试；`ctx service start/stop/status` 适合产品测试和后台运行。

后台服务的 record 保存 PID、端口、日志路径、launch contract、`token_configured` 和本次启动随机生成的 `service_instance_id`，不保存 bearer/token 明文，也不把 token 写进可见命令行；子进程通过环境变量接收 secret 和 instance id。Broker / Sidecar 的 Bearer-authenticated `/health` 同时回报 runtime/build contract、instance id 和自身 PID。`ctx service status` 必须把这些事实与 record 全部对齐；无法证明目标身份时返回 `unverified` 并保留 record。

`ctx service stop` 调用 service-token-only 的精确 `/control/shutdown`，由服务进程再次核对 instance id、PID 与 Bearer。Sidecar 先进入 `draining` 并完成残余 ingress 脱敏栅栏；secure checkpoint 暂时失败时显式转为 `blocked`，保留相同 service identity、record 和 owner lock，后续 stop 只续做同一栅栏。只有关闭契约闭合后进程才自行退出；认证关闭不可达、响应不闭合或退出超时同样保留 record，绝不向裸 PID 发信号。启动未就绪只通过本轮仍持有的 `Popen` handle 清理。`ctx service status` 对旧 record 中可能遗留的 `--token`、`token` 或 `endpoint_secret` 也会先脱敏再返回。

`ctx service status/stop`、`ctx config llm-budget unlimited`、`ctx mcp status` 与 `ctx dev reset` 属于基础设施命令，不会为了执行自身而初始化 LocalSidecar 或打开任一 Route 数据库。因此旧 Route schema 已失效时，用户仍能查看/停止服务、切换预算并执行 reset；需要业务状态的命令则明确返回 `reset_required` 和保留项，不用理解具体 schema 版本。`stop all` 会聚合任何 `unverified / failed`，CLI 返回非零；reset 只有在全部目标服务明确 `stopped`（含 not-running）后才删除派生状态，否则以 safety error 停止。

Native Hook 的同步路径对所有 Host 都只先做本机 observation 承运和 WindowActivity；只有 `probe_verified=true` 的 Host 才继续进入 Assist Ticket / dirty-key Gate，整个同步路径都不运行 LLM、中央查询或正文读取。`hook_governance_ingress.v5` 先持久化 observation 并记录 activity `pending`；`window_activity.v11` 再把 observation identity 去重回执与 activity mutation（包括 identity / workspace 缺失时的确定性 no-op）放在同一 SQLite 事务中；Ingress 获得 durable ack 后才转为 `committed`。即使进程在 activity 已提交、Ingress 尚未确认之间崩溃，worker 重放也只读取 WindowActivity 回执，不会再次推进 generation。`probe_verified=false` 的 Native Hook 到此 fail-open，不写 Assist request receipt、不创建或修改 Aggregate；用户显式建立的 MCP 任务由自身 durable Receipt 与 bounded maintenance 恢复。

Host 能力报告使用 `assist_host_capability.v2`。Codex 发布当前已接线的 A 级能力；Cursor / Claude Code 在各自真实 Host Probe 通过前固定发布 `contract_status=candidate_unverified`、`probe_verified=false` 和 E 级 `explicit_mcp_only`。其 Hook 只做 fail-open 治理 observation 承运，统一入口不调用 Assist facade、不创建隐藏 Aggregate，也不执行候选同轮注入。未验证能力不能通过配置开关、Rule / Skill 或模拟响应提升。

完整 Native payload 只在本机 WAL 中做 bounded at-least-once 承运。成功或永久失败时，系统在清空原文的同一事务设置 durable `redaction_pending`；只有 secure WAL checkpoint 完成后才解除栅栏。checkpoint 暂时失败时由维护、重启或关机流程续做，栅栏解除前对应回执不可清理，服务健康状态也不会伪装 ready。永久失败最多尝试 8 次，或在 24 小时原文期限到达时转为不再 claim 的脱敏 `terminal_failed`；terminal row 同时清空整个 activity result、committed time 和 agent/event/workspace 等可识别字段，只保留摘要、错误、次数、原因与时间。

WindowActivity observation receipt 固定保留 8 天并按批次清理，覆盖原文投递和 Ingress 重启安全期；仍被 pending observation 保护的回执不进入清理批次。Ingress completed / terminal receipt 默认保留 7 天，且只有 `redaction_pending=0` 才可清理。Assist Core 始终只接收不含完整 prompt、命令、工具结果和 transcript 的有界投影。

中央服文件默认不在仓库里，而在本机 shared-context 状态目录：

```text
~/.shared-context/team-broker/
  artifact-registry/artifact-registry.db       # Artifact 权威库与其 Steward 投影
  governed-scopes/catalog.json                 # 中央 Project / owner scope 权威目录
  transactions/generated-commits/control.sqlite3
                                                # Generated 原子提交控制面
  resources/generated/...                      # 首个正式 Generated revision 后才出现
  proposals/...                                 # 首个真实 Proposal 后才出现
  indexes/generated-route-search/...            # 首个 Design search generation 后才出现
  commands/user_distillation/control.db         # User owner command 控制面
  resources/ projects/ users/ capabilities/     # Generic Plane；有对应真实数据才出现
  overview/ indexes/search/ timeline/            # Generic 可重建投影；首次写入才出现
```

中央服不是“已经全部改成一个数据库”，也不再用一组空文件夹假装功能存在。Artifact Plane 的身份、命令、grant、搜索和 Central Steward 状态全部以同一个 SQLite WAL 为权威；Design / User Generated Plane 用 SQLite Commit Coordinator 发布不可变正文、revision、head、feed 和 search generation；Generic Plane 仍保留文件目录及 Central Steward 能力。数据库、Scope catalog 等控制面可在服务初始化时创建；Generic 投影、Generated 正文与搜索 generation 等业务内容只在首次真实写入时懒创建，`reset all` 后没有对应数据时看不到这些目录是正常状态。

`team-broker/governed-scopes` 只保存中央权威 Scope。Sidecar 的授权副本固定保存到 `~/.shared-context/runtime/governance-sync/governed-scope-replica`：project/team 等成员关系只能来自中央分页 snapshot；本机依据已认证且不可重绑的 Identity 建立的 `owner_private_professional` scope 只服务个人专业对象，不能替代 Route 1 的 workspace project scope、增加成员或扩大 ACL。即使中央服与 Sidecar 被配置成同一个 `team_home`，本地副本也不能覆盖中央目录，中央 authority 也拒绝执行 snapshot replace。

Windows 一键 `start_services.bat` / `stop_services.bat` 是自动模式：central URL 指向本机时会操作 Broker + Sidecar；central URL 指向其他机器时只操作本机 Sidecar。`reset_local_state.bat` 在 LocalSidecar/schema 初始化前停止本机 Sidecar 并清理可重建的 runtime、queue、cache、generated 与 Artifact Registry 派生状态，旧 schema mismatch 不会阻塞 reset；Identity、Device、Workspace 注册、LocalPolicies、运行配置、认证凭据和业务工作区保留。Sidecar 重启后从仍 enabled 的 Workspace fact 重建 durable 启用事件，Route 各自在后台恢复派生状态，不要求用户再次 setup。`reset_all.bat` 是干净重测入口：它在使用 `workspaces.json` 清理各工作区 `.mcp.json` 后删除全部 workspace 登记，因此旧项目不会在 Sidecar 重启后被自动重建；Identity、Device、LocalPolicies、配置、凭据和业务文件仍保留。运行 `reset_all.bat -Preview` 可先查看精确目标且不做任何修改；真正清中央必须同时满足 central URL 指向本机接口、URL 端口匹配本机 Broker service record、record 中的 home/team_home 与本次目标完全一致，否则只清本机派生状态、workspace 登记和 MCP/Hook，不删除远端中央数据。reset 只移除 shared-context 自己的 MCP / Hook 条目，保留其它插件。它不会杀掉 Agent 进程，执行后需重启当前打开的 Agent 应用以释放旧 MCP 会话。`reset_all` 后只有重新显式启用的 workspace 会产生新代事件并重建 Route 1 baseline 与中央 binding。Broker 和 Sidecar 均默认绑定到 `0.0.0.0`，便于中央服按授权回连 owner Sidecar。

上述 reset 的前提是目标服务已经由 bearer、build/runtime contract、service instance id 与 PID 共同确认停止。任一 stop 返回 `unverified / failed` 时，`stop_services.ps1` 通过 CLI 非零退出立即失败，`ctx dev reset` 返回 safety error，runtime、中央状态、Workspace 和 MCP 均保持零删除。“旧 schema mismatch 不阻塞 reset”只表示无需初始化旧 Route 数据库，不表示可以绕过服务停止认证。

本轮 Workspace registry 已 clean-cutover 到 `workspace_record.v2`（含 `enable_generation / enabled_at`）。旧 Demo 的 `workspaces.json` 不做兼容读取；首次切换必须执行一次 `reset_all.bat`，不能只执行保留 Workspace 的 `reset_local_state.bat`。

未写入中央服配置时，Local Sidecar 仍可做本机 workspace 启用、索引和推荐；同一 endpoint 的当前工作区或其它已登记工作区文件都只返回 `local_file_references`，由 Agent 原生文件工具读取。跨工作区引用携带经授权校验的 `local_absolute_path`；若 Agent 沙箱不允许访问，应为 Agent 增加该目录权限，不能静默改走 owner-side read-through。发布、公共项目、跨用户 read-through 等团队能力会返回 `central_not_configured`，不会再在插件进程内实例化中央服实现。

Generic `central_search.v9` 使用 immutable `acl_search.sqlite3`：resource 的 project / user / type / tag / intent / question / lexical signal 只存一份，discover ACL 另存为 `resource -> partition` 关系，搜索时联接当前认证 principal 与 Governed Scope 对应的分区，并在 SQLite 内以 `240 + 1` 固定预算截断；新增权限不会复制整套词元，隐藏资源不会占用预算或进入 hit count。候选随后仍按当前 Manifest ACL、状态和 exact selector 复核；Manifest ACL 与 generation 不一致或权限 mutation 正在切换时，该数据面返回 retryable `index_unavailable`，不会用旧 posting 继续给结果或统计。Broker 聚合 Generic、Artifact、Generated 时保留其它健康数据面的候选，并在 `/resources/search` 与 `/resources/search-meta` 顶层返回 `status=partial + partial_reasons`；两者都保留逐数据面状态、原因、retryable 与索引版本，search 另外保留逐面预算和扫描统计，不能把局部失败包装成 `ok`。`/users/inspect` 对 Generic、Artifact、Design、Handbook 使用同样的逐面状态语义。search、search-meta、users inspect 和 `/health` 只读已发布 generation / SQLite index / maintained hint，不在请求期扫描权威目录或触发重建；启动与后台 maintenance 负责重建和原子切换。Generic catalog version 只包含真实索引字段，不包含 Project 的易变 `updated_at`；发布后立即 best-effort 保留 active + 最近两个 generation。partial 结果不进入本机搜索缓存。LLM 只看复核后的 top candidates 和 compact 摘要。

四套持久搜索平面共用同一稀疏词元契约：每个 document 最多 64 个词、单字段最多 16 个词；中文保留完整短词与 2/3/4-gram，不保存单字，也不再生成任意 5～8 字子串；英文只保存完整 token。标题、类型 / Route、tag、intent、问题类型和 module / object key 是共同的强召回字段；Generic 还保留 producer 与 Steward 的有界发现证据，Artifact 还把有界 summary、examples、recommend reason、applicability、anti-applicability 与 risk signals 纳入 posting，使治理增强词确实能够召回候选。description、正文和正文摘录不展开成 posting，只用于候选复核、展示与二次排序；Generated 与 Handbook 仍各自遵守其闭合索引字段。Artifact、Generic、Generated、Handbook 都把词元与权限分区拆表，权限增加不复制 postings。

## 5. 核心命令

| 命令 | 作用 |
|---|---|
| `ctx ready` | 检查 identity / workspace 是否就绪 |
| `ctx setup` | 注册身份并启用当前 Agent 打开的目录 |
| `ctx setup --prompt-user-id` | CLI fallback：通过 Windows prompt 或命令行填写 user_id |
| `ctx index` | 刷新 Route 1 项目上下文资产治理：项目 rules / skills / workflows / agent assets / project tooling 候选 |
| `ctx recommend` | 从 manifest 推荐资源列表 |
| `ctx read-resource <resource_id> --operation search --query <text>` | 在同事 / 团队可见资源内按 `resource_id` 搜索；同一 endpoint 的本机文件返回原生文件工具指引和本地路径 |
| `ctx read-resource <resource_id> --operation line_range --start-line 1 --line-count 80` | 在同事 / 团队可见资源内读取指定行范围；同一 endpoint 的本机文件返回原生文件工具指引和本地路径 |
| `ctx pack <resource_id>` | 生成 Context Pack；同一 endpoint 的本机文件进入 `local_file_references`，不由 shared-context 代读正文 |
| `ctx pack <resource_id> --max-tokens 6000` | 按 token 预算生成 Context Pack，超出时裁剪并说明原因 |
| `ctx publish <resource_id>` | 仅发布仍属于 generic catalog 的合格资源；外部 Artifact 必须走 Artifact Registry Command，Design Note / 用户知识卡必须走 Generated Proposal |
| `ctx project promote --confirmed-by-user` | 负责人显式把当前 workspace 建立为公共项目视图 |
| `ctx project maintainers --project-id <id> --set gz1270` | 设置公共项目负责人 |
| `ctx revoke <resource_id>` | 仅撤回 generic catalog 资源；Artifact 与生成资产分别走各自 Owner Control |
| `ctx serve sidecar/broker` | 前台启动本机或内网 HTTP 服务，适合开发调试 |
| `ctx service start all` | 手动强制后台启动中央 Broker 和本机 Sidecar，并记录 PID / 日志 |
| `ctx service stop all` | 认证并停止后台中央 Broker 和本机 Sidecar；任一身份无法证明或停止失败都会整体非零退出并保留 record，普通同事建议使用自动判断的 `stop_services.bat` |
| `ctx service status all` | 查看后台服务 PID、状态和记录文件 |
| `ctx mcp install --target all` | 注册 Cursor / Codex / Claude Code MCP，并默认注册 Cursor / Codex 用户级 hook adapter |
| `ctx mcp uninstall` | 移除 shared-context 自己写入的 MCP 注册，保留其它 MCP 服务 |
| `ctx config show` | 查看本机 shared-context 运行配置，敏感字段会脱敏 |
| `ctx config init --overwrite` | 从团队默认配置重写本机运行配置 |
| `ctx background-recovery inspect --workspace-path .` | 列出当前 workspace 中 fail-closed 的可靠 unknown window 与永久匿名 guard |
| `ctx background-recovery confirm --workspace-path . --window-id-hash <hash> --expected-generation <n> --reason <reason> --confirmed-by-user` | 用户按 inspect 返回的唯一目标和 generation 显式确认窗口已结束；匿名 guard 改用 `--agent-name` + `--guard-kind operation_liveness_unknown`，known-active 会被拒绝 |
| `ctx background-recovery status --recovery-id <id>` | 查询 confirm 产生的 durable receipt |
| `ctx doctor` | 诊断 Sidecar、Broker、Registry、审计和缓存边界 |
| `ctx dev reset --yes` | 在 Sidecar/schema 初始化前认证并停止本机 Sidecar；只有明确 stopped / not-running 才清理可重建派生状态，否则 safety error 且零删除。保留 Identity、Device、Workspace、LocalPolicies、配置、认证凭据和业务工作区 |
| `ctx dev reset --yes --clear-workspaces` | 在普通本机 reset 基础上删除全部 workspace 登记；不会删除中央数据 |
| `ctx dev reset --yes --all --allow-central-reset --remove-mcp` | disposable 中央服机器干净重测：自动删除 workspace 登记，并额外删除明确指定的中央状态和 shared-context MCP 注册；普通同事使用自动判断的 `reset_all.bat` |

Demo 不再提供 `ctx artifact`、`ctx discover-personal` 或对应 Sidecar writer。外部文件只有在 Route、Artifact Inbox、owner 明确组件操作或 Resolver 提供真实引用后，才进入 Local Artifact Registry；配置 `allowed_personal_asset_roots` 只是授权 Resolver 回读，不会触发目录扫描。`local_file / owner_local_file` 不会被正向适配为 Artifact，generic ingress 直接拒绝，也没有 Sidecar generic file reader。Design / User 的 generic `ResourceManifest` 只是本机检索投影，可读但不能经 `publish/revoke` 绕过 Generated Proposal 与 Owner Control。

### 5.1 后台事件与崩溃恢复

窗口长时静默的唯一事件是 `agent_window_long_silence_observed.v4`。Window Runtime 的 SQLite schema 为 `window_activity.v11`：默认在可靠窗口静默 1800 秒后产生事件，持续静默最多每 21600 秒重复一次，只在最近活动后的 24 小时 horizon 内生产；Sidecar 的 300 秒轻量检查只是内部 timer，不是 ContextEvent。每个可靠窗口绑定自己的单调 Conversation Inbox checkpoint；长静默 authority 固定 `window episode + Inbox ref + high watermark + activity generation + silence period + facts digest`，只证明该窗口截至该游标的不可变治理切片，不代表整个 workspace 静默。`conversation_slice_available=false` 时非聊天 Route 仍能消费这次通用机会，Conversation Runtime 只返回 no-op / coverage，绝不退回 sibling 或 workspace 扫描。该事件必须携带 payload 外的 durable producer authority，generic emit 即使复制完整 payload 也会被 Dispatcher 拒绝。

Design / User / Progress 的自动 `service_reconcile` 与窗口长时静默事件只做 adoption、history reconcile、来源 / Artifact / evidence 维护和 durable task 排队，不直接 claim Conversation projection，也不调用 Route Conversation LLM。事件 worker 完成一次有效投递后只发送 Route-neutral wake signal，通用 durable dispatcher 立即检查已落盘任务，不必再等下一个 300 秒观察周期；signal 自身不携带 Route 名也不执行 Route。已经落盘且到期的任务按持久 workspace / Route 公平游标消费；三条 Route 均使用 240 秒时间片，Design / Progress 至少保有 125 秒、User 至少保有 185 秒才启动新的重阶段。三条 Route 均显式声明并发安全，可在同一 workspace 并行等待 provider，所有本机 provider 请求共用 endpoint 级 4 槽上限。Design / User / Progress 同时声明 window partition aware：可靠 active / unknown 只把其精确 origin window 从 due / claim 中排除，其他静默窗口、保守历史 slice 和已经脱离窗口的本机语义对象继续运行；窗口在处理期间重新活跃时，Runtime 原子归还该窗口尚未提交的 Projection batch，并保留已落盘的 Route stage，不能推进被围栏的 Conversation cursor。只有无法归窗的匿名 operation liveness unknown 继续对 workspace fail-closed；尚未采用窗口分区契约的 Route 也继续使用保守 workspace admission。普通匿名 Hook 的 4 小时弱信号只阻止新的静默 / discovery 机会，不冻结已落盘 durable work。只有 `explicit_refresh` 允许 Route 在事件执行内直接有界处理，仍受权限、lease、额度和总 deadline 约束。

125 / 185 秒分别是 Design / Progress 与 User 的入口门槛，不是一次性检查。Route 内每个真实 provider 请求前还会重新要求“该请求的完整配置超时 + 5 秒 effect / budget / receipt 提交余量”；前置 Artifact、Admission 或其它治理请求已消耗时间且余量不足时，在 charge、claim / inflight、预算预约和网络请求前以独立 `LLMStartWindowInsufficient` 安全停止。等待 endpoint provider 槽位也不得侵占这段完整 runway。它不是 `LLMDeadlineExceeded`：任务保持 pending / continuation、`last_error` 留空，由公平游标留给后续维护机会，不生成 Timeout、partial 健康状态或失败退避。User 的 Admission 和 Deep 可以分别占用不同的 240 秒 pass，不强求在同一 pass 内连续完成。

窗口身份不包含 cwd，observed-order CAS 会阻止乱序 Start 覆盖更新的 terminal。可靠窗口重新活跃只取消或阻止该窗口旧 activity generation 的 claim / Projection，不取消 sibling window 的 authority；`activity_generation=0` 的保守历史 slice 不受当前窗口排除集影响。可靠 active 超过 2 小时会进入 `unknown`，不会按 TTL 假装 idle；窗口越过 24 小时静默生产 horizon 后保留最小 terminal tombstone，避免更晚重试的旧 slice 陷入 `origin_window_not_found`。普通匿名活动对新的静默 / discovery 机会抑制 4 小时，但不阻塞已落盘 durable work；匿名 operation start 代表 liveness unknown，永久对 workspace fail-closed。崩溃恢复必须先 `inspect`，再由用户对唯一目标和当前 generation 执行 `confirm`，最后用 `status` 查询回执；known-active 不可清除。confirm 在一个 CAS 事务内失效目标窗口旧 claim / authority 并写 durable receipt，Sidecar 随后写审计。

## 6. 身份规则

`user_id` 当前采用手填方案，但不要求用户记复杂命令。普通路径是 Agent 在首次 `@shared-context` 触发时通过聊天询问；CLI 可通过 `--prompt-user-id` 弹出 Windows 输入框或回退到命令行输入。

当前校验规则：

| 规则 | 说明 |
|---|---|
| 格式 | `gz` + 4 或 5 位数字 |
| 示例 | `gz1270`、`gz10001` |
| 正则 | `^gz[0-9]{4,5}$` |
| 归一化 | 自动 trim 并转小写 |
| 禁止 | 中文、空格、姓名拼音、工号外的任意前缀或后缀 |

首次设置时可一并填写姓名和岗位，之后也可在对话中更新。本机身份绑定由 `user_id + team_id + local_device_id` 确定。姓名和岗位由成员维护，用于个人资料和团队内识别。需要更换成员编号或团队时使用另一份本机状态。首次注册的读取、校验与写入处于同一个跨进程锁内。

中央 endpoint 采用首次使用自动登记。Agent 只需在首次 setup 确定 `user_id`；Sidecar 创建本机 Identity / Device 后，使用团队安装配置中的 deployment bearer 自动提交精确的 `user_id + team_id + local_device_id + endpoint secret` 绑定。中央在一个锁事务中创建记录，同一 endpoint 的重复请求幂等，但换用户、换团队、换 secret 或复用已撤销 endpoint 都会 fail-closed。后续请求只使用 endpoint id + secret 认证，请求 body 不能覆盖 transport principal。

普通用户不需要向管理员索取、复制或保存额外凭证。自动登记失败时 setup 明确返回 `capability_mode=local_only` 和中央失败原因；本机 workspace、索引和推荐继续工作，团队搜索、上传与跨设备治理暂时关闭。检查中央 URL、deployment bearer 与网络后重新 setup 即可自动重试。

## 7. LLM 配置口径

shared-context 的 LLM 分两层：

| LLM 类型 | 位置 | 用途 | 当前状态 |
|---|---|---|---|
| 插件侧 LLM | Local Sidecar / Agent 插件侧 | 本机抽取、摘要、标签、证据整理、资源类型识别 | 可选启用；优先复用已有 description，缺失时生成轻量预处理字段，失败降级到确定性摘要。 |
| 中央服 LLM | Team Broker / Central Server | Generic / Artifact 治理、Design 与 User canonical 合并、Generic / Design 小候选语义判断、User Handbook 有界 rerank | 必需能力。候选必须先经工程 ACL 与扫描上界收窄；Design / User Proposal 未完成中央语义决策时保持 retryable，不产生伪 canonical revision。工程层负责 schema、identity、revision/hash、原子落盘和审计。 |

插件侧 LLM 和中央服 LLM 不是同一个治理角色。插件侧 LLM 只能处理本机授权材料，目标是把本机文件先整理成更好的 manifest；中央服 LLM 只能处理中央服已登记的 manifest / view slice / 授权摘要，目标是做团队目录治理。

所有本机与中央 User 治理的额度机制都保留，但默认 `llm_budget.enabled=false`，即不限调用次数和累计 token；SQLite charge / reservation / settlement / receipt 仍照常记录，幂等、崩溃恢复和审计不因不限额而关闭。后台 Route 事件总时限仍默认 300 秒，显式刷新默认 900 秒，单次 provider timeout、批大小、cards 数量和字段长度等稳定性边界也始终生效。

Design / User / Progress durable Route 都使用 240 秒时间片；Design / Progress 的最小启动窗口为 125 秒，User 为 185 秒。已有 Conversation projection 时优先完成 Admission、Note / Deep Extraction，不再先领取新的 history triage；Design 在没有 ready projection 时可并行运行独立的历史筛选与 Artifact 分类。首次历史按每批 12 个窗口做摘要 triage，同轮最多并发两批；Design 深化阶段最多 4 路并发 Admission 并持久化 `design-admission.v1`。User 历史 owner 长消息和 owner-authored Artifact excerpt 都按总长不超过 3,200 字符无损切分；单次 Admission 最多携带 32 个 anchors、最多 8 个语义最相关既有候选，并按 64K input hard cap 动态保留尽可能多的候选。默认 unlimited 时最多 3 路 Admission pack 和 3 路独立 Projection Deep，Deep 默认有 8,000 output tokens；启用限额时 Admission 与 Deep 按 cycle 输出池分配可用份额。所有 provider 仍受 endpoint 级 4 槽总上限。已提交部分 Deep 分片或完成 Admission 但当前 pass 已不足以安全启动 Deep 时进入立即 continuation，不记为 quota；卡片级语义安全拒绝只过滤该卡，整批为空时正常闭合，不重打相同 LLM。Route durable retry 按最早 `next_due_at_epoch` 精确唤醒，不额外等待普通 300 秒维护周期；长静默 discovery 仍保持低频。

使用 `ctx config llm-budget unlimited` 可切到不限额；使用 `ctx config llm-budget limit` 可按已保存数值重新启用，或同时传入 `--endpoint-daily-calls`、`--workspace-daily-calls`、User / explicit owner / central User 等参数更新限额。配置由运行中的 Sidecar 和 Broker 在调用前读取，无需手工重启。启用后默认 endpoint 128 次、workspace 48 次，`explicit_refresh` 预留 16 / 8 次，User 自动蒸馏 32 次/日、显式 owner draft 8 次/日、中央 User 32 次/日。

切换为 unlimited 会立即释放尚未执行的 quota retry：本机 `llm_quota_exceeded` 和中央 `quota_deferred:*` 不等待旧 retry time 到期即可继续。执行 deadline、provider、schema、权限等失败不属于额度拒绝，不会被该开关提前释放。

```powershell
ctx config llm-budget show
ctx config llm-budget unlimited
ctx config llm-budget limit --endpoint-daily-calls 128 --workspace-daily-calls 48
```

本机预处理策略：

| 情况 | 行为 |
|---|---|
| skill / rule / workflow 已声明 `description` | 直接复用 description，不调用插件侧 LLM。 |
| 无 description 且插件侧 LLM 可用 | 生成 summary、tags、intents、examples、`project_context_role` 和项目绑定证据。 |
| full digest 与 extraction contract 未变化 | 在 LLM 前 exact-hit 本机 extraction cache，复用完整 hints，不重复计费，也不因模型措辞漂移制造新 Artifact command。 |
| 插件侧 LLM 不可用、失败或返回非法 | 降级为确定性摘要和路径 / 类型规则，索引不阻塞；持久化指数退避，并在本批首次 provider 故障后熔断其余候选。 |
| 上传外部事实型资源到中央服 | Route 1 等只上传 manifest / summary / tags / hash / relative_path / owner_endpoint_id 等安全字段，不上传项目源文件正文。 |

`design_thinking` Route 的本地 LLM 只根据授权聊天安全投影和 Artifact 正文生成有界 `Design Change Proposal`；中央 Broker 的独立后台 worker 通过 `CentralDesignCanonicalDecider`，按 governed scope + 上层 object identity，把不同窗口、Codex / Cursor / Claude Code 和 endpoint 的兼容 Proposal 合并为一个 canonical `summary + evolution_text` revision。Decider 只能选择 ACL 隔离后的 current / top-K candidates；`evolve / supersede` 必须基于完整 exact target 正文输出完整合并 Markdown，不能改变 identity、scope 或 ACL。中央 LLM 不可用或返回越界结果时 Proposal 原样 retryable，不走确定性 new/evolve fallback。Proposal 与 canonical Note 都不包含原始聊天、LLM 思维链或项目文件正文。`upload_enabled + team_broker_enabled` 控制是否提交，`share_enabled` 只控制是否扩大现有 ACL，不新增权限。

生成正文统一进入公共 Generated Asset Repository：本机 local revision 与中央 canonical revision 分开编号，每个正式 revision 都保存不可变完整正文，并由 `latest_local`、`latest_owner`、`latest_owner_confirmed`、`latest_shared[grant_id]` 等命名 head 选择当前版本。Proposal 固定携带 canonical base revision/hash，中央通过 CAS、rebase、review 和 terminal receipt 收敛并发；新设备通过分页 catalog、change feed、binding receipt 和 exact revision 恢复，不依赖 `latest / previous` 事实文件或 `revision=0` 魔法读取。

该 Route 使用 `Admission -> Design Change Proposal -> central canonical revision` 契约；本地 Note 不能绕过 Proposal 直接覆盖中央版本，无可靠 turn 边界的 transcript 不进入自动治理。

Design Artifact 先批量分类并做父对象分组：只有产品 / 主要能力、系统 / 框架 / 跨模块约束和整体视觉系统成为独立 `design_artifact`；具体路由、组件和动效作为父对象的 `artifact_members`，使用端仍可定位其相对路径。开发 skill、守门 Agent、代码审查 / 测试工具和个人开发工作流默认不进入 Design Route，除非证据明确说明它本身是面向最终用户的产品能力。LLM 只输出唯一的 `artifact_disposition`，内部布尔状态由工程派生；单项缺失、引用错误或业务校验失败只重试该文档，不额外调用 repair LLM，也不阻塞同批合法项。精确 current-solution 查询走工程快速路径；歧义、宽泛和原因类查询才调用中央 LLM，语义缓存按实际 top-K candidate digest 失效。

父 Note 的搜索结果只披露最多 20 个 compact `artifact_members`。读取某个子文档必须调用专用 member resolver，并原样携带父 Note 的 Generated exact selector 与结果中的 `canonical_view_id`：中央先从父 exact immutable revision 取 member，再复核当前 Design Artifact cview、digest、scope、ACL 和在线 binding。`design_member_read.v2` 按 operation 闭合响应，并把分页完整性字段纳入强校验；denied 与 `availability` 不能夹带 content、matches 或 lines。`binding_display` 只允许无歧义相对显示，URI、绝对路径、UNC、traversal 和编码变体全部拒绝。summary/search/line_range/full_text 只回源被选中的子文档。

Artifact 使用 `max_read_bytes` 控制单次工具响应大小。已授权源文件支持整份搜索、按行定位和分页读取，每份源文本上限为 64 MiB 和 100 万行。来源端按内容哈希复用已解析的文本，文件内容变化后会重新检查。每页返回 `content_complete / at_source_end / next_start_line / total_lines / returned_bytes / source_total_bytes`。调用端应固定同一 exact selector 与 content hash，从第 1 行连续读到 `at_source_end=true` 后再报告完整读取。搜索命中超出响应预算时应缩小查询词。

中央 Design canonical 决策会记录它实际读取的 target revision/hash。提交前除了 Proposal base CAS，还必须复核 `observed_target_revision/hash`；另一请求若已推进 target，当前决策进入 durable retry，不能把基于旧正文生成的 merge 强行 rebase 到新 head。普通 Generated exact read 同样使用 `canonical_generated_exact_read_response.v1` 的闭合成功响应；字段多余、selector echo 不一致或 denied 响应夹带正文时全部丢弃。

Design 治理只覆盖产品、技术、美术三类持久设计对象。后台先运行 Admission Pass，依次判断 Persistent Object、Design Value 和 governed object binding；只有 `bound` 对象才进入 Note Maintenance Pass。分享稿、汇报、普通文档编辑和一次性执行过程不会生成 Note；对象有长期价值但归属不足时只写本机 `runtime/design-thinking/unbound-candidates.json`，不会进入 Manifest、中央队列或搜索。聊天所在 source workspace 与对象真实 governed scope 分开保存，跨 workspace 继续讨论不会改变既有对象的归属或 ACL。

`design_thinking` 首次接管只读取 adoption boundary 之前滚动最近 30 天且有可靠时间戳的聊天，以覆盖三到四周前仍有价值的设计测试和讨论。Codex 历史优先使用原生 Handoff Summary、用户输入和 `task_complete.last_agent_message` 构造窗口安全投影；双重消息表示、reasoning、工具调用 / 输出、token、patch、过程播报，以及强签名的 AGENTS/environment/system-reminder/中断注入不会进入设计治理 LLM。当前增量和显式治理请求优先于历史 backfill。

同一可信 session/window 下的多个 native rollout / compact / snapshot 文件属于同一个 logical conversation cluster。Codex 冷 inventory 先读取 workspace binding 与 opaque identity；同一 exact native session 只完整解析最大和最新两个代表，其余 rollout 候选在 source binding 前折叠。代表进入 cluster 后只形成一份 Projection / Evidence；没有可信 opaque ref 时仍逐文件读取，禁止按正文或 hash 猜测合并。

公共 Conversation Runtime 使用 `conversation_governance.v8`，历史发现始终有界：按 Resolver 注册顺序使用持久候选游标，每页最多检查 200 个 transcript 候选；Codex 先做轻量 binding / identity preflight，只有 exact session 相同才折叠为最大 / 最新代表，代表再以最多 4 文件并行做完整安全投影。单文件异常只形成 partial coverage。首个页面完成 bootstrap，未穷尽时 1 小时后续页，穷尽后每 24 小时低频发现新增来源。同一个 workspace 事件把 `event.created_at` 作为所有 Route 的精确 adoption boundary，Design / User / Progress 共享 route-neutral inventory 深拷贝。预览优先保留原生 summary、首尾消息、artifact hints，并为 User / Progress 均匀采样 owner turn；安全投影不含 reasoning / tool output。当前聊天在事件节流前写入本机 Conversation Inbox。每个 Projection / durable task 固定 `governance_slice_id`、origin window、activity generation、cursor upper bound 和 `work_episode_ref`；同一 logical cluster 的历史工程 chunk 共享一个 work episode，chunk 数量不能虚增独立证据。User Distillation 的事实证据仍只包含 authenticated owner 表达，assistant / summary 仅为 `context_only`；Progress 将 assistant final 单独投影为 `agent_progress_report`，只允许形成带工程 provenance 与未验证风险标记的 Work Package 进度，不能授权 Catalog、Attestation 或 `done`，summary 仍为 `context_only`。native 与 Hook 只按可信 opaque refs 聚类，晚关联由 durable repair 修复；相同文字出现在独立任务时不会被全局去重。Design / User / Progress 自动接管最近 30 天历史，Inbox 正文保留 14 天，原文不进入 ContextEvent、audit、diagnostic 或中央服。

User Distillation 的 `state.db` 使用 schema 17，Admission 只接受 `user_work_anchor_admission.v5`。schema 17 将 owner 长消息和 owner-authored Artifact excerpt 都无损切成总长不超过 3,200 字符的独立子片，并以公共 Runtime 的 durable work episode boundary 记录 Evidence；Admission 至多携带 8 个相关候选，并把每项压缩为合并判断所需的有界字段。单个异常 Projection 不会牵连同批其它 Projection；连空候选请求都超过输入契约时记为 `internal:llm_input_contract_exceeded`，不再伪装成 quota；Deep 未完成分片继续使用立即 continuation。它不读取旧子片 effect。`card_controls` 以 terminal receipt cursor 做 CAS，保存最新 binding terminal identity，并只从 completed receipt 投影 exact accepted canonical base；公共 Generated canonical-link 仍是权威。LLM / deep-card 语义 payload 只为崩溃重放短暂保留：正式 effect 后立即压缩，未闭合副本最多保留 14 天；删除 evidence、卡片或 draft 时，durable relation index 会先取消关联的非终态任务并清理本机与中央预算 replay 副本，SQLite secure checkpoint 同时清理 WAL。

Route 3 自动抽取会区分当次要求和长期做法。单次发布需要本人界定的个人词义、明确的长期原则或有分支、验收和停止条件的完整方法。其他候选跨独立会话积累，提炼时比较历史信号，把来源案例放入 `origin_examples`。推测的适用场景不计入重复证据。质量不足的自动卡留在 `quality_hold`，后台恢复上传时也不会补发。中央审核要求给出另一个可用任务、具体行动变化和适用边界。详见 [个人蒸馏发布条件](../routes/route-user-distillation.md#71-本机正式卡与中央发布门)。

可在本机私有配置中设置 `SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL`，单独指定深度提炼模型。留空时沿用插件模型。预筛和准入使用插件模型，深度提炼复用相同服务地址、协议与 Key。切换服务时请确认指定模型仍然可用。中央审核使用中央服模型。

Route 2/3 都先在本 endpoint 完成跨窗口收敛，再向中央提交。Route 2 使用不可变 Window Projection 和持久 Admission stage，再按 governed object identity / matched resource 领取 keyed lease，重新读取本机 Note head 并以 parent revision/hash CAS 写下一 revision，最后生成 Proposal；中央只治理跨 endpoint 的同对象 Proposal。Route 3 以 durable work episode boundary 而非工程 chunk 计 Evidence，candidate/card identity 领取 keyed lease 后重新读取并做 Evidence 集合并集、Deep 与 revision CAS；中央只归并跨 endpoint 的同 owner 兼容候选。窗口并行因此不会把单机竞争或 lost update 推给中央 LLM。

User canonical 归并使用专用 `user_knowledge_canonical_maintenance.v3`，不复用 Generic Steward 输出。工程先按 verified owner、ACL、card type 和语义锚点收窄候选，再 exact hydrate 至多两个完整候选，其余只给有界片段；`evolve / supersede` 只能选择完整候选并携带 observed target revision/hash，提交前 CAS 失败即 durable retry。

Owner 的 Handbook 搜索会合并中央 `user_collaboration_handbook_index.v11` 与本机 owner-only `local_user_handbook_index.v6`。Route 3 正式卡的主 Scope 是 `owner_team_handbook`，`distill_enabled=true` 时 clean exact revision 自动取得团队 grant；关闭后中央消费层会同时拒绝非 owner 搜索和已经发出的 exact selector，重新开启无需逐卡重建 grant。两种索引统一返回闭合 `user_handbook_read_selector.v1`，`source=central | local` 的字段不能混用或由 Agent 重建；本机分支由 Sidecar 直接查询，不经过中央 HTTP。`consume_user_handbook_tool` 在授权搜索后读取 exact revision，并按 `interpret_expression / understand_judgment / apply_method / collaborate_with` 返回结构化解释、行动、边界或步骤，不返回整张卡片正文；搜索和精确读取工具继续用于浏览和诊断。中央当前 canonical revision 优先于基于旧 canonical base 的本机分支。中央不可用时，本机正式 revision 仍可搜索、精确读取、解释和按步骤解析本机 owner-private Artifact 组件，但融合结果必须是 `partial`；本机候选标记 `central_freshness_unverified`，存在 canonical base 时再标记 `canonical_freshness_unverified`，不能把未核验中央新鲜度包装成 `ok`。搜索请求只读已有索引；索引缺失或 stale 时明确返回不可用，由启动或后台维护重建。

所有 MCP、Sidecar、Broker、Generic、Artifact、Design、Handbook 与渐进读取的 query 入口共享同一闭合契约：原始 query 最多 2000 字符，归一后的工作词最多 24 个，超限在进入搜索或读取前明确拒绝。durable audit / diagnostic 只记录 `query_hash`（`sha256:` + 64 位十六进制）、`query_length` 和 `term_count`，不保存 raw query。

`inspect_user_context_tool` 按 Generic、Artifact、Design、Handbook 四个数据面分源返回。每个数据面都先在权限分区内有界召回，再复核当前权威事实，并分别报告 budget、scanned、truncated、catalog version 和 index kind；不可见资源或项目的数量、标题和摘要都不披露。Handbook 卡片使用专用 Handbook selector，不伪装成 Generic selector。

Artifact 读取不接受 bare base selector。中央授权链固定 `cart + canonical record revision + cview/revision + source endpoint aview/revision + source binding/revision + route_scope + governed_scope_ref + grant_scope_ref + operation + full digest`；view scope 表示资源由哪个 Route / scope 治理，grant scope 表示本次向哪个范围授权，两者分开校验。Route 1 尚无 Project scope 时，本机 selector 固定 `aview/revision + artifact_view_authority=local_workspace_artifact_view.v1 + local_workspace_view_ref + current workspace`，不携带 governed scope，正文交给 Agent 原生文件工具读取。User 方法组件始终使用 owner-private `user_distillation` cview，`content_strategy` 只有 `local_only` 和 `owner_read_through`，Playbook 不上传组件正文。

User Proposal 的 scope 唯一来自 manifest 的 `governed_scope_applications[]` 与一一对应的 `scope_application_attestations[]`；每卡两组数组均最多 20 个且 `scope_ref` 唯一。envelope 不保存第二份顶层 scope / ACL / lifecycle 字段，因此 proposal hash、outbox 与中央校验共享同一个 wire shape。

中央服 LLM 使用独立的 OpenAI API 兼容配置，不读取其它聊天产品的通用变量：

| 配置 | 环境变量 |
|---|---|
| Endpoint | `SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT`；由中央服管理员明确配置，无内置地址 |
| Model | `SHARED_CONTEXT_CENTRAL_LLM_MODEL`；由中央服管理员明确配置，无内置模型 |
| API Key | `SHARED_CONTEXT_CENTRAL_LLM_API_KEY`，或 `SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV` 指向的专用变量 |
| Key 来源 | `SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE` 默认 `env`。主机管理员可在私有 `.env` 中设为 `member`，让 Broker 从本机状态目录的 `member.env` 读取 Unity 面板保存的 Key |
| 批量治理大小 | `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE`，默认 `3`；只批量传 manifest 摘要、标签、意图和轻量相关候选，不上传正文 |
| Fast Worker | `SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS=1`、`SHARED_CONTEXT_CENTRAL_FAST_BATCH_SIZE=100`；只提交 Artifact command / receipt / 初始搜索文档并入队 Steward，绝不调用 LLM |
| LLM Worker | `SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS=2`、`SHARED_CONTEXT_CENTRAL_LLM_BATCH_SIZE=32`、`SHARED_CONTEXT_CENTRAL_LLM_CONCURRENCY=8`；Generic、Generated、Artifact 共用一个全局有界并发池，最大并发可调至 32 |
| Sidecar Artifact 快速同步 | `SHARED_CONTEXT_FAST_ARTIFACT_SYNC_SECONDS=2`；只同步 command、receipt、grant、feed 和 binding，不运行 Route 或 LLM |

Generic 与 Artifact 发布固定为“先确定性提交、再异步治理”，不存在同步发布模式或外部 maintenance 冒充入口。Broker 的 Fast Worker 与 LLM Worker 相互独立，所以慢 LLM 不阻塞 Artifact terminal receipt 和初始可搜索状态；LLM Worker 在同一全局并发上限内并行处理 Generic Steward、Design / User Proposal 与 Artifact Steward。Generated Proposal 跨 owner/project ACL partition 并行，同一 partition 内按提交顺序串行完成语义判断，让后一个请求看到前一个刚提交的 canonical head，避免重复 LLM 与陈旧候选；领取 lease 会覆盖这段有界等待。最终写入继续由 SQLite 短事务、lease、版本复核、CAS 和 superseded 检查收敛。

Generic Steward 的 durable job 唯一使用 `central_maintenance_job.v2`，保存 `attempt_count / retry_after_epoch`，失败从 30 秒开始指数退避、最长 3600 秒。LLM 调用期间不持全局文件锁；返回后在锁内按完整 Resource + matched Project token 做 CAS。资源被更新时旧结果丢弃并重新排队，资源已撤回时任务闭合，旧 LLM 结果不能把它复活。

插件侧 LLM 和中央服 LLM 使用不同前缀：

| 配置层 | 前缀 |
|---|---|
| 插件侧 LLM | `SHARED_CONTEXT_PLUGIN_LLM_*` |
| 中央服 LLM | `SHARED_CONTEXT_CENTRAL_LLM_*` |

插件侧 LLM 同样只读取自己的配置前缀：

| 配置 | 环境变量 |
|---|---|
| Enabled | `SHARED_CONTEXT_PLUGIN_LLM_ENABLED`，默认 `auto`：有 key 时尝试，失败安全降级。 |
| Endpoint | `SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT`；面板按协议提供可编辑的默认地址，确认保存后使用；运行时无隐式地址回退。 |
| Model | `SHARED_CONTEXT_PLUGIN_LLM_MODEL`；由成员在本机明确配置，无内置模型。 |
| API protocol | Unity 面板仅提供个人 API Key，使用 `chat_completions`。底层配置 `SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL` 仍支持 `chat_completions` 和 `responses`。 |
| API Key | `SHARED_CONTEXT_PLUGIN_LLM_API_KEY`，或 `SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV` 指向的专用变量。 |
| Design 后台超时 | `SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS`，默认 `120`；独立于交互式 `SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS`。 |
| User Distillation 后台超时 | `SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS`，默认 `180`；Admission / Deep 不继承 8 秒交互超时，并仍受单次 Route 时间片与总维护时限约束。 |
| 后台维护检查周期 | `SHARED_CONTEXT_BACKGROUND_MAINTENANCE_SECONDS`，默认 `300`；按相邻两轮启动时间计算，本轮耗时会从下次等待中扣除，但每轮后至少休息 `min(60, interval)` 秒，避免长维护形成“运行耗时 + 300 秒”的隐性延迟或无间隔热循环。检查长时静默、删除指令和同步状态，`service_reconcile` 仍遵守每 workspace 的 3600 秒默认节流。 |
| 长时静默 | `SHARED_CONTEXT_LONG_SILENCE_SECONDS` 默认 `1800`；`SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS` 默认 `21600`。Window Runtime v11 只让可靠 idle window 在最近活动后的 24 小时 horizon 内产生 `agent_window_long_silence_observed.v4`；producer authority 位于 payload 外，并以窗口 episode、Inbox ref/high watermark、activity generation、silence period、claim、lease 和 facts digest 做 SQLite WAL fencing。 |

插件侧与中央侧所有真实 LLM 调用都要求 provider 支持 Chat Completions Structured Outputs：请求固定使用 `response_format.type=json_schema + strict=true`，每个 task 使用稳定静态 JSON Schema；doctor / ping 将能力报告为 `json_schema_strict_required`。系统不再回退到 `json_object`、Markdown fence 清理或二次 schema-repair LLM。Strict 保证闭合字段、必填项、类型和固定枚举，但 exact resource / observation / evidence ID、完整覆盖、跨字段组合、权限、大小和 CAS 仍由工程 validator 校验。User Deep 每个 pack 只让模型回传 `d1..dn` 单一短别名，工程通过本次调用的闭合映射还原内部 anchor / admission exact refs，避免模型复制两个长 opaque ID 时错位。HTTP / 网络 / timeout 归为 provider failure；refusal、`finish_reason=length/content_filter`、结构化输出缺失和业务 validator 失败保持不同错误语义并进入各自 durable retry；User journal 保存无正文的 HTTP / URL / strict-output / validator 稳定 detail code 供诊断。

工程不会把 API Key 写入源码或文档。Generic Central Steward 继续把结构化 action 写入 Generic timeline / maintenance files；Artifact Central Steward 则把 durable job、exact-view projection 和 action 写在 `artifact-registry.db`，不生成重复目录文件。两者都先做工程权限和 schema 校验；缺 key、调用失败、低置信度或非法响应时保留 retryable/pending，不用写死分类伪造 LLM 结果。Design canonical decision 失败时不提交 revision，由同一 Proposal 重试。任何 LLM 都不能绕过 RouteRule / Ability / EffectApplier、Artifact identity/ACL 或 Generated Commit Coordinator 直接写权威状态。

## 8. 数据边界

- 外部项目文件和方法组件默认只登记 Resource / Artifact Manifest、摘要、digest、权限和安全 locator，不长期缓存正文；Design Note 与用户知识卡等正式生成资产按不可变完整 revision 受控保存。
- 本机一个随机 `lart_*` base 只保存物理身份、稳定 full digest、source binding、版本与 lifecycle；每个 `route_scope + scope_ref` 使用独立 `aview_*` 保存语义、Manifest、authority 与 ACL。同一文件可被 Route 1、Design 和 User 共用 base，但 sibling view 权限绝不取并集。Route 1 的 `local-workspace-view_*` 只属于 `local_workspace_artifact_view.v1` 本机 authority，不是 GovernedScope；bare `lart_*` 始终不可发现或读取。
- 中央一个 `cart_*` base / source binding 对应同一外部 Artifact，每个 Route / Scope 使用独立 `cview_*`、grant、revision 与 terminal receipt。中央 Artifact Registry v11 的 SQLite 是唯一权威，并在同库保存权限分区搜索及 exact-view Central Steward 投影；不再向 `resources / projects / users / capabilities / indexes/search` 双写 Artifact 文件。Broker 只在响应层合并 Artifact、Generated 与 Generic 三个平面。搜索和读取必须选择明确 view，多视图 `cart_*` 直接读取 fail-closed。Command 的 retry/review 状态、CAS cursor 与到期 rejected receipt 同样只在该权威库中；HTTP/Client/MCP 控制入口只披露 status 元数据，不披露 retained payload。
- 同一 endpoint 的文件即使位于另一个已登记工作区，也返回经本机授权验证的绝对路径并交给 Codex / Cursor 等 Agent 的原生文件能力；Agent 沙箱拒绝时显式增加目录权限。只有其它电脑上的文件才通过 HTTP owner-side read-through 按 `resource_id + exact_selector` 只读读取；裸 ID、展示路径或 stale selector 均不可读。
- 中央不保存外部 Artifact 正文、patch 或 owner 绝对路径；读取必须经过选中 view 的 scope、ACL version 与 exact-version grant。
- 安装脚本会从 `shared-context.config.json` 写入本机中央服配置，Local Sidecar 自动通过 HTTP Broker 发布、列出和 read-through。
- 插件目录不 import 中央服实现；MCP 只调用插件侧 API；中央服不 import 插件实现。`DesignGeneratedRouteStrategy` 唯一位于 `shared_context/central/design_strategy.py`；跨边界的 User 知识常量、组件绑定与 Generated Proposal hash 分别只位于 `shared_context/contracts/user_knowledge.py`、`user_components.py`、`generated_proposal.py`。根包保留 `cli.py`、`hook_adapter.py`、`installer.py`、`service_manager.py`、`version.py` 和包初始化文件，其中 Hook adapter 与 Service Manager 分别承担基础设施入口与服务生命周期。
- 云文档、功能统计、产品 UI 当前冻结，等方案明确后再进入实现。

中央服是三个独立数据面，不是“所有内容都改成一个数据库”，也不要求空服启动时先创建一套空业务目录：

```text
team-broker
├── artifact-registry
│   └── artifact-registry.db              # Artifact 权威、ACL、搜索、Steward job/projection
├── resources
│   └── generated/...                     # Generated canonical 完整不可变 revision
├── governed-scopes                       # 中央 Project/owner scope authority
├── projects / users / capabilities       # Generic 业务投影；有数据时才创建
├── timeline                               # Generic durable governance job/action；有数据时才创建
├── indexes
│   ├── search/current.json -> generations/...       # Generic immutable generation，v9
│   └── generated-route-search/.../current.json      # Generated immutable generation，v9
├── transactions / commands              # Generated/User durable control state
└── audit.jsonl                           # 有审计事件时创建
```

逻辑产品视图仍是 `projects / users / capabilities`，但 Artifact 不会为了让目录“看起来有文件”再双写一份 JSON；它由 SQLite 权威和 HTTP 聚合提供。Generic 使用 manifest/projection 文件和 immutable search generation；Generated 使用不可变正文 revision、head/grant 与 route search generation。中央搜索先分别在三个数据面做 ACL-first bounded recall，再合并 compact metadata 与 exact selector；Design 只有在工程排序仍有歧义时才允许中央 LLM 对已授权 top-K 重排。搜索不读取正文。

Generic search v9 同时索引 producer 的 bounded summary/tags/intents 和 Central Steward 治理投影；中央归一不能抹掉资源原先可被搜到的关键词，隐藏资源也不能占用 240 candidate budget 或进入 hit count。Artifact 搜索同样保留 manifest content index 与 Steward enrichment。Generated search v9 为 owner 与每个 active grant 建立 ACL-first partition，但 term posting 只按 resource 保存一份，权限关系独立保存并在查询时联接；中央共享 scope key 固定包含 `scope_ref + acl_version + lifecycle_epoch`，Artifact 与 Handbook 也遵循同一分离规则，旧 ACL/lifecycle 候选不会占用当前授权的有界窗口。不存在全局 shared 粗召回。Generated search generation 只保留当前与最近两个旧版本，Windows 正在读取的旧文件延后到后续维护重试。Broker 的 `workspace` 与 `project` 搜索都表示“由当前 `workspace_path` 唯一映射出的那个中央 Project”；无映射、歧义或未授权时返回空中央项目候选，不退化成所有可访问项目。Route 1 的 local-workspace view 不进入 Broker 索引，而由 Sidecar 当前 workspace 的本机推荐返回。`team` 才表示当前用户所有可发现的共享 team/project 资源，并排除 owner-private。

`projects/` 表示项目维度，不只表示公共项目。普通 workspace setup 先持久发布启用事实；后台事件消费在中央可用时确定性建立默认团队可访问的 project。`governance_state=private | public` 只决定治理策略，不决定谁能访问。Central Steward 只能把资源分流到已有且已授权的项目视图。负责人显式确认后才把治理状态提升为 public，并启用 official resource 与公共任务 Route；项目访问由独立 `access_principals` 控制。

中央服配置文件：

| 配置位置 | 作用 |
|---|---|
| `shared-context.config.json` | 团队默认配置，团队维护一次，普通成员不需要改 IP。 |
| `~/.shared-context/config.json` | 安装脚本写入的本机运行配置，Sidecar 默认读取这里。 |

环境变量 `SHARED_CONTEXT_BROKER_URL` / `SHARED_CONTEXT_BROKER_TOKEN` / `SHARED_CONTEXT_OWNER_URL` / `SHARED_CONTEXT_OWNER_TOKEN` 仍保留为高级调试覆盖入口，不是普通新人必填项；`ctx config show` 会脱敏中央 bearer 与 endpoint secret。

## 8.1 项目视图、公共项目与中央服目录口径

「共享当前项目」将当前目录纳入 shared-context 的本机读取、索引和路由范围。项目资料的同步和访问遵循现有授权。

`projects/` 表示项目维度视图，不表示“只有公共项目”。项目负责人进入真实项目目录后，在 Agent 中声明“把当前项目作为公共项目管理”，系统沿用普通 workspace 识别流程，把已有项目视图提升为 public project，保存项目识别信息、repo fingerprint、负责人和 official resource id；独立 route config 结构待后续补齐，当前路由线索主要保存在 route hint / steward action / indexes 中。

| 场景 | 当前产品规则 |
|---|---|
| 普通用户启用目录 | 创建本机 workspace，以 `enable_generation` 幂等发布 `workspace_enabled` 后立即返回。独立 durable event worker 再确保默认团队可访问、治理状态为 private 的 project / scope，按订阅运行 Route 并同步回执。不会创建 public project。 |
| LLM 判定资源服务某项目 | 只能把资源归入已经由工程身份事实建立、且 caller 有权的 project；LLM 不能发明 project、成员或 ACL。 |
| 公共项目 | private 治理状态经过负责人显式确认后升级为 public，才能启用 official resource 治理流程和公共项目本地 checkout 命中；项目访问仍由独立策略决定，official resource 的 CLI / MCP 管理入口待补。 |
| 项目公共文件 | 如果所有开发者都 checkout 到本地，中央服不缓存正文，只保存必要索引。 |
| 中央服目录 | 按 overview / resources / projects / users / capabilities / timeline / indexes 组织 Manifest、视图、索引和审计。 |

`@shared-context 把当前项目提成公共项目` 只改变现有项目的治理状态，不扩大或收窄访问权限。项目一旦启用默认对当前认证团队开放；不希望接入中央服时不要启用，需要限制已启用项目时使用独立项目访问策略。项目负责人可以分别维护 maintainer、协作成员和访问策略；成员关系本身不授予访问。治理端 Route 1 已重新定义为“项目上下文资产治理”，`workspace_enabled` 只是触发事件之一。

本地文件判断采用三档：

| 判断 | 行为 |
|---|---|
| `owner_endpoint_id == 当前 local_device_id` | 同设备资源，优先返回本机文件引用。 |
| 当前资源属于当前 workspace | 返回 `local_file_references`，Agent 用原生文件工具读取。 |
| 公共项目资源且当前 checkout 的 Git remote / SVN 指纹与项目匹配，`relative_path` 本地存在 | 返回当前 checkout 的本地文件引用；找不到则回退 read-through / snapshot。 |

## 8.2 Route 1 当前契约

Route 1 治理当前 workspace 中真正可复用的 rules、skills、workflows、Agent assets 和 project tooling。`workspace_enabled`、`workspace_opened`、`ctx index`、窗口长时静默、`service_reconcile` 与显式刷新只是低频机会；它不监听每次用户输入、文档变化或 file watcher。新增 / 复制的 Markdown 会在后续低频机会被重新发现，是否收录仍由 policy、Rule 和 evidence 决定。

Route 1 将完整 inventory 与每批最多治理 300 项分开。持久 source cursor 会在后续机会继续推进，最终覆盖所有候选；root 不存在、walk/stat/README 异常会把 inventory 标为 incomplete，此时不判 missing、不发 unregister、也不提交 cursor，单文件不可读只记 uncertain。`workspace_enabled / workspace_opened` 不运行 LLM；其它机会始终受 Route 内单 pass 时间、批量和 provider timeout 等稳定性边界约束，只有启用 `llm_budget` 后才额外受共享日额度限制。

高置信资产先进入 Local Artifact Registry 的 `lart` base。正常入口会在 Route 前自动 ensure/refresh 默认团队可访问、治理状态为 private 的 Project 并同步 exact governed scope，随后建立唯一 project `aview`、提交 manifest-only Artifact Command，并在中央形成 `cart + cview`。缺 project scope 时建立 authority 为 `local_workspace_artifact_view.v1`、ref 为 `local-workspace-view_*` 的本机 `aview` 并返回 `project_scope_required`；它只允许创建它的当前 endpoint、owner 与 workspace 本地发现和使用，不建 `cview`、不发中央 Command，也不进入 governed `artifact_scope_ref`。同一 endpoint 的 `workspace_id` 与 resolved root 双向不可重绑，dismiss / re-enable 自动复用原 ID。精确 scope 到达时，在同一 SQLite 事务只将对应 workspace 的本地 view 替换为 project view，不删除 sibling。完整 inventory 中，已进入发布链的 `missing + unregister outbox` 原子提交；只有 local-workspace view 且没有 Command / canonical binding 时，只在本机事务标记 missing 并删除 view，绝不发 unregister。Detector、Rule、Ability 与 EffectApplier 仍保持分层，LLM 不能决定权限、发布或直接写权威状态。

## 9. 测试

日常开发按改动层级运行相关测试文件或小组合；公共契约改动再扩大到相邻模块。交付前固定执行 `compileall`、`git diff --check` 和一次 `pytest --collect-only`，确认所有测试都能收集且没有 import error。只有发布验收、跨多个公共底座的大改或精准回归暴露未知影响时才运行全量测试，不要求每次修改都等待全部用例执行完。

```powershell
python -m pytest -q tests/test_setup_and_boundary.py tests/test_mcp.py
python -m compileall -q src/shared_context
python -m pytest --collect-only -q
```

当前正式测试覆盖：

- 首次启用和身份缺失流程。
- Agent 对话式 `agent_setup_flow` 可完成 user_id 填写和 workspace 启用。
- 当前目录作为 workspace 边界，不自动提升到 Git / SVN 根。
- Registry 和 list / inspect 不返回完整正文。
- `read_context_resource` / `ctx read-resource` 支持按 `resource_id + exact_selector` 做 summary、search、line_range、full_text 渐进读取；同一 endpoint 的本机文件返回原生文件工具指引，跨已登记工作区同时返回授权绝对路径。
- Context Pack 的 loaded / local_file_references / skipped / boundaries / must_not_claim。
- Context Pack `max_tokens` 裁剪和裁剪说明。
- Team Broker owner-side read-through 只按本次发现返回的 exact selector 与授权 grant 通过 HTTP Owner Endpoint 读取。
- Team Broker owner-side read-through 支持整份授权文件的 search、任意行 line_range 和可续读 full_text 页面，不暴露 owner 机器上的 locator；32 KiB 默认值只约束单次响应。Agent 必须遵守返回的 `completion_contract / must_not_claim`，不能根据残缺页归纳“原文结束”或“完整方案只有这些”。
- Generic Resource 发布后先确定性写入 Generic manifest、owner/user 视图与 immutable search generation；`projects` / `capabilities` 由后续 Central Steward 的 `view_route`、项目身份或 official resource 关系驱动，不靠资源类型或路径写死推断。Artifact 和 Generated 不向这些 Generic 文件双写。
- 使用端只能基于本机资源或当前用户可见团队资源继续 inspect / check / pack，不能靠猜 resource_id 读取隐藏团队资源。
- workspace setup 只提交本机 workspace fact 和 durable `workspace_enabled`，不等待 Route 或中央服；事件 worker 随后建立默认团队可访问、治理状态为 private 的 project。LLM 只能把资源归入已有且已授权的 project。private/public 只驱动治理策略；负责人显式提升为 public 后才允许 official resource 挂载并启用公共任务 Route，挂载仍要求 maintainer 权限。
- Sidecar 通过 HTTP Broker 发布、列出和加载团队资源。
- 安装器会写入本机中央服配置，Sidecar 可不依赖环境变量接入 HTTP Broker。
- HTTP Sidecar token 校验和 HTTP owner read-through。
- Route 1 按项目上下文资产治理；代码验收以 `routes/route-1-project-context-assets.md` 为准。高置信项目上下文资产会 manifest-only 自动提交中央服，不确定候选进入 pending/review。
- Route 1 不监听每次用户输入或文档变化；新增候选由 workspace open、窗口长时静默、service reconcile 或显式刷新低频发现。同 workspace 的后台机会由 durable lease + generation / dirty bit 合并，运行中到达的新机会会补一轮。
- Route 1 和 `read_context_resource` 会写 source fingerprint cache，仅保存 hash / mtime / size / access_status / 操作边界，不缓存正文、命中片段或 query。Route 1 另用 source identity + full digest + schema/prompt/model contract 缓存完整本机抽取 hints；内容或 contract 改变才重新调用插件 LLM。
- Design Route 的 30 天历史边界、Codex 原生 summary / turn final 投影、双记录去重、执行噪声排除、窗口外历史过滤和当前增量优先级。
- Design / User / Progress 自动 reconcile 与长时静默只发现、排队和维护，Conversation LLM 统一由持久公平 durable dispatcher 消费；三者使用 240 秒 Route 时间片，Design / Progress 要求 125 秒、User 要求 185 秒启动窗口，余量不足时保留任务而不旁路启动，explicit refresh 保留直接有界处理能力。
- MCP JSON-RPC tools/list 返回显式 inputSchema，服务版本使用包版本；SDK 2.x 的 MCPServer / Cursor 路径保留真实函数签名，全部正式工具都有字段级 schema，避免参数退化为 `kwargs`；个人权限与 Owner Knowledge 控制均通过 Agent 对话式入口执行；`@shared-context 共享当前项目` 进入工作区接入流程。
- 服务生命周期和全量重测清理：`ctx service start/stop/status`、`ctx mcp uninstall`、`ctx dev reset --all --allow-central-reset --remove-mcp`；Windows bat 默认按中央服地址自动降级，避免成员机器误清中央服资源。
- Generic 与 Artifact 发布都先确定性提交，再由 Broker 内部 durable worker 异步调用 Central Steward；不存在外部 maintenance HTTP/MCP/CLI 执行入口，也不存在同步发布治理模式。Generic job/action 落在 Generic timeline，Artifact job/projection/action 只落在 Artifact SQLite。
- Design / User Proposal 由同一中央控制面领取 durable job；中央 LLM 缺失、失败、超时或返回越界结果时保留 retryable，不生成伪 canonical revision。Design 精确问题走工程快速路径，只有已授权 top-K 仍歧义时才调用中央语义判断。
- 项目负责人设置入口要求团队管理员或现有项目负责人；首次公共项目负责人配置允许 bootstrap。
- 使用端不保留全量可见目录缓存。`central-search` 结果缓存只有在 Broker 在线返回相同 `catalog_version + permission_version` 且 TTL 有效时才命中；Broker 不可达时不继续推荐 stale 团队候选。本机 owner Handbook 使用独立的正式卡片派生索引，不是团队搜索缓存。
- 同设备资源和公共项目本地 checkout 会优先本地化为 `local_file_references`，公共项目未命中本地文件时回退 shared-context 授权读取链。
- Generic publish 会写入 Team Broker，并由内部 Central Steward worker 异步分流；Artifact 与 Generated 使用各自的 Command / Proposal 入口，public project 提升仍需要负责人显式确认。
- 外部事实资源在 owner offline 且 snapshot policy / grant 明确允许时，才返回带版本与来源标记的授权摘要；Design / User 正式生成 revision 直接从中央 exact-read，不把 snapshot 当作另一条正文来源。
- Cursor / Codex / Claude Code MCP 安装配置写入。
- owner offline、撤回和 MCP 工具描述。
- Assist Runtime 的 durable Aggregate/CAS/replay、双 applicability fence、valid-only 精确 coverage，以及 Route 1～3 Verification Sweep 的 2/2/4 配额、续 `verify`、重启恢复和预算拒绝不推进；Sweep proof 必须从目标 Binding 的 exact selector、fragment、claim、comparison key 与 semantic value 重算 `evidence_claim_ref`，不能用正确 target key 绑定另一条 claim。
- 同一任务的 checkpoint 在 256 个固定跨进程 stripes 上串行，guard 内再次核对 replay、revision 与 nonce；同 revision 并发只允许一次权威读取，超时返回 replay / stale 或 retryable busy。checkpoint、JsonStore、服务 launch / owner、Progress 公共状态、Generic Search generation 和 Generated Commit Coordinator 共用持久 OS byte-range file lock；release 不删除锁文件，进程异常退出由操作系统释放。
- Route 4 普通分页续接、单 checkpoint Completion Gate 全量 Exact Read、passed-only coverage、历史状态隔离与最终 Work View Token barrier。
- Hook ingress v5 / WindowActivity v11 的 crash-gap 重放、8 天 observation receipt、`redaction_pending` secure checkpoint、`draining / blocked` shutdown 与真实 Sidecar 启停。

## 10. 关联文档

- `../任务卡.md`
- `../产品方案.md`
- `../确定性上下文加载MVP技术方案.md`
- `../完整实现任务书.md`
- `../使用端产品化方案/使用端产品方案.md`
- `../使用端产品化方案/使用端技术方案.md`
- `docs/implementation_review.md`
