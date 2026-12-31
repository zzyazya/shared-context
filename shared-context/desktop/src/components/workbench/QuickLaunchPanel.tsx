import React, { useMemo, useState } from "react";
import {
  Copy,
  FileDiff,
  GitBranch,
  Play,
  ScrollText,
  Sparkles,
  Terminal,
  UserCheck,
  X,
} from "lucide-react";
import { Badge, Button, Card, Input } from "@/components/ui/primitives";
import { api } from "@/core/api";
import type { BootstrapSnapshot, WorkspaceMember } from "@/core/types";

export interface QuickAgentOption {
  id: string;
  label: string;
}

const AGENT_SHORT_LABELS: Record<string, string> = {
  codex: "Codex",
  codemaker: "CodeMaker",
  "claude-code": "Claude",
  antigravity: "Antigravity",
  clipboard: "复制指令",
};

const QUICK_AGENT_STORAGE_KEY = "sc_quick_launch_agent_v1";

export function getQuickAgentOptions(bootstrap: BootstrapSnapshot | null): QuickAgentOption[] {
  const detected = (bootstrap?.agents || [])
    .filter((a) => a.supports_cli_launch && (a.cli_available || a.detected))
    .map((a) => ({
      id: a.id,
      label: AGENT_SHORT_LABELS[a.id] || a.name || a.id,
    }));
  const base = detected.length > 0 ? detected : [{ id: "codex", label: "Codex" }];
  return [...base, { id: "clipboard", label: "仅复制指令" }];
}

export function pickPreferredQuickAgent(bootstrap: BootstrapSnapshot | null): string {
  const options = getQuickAgentOptions(bootstrap);
  try {
    const saved = localStorage.getItem(QUICK_AGENT_STORAGE_KEY) || "";
    if (saved && options.some((o) => o.id === saved)) return saved;
  } catch {
    // ignore storage failures
  }
  return options[0]?.id || "clipboard";
}

export function rememberQuickAgent(agentId: string): void {
  try {
    localStorage.setItem(QUICK_AGENT_STORAGE_KEY, agentId);
  } catch {
    // ignore storage failures
  }
}

type ScenarioId = "roleplay" | "brief" | "workflow" | "conflict" | "handoff";

interface ScenarioMeta {
  id: ScenarioId;
  title: string;
  desc: string;
  icon: React.ComponentType<{ className?: string }>;
  tone: string;
  needsInput: boolean;
}

const SCENARIOS: ScenarioMeta[] = [
  {
    id: "roleplay",
    title: "请同事分身审方案",
    desc: "复用同事的方法与评审标尺",
    icon: UserCheck,
    tone: "text-violet-400",
    needsInput: true,
  },
  {
    id: "brief",
    title: "接手陌生模块",
    desc: "一键生成规则+设计+流程简报",
    icon: ScrollText,
    tone: "text-sky-400",
    needsInput: true,
  },
  {
    id: "workflow",
    title: "按团队工作流干活",
    desc: "查找并照步执行同事 Playbook",
    icon: Sparkles,
    tone: "text-emerald-400",
    needsInput: true,
  },
  {
    id: "conflict",
    title: "检查改动撞车",
    desc: "代码与 Excel 配置表秒级预审",
    icon: GitBranch,
    tone: "text-amber-400",
    needsInput: false,
  },
  {
    id: "handoff",
    title: "打包改动交接",
    desc: "零提交发代码 Diff / Excel 变更包",
    icon: FileDiff,
    tone: "text-[var(--accent)]",
    needsInput: true,
  },
];

interface QuickLaunchPanelProps {
  bootstrap: BootstrapSnapshot | null;
  projectId: string;
  members: WorkspaceMember[];
  onNotify: (msg: string, tone?: "info" | "success" | "danger") => void;
  onLaunched?: () => void;
}

export function QuickLaunchPanel({
  bootstrap,
  projectId,
  members,
  onNotify,
  onLaunched,
}: QuickLaunchPanelProps) {
  const agentOptions = useMemo(() => getQuickAgentOptions(bootstrap), [bootstrap]);
  const [selectedAgent, setSelectedAgent] = useState<string>(() => pickPreferredQuickAgent(bootstrap));
  const [activeScenario, setActiveScenario] = useState<ScenarioId | null>(null);
  const [targetMember, setTargetMember] = useState("");
  const [topic, setTopic] = useState("");
  const [launching, setLaunching] = useState(false);

  const effectiveAgent = agentOptions.some((o) => o.id === selectedAgent)
    ? selectedAgent
    : agentOptions[0]?.id || "clipboard";

  const handleSelectAgent = (next: string) => {
    setSelectedAgent(next);
    rememberQuickAgent(next);
  };

  const runLaunch = async (scenario: ScenarioId, overrideTarget = "", overrideTopic = "") => {
    setLaunching(true);
    try {
      const res = await api.quickLaunch({
        scenario,
        agent: effectiveAgent,
        project_id: projectId,
        target_id: overrideTarget,
        target_name: overrideTarget,
        topic: overrideTopic,
      });
      if (res.status === "ok") {
        onNotify(`已拉起 ${AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent}：${res.label || "新会话"}`, "success");
        setActiveScenario(null);
        setTopic("");
        onLaunched?.();
      } else if (res.status === "clipboard_copied" || res.status === "fallback_clipboard") {
        onNotify("起手指令已复制到剪贴板，直接在任意 Agent 窗口粘贴即可开始", "success");
        setActiveScenario(null);
        setTopic("");
        onLaunched?.();
      } else {
        onNotify(res.error || res.reason || "启动失败", "danger");
      }
    } catch (err) {
      onNotify(`启动失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setLaunching(false);
    }
  };

  const handleScenarioClick = (meta: ScenarioMeta) => {
    if (!meta.needsInput) {
      void runLaunch(meta.id);
      return;
    }
    if (activeScenario === meta.id) {
      setActiveScenario(null);
      return;
    }
    setActiveScenario(meta.id);
    setTopic("");
    if (meta.id === "roleplay" && !targetMember && members.length > 0) {
      setTargetMember(members[0].user);
    }
  };

  return (
    <Card className="p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Play className="w-4 h-4 text-[var(--accent)]" />
          <span className="text-[14px] font-semibold text-[var(--text)]">场景快启发射器</span>
          <Badge tone="neutral">不知道怎么用？点一下直接拉起 Agent</Badge>
        </div>
        <div className="flex items-center gap-1.5 text-xs">
          <Terminal className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span className="text-[var(--text-muted)]">目标：</span>
          <select
            value={effectiveAgent}
            onChange={(e) => handleSelectAgent(e.target.value)}
            className="px-2 py-1 rounded-md bg-[var(--surface-subtle)] border border-[var(--border)] text-xs text-[var(--text)] cursor-pointer"
          >
            {agentOptions.map((opt) => (
              <option key={opt.id} value={opt.id}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-5 gap-2.5">
        {SCENARIOS.map((meta) => {
          const Icon = meta.icon;
          const active = activeScenario === meta.id;
          return (
            <button
              key={meta.id}
              type="button"
              disabled={launching}
              onClick={() => handleScenarioClick(meta)}
              className={`text-left rounded-lg border px-3 py-2.5 transition-colors cursor-pointer ${
                active
                  ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                  : "border-[var(--border)] bg-[var(--surface-subtle)]/40 hover:border-[var(--accent)]/50 hover:bg-[var(--surface-hover)]"
              }`}
            >
              <div className="flex items-center gap-1.5">
                <Icon className={`w-4 h-4 shrink-0 ${meta.tone}`} />
                <span className="text-[13px] font-medium text-[var(--text)] truncate">{meta.title}</span>
              </div>
              <div className="text-[11.5px] text-[var(--text-muted)] mt-1 line-clamp-1">{meta.desc}</div>
            </button>
          );
        })}
      </div>

      {activeScenario && (
        <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-subtle)]/50 p-3 flex flex-wrap items-center gap-2.5">
          {(activeScenario === "roleplay" || activeScenario === "handoff") && (
            members.length > 0 ? (
              <select
                value={targetMember}
                onChange={(e) => setTargetMember(e.target.value)}
                className="px-2.5 py-1.5 rounded-md bg-[var(--surface)] border border-[var(--border)] text-xs text-[var(--text)] min-w-[150px]"
              >
                <option value="">{activeScenario === "roleplay" ? "选择一位同事…" : "选择交接对象（可选）"}</option>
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
                className="w-48 h-8 text-xs"
              />
            )
          )}

          <Input
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !launching) {
                void runLaunch(activeScenario, targetMember, topic);
              }
            }}
            placeholder={
              activeScenario === "brief"
                ? "输入模块名或主题（如：战斗技能 / 支付流程）"
                : activeScenario === "workflow"
                  ? "输入你想做的任务（如：技能数值导表并验证 Demo）"
                  : activeScenario === "roleplay"
                    ? "想请 TA 评审什么方案或代码（可选）"
                    : "简述要交接的改动或问题（可选）"
            }
            className="flex-1 min-w-[200px] h-8 text-xs"
          />

          <Button
            size="sm"
            variant="primary"
            loading={launching}
            onClick={() => void runLaunch(activeScenario, targetMember, topic)}
          >
            {effectiveAgent === "clipboard" ? <Copy className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
            {effectiveAgent === "clipboard" ? "复制起手指令" : `拉起 ${AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent}`}
          </Button>
          <Button size="xs" variant="ghost" onClick={() => setActiveScenario(null)}>
            <X className="w-3.5 h-3.5" />
          </Button>
        </div>
      )}
    </Card>
  );
}
