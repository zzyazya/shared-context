# EP05｜不用再问“谁有拆解 App 的工作流”：共享全队的技能硬盘（脱敏教学版）

> **核心命题**：一旦共享，所有人的电脑就像一台电脑。  
> **本集视频**：[demo.mp4](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/demo.mp4)（1920×1080 · 30fps · 46 秒，全脱敏 · 兼容汇报与实操教学）  
> **封面海报**：[cover.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/cover.png)

---

## 一、向上汇报 1 分钟口播讲稿

1. **痛点切入（0:00–0:05）**  
   “团队里不同项目、不同同事的电脑里其实攒了大量极好用的工作流——比如拆解 App、资源扫描、自动化导表。以前这些全锁在各自硬盘里，别人想用得先在群里吼一句‘谁有拆解 App 的工作流发我一份’，发过来还常因为漏了前置 Skill 跑不通。”

2. **跨人跨项目盲查 + 项目知识底座跨机透传（0:05–0:19）**  
   “共享开启之后，**所有人的电脑就像共享同一块技能硬盘**。同事 B 电脑上根本没有拆解 App 的 Skill，也不知道是谁写过，直接在 Antigravity 里提出需求——AI 通过 `consult_context` 自动跨项目命中同事 A 设为全团队通用的工作流，发现本机缺引用的 `app-unpack/SKILL.md`，又顺着**项目知识引用底座**走 30 秒一次性签名凭证，直接从 A 电脑只读透传读取（源码不上传中央服），再叠加同事 C 沉淀的 UTF-8 编码避坑卡，全程没问过任何人，一次跑通！”

3. **工作台防腐巡检 + 一键晋升仓库 Skill（0:19–0:34）**  
   “为了防止技能盘变成过时文档堆，桌面工作台左侧「项目知识」明确展示跨机回源状态，右侧「实战流程」内置基于 `origin/HEAD` 的**零 LLM 失效锚点巡检**；验证成熟的工作流，还能点一下**「晋升为仓库 Skill」**，直接生成标准的 `.agents/skills/*/SKILL.md` 或 `.cursor/rules/*.mdc` 写入仓库提交。”

4. **自循环收口（0:34–0:46）**  
   “这就形成了 **个人探索 → 全队跨机复用 → 仓库正式资产** 的正循环：一个人跑通并共享，全队所有电脑当场就能用。”

---

## 二、内部分享 / 教学配图清单（均已脱敏）

| 关键帧 | 教学/汇报配文 |
|---|---|
| [01-hook.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/keyframes/01-hook.png) | **破局定位**：打破“群里到处找人要工作流”的技能孤岛，立住“全队共享同一块技能硬盘”心智 |
| [02-blind-recall-readthrough.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/keyframes/02-blind-recall-readthrough.png) | **两级引用联动**：不提作者姓名盲查命中 `team` 工作流，再经项目知识底座 `Owner Read-through` 跨机透传 Skill |
| [03-workbench-base-promote.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/keyframes/03-workbench-base-promote.png) | **防腐与晋升闭环**：左侧项目知识显式回源状态，右侧锚点健康巡检 + 一键导出仓库标准 `SKILL.md` |
| [04-flywheel.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/05-%E5%85%B1%E4%BA%AB%E5%85%A8%E9%98%9F%E7%9A%84%E6%8A%80%E8%83%BD%E7%A1%AC%E7%9B%98/keyframes/04-flywheel.png) | **三层自循环飞轮**：项目知识打地基 → 工作流盲查复用 → 成熟流程一键沉淀为仓库正式资产 |

---

## 三、同事可直接照抄的日常实操
- **跨项目共享通用工作流**：在桌面工作台「实战流程」中，将高复用流程的可见范围切为 **`全团队通用 (team)`**；
- **盲查团队最佳实践**：无需记同事工号，直接向 AI 描述任务目标即可自动召回团队工作流、底层引用 Skill 与避坑卡；
- **沉淀进仓库**：在「实战流程」点 **「晋升为 Skill」**，选择 `.agents/skills/*/SKILL.md` 或 `.cursor/rules/*.mdc` 一键写入工作区。
