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
