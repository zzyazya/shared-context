import React, { useMemo, useState } from "react";
import {
  Copy,
  FileDiff,
  GitBranch,
  HelpCircle,
  MessageSquarePlus,
  Play,
  Rocket,
  ScrollText,
  Sparkles,
  Terminal,
  UserCheck,
} from "lucide-react";
import { Badge, Button, Card, Input, Textarea } from "@/components/ui/primitives";
import {
  getQuickAgentOptions,
  pickPreferredQuickAgent,
  rememberQuickAgent,
} from "@/components/workbench/QuickLaunchPanel";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

type ScenarioId = "roleplay" | "brief" | "workflow" | "conflict" | "handoff" | "custom" | "help";

interface ScenarioSpec {
  id: ScenarioId;
  title: string;
  desc: string;
  badge: string;
  icon: React.ComponentType<{ className?: string }>;
  tone: string;
}

const AGENT_SHORT_LABELS: Record<string, string> = {
  codex: "Codex",
  codemaker: "CodeMaker",
  "claude-code": "Claude",
  antigravity: "Antigravity",
  clipboard: "仅复制指令",
};

const SCENARIOS: ScenarioSpec[] = [
  {
    id: "roleplay",
    title: "请同事分身审方案",
    desc: "按指定同事沉淀的评审标尺、判断框架与工作流视角，帮你审方案或提代码建议。",
    badge: "角色视角",
    icon: UserCheck,
    tone: "text-violet-400",
  },
  {
    id: "brief",
    title: "接手陌生模块",
    desc: "一键聚合目标模块的必守规则、设计演进背景与同事实战工作流，输出一页接手简报。",
    badge: "新人上手",
    icon: ScrollText,
    tone: "text-sky-400",
  },
  {
    id: "workflow",
    title: "按团队工作流干活",
    desc: "按当前任务检索同事跑通的 Skill 组合、Unity/MCP 工具链与避坑步骤并逐步执行。",
    badge: "Playbook",
    icon: Sparkles,
    tone: "text-emerald-400",
  },
  {
    id: "conflict",
    title: "提前撞车与 Excel 预审",
    desc: "不提交代码也能查此刻谁在改同一批代码或 Excel 配置表，命中后一键打包预审。",
    badge: "防撞车",
    icon: GitBranch,
    tone: "text-amber-400",
  },
  {
    id: "handoff",
    title: "打包改动交接给同事",
    desc: "把本地未提交代码 Diff、Excel 变更或问题结论打成变更包投递，对方 AI 直接接力。",
    badge: "零提交交接",
    icon: FileDiff,
    tone: "text-[var(--accent)]",
  },
  {
    id: "custom",
    title: "自定义带上下文任务",
    desc: "自由编写一段起手需求，带共享上下文标准审计标记直接拉起你常用的 Agent 新窗口。",
    badge: "自由起手",
    icon: MessageSquarePlus,
    tone: "text-cyan-400",
  },
];

const SLASH_SHORTCUTS = [
  { cmd: "/shared-context:help", desc: "能力介绍、状态自检、清缓存或安全换号" },
  { cmd: "/shared-context:brief", desc: "一键生成模块接手简报" },
  { cmd: "/shared-context:roleplay", desc: "请某位同事分身审方案 / 给建议" },
  { cmd: "/shared-context:workflows", desc: "按任务找团队现成工作流照步执行" },
  { cmd: "/shared-context:conflict", desc: "查当前代码与 Excel 配置表是否撞车" },
  { cmd: "/shared-context:handoff", desc: "打包当前未提交改动交接给同事" },
];

function buildPreviewPrompt(
  scenario: ScenarioId,
  targetMember: string,
  topic: string,
  customPrompt: string,
): string {
  const who = targetMember.trim();
  const cleanTopic = topic.trim();
  if (scenario === "roleplay") {
    const label = who || "指定同事";
    const focus = cleanTopic ? `重点针对「${cleanTopic}」` : "先了解我当前要评审的方案或改动";
    return `请检索同事 ${label} 已分享的评审标尺、判断框架与工作流，精读后以 TA 的专业视角为我评审与提建议（${focus}）。`;
  }
  if (scenario === "brief") {
    return `请调用 get_module_brief 生成《${cleanTopic || "当前核心模块"}》一页接手简报（聚合项目规则、设计演进与同事工作流）。`;
  }
  if (scenario === "workflow") {
    return `请围绕「${cleanTopic || "当前任务"}」检索当前项目最匹配的团队实战工作流（Playbooks），列出关键 Skill/工具链并带我按步骤执行。`;
  }
  if (scenario === "conflict") {
    return "请调用 review_conflicts 检查我当前未提交的代码和 Excel 配置表改动是否与同事撞车；若有重叠请发起预审并给出合并建议。";
  }
  if (scenario === "handoff") {
    const whoClause = who ? `给同事 ${who}` : "给相关同事";
    const topicClause = cleanTopic ? `（说明：${cleanTopic}）` : "";
    return `请帮我整理当前本地未提交代码/配置表改动并交接${whoClause}${topicClause}，确认后自动附带变更包投递。`;
  }
  if (scenario === "help") {
    return "请调用 shared_context_help(action='overview')，告诉我当前账号与项目共享状态、核心能力与排障入口。";
  }
  return customPrompt.trim() || "请输入想让 Agent 执行的起手任务…";
}

function LauncherView() {
  const { bootstrap, activeProject, activeProjectId, projectOverview, openTab, notify } = useWorkbench();
  const members = projectOverview?.members || [];
  const agentOptions = useMemo(() => getQuickAgentOptions(bootstrap), [bootstrap]);
  const [selectedAgent, setSelectedAgent] = useState<string>(() => pickPreferredQuickAgent(bootstrap));
  const [scenario, setScenario] = useState<ScenarioId>("roleplay");
  const [targetMember, setTargetMember] = useState<string>(() => members[0]?.user || "");
  const [topic, setTopic] = useState("");
  const [customPrompt, setCustomPrompt] = useState("");
  const [launching, setLaunching] = useState(false);

  const effectiveAgent = agentOptions.some((o) => o.id === selectedAgent)
    ? selectedAgent
    : agentOptions[0]?.id || "clipboard";

  const enabledWorkspaces = (bootstrap?.workspaces || []).filter((w) => w.enabled);

  const handleSelectAgent = (next: string) => {
    setSelectedAgent(next);
    rememberQuickAgent(next);
  };

  const activeSpec = SCENARIOS.find((s) => s.id === scenario) || SCENARIOS[0];
  const previewText = useMemo(
    () => buildPreviewPrompt(scenario, targetMember, topic, customPrompt),
    [scenario, targetMember, topic, customPrompt],
  );

  const runLaunch = async (overrideAgent?: string, overrideScenario?: ScenarioId) => {
    const useScenario = overrideScenario || scenario;
    const useAgent = overrideAgent || effectiveAgent;
    if (useScenario === "custom" && !customPrompt.trim()) {
      notify("请先输入自定义任务指令", "warning");
      return;
    }
    setLaunching(true);
    try {
      const res = await api.quickLaunch({
        scenario: useScenario,
        agent: useAgent,
        project_id: activeProjectId,
        target_id: targetMember.trim(),
        target_name: targetMember.trim(),
        topic: topic.trim(),
        prompt: useScenario === "custom" ? customPrompt.trim() : "",
      });
      if (res.status === "ok") {
        notify(`已拉起 ${AGENT_SHORT_LABELS[useAgent] || useAgent}：${res.label || "新会话"}`, "success");
      } else if (res.status === "clipboard_copied" || res.status === "fallback_clipboard") {
        notify("起手指令已复制到剪贴板，直接在任意 Agent 窗口粘贴即可开始", "success");
      } else {
        notify(res.error || res.reason || "启动失败", "danger");
      }
    } catch (err) {
      notify(`启动失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setLaunching(false);
    }
  };

  const handleCopyShortcut = async (cmd: string) => {
    try {
      await navigator.clipboard.writeText(cmd);
      notify(`已复制 ${cmd}，在 Agent 输入框粘贴即可`, "success");
    } catch {
      notify("复制失败", "danger");
    }
  };

  return (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-6xl mx-auto space-y-6 pb-12">
        {/* Header */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--border)] pb-5">
          <div>
            <div className="flex items-center gap-2.5">
              <Rocket className="w-5 h-5 text-[var(--accent)]" />
              <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text)]">场景快启</h1>
              <Badge tone="neutral">{projectOverview?.name || activeProject?.name || "当前项目"}</Badge>
            </div>
            <p className="text-[13.5px] text-[var(--text-muted)] mt-1">
              挑一个高频协作场景，直接拉起本机 Agent 新窗口并自动注入共享上下文起手指令；后续也会持续扩展更多模板。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="flex items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs">
              <Terminal className="w-3.5 h-3.5 text-[var(--text-muted)]" />
              <span className="text-[var(--text-muted)]">目标 Agent：</span>
              <select
                value={effectiveAgent}
                onChange={(e) => handleSelectAgent(e.target.value)}
                className="bg-transparent text-[var(--text)] font-medium focus:outline-none cursor-pointer"
              >
                {agentOptions.map((opt) => (
                  <option key={opt.id} value={opt.id} className="bg-[var(--surface)] text-[var(--text)]">
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
            <Button size="sm" variant="secondary" loading={launching} onClick={() => void runLaunch(undefined, "help")}>
              <HelpCircle className="w-4 h-4" /> 能力自检 / 换号排障
            </Button>
          </div>
        </div>

        {/* Scenario grid */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3.5">
          {SCENARIOS.map((item) => {
            const Icon = item.icon;
            const active = scenario === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  setScenario(item.id);
                  if (item.id === "roleplay" && !targetMember && members.length > 0) {
                    setTargetMember(members[0].user);
                  }
                }}
                className={`text-left rounded-xl border p-4 transition-all cursor-pointer ${
                  active
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] shadow-xs"
                    : "border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]/50 hover:bg-[var(--surface-hover)]"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <Icon className={`w-4.5 h-4.5 shrink-0 ${item.tone}`} />
                    <span className="text-[14.5px] font-semibold text-[var(--text)] truncate">{item.title}</span>
                  </div>
                  <Badge tone={active ? "accent" : "neutral"}>{item.badge}</Badge>
                </div>
                <p className="text-[12.5px] text-[var(--text-muted)] mt-2 leading-relaxed">{item.desc}</p>
              </button>
            );
          })}
        </div>

        {/* Active scenario composer */}
        <Card className="p-5 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <activeSpec.icon className={`w-4.5 h-4.5 ${activeSpec.tone}`} />
              <span className="text-[15px] font-semibold text-[var(--text)]">{activeSpec.title}</span>
              {enabledWorkspaces.length === 0 && (
                <Badge tone="warning">尚未启用本地工作区（将自动复制到剪贴板）</Badge>
              )}
            </div>
            <div className="flex items-center gap-2">
              {scenario === "workflow" && (
                <Button size="xs" variant="ghost" onClick={() => openTab("methods")}>
                  去实战流程挑选 →
                </Button>
              )}
              {scenario === "roleplay" && (
                <Button size="xs" variant="ghost" onClick={() => openTab("members")}>
                  查看成员贡献 →
                </Button>
              )}
              {scenario === "brief" && (
                <Button size="xs" variant="ghost" onClick={() => openTab("brief")}>
                  在工作台直接生成 →
                </Button>
              )}
            </div>
          </div>

          {/* Dynamic parameter inputs */}
          {scenario !== "conflict" && (
            <div className="space-y-3">
              {(scenario === "roleplay" || scenario === "handoff") && (
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-xs font-medium text-[var(--text-muted)] w-20 shrink-0">
                    {scenario === "roleplay" ? "目标同事" : "交接对象"}
                  </span>
                  {members.length > 0 ? (
                    <select
                      value={targetMember}
                      onChange={(e) => setTargetMember(e.target.value)}
                      className="px-3 py-1.5 rounded-lg bg-[var(--surface-subtle)] border border-[var(--border)] text-sm text-[var(--text)] min-w-[220px]"
                    >
                      <option value="">{scenario === "roleplay" ? "选择一位同事…" : "不指定（由 Agent 确认）"}</option>
                      {members.map((m) => (
                        <option key={m.id} value={m.user}>
                          {m.user} {m.role ? `(${m.role})` : ""}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <Input
                      value={targetMember}
                      onChange={(e) => setTargetMember(e.target.value)}
                      placeholder="输入同事姓名或工号（如 gz10001）"
                      className="max-w-sm"
                    />
                  )}
                </div>
              )}

              {scenario === "custom" ? (
                <Textarea
                  rows={3}
                  value={customPrompt}
                  onChange={(e) => setCustomPrompt(e.target.value)}
                  placeholder="例如：帮我参考项目规范和战斗技能设计演进，排查连击打断状态机异常…"
                />
              ) : (
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-xs font-medium text-[var(--text-muted)] w-20 shrink-0">
                    {scenario === "brief" ? "模块 / 主题" : scenario === "workflow" ? "任务描述" : "补充说明"}
                  </span>
                  <Input
                    value={topic}
                    onChange={(e) => setTopic(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !launching) void runLaunch();
                    }}
                    placeholder={
                      scenario === "brief"
                        ? "例如：战斗技能 / 背包系统 / 导表管线"
                        : scenario === "workflow"
                          ? "例如：新增技能数值并跑导表验证 Demo"
                          : scenario === "roleplay"
                            ? "例如：评审我刚写的冷却重构方案（可选）"
                            : "例如：修改了 Skill.xlsx 倍率，请程序同步验收（可选）"
                    }
                    className="flex-1 min-w-[260px]"
                  />
                </div>
              )}
            </div>
          )}

          {/* Prompt preview + launch controls */}
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-subtle)]/50 px-3.5 py-2.5 text-xs text-[var(--text-secondary)] leading-relaxed">
            <span className="font-mono text-[11px] text-[var(--text-muted)] block mb-1">起手指令预览：</span>
            {previewText}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <span className="text-xs text-[var(--text-muted)]">
              启动的会话会自动保留在本机聊天历史中，不跳过任何审计与权限边界。
            </span>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="secondary" loading={launching} onClick={() => void runLaunch("clipboard")}>
                <Copy className="w-3.5 h-3.5" /> 仅复制起手指令
              </Button>
              <Button size="sm" variant="primary" loading={launching} onClick={() => void runLaunch()}>
                {effectiveAgent === "clipboard" ? <Copy className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
                {effectiveAgent === "clipboard"
                  ? "复制起手指令"
                  : `拉起 ${AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent}`}
              </Button>
            </div>
          </div>
        </Card>

        {/* Slash commands cheat-sheet */}
        <Card className="p-5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-[14.5px] font-semibold text-[var(--text)]">Agent 聊天框快捷 `/` 命令速查</h2>
              <p className="text-xs text-[var(--text-muted)] mt-0.5">
                在 Codex / Claude Code / Cursor / Antigravity 新窗口输入 <code className="font-mono">/</code> 也可直接唤出以下共享上下文场景：
              </p>
            </div>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2.5">
            {SLASH_SHORTCUTS.map((sc) => (
              <button
                key={sc.cmd}
                type="button"
                onClick={() => void handleCopyShortcut(sc.cmd)}
                className="text-left rounded-lg border border-[var(--border)] bg-[var(--surface-subtle)]/40 hover:border-[var(--accent)]/50 hover:bg-[var(--surface-hover)] px-3 py-2.5 transition-colors cursor-pointer"
              >
                <div className="flex items-center justify-between gap-2">
                  <code className="text-xs font-mono font-semibold text-[var(--accent)]">{sc.cmd}</code>
                  <Copy className="w-3 h-3 text-[var(--text-muted)] shrink-0" />
                </div>
                <div className="text-xs text-[var(--text-muted)] mt-1">{sc.desc}</div>
              </button>
            ))}
          </div>
        </Card>
      </div>
    </div>
  );
}

export const launcherModule: WorkbenchModule = {
  id: "launcher",
  section: "workspace",
  title: "场景快启",
  description: "按高频场景一键拉起 Agent 新窗口与 / 快捷命令速查",
  icon: Rocket,
  order: 15,
  layout: "full",
  showInRail: true,
  component: LauncherView,
  commands: [
    {
      id: "open-quick-launcher",
      title: "打开「场景快启」发射器",
      keywords: ["launch", "quick", "roleplay", "场景", "快启", "分身", "工作流"],
      run: (ctx) => ctx.openTab("launcher"),
    },
  ],
};
