# 确定性上下文加载 MVP 技术方案拆分

本目录从拆分前的 `../确定性上下文加载MVP技术方案.md` 按开发职责拆出详细内容，并按每个模块的阅读路径重新编排标题、导语和交叉引用。原文件保留框架、模块索引和开发导航；需要进入某个功能面时，只加载对应模块，避免一次性加载整份大文档。

当前正式口径：通用 Context Resource 与 Design Generated 的使用端召回走中央服 `/resources/search`，版本探针走 `/resources/search-meta`；不保留 `/resources/list`、visible catalog 或本地全量 manifest 遍历作为搜索路径。User Knowledge Card 不进入该通用入口，只能走 `/user-handbook/search`、`/user-handbook/read-exact` 和 `/user-handbook/resolve-step-components`。

| 模块 | 内容 |
|---|---|
| `00-总览与端到端闭环.md` | 设计边界、当前结论、目标闭环、系统架构、端到端例子、验收标准、最终结论和参考资料。 |
| `01-治理端-MCP与路由框架.md` | MCP 工具设计、工作区识别与启用、识别与抽取路由框架、客户端 LLM 边界、聊天记录策略、MCP 注册与安装、CLI 边界。 |
| `02-中央服-目录资源与LLM治理.md` | Context Resource 抽象、中央服目录与 Registry、存储边界、Owner-side read-through、Central Steward LLM 治理逻辑。 |
| `03-使用端-渐进式披露与内容加载.md` | Agent 聊天渐进式披露、显式触发、Context Pack、资源检索、内容解析策略。 |
| `04-权限与统一入口出口.md` | User Local Control、Team Role Permission、权限动作和统一入口出口。 |
| `05-缓存与本地状态.md` | 本地目录、central search result cache、local search cache、runtime cache、source fingerprint cache 和缓存边界。 |
| `06-去重增量与一致性.md` | 本地缓存与中央服不一致时的工程幂等、自然键、增量、冲突和跨设备去重策略。 |
| `07-通用触发时机与路由调度.md` | 唯一权威事件目录：当前代码事件、Native Hook 映射、payload、状态、节流、Route 订阅矩阵与解耦审计。 |
| `08-中央搜索与使用端召回闭环.md` | 通用 Context Resource 与 Design Generated 的中央搜索索引、`/resources/search`、使用端召回、本地缓存和 Central Steward LLM rerank；同时声明 User Handbook 的专用入口边界。 |
| `10-路由订阅方案对齐.md` | 当前 4 条产品 Route 的治理对象、产物和边界；订阅矩阵以 07 为准。 |
| `../routes/README.md` | 每条 Route 的独立方案索引。 |
| `../routes/路由设计原则与落地清单.md` | 新增/修改 Route 必读：Hook、事件、Route、权限、LLM、中央服、使用端和测试原则。 |
| `../routes/route-1-project-context-assets.md` | Route 1 项目上下文资产治理：治理对象、触发事件、判定维度、中央服 manifest-only 提交和验收点。 |

使用建议：

1. 新增或调整 MCP / route / CLI / 客户端 LLM 时，优先加载 `01-治理端-MCP与路由框架.md`；调整具体 Route 时必须同时加载 `../routes/路由设计原则与落地清单.md`、07、`../routes/README.md` 和对应 Route 文档。
2. 调整 Broker、Registry、项目视图、Central Steward LLM 时，优先加载 `02-中央服-目录资源与LLM治理.md`。
3. 调整推荐、中央服搜索、使用端召回或 `/resources/search` 时，优先加载 `08-中央搜索与使用端召回闭环.md`；调整 inspect、read-resource、Context Pack 时加载 `03-使用端-渐进式披露与内容加载.md`。
4. 调整策略、角色和审计时，优先加载 `04-权限与统一入口出口.md`。
5. 调整本机状态、搜索结果缓存、TTL、hash 和缓存失效时，优先加载 `05-缓存与本地状态.md`。
6. 调整资源 ID、跨设备归一、中央服 upsert、重复上传、hash 增量或冲突处理时，优先加载 `06-去重增量与一致性.md`。
7. 新增或调整事件、payload、Agent Hook、窗口长时静默、服务恢复、节流和 Route 订阅时，只加载并更新 `07-通用触发时机与路由调度.md`。
8. 对齐 Route 的治理对象、产物和非事件边界时加载 `10-路由订阅方案对齐.md`；精确订阅仍以 07 为准。
