# Windows 成员客户端与 Unity 分发

成员不需要源码、系统 Python、uv 或 pip。shared-context 在开发环境中构建独立的 Windows x64 目录程序，再随 Unity `McpServices/Editor/Distribution` 的工具包分发。中央 Broker 独立部署，不进入成员客户端。

## 构建成员程序

在 Windows 的项目 Python 3.12 环境安装 `.[build]` 后执行：

```powershell
python scripts/build_member.py --config shared-context.config.json --output dist --broker-state-home C:/Users/<主机用户>/.shared-context-dev
```

结果为 `dist/shared-context-client/`。它包含 `shared-context-client.exe`、运行库、团队运行配置和 `client-release.json`。构建不会复制 `.env`、用户身份、数据库、测试或业务源码文件。PyInstaller 目录模式避免 Hook 每回合自解压；这是分发封装，不承诺防止逆向工程。

`--config` 是明确批准向成员分发的团队配置。`--broker-state-home` 指向当前中央服状态目录，只将其中 `central.token` 用作团队接入凭据，不复制个人模型密钥或来源端私钥。构建先使用所选地址和凭据验证中央服 `/health`，失败就停止。未提供状态目录时使用配置文件中的凭据，同样验证连接。用户已有运行配置优先保留，已知旧发布默认地址及凭据按下述迁移规则更新。

`mcp`、`hook`、`prepare` 和受限 `cli` 共用该程序；成员 CLI 只允许 Sidecar 服务和本机运行配置命令，没有 Broker 启停、中央重置或任意旧 Python 模块执行入口。

## 接入 Unity 工具包

在独立的 Windows Python 3.13.9 环境中按 QZ 的 `requirements.lock` 准备依赖，然后在 `McpServices/Editor/Python` 执行：

```powershell
python build_distribution.py --output ../Distribution --shared-context-client F:/shared-context-main/shared-context/dist/shared-context-client
```

Unity 网关保持自己的 Python 3.13/MCP 2.2 运行环境；共享上下文使用已打包的独立运行环境。客户端默认注册 `qz_gateway`，在面板明确勾选共享上下文后才注册 `shared-context`；消费工具及 Assist 入口由独立 MCP 提供，上下文不加入网关的逐次发现和转发链。

Assist 的对外参数 Schema 使用普通对象树，避免宿主在转换条件组合时把入口显示成无参数工具。服务端仍校验完整的跨字段契约，包括 Ticket、完成声明、设计主题和 Professional Lens 授权；简化发现格式不会放宽调用权限。`subject_mode` 只描述 Design 主题，普通项目规则或工作状态查询使用 `none`。

普通资源发现对精确匹配的本地与中央文件优先保留本地读取入口；Assist 内部召回则保留同一条已授权中央命中的完整 Exact Selector，用于版本固定的摘要消费。只有本地绑定和中央命中的身份、版本及摘要完全一致才合并，不从本地摘要猜测或构造中央授权。

Assist 的纯解释型查询会检索当前身份有权访问的各工作区资料，支持在另一个项目窗口查询已分享的说明文档。其他工作区的文档仅作为参考，保留来源边界，不覆盖当前项目规则，也不作为当前项目实现或验收的证明。实施、评审和正式验证仍按当前工作区及已有绑定收窄；检索范围变化不授予新的读取权限。

说明类查询和同一任务的 `explain + watch_delta` 重查使用 6 秒检索、10 秒内核总预算，重查继续保持授权的跨工作区范围。普通开发辅助保持较短预算。MCP 只向 Agent 提供四个直接查询领域；仅传 `shared_resources` 等修饰项时立即返回纠正指引，避免显示成功却没有实际检索。参数纠正由 Agent 完成，用户无需理解或填写这些字段。

## 项目上下文文件发现

启用工作区后，Sidecar 识别 `.agents/`、`.codemaker/` 及其后代目录中的允许文本文件，包括 `.agents/rules/`、`.agents/skills/` 和 `.agents/superpowers/`。这两个目录也可出现在工作区子目录中。既有的 `AGENTS.md`、`CLAUDE.md`、Cursor、Codex、Claude 和 Copilot 上下文入口继续支持。

普通目录支持 `rule` / `rules`、`skill` / `skills`、`workflow` / `workflows`，入口限于工作区根目录或其直接子目录，例如 `skills/review/SKILL.md`、`aaaa/skills/review/SKILL.md` 和 `aaaa/rules/project.md`。识别到入口后可继续读取其深层后代文件；`src/game/skills/` 这样的更深普通目录不因同名而自动纳入。目录名不区分大小写，规则、技能和工作流分别标记相应资源类型。

发现只产生 Route 1 候选，实际抽取和上传仍遵循本机权限、路径边界、敏感内容检查及项目归属判断。`.git`、`node_modules`、构建缓存和不允许的文件扩展名仍排除；未启用工作区不会因此自动开始索引。

## 安装与更新

首次点击 `Tools/mcp服务` 后，Unity 记住当前工程的接入意愿。以后在 Editor 稳定时比较发布清单，版本变化才重新准备；同版本失败不在每帧循环重试。Editor 通道恢复和本机 Sidecar 是独立生命周期。

共享上下文还需要独立勾选“启用共享上下文 MCP 与 Hook（当前电脑）”，新安装默认关闭；网关接入意愿不等于共享上下文授权。开关在当前电脑的 `%LOCALAPPDATA%/QZ/Mcp/shared-context-preference.json` 保存，资源包更新和切换工程不会自动重新开启。关闭时跳过成员包校验、状态目录选择与服务准备；此前已自动安装的注册会移除，本机 Sidecar 经验证停止。个人 Key、身份、凭据、工作区授权、数据库和程序文件保留；再次开启沿用已有状态。只移除本管理器的注册，其他 MCP 和 Hook 保留；注册归属冲突或停止未验证时显示诊断。关闭后请断开现有 Agent 的共享上下文 MCP 会话，稳定启动器不再启动新的 MCP 进程，Hook 直接返回 continue。

中央服管理员也可只用 Unity 面板：识别到本机中央服后，勾选“随 MCP 一起启动中央服（本机主机）”。选择保存在本机，以后打开已接入的 Unity 工程时一并启动；中央服和个人插件两个开关独立，重复启动复用同一个 Broker。取消中央服勾选会验证停止 Broker，保留全部中央数据；关闭个人插件只停止 Sidecar，不影响 Broker。未勾选时不停止管理员通过其他方式运行的中央服。

主机识别依据是本机中央服部署登记、既有状态目录及中央地址确实属于本机；不会因成员可以访问中央服、拷贝了配置或打开了 Unity 工程而提升为主机。部署登记在 `%LOCALAPPDATA%/QZ/Mcp/broker-host.json`，仅保存程序和状态目录定位，不存密钥。源码部署的启动脚本在中央服启动后自动更新此登记；已部署的主机可由部署工具调用 `python -m shared_context.broker_host register --home <已有状态目录>` 完成一次接入，之后面板不再要求填写参数。多份中央状态冲突时保留原登记，不自动切换。成员分发包仍不包含中央服实现。

面板通过已登记的中央服 Python 和源码运行环境操作 Broker，继续读取管理员私有模型配置与已有凭据，不将它们复制到 Unity。启动前只读检查中央结构；需要更新进程时先验证停止旧实例再重启，不自动清库、迁移或 reset。无法确认本机归属、结构不兼容或端口被其他程序占用时显示诊断，不影响其他 MCP 服务。中央服在后台运行，关闭 Unity 不自动停止；明确取消勾选才停止面板管理的中央服。

QZ 校验成员包的文件集合、每个文件的摘要和 release identity。准备流程识别既有 Codex 注册和 `.shared-context` / `.shared-context-dev`；多个可能的身份目录不猜测，不把网关的工程 ID 变成 shared-context 的工作区身份。已有配置与显式目录冲突时保留状态并返回诊断。

注册的 MCP 与 Hook 使用用户目录中的稳定 `shared-context-launcher.py`。该脚本仅用固定的内嵌标准库 Python 读取 active pointer，再启动独立客户端；Hook 失败时返回 continue。不会从业务工程寻找运行程序、加载业务 `.env` 或连接网关。

重复注册时，配置内容没有变化就不重写、不新增备份；JSON 配置仅缩进、键顺序或 BOM 不同也保持原文件。真实修改前保留原始字节备份，再以临时文件原子替换配置，正常完成或写入失败都会清理临时文件。共享上下文的 `.bak.时间` 与 QZ 的 `.qz-backup-时间` 各保留最近 5 份；成功注册（包括无需修改时）会收敛已有旧备份，只匹配本工具的命名格式，不清理手工备份或其他工具的文件。写入失败时保留原配置和已有历史备份，备份清理失败不会阻塞注册。

旧 MCP 注册明确引用的插件模型设置及其引用的 Key，可以在只读兼容检查通过后迁到该用户的 `member.env`，不再依赖原源码目录；已有 `member.env` 不覆盖，中央模型密钥和无关环境变量不迁入。该文件只留用户状态目录，不进入项目资源包。新机器可由本机环境或该文件提供插件模型配置。

新版本先做只读 SQLite 结构及版本检查，结构不兼容时不停止旧 Sidecar、不修改 Agent 配置、不 reset。允许的升级通过精确 service instance 身份关闭旧 Sidecar，启动并验证新进程，再发布 active pointer。失败保留旧指针，有旧程序时尝试恢复旧 Sidecar。不同工程携带较旧包时不自动降级现有成员程序。

## 每位成员的模型配置

打开 Unity `Tools/mcp服务`，在“共享上下文本机模型配置”中确认接口地址、模型名称和 API Key，点击“保存本机配置”。面板按接口类型提供可编辑的地址初始值：通用 Chat Completions 为 `https://api.openai.com/v1`，Responses 为 `http://127.0.0.1:15721/v1`，本机代理端口按实际运行情况修改。已有自定义地址保持，“默认地址”按钮可恢复当前类型的初始值；默认地址仅用于面板填写，不会在打开窗口时自动保存或发起请求。模型名可手填，也可点击其右侧“获取模型”，从返回的列表选择。新输入的 Key 不必先保存即可查询；留空时查询使用本机已保存的 Key。获取列表不保存任何草稿，不保证列表中每个模型均支持严格结构化输出。Key 使用密码框输入，保存后清空输入框，仅显示是否已配置；留空保留已有 Key，“清除本机 Key”明确移除插件使用的 Key。配置只写当前用户已绑定状态目录中的 `member.env`，不写 Unity 工程、发布包、Codex 配置或诊断输出，也不生成包含 Key 的历史备份。修改对后续模型请求即时生效，不需要重启 Sidecar 或 MCP。

“接口类型”下拉按服务支持的协议选择，不根据 Key 外形判断：

| 面板选项 | `api_protocol` | 填写方式 |
|---|---|---|
| 通用 API（Chat Completions） | `chat_completions` | 填兼容服务的基础地址、模型和 API Key；原有配置默认沿用此协议，官方 DeepSeek 保留严格函数调用适配 |
| 本机代理 / Responses | `responses` | 填代理或 Responses 服务地址、模型和访问令牌／API Key；例如本机代理基础地址为 `http://127.0.0.1:15721/v1`，须先启动各自电脑上的代理 |

两种凭据均通过 Bearer 鉴权，本机令牌和普通 API Key 并不决定接口协议。基础地址保留服务要求的 `/v1` 等前缀，调用时按选择追加 `/chat/completions` 或 `/responses`；填写完整接口路径也可正常处理。凭据不从 Codex 中自动复制。切换类型只在点击保存后生效，Key 留空时继续使用已有凭据。Responses 保留严格 JSON Schema、拒绝／截断检测和本机 Schema 校验，设置 `store=false`；摘要、设计治理、个人蒸馏和公共项目进展均使用同一协议选择，不在失败后自动切协议重放。

模型列表通过基础地址的 `/models` 查询，只有点击按钮时才执行。请求在后台运行，总超时 8 秒、响应最多 1 MiB、最多显示 2000 个去重模型 ID；返回错误、未授权或不支持列表时提示原因并保留手填。查询不跟随 HTTP 跳转，不将凭据转发到跳转地址，不回显远端错误正文。命令行同样可用 `settings models`，通过标准输入提供 `endpoint`、`api_protocol` 和可选的未保存 `api_key`；缺省值读取本机已有配置，结果只返回模型 ID 和数量，不写 `member.env`。

AI 也可以通过本机稳定启动器执行 `settings show` 查看脱敏状态，执行 `settings set` 从标准输入接收 JSON。支持 `endpoint`、`model`、`api_protocol`（`chat_completions` / `responses`）、`api_key`、`enabled`（`auto` / `true` / `false`）和 `clear_api_key`；没有传入的设置保持原值。启动命令及参数中不携带 Key，返回内容不包含 Key；不要将真实 Key 写进项目脚本或日志。

```powershell
$bootstrap = "$env:LOCALAPPDATA/QZ/Mcp/bootstrap/python-3.13.9/python.exe"
$launcher = "$env:LOCALAPPDATA/QZ/Mcp/shared-context-launcher.py"
& $bootstrap $launcher settings show
```

写入时将用户明确提供的配置 JSON 通过进程标准输入交给 `settings set`，无需创建临时 JSON 文件；未打包开发环境也可用 `python -m shared_context.member_settings set --home <本机状态目录>`。这条入口只管理插件本机模型配置，不修改中央凭据、用户身份或项目上传权限。

## 面板清理操作

主机操作区提供“清理中央服资源”和“清空本地接入”。两者均按从零重新接入处理，撤销本机全部工作区启用登记。点击先读取已登记的本机目录并生成预览，再弹窗列出当前目标、将重置的工作区、影响和保留内容；取消不会停止服务或修改文件。确认摘要固定绑定状态目录、派生目录范围、保留项和工作区登记内容；清理边界或启用名单变化时重新预览，范围内后台新增日志不会使确认失效。执行前重新枚举并验证实际路径，仍拒绝联接、符号链接及越界目标。

“清空本地接入”只使用当前已绑定的成员状态目录。它验证停止 Sidecar 后清理 `workspaces.json`、本地派生索引、处理队列、日志、缓存、生成上下文和派生 registry；保留 `member.env`、身份、设备、认证、个人策略和 `config.json`。保留 `runtime/services`、`logs/services`，因此主机上的 Broker 进程、服务记录和打开的服务日志不受影响；中央目录与工程文件不删除。

“清理中央服资源”仅本机部署已验证为中央主机时可用。它停止本机 Broker 和同目录 Sidecar，清空**已登记的整个中央 team home**，包括共享资源、索引、用户与项目记录、中央权限和设备登记、队列及历史，并一并清空该主机的工作区启用登记及本地派生状态，防止旧项目、队列和历史自动回灌。管理员的本机 Key、身份、认证、个人策略和配置保留；中央业务数据不可撤销，必须先备份。其他成员电脑仍保留各自状态，其重新接入可能再次提交有权发布的资料；中央清理不能远程抹除其他电脑的数据。

清理只在用户确认按钮中触发，不进入自动安装、更新或自检。执行期间阻止并发启动；服务身份或停止结果无法验证时不删除。删除仅限检查后的目标，拒绝符号链接／Windows 联接与越界目录。文件仍被已有 Agent 会话占用时返回失败或已完成的部分路径，不声称全部成功。清理前应断开共享上下文 MCP 会话。清理会关闭对应自动启动开关，保留程序及个人配置；服务保持停止，不立刻自动重建。成功后移除本管理器的共享上下文注册，网关和第三方条目保留；需要使用时重新勾选个人插件或中央服，再重连 Agent，并在要接入的业务项目中重新执行“启用当前项目”。本机旧工作区不自动恢复；服务基础索引和控制数据库仍会正常重建。

安装只登记 Codex MCP 与一次 `UserPromptSubmit` Hook，不创建用户身份、不启用工作区、不授权蒸馏、不上传项目、不启动 Broker。Sidecar 监听地址沿用 `owner_endpoint.host`：团队跨设备回读和本机开发模式分别保留自己的网络边界，不强制改成 loopback 或对外监听。用户仍在 Agent 中完成首次身份与工作区授权。现有 MCP 会话需要时重连，新程序不能强制替换 Host 内存中的旧工具说明。

中央连接地址应使用团队内网能解析的稳定主机名，避免在成员包里固定会随网络变化的 IP。构建时将中央默认地址和 `member-connection-history.json` 中的已废弃地址写入发行清单；从主机导出新凭据时仅记录旧分发凭据的摘要，供升级识别。升级只迁移已知旧默认地址与凭据，或仍与上次分发默认值一致的连接；手动指定的其他地址、关闭中央连接的选择，以及中央主机的 loopback 连接都会保留。迁移状态保存在本机 `runtime/member-connection.json`，不保存明文凭据，也不修改个人 Key、身份或工作区。

中央服与本机来源端分别使用独立认证文件。来源端认证保存在本机 `runtime/services/sidecar-auth/auth.json`，沿用已配置的 `owner_endpoint.token`；中央服继续使用主机根目录的认证。接入成员包只包含中央连接凭据，来源端私钥留在各自电脑；服务启停入口仅接受本机请求，并继续验证服务实例与进程身份。

“启用项目成功”表示本机登记和后台事件已完成，中央连接与索引同步另行收敛。异机验收需同时检查成员到中央服，以及中央服到资料来源端的网络；来源端不能向其他电脑登记 `127.0.0.1`。更换地址或安装新包后，已有 MCP 进程需要重连才能使用新的连接配置。

## 验证

```powershell
python -m pytest tests/test_member_distribution.py tests/test_installer.py tests/test_service_manager.py
```

已构建程序时，成员测试还会在临时目录运行真实 MCP 握手、26 工具发现、Hook、Sidecar 启停和原生启动参数检查；不会使用真实用户状态或 Agent Home。

QZ 的 `Python/tests/test_shared_context.py` 覆盖包损坏、状态归属、升级失败保留、幂等及防自动降级。正式验收还需在策划机器检查 Codex Hook 信任、重连和真实工程资源更新。卸载/清理真实业务数据仍走明确操作，不是自动更新步骤。
