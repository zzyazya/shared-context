# EP07｜「还没 Commit，冲突就已提前化解」：撞车雷达 + Excel 秒级预审 + 跨机 AI 协商（脱敏教学版）

> **核心命题**：一旦共享，所有人的电脑就像一台电脑。  
> **本集视频**：[demo.mp4](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/demo.mp4)（1920×1080 · 30fps · 47 秒，全脱敏 · 兼容汇报与实操教学）  
> **封面海报**：[cover.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/cover.png)

---

## 一、向上汇报 1 分钟口播讲稿

1. **痛点切入（0:00–0:05）**  
   “游戏研发最消耗情绪的协同损耗，就是‘提交那一刻才发现撞车’——尤其是二进制 Excel 配表或核心战斗脚本，两个人各改了半天，Commit 冲突时只能口头对表、整张覆盖甚至推倒重做。”

2. **L0/L1 撞车雷达 + S1 零模型 Excel 秒级预审（0:05–0:21）**  
   “在桌面工作台「改动文件 & 冲突」里，系统跨仓库追踪全队未提交改动并自动过滤编译噪音，**不上传源码与二进制文件**，就能第一时间标红 `2 人撞车`。策划在 Codex 打一句 `@shared-context 查一下谁也在改 SkillShield.xlsx`，对方点一下「秒发 Excel 差异」，走 **S1 零模型通道 62 毫秒** 直接返回主键与单元格级对比——精准指出只有 `ID=30042` 的 `ReflectRatio` 同格撞车，其余行安全可并。勾选 **「2 小时内免打扰」** 后，15 分钟后再次复核直接 48 毫秒静默秒回，彻底不打断同事。”

3. **复杂代码重叠：`ask_ai` 跨机只读协商拆口（0:21–0:36）**  
   “如果撞车的是核心脚本 `CombatCalc.lua`，光看文本 diff 还不够。主程在 Antigravity 里调用 `review_conflicts(mode='ask_ai')`，经对方点击「本机 AI 查验回传」授权后，由**对方本机 AI 只读分析未提交意图**并回传结构化摘要（源码零外传）。双方 AI 当场谈妥边界：陈工改前段并透传 `ctx.overflow_dmg`，周工改后段 `OnShieldBroken` 消费该字段，把 Git 合并冲突在提交前直接清零。”

4. **三层防撞体系收口（0:36–0:47）**  
   “L0/L1 实时雷达发现撞车 → S1 零模型 62ms 秒审配表 + 2 小时免打扰 → `ask_ai` 跨机只读协商代码边界。既快又省 Token，又牢牢守住源码不出本机的隐私红线。”

---

## 二、内部分享 / 教学配图清单（均已脱敏）

| 关键帧 | 教学/汇报配文 |
|---|---|
| [01-hook.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/keyframes/01-hook.png) | **痛点破题**：从提交后救火（二进制整表冲突重做）到动笔前预警预审 |
| [02-excel-fastlane.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/keyframes/02-excel-fastlane.png) | **S1 零模型 Excel 快车道**：左侧工作台撞车雷达 + 2 小时免打扰授权，右侧 Codex 62ms 输出单元格级冲突表 |
| [03-code-negotiate.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/keyframes/03-code-negotiate.png) | **跨机 AI 只读协商**：左侧周工本机 AI 只读查验意图（0 行源码外传），右侧 Antigravity 自动拆清双端函数边界与接口约定 |
| [04-shield-bento.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/07-%E6%8F%90%E5%89%8D%E6%92%9E%E8%BD%A6%E4%B8%8EExcel%E7%A7%92%E7%BA%A7%E9%A2%84%E5%AE%A1/keyframes/04-shield-bento.png) | **三层防撞体系**：L0/L1 实时雷达 + S1 零模型 Excel 秒审 + `ask_ai` 跨机只读协商 |

---

## 三、同事可直接照抄的实操指令
- **改配表前查撞行（S1 零模型快车道）**：`@shared-context 查一下谁也在改 SkillShield.xlsx，帮我跑 Excel 单元格预审看会不会撞行`
- **改公共代码前跨机协商拆口**：`@shared-context 我和 <同事> 都在改 CombatCalc.lua，先用 ask_ai 问下对方本机 AI 的改动意图并给我无冲突拆口方案`
- **减少高频弹窗打扰**：在桌面工作台「改动文件 & 冲突」响应预审时勾选 **「2 小时内免打扰」**，同人同文件后续复核自动静默秒发差异。
