# EP03｜「不用去工位」：你给权限，我直接跟你的 AI 聊着帮你修 Bug（脱敏教学版）

> **核心命题**：一旦共享，所有人的电脑就像一台电脑。  
> **本集视频**：[demo.mp4](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/demo.mp4)（1920×1080 · 30fps · 46 秒，全脱敏 · 兼容汇报与实操教学）  
> **封面海报**：[cover.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/cover.png)

---

## 一、向上汇报 1 分钟口播讲稿

1. **痛点切入（0:00–0:05）**  
   “研发团队每天都有这种场景：新人或策划 Git 合并爆红冲突了、提交不了了、本地导表脚本报错了，不敢乱点，只能叫大佬救火。以前大佬必须中断深度开发，走过去弯腰盯屏半小时，或者远程控制抢鼠标。”

2. **第一轮：原地不动，授权隔空只读查现场（0:05–0:18）**  
   “现在大佬完全不用起身——在自己原来的 Codex 窗口里打一句 `@shared-context`，请对方本机 AI 只读查一下 `git status`、冲突文件和报错日志（严禁强推）。同事在自己电脑弹窗点一下**「允许并拉起本机 AI」**后，对方 AI 立刻查清原因并自动回传：`.lua` 只是相邻行撞车，二进制 `.xlsx` 两边改的是不同主键行（30101 与 30108），完全可以零丢失合并。”

3. **第二轮：隔空指挥对方 AI 透明修复（0:18–0:33）**  
   “大佬看清现场后，在同一个窗口继续跟对方 AI 对话，下达精确合并策略与导表 + `luac` 自检要求。同事电脑的可见终端按步骤执行无损合并、主键合并配表、自动导表校验，**28 秒解决障碍**，同事全程看着每一步，顺手就学会了怎么处理。”

4. **复利价值与安全定心丸（0:33–0:46）**  
   “更妙的是，这次解决二进制 Excel 合并冲突的完整闭环，后台会自动蒸馏成带错误指纹的**全队避坑卡（`guardrail`）**——下次别的同事再碰到同样报错，自己的 AI 直接就会修，连大佬都不用叫了。而且全程必须本人显式授权才执行、强制在对方可见终端运行并完整写入本地对话历史，透明可审计。”

---

## 二、内部分享 / 教学配图清单（均已脱敏）

| 关键帧 | 教学/汇报配文 |
|---|---|
| [01-hook.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/keyframes/01-hook.png) | **破局定位**：对比传统走去工位救火 vs 获授权后跨机对话对方 AI 排障 |
| [02-remote-diagnose.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/keyframes/02-remote-diagnose.png) | **授权只读查现场**：同事弹窗点头放行后，本机 AI 自动查清 `.lua` 与二进制 `.xlsx` 冲突根因并回传 |
| [03-remote-fix.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/keyframes/03-remote-fix.png) | **隔空透明修复**：大佬在同一窗口指挥对方 AI 无损合完代码与配表并跑过导表+语法检查，28 秒搞定 |
| [04-compound-security.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/03-%E9%9A%94%E7%A9%BA%E8%B7%9F%E5%90%8C%E4%BA%8BAI%E8%81%8A%E7%9D%80%E4%BF%AEBug/keyframes/04-compound-security.png) | **复利与安全边界**：自动沉淀带错误指纹的避坑卡（下次 AI 自愈）+ 显式授权与本地历史审计留痕 |

---

## 三、同事可直接照抄的实操指令
- **第一步（只读排查）**：`@shared-context 联系 <工号> 的本机 AI：先只读检查他的 git status、冲突文件和最近报错日志，不要强推，把现场发给我`
- **第二步（安全修复）**：`让 <工号> 的 AI 按这个方案修复合并冲突，跑完导表和语法检查后自动回传结果给我`
- **对应底层能力**：`handoff_work_intent(collaboration_mode="collaborate")` + 桌面悬浮窗显式授权拉起可见 CLI + `auto_reply` 自动回传 + `continue_reply` 续接 + S3 踩坑避坑卡（`guardrail`）自动蒸馏。
