# shared-context Web 团队工作空间

> 内网跨项目浏览与轻量闭环治理台（`shared-context/web/`）

---

## 1. 产品定位

团队成员从浏览器打开内网工作空间，选择有权访问的项目，完成跨对象浏览与轻量人工闭环操作；具体编码、分析与交接起草仍由 Agent 承接。

核心视图：
- **项目概览 & 模块简报**：里程碑计数、模块进度、近期动态，以及一键聚合该模块「必守规则 + 核心设计演进 + 阻塞/待验收 + 同事方法」的《模块接手简报》。
- **工作进度**：按模块与状态筛选，区分依赖、阻塞、待验证与正式完成。
- **设计演进**：按对象组织「当前方案 + 变更脉络（`### 主题名` / `- 变更对象｜原方案 → 新方案｜原因`）」，支持展开历史子文档、**负责人标记归档/恢复与质量反馈**。
- **同步给我（收件箱）**：展示交给当前成员的 Bug / 体验优化 / 新功能 / 可行性验证交接（含媒体附件预览/下载与外链）；支持 **确认接收（Acknowledged）、标记已解决（Resolved）跨设备持久同步**，以及 **「一键复制给 Codex 启动指令」**。
- **项目知识**：按 Skill / Rules / Workflow / 文档与模块筛选，支持原文按需回源与**有用 / 过时 / 不准确质量反馈**（直接影响混合搜索排序权重）。
- **个人蒸馏**：按成员和卡片类型浏览共享方法、术语、判断与协议；**作者本人可一键确认正式卡片或切换团队共享状态**。
- **系统诊断与成本面板**：实时查看 Broker 健康、当前启用的降本策略与 LLM 调用/Token/缓存命中统计。

---

## 2. 认证与安全边界

- **首次注册**：通过 Unity 面板「打开团队工作空间」或 `web/open_workspace.bat`，由本机已登记设备签名一次性随机值自动填入 `gz` 账号并设置本站专用密码（10–128 字符，使用随机盐 + scrypt 存中央 `web-accounts.sqlite3`）。
- **日常登录**：输入 `gz` 账号与本站密码，连续失败 6 次触发短暂限流；原设备被撤销后账号会话立即失效。
- **权限铁律**：所有读、写、反馈和状态流转均由中央 Broker 按当前已认证 principal 复核权限，前端不能越权修改他人卡片、查看无权项目或遍历团队目录。
- **传输模式**：正式部署使用 `--cert / --key` 启用 HTTPS（会话 60 分钟）；内网短时联调可使用 `--trial-subnet <CIDR>`（仅允许指定网段，一次性密钥加密密码提交，会话 15 分钟）。

---

## 3. 启动与调试

### 跟随中央服启停

主机在中央服状态目录（与 `config.json` 同级）中配置 `web-workspace.json` 后，中央服进程会同时管理网页服务。没有这个文件时只启动中央服。成员机无需部署网页。

当前内网联调使用以下设置，访问来源限制在主机网卡所在的 `/23` 子网。

```json
{
  "host": "10.226.101.170",
  "port": 18767,
  "trial_subnet": "10.226.100.0/23"
}
```

正式环境使用 `cert` 和 `private_key` 指定证书和私钥路径，去掉 `trial_subnet`。更换网页地址时同步更新成员机的 `SHARED_CONTEXT_WEB_URL`。网页通过回环地址访问中央服，中央服须监听 `127.0.0.1` 或 `0.0.0.0`。

修改后重启中央服，在中央服 `/health` 查看 `web_workspace`，值为 `running` 表示已启动。访问网页地址的 `/health` 应返回 `mode=live`。若网页启动失败，检查主机网卡地址、端口占用、`logs/services/broker.log` 和联调所需的 PyNaCl、`web/node_modules/tweetnacl`。同一端口只运行一个网页服务。

启用项目会触发后台同步。原文按当前项目成员和资源授权提供，工作区已就绪时仍可能只有本人能读取。公共工作进度需要公共项目视图。变更授权前先确认开放范围。

### 真实联调模式（连接中央 Broker）
```powershell
cd shared-context
# 终端 1：启动中央 Broker
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m shared_context.central.http_server --host 127.0.0.1 --port 8766 --team-home "$env:USERPROFILE\.shared-context-dev\team-broker"

# 终端 2：启动 Web 工作空间（正式 HTTPS 或内网联调 --trial-subnet）
.\.venv\Scripts\python.exe web\live.py --home "$env:USERPROFILE\.shared-context-dev" --host 127.0.0.1 --port 18767 --trial-subnet 127.0.0.0/24
```

### 独立演示样例模式（无登录、纯虚构数据）
```powershell
.\.venv\Scripts\python.exe web\serve.py --host 127.0.0.1 --port 18767
```

---

## 4. 核心读写接口一览

| 接口 | 用途 | 权限边界 |
|---|---|---|
| `GET /api/live/workspace` | 当前项目概览、进度、设计、知识、成员、个人蒸馏 | Broker 按当前成员 ACL 过滤 |
| `GET /api/live/brief?project=...&module=...` | 一键生成模块接手简报 | 复用同一项目权限视图 |
| `GET /api/live/inbox` / `POST /api/live/inbox/ack` | 查询收件箱 / 确认接收或标记已解决（跨设备持久） | 仅该交接的授权收件人 |
| `POST /api/live/feedback` | 提交知识/设计/方法质量反馈（`helpful/outdated/inaccurate/archived`） | 仅对该资源有读/维护权限的成员 |
| `POST /api/live/methods/action` | 作者本人确认卡片或切换团队共享开关 | 仅卡片 `owner_user_id` 本人 |
| `GET /api/live/diagnostics` | 查看服务健康、成本优化开关与 LLM 遥测汇总 | 已登录团队成员只读脱敏视图 |
