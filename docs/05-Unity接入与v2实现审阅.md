# Unity 接入与 v2 实现审阅

本次核对当前 Unity C# 面板、成员程序、后台抽取、中央服和网页之间的调用。旧版客户端不在验收范围内。

## 使用与发布

1. 打开 `Tools → mcp服务 → 概览`，启用共享上下文，等待资源检查和安装完成。若本机承担中央服，还需在「高级」启用中央服。中央服和网页由源码部署维护，成员 ZIP 不包含这两项服务。主机配置 `web-workspace.json` 后，网页随中央服一起启动。
2. 打开「模型设置」，选择「个人 API Key」或「Codex CLI」。后者使用本机 Codex 所配置的服务商，授权材料会发送给该服务商并消耗账号额度。点「检测 CLI」核对服务商，再点「测试推理」验证模型权限。模型 ID 留空使用 CLI 默认值，保存后生效。
3. 检测失败会保留原有配置。切回相同 API 地址可以复用已保存的凭据。主机用 `SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE=member` 时，中央服继续使用与其地址和协议匹配的 API Key。更改服务地址或清除该 Key 会影响中央服。
4. 同步 Unity 工程中的 `Bootstrap/McpServicesMenu.cs`、`Distribution/release-manifest.json` 和 `Distribution/runtime-and-services-win-x64.zip`。更新中央服和托管的网页后端时重启中央服。成员端打开已连接的 Agent 时，重连 MCP 使工具清单更新。

## 发现与修正

| 影响 | 代码位置 | 处理 |
| --- | --- | --- |
| 关闭路由或窗口仍活跃时可能提前发送预览，模型调用也可能绕过路由预算 | `plugin/sidecar.py`、`plugin/sidecar_maintenance.py` | 移除事件分发前的无租约扫描，使用已授权、已领取的窗口。只有证据一致时才共享预筛结果。 |
| 真实预览和基准样本字段不同，简短设计决策容易漏掉 | `plugin/unified_history_triage.py` | 读取实际首尾发言和个人采样字段，仅过滤明确的简单应答。对采样不完整的窗口交给模型判断。 |
| 切 CLI 后混入 HTTP 模型名，或主机失去共用 Key | `member_settings.py`、`plugin/plugin_llm.py`、`central/steward_llm.py` | 分开保存 CLI 模型与 HTTP 配置，限定已保存 Key 的适用地址。CLI 保存前核验程序与登录。 |
| 普通资源反馈访问不存在的接口和字段，组合提交可能留下部分写入 | `central/http_server.py`、`central/feedback_store.py` | 用实际资源目录和可发现、可读权限校验，再以一笔事务保存投票及归档等修改。 |
| 个人方法确认和撤回可能定位到错误版本，第二次操作可能发生版本冲突 | `web/workspace.py`、`web/live.py`、`central/web_mutations.py` | 从会话中的卡片取得授权、范围、修订号和哈希，核对当前共享记录。使用实际的 `generation` 提交，过期时要求刷新。 |

## 后续建议

1. **优先隔离并发会话**。`mcp/session_state.py` 的 `AssistSessionStore._key` 按工作区与 `session_key` 索引。多个会话共用同一 MCP 进程且都省略键时，同一工作区会复用 `default`。`mcp/tools_v2.py` 读票、调用、更新分开执行，并发响应还有倒序覆盖风险。建议接入宿主稳定会话 ID，按任务代次和修订号拒绝旧响应。验收时在同一工作区交错执行两组规划和验证，检查两组任务 ID 与专业视角互不影响。当前可显式传不同 `session_key`。
2. **统一检索排序依据**。`central/http_server.py` 接收 `hybrid_rerank_candidates` 的融合结果后又按自算的 `score` 排序，`hybrid_score` 只在同分时决定先后。建议用固定的同义词、精确规则名和归档样本对比前五条命中率，再决定保留哪种排序方式。
3. **量化实际推理成本与失败原因**。建议按路由记录请求耗时、失败类别、缓存命中和延期次数，避免将缺少用量信息的 CLI 调用计作零成本。工作进度有独立的工作包匹配，历史基准中的跨路由复用比例不代表生产节省比例。

## 验证边界

- Unity 2022.3.50 的 Roslyn 编译器和项目程序集已通过面板编译。已验证发布 ZIP 的完整性、隔离安装、MCP 工具发现、Hook 和临时中央服启停。
- 初版在本机检测成功，但 `--ignore-user-config` 同时忽略了自定义服务商，实际请求返回 401。修正后保留隔离参数，只传递需要的服务商配置。两条虚构窗口通过一次真实 CLI 请求完成联合预筛，耗时 4.31 秒。另从发布 ZIP 解压并运行 `settings test-cli`，结构化算术测试耗时 2.64 秒。两次均使用本机 `newapi` 配置的 `deepseek-flash`，其他服务商需各自验证。
- 本次中央服处于关闭状态。离线构建校验了上一版 ZIP 摘要和完整成员配置的一致性。尚未在实际 Unity 窗口点击或验证局域网线上连通性。
