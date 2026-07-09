# 共享上下文与能力推荐插件正式技术方案

> 版本：v1.1  
> 日期：2026-07-07  
> 状态：正式实现依据；2026-07-09 已按模块拆分并重排阅读结构  
> 关联产品方案：`D:\aiapp\main\governance\agents\共享上下文能力推荐插件\产品方案.md`  
> 关联任务卡：`D:\aiapp\main\governance\agents\共享上下文能力推荐插件\任务卡.md`  
> 关联实现任务书：`D:\aiapp\main\governance\agents\共享上下文能力推荐插件\完整实现任务书.md`

---

## 0. 拆分说明

本文件是正式技术方案的框架入口，不再承载所有详细章节正文。详细内容已经按开发职责拆分到：

```text
确定性上下文加载MVP技术方案拆分/
```

拆分原则：

1. 原设计内容按模块迁移并重新编排标题、导语和交叉引用，不做随意删减。
2. 本文件只保留设计边界、系统框架、模块索引和开发导航。
3. 后续开发和优化时，优先加载相关模块文档，避免整份大文档造成上下文浪费。
4. 如果本文件与模块文档在细节上冲突，以模块文档和当前代码实现 Review 为准；本文件负责说明全局关系。

## 0.1 当前执行口径

本节优先级高于远期能力设想。

| 主题 | 当前执行口径 |
|---|---|
| Team Broker | 选择内网 HTTP 服务形态；第一版存储仍使用本地 JSON 文件 Registry，不先引入中心数据库。 |
| Identity | 选择手填 user_id，但通过 Agent 交互和 Windows prompt 降低心智负担；格式固定为 `gz` + 4 位数字，例如 `gz1270`。 |
| Read-through | 采用 owner-side read-through + authorized summary snapshot fallback。 |
| 安装分发 | 团队 git / svn 拉取工程后，运行 Windows 一键脚本完成安装、默认配置写入、MCP 注册，并后台启动本机 owner Sidecar；只有 central URL 指向本机时才启动中央 Broker。`ctx mcp install` 只负责写配置和注册 MCP。 |
| 云文档 | 个人产出路由方案未明确，本轮不实现云文档 resolver。 |
| LLM | 拆成插件侧 LLM（客户端抽取 / 能力执行辅助）和 Central Steward LLM（中央服智能仓库管理员）。二者不是同一个 LLM，也不能混用权限边界。 |
| 进度 / 统计 | 方案未明确，本轮不实现 `progress_aggregate` 或相关 MCP / CLI 能力。 |
| 表现层 | 当前只保留 CLI + MCP，不实现设置页 UI。 |

## 1. 设计边界

本方案的目标是完整实现共享上下文与能力推荐系统，而不是继续维护临时本机验证形态。

必须明确三件事：

1. MCP 是 Agent 入口，不是完整产品本体。
2. 本机状态目录是本机运行状态和可重建索引，不是团队服务器存储。
3. 共享系统默认登记 Resource Manifest，不默认上传或长期复制用户本地原文。

正式系统由以下部分组成：

```text
Agent Adapter / MCP 入口
  -> Local Sidecar 本机服务
  -> Local State / Source Reader / PolicyGate
  -> Extraction Engine / Plugin-side LLM（可选）
  -> Team Broker 团队服务
  -> Central Steward LLM（服务器侧）
  -> Resource Registry / Recommendation Index / Audit
  -> Owner-side Read-through
  -> Context Pack
```

如果实现中出现以下形态，应视为过时设计并删除或重构：

| 过时形态 | 正式替代 |
|---|---|
| 本机 cache 长期保存完整 `text` | 保存 manifest、hash、summary、index；正文按需读取 |
| 只服务本机 local scope 的伪共享 | Team Broker + Resource Registry + 权限审计 |
| 半截个人资产扫描 | 正式 Personal Asset Discovery |
| 半截 `.share-context` 文件型共享 | Registry / 本地只读镜像 / 团队能力仓库 |
| 旧触发词或旧命令兼容 | 只保留明确的 shared-context 服务入口 |
| 让 Agent 根据路径自行读取 share / 同事资源 | 必须通过 shared-context MCP / Sidecar / Broker |

## 2. 模块文档索引

| 模块 | 文件 | 什么时候加载 |
|---|---|---|
| 总览与端到端闭环 | `确定性上下文加载MVP技术方案拆分/00-总览与端到端闭环.md` | 需要理解产品目标、系统架构、端到端流程、正式验收和最终技术结论。 |
| 治理端：MCP 与路由框架 | `确定性上下文加载MVP技术方案拆分/01-治理端-MCP与路由框架.md` | 修改 MCP tools、route_shared_context、workspace setup、extraction route、客户端 LLM、CLI、安装注册时加载。 |
| 中央服：目录、资源与 LLM 治理 | `确定性上下文加载MVP技术方案拆分/02-中央服-目录资源与LLM治理.md` | 修改 Team Broker、Central Registry、Resource Manifest、Project View、Owner-side read-through、Central Steward LLM 时加载。 |
| 使用端：渐进式披露与内容加载 | `确定性上下文加载MVP技术方案拆分/03-使用端-渐进式披露与内容加载.md` | 修改 recommend、inspect、check_access、read_context_resource、get_context_pack、Agent loop contract 时加载。 |
| 权限与统一入口出口 | `确定性上下文加载MVP技术方案拆分/04-权限与统一入口出口.md` | 修改 PolicyGate、User Local Control、Team Role Permission、审计和权限动作时加载。 |
| 缓存与本地状态 | `确定性上下文加载MVP技术方案拆分/05-缓存与本地状态.md` | 修改 `~/.shared-context` 目录、本机缓存、visible catalog cache、source fingerprint cache、runtime cache 时加载。 |

模块目录还有一个入口说明：

```text
确定性上下文加载MVP技术方案拆分/README.md
```

## 3. 开发加载指南

后续开发时按任务类型选择最小文档集：

| 任务 | 推荐加载 |
|---|---|
| 新增 / 调整 MCP 工具 | `01-治理端-MCP与路由框架.md`、必要时 `04-权限与统一入口出口.md` |
| 调整 workspace setup / Route 1 项目上下文资产治理 / extraction pipeline | `01-治理端-MCP与路由框架.md`、`05-缓存与本地状态.md`、`routes/route-1-project-context-assets.md` |
| 调整客户端 LLM / 本机抽取辅助 | `01-治理端-MCP与路由框架.md`、必要时对应 route 文档 |
| 调整 Team Broker / Registry / central views | `02-中央服-目录资源与LLM治理.md` |
| 调整 Central Steward LLM prompt / schema / action | `02-中央服-目录资源与LLM治理.md`、必要时 `04-权限与统一入口出口.md` |
| 调整推荐、inspect、read-resource、Context Pack | `03-使用端-渐进式披露与内容加载.md` |
| 调整 owner-side read-through | `02-中央服-目录资源与LLM治理.md`、`04-权限与统一入口出口.md` |
| 调整 user_id、角色、project maintainer、official resource 权限 | `04-权限与统一入口出口.md` |
| 调整缓存 TTL、hash、新鲜度、离线 fallback | `05-缓存与本地状态.md` |
| 做端到端验收或 Review | `00-总览与端到端闭环.md`，再按问题加载对应模块 |

## 4. 当前主链路

日常使用入口不应是复杂 CLI，而应是用户在 Cursor / Codex / Claude Code 等 Agent 聊天窗口中的明确请求：

```text
用户在 Agent 聊天窗口里提出任务
  -> Agent 通过 MCP / Adapter 调用 shared-context
  -> Local Sidecar 返回可用候选、访问状态或不可访问原因
  -> Agent 按任务需要加载
  -> Sidecar / Team Broker 按权限读取资源
  -> 返回 Context Pack
  -> Agent 基于 Context Pack 工作
```

CLI 保留，但只承担安装、注册、诊断、清理和管理员操作。

| CLI 职责 | 说明 |
|---|---|
| 安装 / 注册 | 写入 Cursor / Codex / Claude Code MCP 配置 |
| 诊断 | 检查 identity、workspace、Sidecar、Broker、审计和缓存 |
| 清理 | 清理本机 shared-context 状态；全量重测可同时清理中央服文件状态和 shared-context MCP 注册，不修改业务工作区 |
| 管理 | 设置项目负责人、启动 broker / sidecar、发布或撤回资源 |

## 5. 模块关系图

```mermaid
flowchart TD
    A["Agent / MCP 入口"] --> B["治理端：MCP 与路由框架"]
    B --> C["Local Sidecar / Extraction Engine"]
    C --> D["缓存与本地状态"]
    C --> E["权限与统一入口出口"]
    C --> F["中央服：目录、资源与 LLM 治理"]
    F --> G["Owner-side Read-through"]
    F --> H["Central Registry / Project / User / Capability Views"]
    A --> I["使用端：渐进式披露与内容加载"]
    I --> E
    I --> F
```

## 6. 当前冻结项

| 冻结项 | 当前处理 |
|---|---|
| 云文档 resolver | 个人产出路由方案未明确，本轮不实现。 |
| 功能进度 / 统计 | 数据来源、展示对象和权限边界未明确，本轮不实现。 |
| 设置页 UI | 当前保持 CLI + MCP，不做设置页。 |
| 插件侧 LLM | 可选启用；默认复用 `CHAT_*` 当前环境变量，也可用 `SHARED_CONTEXT_PLUGIN_LLM_*` 覆盖。只处理本机授权材料，提前生成 summary / tags / intents / examples / `project_context_role` / evidence，失败时降级到确定性摘要。 |
| 使用端 LLM 在线重排 / embedding 召回 | 当前推荐为 deterministic manifest scoring；后续按试用效果接入。 |
| Sidecar / Broker 服务生命周期 | 已支持脚本级后台启动、状态查询、停止和全量重测清理；Windows Service / 托盘属于后续生产化形态。 |

## 7. 正式验收入口

完整验收标准保留在：

```text
确定性上下文加载MVP技术方案拆分/00-总览与端到端闭环.md
```

当前核心验收点：

1. 用户安装后能在 Cursor / Codex 中稳定触发 shared-context。
2. 用户首次交互能完成身份和工作区启用，且以当前打开目录为边界。
3. Registry 默认不保存完整正文。
4. 同事本机资源只能通过 owner-side read-through 授权读取。
5. Context Pack 返回 loaded、skipped、local_file_references、权限原因和 must_not_claim。
6. 所有关键入口和出口都有 PolicyGate 与审计日志。
7. Route 1 已按项目上下文资产治理落地；代码验收以 `routes/route-1-project-context-assets.md` 为准，旧 `workspace_enabled` 触发型实现不作为兼容对象。
8. 云文档、统计、设置页 UI 等冻结项不混入当前实现。

## 8. 参考资料

详细参考资料保留在：

```text
确定性上下文加载MVP技术方案拆分/00-总览与端到端闭环.md
```

其他关联文档：

- `产品方案.md`
- `完整实现任务书.md`
- `任务卡.md`
- `shared-context/README.md`
- `shared-context/docs/implementation_review.md`
- `routes/route-1-project-context-assets.md`
