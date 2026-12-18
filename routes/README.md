# Routes 方案索引

本目录按 Route 维度保存独立方案。每条 Route 必须按产品治理对象定义，不按触发时机、材料来源或中央服维护流程定义；事件只是 Route 的入口之一。

新增或修改任何 Route 前，必须先阅读：

```text
路由设计原则与落地清单.md
../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md
```

| Route | 文档 | 状态 |
|---|---|---|
| Route 设计原则与落地清单 | `路由设计原则与落地清单.md` | 必读规范 |
| Route 1：项目上下文资产治理 | `route-1-project-context-assets.md` | 使用公共 Artifact Registry 与统一权限链 |
| 用户蒸馏 Route | `route-user-distillation.md` | 已实现：工作知识准入、四类卡片、Owner 控制、中央治理与 Handbook |
| 产品 / 技术 / 美术设计演进 Route | `route-design-thinking.md` | 使用公共 Conversation / Generated / Artifact 能力，并承载 AI-native Work Intent 与程序交接快照 |
| `public_project_work_progress`：公共项目工作进度 Route | `route-progress-statistics.md` | 已完整实现并注册：最终 Catalog / Contribution / Verification 控制面、Conversation 治理、绑定文档、30 天有界接管、canonical Work Package Note、Feature Progress、专用查询与 exact selector |

新增或调整 Route 时：

1. 先更新本目录对应 Route 文档。
2. 到 `../确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` 登记事件、payload、实现状态和 Route 订阅。
3. 其它产品边界文档不复制订阅表，避免出现多个事件事实源。

每条 Route 文档不能只写概念，必须至少交代：

| 层级 | 必写内容 |
|---|---|
| 治理端事件 | 说明收到权威目录中已登记事件后的 Route 行为；事件 payload 和实现状态以 07 为准。 |
| Agent hook | 默认需要哪些 hook、哪些 hook 只作为未来候选、哪些 hook 禁止默认接入。 |
| 本机数据 | SourceRef、Material、Signal、RouteRule、Ability / Effect 需要的大体字段。 |
| 本机流程 | 事件如何适配成 route intent，如何读取、抽取、落本机状态或跳过。 |
| 本机状态 | runtime、cache、queue、logs 和 local manifest 的存储边界。 |
| 内容持久化 | 区分可按 relative path 回源的外部事实和不可重建的 Route 生成资产；后者必须说明完整正文、revision、中央备份和清 cache / 换设备恢复。 |
| 中央服 LLM | 是否需要 Central Steward LLM 治理、治理什么、不能治理什么。 |
| 中央目录 | 是否沿用通用 `resources / projects / users / capabilities / indexes / timeline`，是否需要新增视图切片。 |
| 结构化存储 | 必须落哪些结构化字段，不能只保存自然语言长文。 |
| 快速搜索 | 需要回答哪些真实问题，对应哪些倒排索引或 compact search docs。 |

当前暂不把个人资产、artifact、同事补充、使用反馈、项目治理、Central Steward LLM 维护流程单独定义为 Route。它们可以是材料来源、输出效果、中央服治理步骤或后续能力，但不是当前产品层面的 Route。
