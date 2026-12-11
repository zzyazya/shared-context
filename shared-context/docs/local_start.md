# Windows 本机启动

本机模式将 Broker、Sidecar 和 Codex 接在同一台电脑上，用于开发和小范围验证。它使用独立状态目录，不读取仓库中旧中央服地址作为运行配置。

## 启动

需要 Windows、已安装的 uv 和当前工程副本。在 `shared-context` 目录执行：

```powershell
.\scripts\windows\local_dev.ps1
```

也可以双击 `scripts\windows\local_dev.bat`。

脚本会：

1. 用 uv 创建项目 `.venv`，使用 Python 3.12。
2. 安装当前工程及开发依赖。MCP 服务直接使用 SDK 2.3.0 起的 `MCPServer` API。
3. 在 `%USERPROFILE%\.shared-context-dev` 建立本机配置，并生成服务认证凭据。
4. 启动 `127.0.0.1:8766` 的 Broker 与 `127.0.0.1:18765` 的 Sidecar。
5. 通过项目虚拟环境注册 Codex MCP 和 `UserPromptSubmit` Hook，保留已有账号、模型配置及其它 MCP 条目。

重复启动复用已有状态和凭据，不执行 reset。已存在的配置若指向其它中央服或端口，脚本会停止，要求使用另一份状态目录。

默认端口避开本机可能已被其它程序占用的 8765。当前模式仅供本机访问，不用于跨设备读取。

已使用 Unity `Tools/mcp服务` 的中央服管理员，可在面板识别到本机部署后勾选“随 MCP 一起启动中央服（本机主机）”。它记住现有程序和数据目录，后续不需填写启动参数；个人插件仍由另一个开关控制。源码启动脚本会自动登记主机部署，登记本身不会自动勾选。`local_dev` 登记保留本机监听，正式团队主机的登记可使用 `0.0.0.0` 监听以供同事访问，沿用已有凭据和数据库。

## 首次启用项目

重启 Codex 后打开新会话，进入要接入的项目并输入：

```text
@shared-context 启用当前项目
```

按提示提供自己的真实 `gz` 加四位数字的用户 ID。脚本不会代填身份；身份创建后不能在同一份状态中换绑其他用户。

也可以在知道用户 ID 后使用脚本完成启用：

```powershell
.\scripts\windows\local_dev.ps1 -UserId <你的用户ID> -WorkspacePath <项目绝对路径>
```

## 状态与停止

```powershell
.\scripts\windows\local_dev.ps1 -Action status
.\scripts\windows\local_dev.ps1 -Action stop
```

停止只关闭本机这份状态对应的服务，保留身份、配置和业务数据。再次启动仍运行同一脚本。只需启动已有环境时可加 `-SkipInstall`；暂不写 Codex 配置时可加 `-SkipCodex`。

自定义状态目录或端口时，后续启动、查看和停止都传入同一个 `-StateHome`：

```powershell
.\scripts\windows\local_dev.ps1 -StateHome C:\shared-context-local -BrokerPort 18766 -SidecarPort 18765
.\scripts\windows\local_dev.ps1 -StateHome C:\shared-context-local -Action status
.\scripts\windows\local_dev.ps1 -StateHome C:\shared-context-local -Action stop
```

需要清理这套自定义状态时，在新的 PowerShell 窗口中也要显式传入同一个状态目录：

```powershell
.\scripts\windows\reset_all.ps1 -StateHome C:\shared-context-local -WorkspacePath <项目目录> -Preview
.\scripts\windows\reset_all.ps1 -StateHome C:\shared-context-local -WorkspacePath <项目目录> -Yes
```

`reset_all.ps1` 会根据该状态目录中的 Broker record 判断是否可以安全删除本机中央 `team-broker`；不传 `-StateHome` 时仍使用默认的 `%USERPROFILE%\.shared-context`。

## 模型配置

没有 API Key 时可先验证服务、MCP 接入、身份与工作区启用，以及明确项目规则的确定性索引和读取。模型缺失时的降级不代表设计演进、同事方法抽取等能力已完成验证。

后续按 `.env.example` 在工程 `.env` 中配置插件侧与中央侧的 Endpoint、Model 和 API Key，再停止并重新启动服务，同时重新加载 Codex MCP。两种职责可以使用同一模型服务，但配置分别提供。不要把本机 Key 或服务 Token 写回仓库默认配置。

### DeepSeek

使用官方 DeepSeek 服务时，配置形态如下，实际 Key 仅保存在被 Git 忽略的 `.env` 中：

```dotenv
DEEPSEEK_API_KEY=<你的DeepSeek密钥>
SHARED_CONTEXT_PLUGIN_LLM_ENABLED=auto
SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=https://api.deepseek.com
SHARED_CONTEXT_PLUGIN_LLM_MODEL=deepseek-v4-pro
SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV=DEEPSEEK_API_KEY
SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT=https://api.deepseek.com
SHARED_CONTEXT_CENTRAL_LLM_MODEL=deepseek-v4-pro
SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV=DEEPSEEK_API_KEY
```

官方接口的严格结构化输出使用 `/beta/chat/completions` 与 `strict=true` 的函数调用。项目会按该协议发送原有闭合 Schema，并校验返回的函数名、唯一调用和参数内容；不会退回未经约束的文本 JSON。抽取请求使用非思考模式，并将完成 Token 上限映射到 DeepSeek 的 `max_tokens`。该配置只影响 shared-context 的插件和中央治理模型，不修改 Codex 自身使用的模型。

本机配置与日志位置：

| 内容 | 路径 |
|---|---|
| Python 环境 | `shared-context\.venv` |
| 运行配置 | `%USERPROFILE%\.shared-context-dev\config.json` |
| 服务认证 | `%USERPROFILE%\.shared-context-dev\auth.json` |
| 本机日志 | `%USERPROFILE%\.shared-context-dev\logs` |
| 本机中央数据 | `%USERPROFILE%\.shared-context-dev\team-broker` |

## Assist 检查报错

`mcp_tool_arguments_schema_invalid:assist_checkpoint_tool:known_evidence.0:type:expected=object` 表示 Agent 把自由文本放进了结构化证据数组。该请求在 MCP 参数校验时已被拒绝，尚未进入 Sidecar 查询。没有完整证据对象时，应使用 `known_evidence=[]`，根据错误提示修正一次；不要重复发送同一错误请求，也不要编造 selector 或 digest。

普通中央搜索和读取只要求身份与对应 ACL；Assist checkpoint 当前还要求工作区已启用。收到 `assist_workspace_not_enabled` 后，应停止对同一未启用目录重复检查，在允许的材料范围内继续任务，不应为了消除提示自动启用项目。普通网页阅读和只依赖当前材料的本地实现规划本身不构成共享上下文依赖。

共享上下文是按话题相关性提供补充的能力，不是正常开发的前置审批。无关任务直接走 Agent 原有流程，不调用 MCP；无命中、报错、超时或未启用项目也不撤销用户已经授权的本地代码读取、修改和测试，不应再次要求用户批准这些操作。缺少共享事实只限制依赖该事实的结论：本地测试可以证明本地实现，不能代替中央正式状态、验收结果或同事共享方法。实际取得且适用于当前任务的权限、正式约束和冲突仍须遵守。

更新调用说明后，需要重新加载 MCP 或重启 Agent，已有 MCP 会话仍可能保留旧工具描述。上述修复改善参数构造和错误后的重试行为，不能单凭此断定真实 Host 的全部等待时间已经消除。

`resource_recall_timeout` 表示检索未在预算内完成，不能解释成“团队没有相关 Skill”。本机有较多 Artifact 时，旧客户端会逐条读取资源记录与文件定位，导致本机预处理耗尽检索预算。当前发现流程跳过不参与推荐的 Artifact base，并批量读取视图对应的源版本与定位；这项性能优化不读取源文件正文，也不改变权限检查。查询预算另按用途区分。遇到旧版超时，更新客户端并重连 MCP 后重查即可，无需清库或重新启用项目。

预算按任务用途区分：普通开发辅助保持 1.5 秒检索预算与 4 秒内核总预算；说明类查询（`explain`，包括同一任务的 `explain + watch_delta` 重查）使用 6 秒检索预算与 10 秒内核总预算。HTTP 与精读共享同一个绝对截止时间，没有命中或预算耗尽仍明确返回未闭合状态，不无限等待或自动重试。

`shared_resources`、`cross_window_history`、`acceptance_boundary` 不能单独指定查询领域。MCP 对外只列出 `project_rules`、`design_history`、`work_state`、`team_methods` 四个直接领域；项目规则、Skill、工作流和使用指南使用 `project_rules`。旧调用只传修饰项时，服务会在执行查询前返回可纠正的参数错误，提示 Agent 保持完整请求结构、换新请求编号并自行纠正一次；不创建一个外层成功、内部未检索的任务，也不要求用户选择协议字段。
