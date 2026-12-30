# EP04｜「不提交代码，把现场直接派给同事的 AI」：变更包 + S2 试合 + 接力闭环（脱敏教学版）

> **核心命题**：一旦共享，所有人的电脑就像一台电脑。  
> **本集视频**：[demo.mp4](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/demo.mp4)（1920×1080 · 30fps · 45.5 秒，全脱敏 · 兼容汇报与实操教学）  
> **封面海报**：[cover.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/cover.png)

---

## 一、向上汇报 1 分钟口播讲稿

1. **痛点切入（0:00–0:05）**  
   “很多同事觉得「同步给我」只是个站内信。其实单单这一条投递，就能跑通一整套**零提交跨机 AI 接力**——代码和配表还没到提交的时候，再也不用手动打压缩包、截一堆图解释改了哪几行。”

2. **零提交打包 → 对方托盘秒弹悬浮窗（0:05–0:17）**  
   “发起方在 Codex 里说一句 `@shared-context 把本地对连招代码和配表的未提交改动打包同步给 EMP-1001`，系统自动把本地 Git 补丁和 Excel 单元格级差异打成 42 KB 的轻量变更包。对方哪怕主窗最小化在托盘，右下角也会秒弹原生悬浮卡片，直接标出文件数、补丁数与配表数，并支持卡片上直接切换「自动回传」快捷拉起 CLI 或进工作台精审。”

3. **工作台 S2 无污染试合 + 代码/配表同屏审阅（0:17–0:34）**  
   “点进桌面工作台「同步给我」，还没动本机工作区一个字节，系统后台 138ms 就跑完了 **S2 `git merge-file` 零污染试合** 并亮出绿灯；下方直接同屏展示高亮代码 Diff 与 Excel 单元格级增删改（连哪一行的旧值改成了新值、新增了哪一行一清二楚）。确认没问题后，勾选「完成后自动回传」，点一下**立即启动**直接拉起本机 Codex CLI 接手补完服务端校验。”

4. **自动回传 + 一键续接原会话（0:34–0:45.5）**  
   “对方 AI 改完并跑过导表与单测后，自动把完整结论回传到发起方桌面弹窗，发起方点一下**「续接原会话」**直接唤醒原来的对话线程继续推进——全程零压缩包、零手动拷贝、零上下文丢失。”

---

## 二、内部分享 / 教学配图清单（均已脱敏）

| 关键帧 | 教学/汇报配文 |
|---|---|
| [01-hook.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/keyframes/01-hook.png) | **破局定位**：打破“站内信”印象，展示零提交变更包 + AI 接力闭环 |
| [02-bundle-popup.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/keyframes/02-bundle-popup.png) | **零提交投递 & 托盘秒弹**：左侧未提交代码+配表一键打包，右侧托盘状态弹出真实 Tauri 悬浮卡片 |
| [03-workbench-review.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/keyframes/03-workbench-review.png) | **工作台旗舰审阅**：S2 零污染试合绿灯 + 代码 DiffViewer + Excel 单元格差异表 + 一键拉起 CLI |
| [04-autoreply-resume.png](file:///f:/shared-context-main/docs/%E8%90%BD%E5%9C%B0%E7%B4%A0%E6%9D%90/04-%E9%9B%B6%E6%8F%90%E4%BA%A4%E5%8F%98%E6%9B%B4%E5%8C%85%E4%B8%8EAI%E6%8E%A5%E5%8A%9B/keyframes/04-autoreply-resume.png) | **自动回传 & 续接原会话**：对方 CLI 完工自动回传，发起方弹窗直接一键续接原对话线程 |

---

## 三、同事可直接照抄的实操指令
- **附带本地未提交代码与配表同步给同事**：`@shared-context 把我刚才对 <模块> 代码和配表的本地未提交改动打包同步给 <工号>，请他审阅并处理 <具体事项>`
- **对应底层能力**：`handoff_work_intent(include_local_changes="auto")` + Tauri `NotifierApp` 悬浮窗 + S2 `probe_extracted_change_bundle` + `VisibleAgentLauncher` + `continue_reply`。
