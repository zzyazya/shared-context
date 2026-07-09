# 确定性上下文加载 MVP 技术方案拆分

本目录从拆分前的 `../确定性上下文加载MVP技术方案.md` 按开发职责拆出详细内容，并按每个模块的阅读路径重新编排标题、导语和交叉引用。原文件保留框架、模块索引和开发导航；需要进入某个功能面时，只加载对应模块，避免一次性加载整份大文档。

| 模块 | 内容 |
|---|---|
| `00-总览与端到端闭环.md` | 设计边界、当前结论、目标闭环、系统架构、端到端例子、验收标准、最终结论和参考资料。 |
| `01-治理端-MCP与路由框架.md` | MCP 工具设计、工作区识别与启用、识别与抽取路由框架、客户端 LLM 边界、聊天记录策略、MCP 注册与安装、CLI 边界。 |
| `02-中央服-目录资源与LLM治理.md` | Context Resource 抽象、中央服目录与 Registry、存储边界、Owner-side read-through、Central Steward LLM 治理逻辑。 |
| `03-使用端-渐进式披露与内容加载.md` | Agent 聊天渐进式披露、显式触发、Context Pack、资源检索、内容解析策略。 |
| `04-权限与统一入口出口.md` | User Local Control、Team Role Permission、权限动作和统一入口出口。 |
| `05-缓存与本地状态.md` | 本地目录、visible catalog cache、runtime cache、source fingerprint cache 和缓存边界。 |

使用建议：

1. 新增或调整 MCP / route / CLI / 客户端 LLM 时，优先加载 `01-治理端-MCP与路由框架.md`。
2. 调整 Broker、Registry、项目视图、Central Steward LLM 时，优先加载 `02-中央服-目录资源与LLM治理.md`。
3. 调整推荐、inspect、read-resource、Context Pack 时，优先加载 `03-使用端-渐进式披露与内容加载.md`。
4. 调整策略、角色和审计时，优先加载 `04-权限与统一入口出口.md`。
5. 调整本机状态、缓存、TTL、hash 和离线 fallback 时，优先加载 `05-缓存与本地状态.md`。
