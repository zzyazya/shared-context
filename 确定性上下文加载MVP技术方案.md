# 共享上下文与能力推荐插件正式技术方案

> 版本：v1.4
> 日期：2026-07-16
> 状态：当前唯一技术方案入口；细节以拆分文档和实现 Review 为准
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
| Team Broker | 内网 HTTP 服务；Generic、Artifact、Generated 三个权威数据面物理隔离。Artifact 使用 SQLite，Generated 使用 WAL 提交控制与不可变对象，Generic 使用 Manifest / 投影文件；业务目录按真实数据懒创建。 |
| Identity | 选择手填 user_id，但通过 Agent 交互和 Windows prompt 降低心智负担；格式固定为 `gz` + 4 位数字，例如 `gz1270`。 |
| Endpoint / Workspace | Sidecar 用 deployment bearer 自动登记当前 endpoint。普通 workspace 启用后在中央可用时自动建立默认团队可访问、治理状态为 private 的 project 与 governed scope；public 状态、成员角色与访问策略分别管理。 |
| Read-through | 外部 Artifact 按 exact cview / revision / digest / scope / grant / operation 做 owner-side read-through；授权摘要快照只能作为明确标注的降级内容。 |
| 安装分发 | 团队 git / svn 拉取工程后，运行 Windows 一键脚本完成安装、默认配置写入、MCP 注册，并后台启动本机 owner Sidecar；只有 central URL 指向本机时才启动中央 Broker。`ctx mcp install` 只负责写配置和注册 MCP。 |
| 云文档 | 个人产出路由方案未明确，本轮不实现云文档 resolver。 |
| LLM | 插件侧 LLM 负责本机准入 / 抽取；中央服 LLM 负责 Generic / Artifact 治理、Design / User 专用 canonical 决策和 ACL-first 小候选判断。语义决策失败时保持 retryable，不伪造 canonical revision。 |
| 搜索 / 读取 | Generic、Artifact、Design、User Handbook 四个召回平面隔离。搜索请求只读已维护索引；正文读取固定 exact selector 并使用闭合响应。 |
| Query | 所有查询 / 渐进读取入口统一限制 2000 字符、24 个工作词；durable audit / diagnostic 只保存 query hash、长度和词数，不保存 raw query。 |
| Conversation | native transcript 与 Hook Inbox 只按可信 opaque transcript / session / window ref 折叠为逻辑会话 cluster；不做跨任务全局内容去重。 |
| 模块边界 | `DesignGeneratedRouteStrategy` 只在 `shared_context/central/design_strategy.py`；跨中央 / 插件的 User 与 Proposal 纯契约只在 `shared_context/contracts/`，中央与 plugin 业务包不互相 import。 |
| Health | Broker / Sidecar `/health` 发布 service、build、package 与完整 schema map；Generic health 读取 O(1) maintained hint，不扫描权威目录或重建索引。旧进程显示 `restart_required`。 |
| 公共项目工作进度 | `public_project_work_progress` 已直接使用最终 Progress Control Store、MCP、后台治理和查询契约完整实现并一次性注册；开发批次只用于内部追溯，不发布中间产品。 |
| 表现层 | 当前只保留 CLI + MCP，不实现设置页 UI。 |

## 1. 设计边界

本方案的目标是完整实现共享上下文与能力推荐系统，而不是继续维护临时本机验证形态。

必须明确三件事：

1. MCP 是 Agent 入口，不是完整产品本体。
2. 本机状态同时包含不可删除的身份 / 策略、外部 Artifact identity、正式 Generated revision、durable outbox 和可重建索引；不能把它们统称为 cache。
3. 共享系统默认登记 Resource Manifest，不默认上传或长期复制用户本地原文。

正式系统由以下部分组成：

```text
Agent Adapter / MCP 入口
  -> Local Sidecar 本机服务
  -> Conversation Runtime / Artifact Registry / Generated Repository / PolicyGate
  -> Extraction Engine / Plugin-side LLM（可选）
  -> Team Broker 团队服务
  -> Central Steward LLM（服务器侧）
  -> Generic / Artifact / Generated 三数据面
  -> 四个隔离召回平面 / Audit
  -> Owner-side Read-through
  -> Context Pack
```

如果实现中出现以下形态，应视为过时设计并删除或重构：

| 过时形态 | 正式替代 |
|---|---|
| 本机 cache 长期保存完整 `text` | 保存 manifest、hash、summary、index；正文按需读取 |
| 只服务本机 local scope 的伪共享 | Team Broker + Resource Registry + 权限审计 |
| 个人目录扫描 / generic file writer | 只允许授权 Route、Artifact Inbox、Owner 操作或 Resolver 的真实引用进入 Local Artifact Registry |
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
| 缓存与本地状态 | `确定性上下文加载MVP技术方案拆分/05-缓存与本地状态.md` | 修改 `~/.shared-context`、central-search 短缓存、本机 Handbook 索引、source fingerprint、runtime 或 durable state 时加载。 |
| 去重、增量与一致性 | `确定性上下文加载MVP技术方案拆分/06-去重增量与一致性.md` | 修改 Artifact / Generated 身份、Proposal、CAS、receipt、change feed 和跨设备恢复时加载。 |
| 通用事件与调度 | `确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md` | 修改事件、Hook、窗口长时静默、Route 订阅和 durable drain 时加载。 |
| 中央搜索与召回 | `确定性上下文加载MVP技术方案拆分/08-中央搜索与使用端召回闭环.md` | 修改四个召回平面、users inspect、rerank、搜索缓存和真实问题验收时加载。 |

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
| 调整缓存 TTL、hash、新鲜度、本机 Handbook 离线索引 | `05-缓存与本地状态.md` |
| 调整 Artifact / Generated 去重、CAS 与跨设备恢复 | `06-去重增量与一致性.md` |
| 调整中央搜索、users inspect、rerank 或搜索索引维护 | `08-中央搜索与使用端召回闭环.md` |
| 做端到端验收或 Review | `00-总览与端到端闭环.md`，再按问题加载对应模块 |

## 4. 当前主链路

日常使用入口不应是复杂 CLI，而应是用户在 Cursor / Codex / Claude Code 等 Agent 聊天窗口中的明确请求：

```text
用户在 Agent 聊天窗口里提出任务
  -> Agent 通过 MCP / Adapter 调用 shared-context
  -> Local Sidecar 调用对应召回平面并合并允许的本机候选
  -> Generic / Artifact / Design 走 /resources/search
  -> User Knowledge 走本机 + 中央 Handbook
  -> Agent 按任务需要加载
  -> Sidecar / Team Broker 按搜索返回的 exact selector 复核权限并闭合读取
  -> 返回 Context Pack
  -> Agent 基于 Context Pack 工作
```

CLI 保留，但只承担安装、注册、诊断、清理和管理员操作。

| CLI 职责 | 说明 |
|---|---|
| 安装 / 注册 | 写入 Cursor / Codex / Claude Code MCP 配置 |
| 诊断 | 检查 identity、workspace、Sidecar、Broker、审计和缓存 |
| 清理 | 普通 reset 只清可重建派生状态并保留 Identity、Device、Workspace、LocalPolicies、配置和认证；disposable 中央清理由用户显式授权 |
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
    F --> H["三数据面 / 四召回平面 / Project-Scope Authority"]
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
| 插件侧 LLM | 已接入；只读取 `SHARED_CONTEXT_PLUGIN_LLM_*`，处理本机授权材料。Route 不允许的语义结论失败时保持 retryable。 |
| 使用端有界 LLM 判断 | 已接入 Generic、Design 与 Handbook 的条件式小候选判断；必须先权限过滤和工程召回。Embedding 仍未实现。 |
| Sidecar / Broker 服务生命周期 | 已支持脚本级后台启动、状态查询、停止和全量重测清理；Windows Service / 托盘属于后续生产化形态。 |

## 7. 正式验收入口

完整验收标准保留在：

```text
确定性上下文加载MVP技术方案拆分/00-总览与端到端闭环.md
```

当前核心验收点：

1. 用户安装后能在 Cursor / Codex 中稳定触发 shared-context。
2. 用户首次交互能完成身份和工作区启用，且以当前打开目录为边界。
3. 外部 Artifact 默认不保存正文；Design Note 与 User Knowledge Card 的正式 revision 保存完整生成正文。
4. 同事本机资源只能通过 owner-side read-through 授权读取。
5. Context Pack 返回 loaded、skipped、local_file_references、权限原因和 must_not_claim。
6. 所有关键入口和出口都有 PolicyGate 与审计日志。
7. Route 1 已按项目上下文资产治理落地；代码验收以 `routes/route-1-project-context-assets.md` 为准，旧 `workspace_enabled` 触发型实现不作为兼容对象。
8. 云文档、统计、设置页 UI 等冻结项不混入当前实现。
9. 普通 workspace 自动建立 team-access private-governance project；public 状态只开启公共治理能力，成员不等于 ACL，受限访问与分享 grant 必须显式设置。
10. Generic、Artifact、Design、Handbook 四个召回平面、四平面用户概览、本机 / 中央 Handbook selector 和闭合 Design / Generated 读取响应都由当前 health schema map 校验。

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
