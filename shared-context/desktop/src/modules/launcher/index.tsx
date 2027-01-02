import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Bug,
  Copy,
  FileDiff,
  FolderGit2,
  GitBranch,
  HelpCircle,
  History,
  MessageSquarePlus,
  Play,
  RefreshCw,
  Rocket,
  ScrollText,
  Send,
  ShieldCheck,
  Sparkles,
  Terminal,
  User,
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
import type {
  QuickLaunchMemberOption,
  QuickLaunchOptionsResponse,
  QuickLaunchSessionOption,
  QuickLaunchWorkspaceOption,
} from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

type ScenarioId =
  | "roleplay"
  | "submit_review"
  | "handoff"
  | "delegate_task"
  | "conflict"
  | "workflow"
  | "brief"
  | "custom"
  | "help";

type DelegateTaskKind = "bug" | "optimize" | "feature";

interface ScenarioSpec {
  id: ScenarioId;
  title: string;
  desc: string;
  badge: string;
  icon: React.ComponentType<{ className?: string }>;
  tone: string;
  memberMode: "primary" | "optional";
  memberLabel: string;
  memberAutoLabel: string;
  recommendsSession: boolean;
  topicLabel: string;
  topicPlaceholder: string;
}

const AGENT_SHORT_LABELS: Record<string, string> = {
  codex: "Codex",
  codemaker: "CodeMaker",
  "claude-code": "Claude",
  antigravity: "Antigravity",
  clipboard: "仅复制指令",
};

const NATIVE_RESUME_AGENTS = new Set(["codex", "claude-code", "codemaker"]);

const TASK_KIND_OPTIONS: Array<{ id: DelegateTaskKind; label: string; hint: string }> = [
  { id: "bug", label: "Bug 修复", hint: "复现现象 / 报错堆栈 / 定位线索" },
  { id: "optimize", label: "性能优化", hint: "瓶颈场景 / 优化目标 / 预期指标" },
  { id: "feature", label: "新需求开发", hint: "功能目标 / 交互规则 / 验收口径" },
];

const SCENARIOS: ScenarioSpec[] = [
  {
    id: "roleplay",
    title: "扮演用户 xxx",
    desc: "加载指定同事沉淀的评审标尺、开发习惯与工作流，以 TA 的视角审方案或给改动建议。",
    badge: "角色分身",
    icon: UserCheck,
    tone: "text-violet-400",
    memberMode: "primary",
    memberLabel: "扮演同事",
    memberAutoLabel: "自动推断（或由 AI 确认）",
    recommendsSession: true,
    topicLabel: "评审 / 开发重点",
    topicPlaceholder: "例如：评审我刚写的冷却重构方案 / 用 TA 的规范检查这段 Lua（可选）",
  },
  {
    id: "submit_review",
    title: "让 xxx 帮我提审",
    desc: "结合会话上下文与本地改动整理提审说明与自测范围，打包发给同事协助评审并提审。",
    badge: "协助提审",
    icon: ShieldCheck,
    tone: "text-indigo-400",
    memberMode: "primary",
    memberLabel: "提审同事",
    memberAutoLabel: "自动推断（或由 AI 确认）",
    recommendsSession: true,
    topicLabel: "提审说明",
    topicPlaceholder: "例如：改动范围、自测结果、需要特别注意的合入点（可选）",
  },
  {
    id: "handoff",
    title: "打包上下文和改动给 xxx",
    desc: "把当前聊天上下文结论与本地未提交代码 Diff / Excel 变更打包投递，对方 AI 直接接力。",
    badge: "零提交交接",
    icon: FileDiff,
    tone: "text-[var(--accent)]",
    memberMode: "primary",
    memberLabel: "交接同事",
    memberAutoLabel: "自动推断（或由 AI 确认）",
    recommendsSession: true,
    topicLabel: "交接说明",
    topicPlaceholder: "例如：已完成底座改动，请接手补完 UI 联调并跑回归（可选）",
  },
  {
    id: "delegate_task",
    title: "Bug / 优化 / 需求投递开发",
    desc: "描述 Bug、优化或需求并附上排查上下文，直接投递给同事的 AI 接手开发/修改。",
    badge: "任务投递",
    icon: Bug,
    tone: "text-rose-400",
    memberMode: "primary",
    memberLabel: "开发同事",
    memberAutoLabel: "自动推断（或由 AI 确认）",
    recommendsSession: true,
    topicLabel: "任务描述",
    topicPlaceholder: "例如：地下停车场站灯模式下怪物波次偶发不刷新，请定位修复并回传",
  },
  {
    id: "conflict",
    title: "开启预审",
    desc: "不提交代码也能查此刻谁在改同一批代码或 Excel 配置表，命中重叠后直接发起预审。",
    badge: "防撞车",
    icon: GitBranch,
    tone: "text-amber-400",
    memberMode: "optional",
    memberLabel: "重点核对同事",
    memberAutoLabel: "自动（检查全部同事撞车）",
    recommendsSession: false,
    topicLabel: "关注范围",
    topicPlaceholder: "例如：战斗技能配置表 / 特殊房模块（可选，留空查全工作区）",
  },
  {
    id: "workflow",
    title: "按工作流开发",
    desc: "按团队实战 Playbook 步骤与工具链开发；可指定某位同事的工作流，不选则由 AI 自主判断。",
    badge: "Playbook",
    icon: Sparkles,
    tone: "text-emerald-400",
    memberMode: "optional",
    memberLabel: "参考同事",
    memberAutoLabel: "自动（不选则 AI 自主判断工作流）",
    recommendsSession: false,
    topicLabel: "开发任务",
    topicPlaceholder: "例如：新增技能数值并走完整导表验证流程",
  },
  {
    id: "brief",
    title: "获取模块相关信息",
    desc: "一键聚合目标模块的必守规则、设计演进脉络、关联文档与团队实战工作流。",
    badge: "模块简报",
    icon: ScrollText,
    tone: "text-sky-400",
    memberMode: "optional",
    memberLabel: "聚焦同事",
    memberAutoLabel: "自动（聚合全部成员沉淀）",
    recommendsSession: false,
    topicLabel: "模块 / 主题",
    topicPlaceholder: "例如：战斗技能 / 地下停车场特殊房 / 导表管线",
  },
  {
    id: "custom",
    title: "自定义",
    desc: "自由编写起手需求，可绑定工作区、同事与聊天会话，带共享上下文审计标记直接拉起 Agent。",
    badge: "自由起手",
    icon: MessageSquarePlus,
    tone: "text-cyan-400",
    memberMode: "optional",
    memberLabel: "关联同事",
    memberAutoLabel: "自动推断 / 不指定",
    recommendsSession: false,
    topicLabel: "起手指令",
    topicPlaceholder: "例如：帮我参考项目规范和设计演进，排查连击打断状态机异常…",
  },
];

const SLASH_SHORTCUTS = [
  { cmd: "/shared-context:help", desc: "能力介绍、状态自检、清缓存或安全换号" },
  { cmd: "/shared-context:brief", desc: "一键获取目标模块规则、设计与工作流简报" },
  { cmd: "/shared-context:roleplay", desc: "扮演某位同事视角审方案 / 给开发建议" },
  { cmd: "/shared-context:workflows", desc: "按任务检索团队工作流逐步开发" },
  { cmd: "/shared-context:conflict", desc: "开启代码与 Excel 配置表撞车预审" },
  { cmd: "/shared-context:handoff", desc: "打包上下文与本地改动投递给同事" },
];

function formatMemberDisplay(m: QuickLaunchMemberOption): string {
  const parts: string[] = [];
  if (m.display_name && m.display_name.toLowerCase() !== m.user_id.toLowerCase()) {
    parts.push(`${m.display_name} (${m.user_id})`);
  } else {
    parts.push(m.user_id);
  }
  const extra = m.job_title || m.role;
  if (extra) parts.push(`· ${extra}`);
  if (m.is_self) parts.push("· 我");
  return parts.join(" ");
}

function formatMemberShort(m: QuickLaunchMemberOption | null): string {
  if (!m) return "";
  if (m.display_name && m.display_name.toLowerCase() !== m.user_id.toLowerCase()) {
    return `${m.display_name}（${m.user_id}）`;
  }
  return m.user_id;
}

function matchMemberInText(
  text: string,
  members: QuickLaunchMemberOption[],
): QuickLaunchMemberOption | null {
  const clean = text.trim();
  if (!clean) return null;
  const lower = clean.toLowerCase();
  const hits: QuickLaunchMemberOption[] = [];
  for (const m of members) {
    const uid = m.user_id.toLowerCase();
    const dname = (m.display_name || "").trim().toLowerCase();
    const uidRe = new RegExp(`(^|[^a-z0-9])${uid.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}([^a-z0-9]|$)`, "i");
    if (uid && uidRe.test(lower)) {
      hits.push(m);
      continue;
    }
    if (dname && dname.length >= 2 && lower.includes(dname)) {
      hits.push(m);
    }
  }
  const nonSelf = hits.filter((m) => !m.is_self);
  if (nonSelf.length === 1) return nonSelf[0];
  if (hits.length === 1) return hits[0];
  return null;
}

function matchWorkspaceInText(
  text: string,
  workspaces: QuickLaunchWorkspaceOption[],
): QuickLaunchWorkspaceOption | null {
  const clean = text.trim().toLowerCase();
  if (!clean || workspaces.length <= 1) return null;
  let best: QuickLaunchWorkspaceOption | null = null;
  let bestScore = 0;
  let tied = false;

  for (const ws of workspaces) {
    let score = 0;
    const exactTokens = [
      ws.workspace_id,
      ws.display_name,
      ws.project_name,
      ws.project_id,
      ...(ws.aliases || []),
      ws.root_path.split(/[\\/]/).filter(Boolean).pop() || "",
    ]
      .map((s) => s.trim().toLowerCase())
      .filter((s) => s.length >= 3);

    for (const tok of new Set(exactTokens)) {
      if (clean.includes(tok)) {
        score = Math.max(score, 100 + tok.length);
      }
    }

    // Soft tech-domain hints when workspaces clearly split by lua vs unity/c#
    if (score === 0) {
      const wsTag = `${ws.workspace_id} ${ws.display_name} ${ws.project_name}`.toLowerCase();
      if (wsTag.includes("unity") && !wsTag.includes("lua") && /(\bunity\b|\.cs\b|prefab|shader|c#|客户端工程)/i.test(clean)) {
        score = 30;
      } else if (wsTag.includes("lua") && !wsTag.includes("unity") && /(\blua\b|\.lua\b|战斗框架|导表|配置表)/i.test(clean)) {
        score = 30;
      }
    }

    if (score > bestScore) {
      bestScore = score;
      best = ws;
      tied = false;
    } else if (score > 0 && score === bestScore) {
      tied = true;
    }
  }
  return bestScore > 0 && !tied ? best : null;
}

function buildPreviewPrompt(params: {
  scenario: ScenarioId;
  workspaceName: string;
  member: QuickLaunchMemberOption | null;
  taskKind: DelegateTaskKind;
  topic: string;
  customPrompt: string;
  session: QuickLaunchSessionOption | null;
  willNativeResume: boolean;
}): string {
  const { scenario, workspaceName, member, taskKind, topic, customPrompt, session, willNativeResume } = params;
  const who = formatMemberShort(member);
  const cleanTopic = topic.trim();
  const wsPrefix = workspaceName ? `【目标工作区：${workspaceName}】 ` : "";
  const sessionNote = session
    ? willNativeResume
      ? `（将直接续接会话「${session.title}」的完整上下文）`
      : `（将自动附带会话「${session.title}」的上下文摘要）`
    : "";

  if (scenario === "roleplay") {
    const label = who || "指定同事";
    const focus = cleanTopic ? `重点针对「${cleanTopic}」` : "结合当前会话上下文、方案或改动";
    return `${wsPrefix}检索同事 ${label} 的评审标尺、开发习惯与工作流，以 TA 的专业视角为我评审、开发或提建议（${focus}）。${sessionNote}`;
  }
  if (scenario === "submit_review") {
    const whoText = who ? `同事 ${who}` : "合适同事（由 AI 结合工作区成员确认）";
    const extra = cleanTopic ? `（补充：${cleanTopic}）` : "";
    return `${wsPrefix}结合当前会话上下文与本工作区最新改动，核查规范并整理提审摘要与自测范围，打包投递给 ${whoText} 协助评审并帮忙提审${extra}。${sessionNote}`;
  }
  if (scenario === "handoff") {
    const whoText = who ? `同事 ${who}` : "相关同事（由 AI 结合工作区成员确认）";
    const extra = cleanTopic ? `（说明：${cleanTopic}）` : "";
    return `${wsPrefix}整理当前会话的关键上下文结论与本地未提交代码 Diff / Excel 配置表变更，调用 handoff_work_intent 打包投递给 ${whoText}${extra}，让对方 AI 直接接力。${sessionNote}`;
  }
  if (scenario === "delegate_task") {
    const kindLabel = TASK_KIND_OPTIONS.find((k) => k.id === taskKind)?.label || "任务";
    const whoText = who ? `同事 ${who}` : "负责该模块的同事（由 AI 确认）";
    const desc = cleanTopic ? `「${cleanTopic}」` : "（结合当前会话整理具体描述）";
    return `${wsPrefix}整理${kindLabel}任务单 ${desc}（含背景、线索与验收口径），打包上下文投递给 ${whoText} 的 AI 接手开发/修改并回传结果。${sessionNote}`;
  }
  if (scenario === "conflict") {
    const whoText = who ? `，重点核对与同事 ${who} 的重叠改动` : "";
    const extra = cleanTopic ? `（关注范围：${cleanTopic}）` : "";
    return `${wsPrefix}调用 review_conflicts 检查本地未提交代码与 Excel 配置表是否与同事撞车${whoText}${extra}；有重叠则发起冲突预审并给合并建议。${sessionNote}`;
  }
  if (scenario === "workflow") {
    const task = cleanTopic || "当前任务";
    if (who) {
      return `${wsPrefix}优先检索同事 ${who} 沉淀的实战工作流（Playbooks）与规范，围绕「${task}」按工具链与避坑步骤逐步开发。${sessionNote}`;
    }
    return `${wsPrefix}由 AI 自主判断并检索当前项目最匹配的团队实战工作流（Playbooks），围绕「${task}」列出关键 Skill/工具链并带我按步骤开发。${sessionNote}`;
  }
  if (scenario === "brief") {
    const mod = cleanTopic || "当前核心模块";
    const whoText = who ? `（重点整理同事 ${who} 的相关沉淀）` : "";
    return `${wsPrefix}调用 get_module_brief 聚合输出《${mod}》的必守项目规则、设计演进、关联文档与团队实战工作流${whoText}。${sessionNote}`;
  }
  if (scenario === "help") {
    return `${wsPrefix}调用 shared_context_help(action='overview')，告诉我当前账号与项目共享状态、核心能力与排障入口。`;
  }
  const base = customPrompt.trim() || "请输入想让 Agent 执行的起手任务…";
  const whoPrefix = who ? `【关联同事：${who}】 ` : "";
  return `${wsPrefix}${whoPrefix}${base}${sessionNote ? ` ${sessionNote}` : ""}`;
}

function LauncherView() {
  const { bootstrap, activeProject, activeProjectId, projectOverview, openTab, notify } = useWorkbench();
  const agentOptions = useMemo(() => getQuickAgentOptions(bootstrap), [bootstrap]);
  const [selectedAgent, setSelectedAgent] = useState<string>(() => pickPreferredQuickAgent(bootstrap));
  const [scenario, setScenario] = useState<ScenarioId>("roleplay");
  const [taskKind, setTaskKind] = useState<DelegateTaskKind>("bug");
  const [manualWorkspacePath, setManualWorkspacePath] = useState<string>("");
  const [manualMemberId, setManualMemberId] = useState<string>("");
  const [selectedSessionId, setSelectedSessionId] = useState<string>("");
  const [topic, setTopic] = useState("");
  const [customPrompt, setCustomPrompt] = useState("");
  const [launching, setLaunching] = useState(false);

  const [optionsData, setOptionsData] = useState<QuickLaunchOptionsResponse | null>(null);
  const [loadingOptions, setLoadingOptions] = useState(false);

  const effectiveAgent = agentOptions.some((o) => o.id === selectedAgent)
    ? selectedAgent
    : agentOptions[0]?.id || "clipboard";

  const fetchOptions = useCallback(
    async (agentName: string, projId: string, wsPath: string) => {
      setLoadingOptions(true);
      try {
        const res = await api.quickLaunchOptions({
          agent: agentName,
          project: projId,
          workspacePath: wsPath,
          limit: 25,
        });
        if (res && res.status === "ok") {
          setOptionsData(res);
        }
      } catch {
        // Fallback gracefully to bootstrap / projectOverview data
      } finally {
        setLoadingOptions(false);
      }
    },
    [],
  );

  useEffect(() => {
    void fetchOptions(effectiveAgent, activeProjectId, manualWorkspacePath);
  }, [effectiveAgent, activeProjectId, manualWorkspacePath, fetchOptions]);

  // Reset selected session when switching to a different CLI agent whose sessions don't contain it
  const sessions = useMemo(() => optionsData?.sessions || [], [optionsData]);
  const selectedSession = useMemo(
    () => sessions.find((s) => s.session_id === selectedSessionId) || null,
    [sessions, selectedSessionId],
  );

  useEffect(() => {
    if (selectedSessionId && optionsData && !sessions.some((s) => s.session_id === selectedSessionId)) {
      setSelectedSessionId("");
    }
  }, [selectedSessionId, optionsData, sessions]);

  // Fallback workspace options from bootstrap if optionsData not loaded yet
  const workspaceOptions = useMemo<QuickLaunchWorkspaceOption[]>(() => {
    if (optionsData?.workspaces && optionsData.workspaces.length > 0) {
      return optionsData.workspaces;
    }
    return (bootstrap?.workspaces || [])
      .filter((w) => w.enabled && w.root_path)
      .map((w) => ({
        workspace_id: w.workspace_id,
        display_name: w.display_name || w.workspace_id,
        root_path: w.root_path,
        project_key: "",
        project_id: "",
        project_name: w.display_name || w.workspace_id,
        aliases: [],
        member_user_ids: [],
        is_active_project: Boolean(
          activeProject &&
            (activeProject.workspace_ids?.includes(w.workspace_id) ||
              activeProject.project_id === w.workspace_id ||
              activeProject.name === w.display_name),
        ),
      }));
  }, [optionsData, bootstrap, activeProject]);

  // Fallback members from projectOverview if optionsData not loaded yet
  const allMembers = useMemo<QuickLaunchMemberOption[]>(() => {
    if (optionsData?.members && optionsData.members.length > 0) {
      return optionsData.members;
    }
    const viewer = bootstrap?.identity?.user_id || "";
    return (projectOverview?.members || []).map((m) => ({
      user_id: m.user,
      display_name: m.title && m.title !== m.user ? m.title : "",
      job_title: "",
      role: m.role || "",
      project_ids: activeProjectId ? [activeProjectId] : [],
      workspace_ids: [],
      in_active_project: true,
      is_self: Boolean(viewer && m.user === viewer),
    }));
  }, [optionsData, projectOverview, bootstrap, activeProjectId]);

  const activeSpec = SCENARIOS.find((s) => s.id === scenario) || SCENARIOS[0];
  const combinedInputText = scenario === "custom" ? customPrompt : topic;

  // Step 1: Resolve target colleague (manual > text mention > session title on colleague-directed scenarios)
  const resolvedMemberInfo = useMemo<{
    member: QuickLaunchMemberOption | null;
    reason: string;
    mode: "manual" | "inferred" | "none";
  }>(() => {
    if (manualMemberId) {
      const found = allMembers.find((m) => m.user_id === manualMemberId) || null;
      return { member: found, reason: "已手动指定", mode: "manual" };
    }
    const fromText = matchMemberInText(combinedInputText, allMembers);
    if (fromText) {
      return { member: fromText, reason: "从输入内容自动识别", mode: "inferred" };
    }
    if (activeSpec.memberMode === "primary" && selectedSession) {
      const fromSession = matchMemberInText(
        `${selectedSession.title} ${selectedSession.preview}`,
        allMembers,
      );
      if (fromSession) {
        return { member: fromSession, reason: "从所选会话自动识别", mode: "inferred" };
      }
    }
    return { member: null, reason: "", mode: "none" };
  }, [manualMemberId, allMembers, combinedInputText, activeSpec.memberMode, selectedSession]);

  // Step 2: Resolve target workspace (manual > session cwd > text match > colleague exclusive workspace > 图2 activeProject fallback)
  const resolvedWorkspaceInfo = useMemo<{
    workspace: QuickLaunchWorkspaceOption | null;
    reason: string;
    mode: "manual" | "inferred" | "fallback";
  }>(() => {
    if (manualWorkspacePath) {
      const found = workspaceOptions.find((w) => w.root_path === manualWorkspacePath) || null;
      if (found) return { workspace: found, reason: "已手动指定", mode: "manual" };
    }
    if (selectedSession && (selectedSession.workspace_path || selectedSession.workspace_id)) {
      const bySession =
        workspaceOptions.find(
          (w) =>
            (selectedSession.workspace_id && w.workspace_id === selectedSession.workspace_id) ||
            (selectedSession.workspace_path &&
              w.root_path.toLowerCase() === selectedSession.workspace_path.toLowerCase()),
        ) || null;
      if (bySession) {
        return { workspace: bySession, reason: "来自所选聊天会话", mode: "inferred" };
      }
    }
    const fromText = matchWorkspaceInText(combinedInputText, workspaceOptions);
    if (fromText) {
      return { workspace: fromText, reason: "匹配输入关键词", mode: "inferred" };
    }
    if (resolvedMemberInfo.member && resolvedMemberInfo.member.workspace_ids.length > 0) {
      const memberWs = workspaceOptions.filter((w) =>
        resolvedMemberInfo.member!.workspace_ids.includes(w.workspace_id),
      );
      if (memberWs.length === 1) {
        return {
          workspace: memberWs[0],
          reason: `匹配 ${resolvedMemberInfo.member.display_name || resolvedMemberInfo.member.user_id} 所在工作区`,
          mode: "inferred",
        };
      }
    }
    const activeFallback = workspaceOptions.find((w) => w.is_active_project) || workspaceOptions[0] || null;
    if (activeFallback) {
      return {
        workspace: activeFallback,
        reason: activeFallback.is_active_project ? "兜底：沿用左侧当前项目" : "兜底：默认已启用工作区",
        mode: "fallback",
      };
    }
    return { workspace: null, reason: "本机暂无已启用工作区", mode: "fallback" };
  }, [manualWorkspacePath, workspaceOptions, selectedSession, combinedInputText, resolvedMemberInfo.member]);

  // Partition members so colleagues in the resolved workspace appear first
  const { workspaceMembers, otherMembers } = useMemo(() => {
    const resolvedWsId = resolvedWorkspaceInfo.workspace?.workspace_id || "";
    const resolvedWsMemberSet = new Set(resolvedWorkspaceInfo.workspace?.member_user_ids || []);
    const inWs: QuickLaunchMemberOption[] = [];
    const others: QuickLaunchMemberOption[] = [];
    for (const m of allMembers) {
      const belongs =
        (resolvedWsId && m.workspace_ids.includes(resolvedWsId)) ||
        resolvedWsMemberSet.has(m.user_id) ||
        (!resolvedWsId && m.in_active_project);
      if (belongs) {
        inWs.push(m);
      } else {
        others.push(m);
      }
    }
    return { workspaceMembers: inWs, otherMembers: others };
  }, [allMembers, resolvedWorkspaceInfo.workspace]);

  const willNativeResume = Boolean(
    selectedSession &&
      NATIVE_RESUME_AGENTS.has(effectiveAgent) &&
      selectedSession.agent === effectiveAgent,
  );

  const resolvedWorkspaceName =
    resolvedWorkspaceInfo.workspace?.project_name ||
    resolvedWorkspaceInfo.workspace?.display_name ||
    projectOverview?.name ||
    activeProject?.name ||
    "";

  const previewText = useMemo(
    () =>
      buildPreviewPrompt({
        scenario,
        workspaceName: resolvedWorkspaceName,
        member: resolvedMemberInfo.member,
        taskKind,
        topic,
        customPrompt,
        session: selectedSession,
        willNativeResume,
      }),
    [scenario, resolvedWorkspaceName, resolvedMemberInfo.member, taskKind, topic, customPrompt, selectedSession, willNativeResume],
  );

  const handleSelectAgent = (next: string) => {
    setSelectedAgent(next);
    rememberQuickAgent(next);
    if (next !== "clipboard" && selectedSession && selectedSession.agent !== next) {
      setSelectedSessionId("");
    }
  };

  const runLaunch = async (overrideAgent?: string, overrideScenario?: ScenarioId) => {
    const useScenario = overrideScenario || scenario;
    const useAgent = overrideAgent || effectiveAgent;
    if (useScenario === "custom" && !customPrompt.trim()) {
      notify("请先输入自定义任务指令", "warning");
      return;
    }
    setLaunching(true);
    try {
      const targetMem = resolvedMemberInfo.member;
      const targetWs = resolvedWorkspaceInfo.workspace;
      const res = await api.quickLaunch({
        scenario: useScenario,
        agent: useAgent,
        project_id: targetWs?.project_key || targetWs?.project_id || activeProjectId,
        workspace_path: targetWs?.root_path || "",
        workspace_name: resolvedWorkspaceName,
        target_id: targetMem?.user_id || "",
        target_name: targetMem?.display_name || targetMem?.user_id || "",
        task_kind: useScenario === "delegate_task" ? taskKind : undefined,
        topic: topic.trim(),
        prompt: useScenario === "custom" ? customPrompt.trim() : "",
        session_id: selectedSession?.session_id || "",
        session_agent: selectedSession?.agent || "",
        session_title: selectedSession?.title || "",
      });
      const wsTag = res.resolved_workspace_name ? ` [${res.resolved_workspace_name}]` : "";
      if (res.status === "ok") {
        const resumeNote = res.resumed_session_id
          ? "（已续接所选会话）"
          : res.session_context_attached
            ? "（已附带会话上下文）"
            : "";
        notify(
          `已拉起 ${AGENT_SHORT_LABELS[useAgent] || useAgent}${wsTag}：${res.label || "新会话"}${resumeNote}`,
          "success",
        );
      } else if (res.status === "clipboard_copied" || res.status === "fallback_clipboard") {
        const ctxNote = res.session_context_attached ? "（已附带所选会话上下文摘要）" : "";
        notify(`起手指令已复制到剪贴板${wsTag}${ctxNote}，直接在 Agent 窗口粘贴即可`, "success");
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

  const fallbackActiveWsLabel =
    workspaceOptions.find((w) => w.is_active_project)?.project_name ||
    projectOverview?.name ||
    activeProject?.name ||
    workspaceOptions[0]?.display_name ||
    "未绑定工作区";

  return (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-6xl mx-auto space-y-6 pb-12">
        {/* Header */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--border)] pb-5">
          <div>
            <div className="flex items-center gap-2.5">
              <Rocket className="w-5 h-5 text-[var(--accent)]" />
              <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text)]">场景快启</h1>
              <Badge tone="neutral">{resolvedWorkspaceName || "当前项目"}</Badge>
            </div>
            <p className="text-[13.5px] text-[var(--text-muted)] mt-1">
              8 大高频协作场景一键拉起本机 Agent，支持指定或智能推断工作区与同事，并可直接续接历史聊天会话上下文。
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

        {/* 8-card 4x2 scenario grid */}
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          {SCENARIOS.map((item) => {
            const Icon = item.icon;
            const active = scenario === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setScenario(item.id)}
                className={`text-left rounded-xl border p-3.5 transition-all cursor-pointer flex flex-col justify-between ${
                  active
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] shadow-xs"
                    : "border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]/50 hover:bg-[var(--surface-hover)]"
                }`}
              >
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <Icon className={`w-4 h-4 shrink-0 ${item.tone}`} />
                      <span className="text-[13.5px] font-semibold text-[var(--text)] truncate">{item.title}</span>
                    </div>
                    <Badge tone={active ? "accent" : "neutral"}>{item.badge}</Badge>
                  </div>
                  <p className="text-[12px] text-[var(--text-muted)] mt-2 leading-relaxed">{item.desc}</p>
                </div>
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
              {workspaceOptions.length === 0 && (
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
              {scenario === "conflict" && (
                <Button size="xs" variant="ghost" onClick={() => openTab("changes")}>
                  查看当前改动 →
                </Button>
              )}
            </div>
          </div>

          {/* Unified Context Targeting Bar: Workspace + Target User + Chat Session */}
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface-subtle)]/35 p-3.5">
            {/* 1. Target Workspace */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className="text-xs font-medium text-[var(--text-muted)] flex items-center gap-1.5">
                  <FolderGit2 className="w-3.5 h-3.5 text-sky-400" />
                  目标工作区
                </label>
                {resolvedWorkspaceInfo.workspace && (
                  <span
                    className={`text-[11px] truncate max-w-[190px] ${
                      resolvedWorkspaceInfo.mode === "inferred"
                        ? "text-sky-400"
                        : resolvedWorkspaceInfo.mode === "manual"
                          ? "text-emerald-400"
                          : "text-[var(--text-muted)]"
                    }`}
                    title={`${resolvedWorkspaceInfo.workspace.display_name} (${resolvedWorkspaceInfo.reason})`}
                  >
                    {resolvedWorkspaceInfo.mode === "manual"
                      ? `已选 · ${resolvedWorkspaceInfo.workspace.display_name}`
                      : `→ ${resolvedWorkspaceInfo.workspace.display_name}`}
                  </span>
                )}
              </div>
              <select
                value={manualWorkspacePath}
                onChange={(e) => setManualWorkspacePath(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-lg bg-[var(--surface)] border border-[var(--border)] text-xs text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
              >
                <option value="">自动推断（兜底：{fallbackActiveWsLabel}）</option>
                {workspaceOptions.map((ws) => (
                  <option key={ws.root_path} value={ws.root_path}>
                    {ws.project_name || ws.display_name}
                    {ws.is_active_project ? " [当前项目]" : ""} · {ws.root_path}
                  </option>
                ))}
              </select>
              <div className="text-[11px] text-[var(--text-muted)] truncate">
                {resolvedWorkspaceInfo.reason}
              </div>
            </div>

            {/* 2. Target User */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className="text-xs font-medium text-[var(--text-muted)] flex items-center gap-1.5">
                  <User className="w-3.5 h-3.5 text-violet-400" />
                  {activeSpec.memberLabel}
                </label>
                {resolvedMemberInfo.member && (
                  <span
                    className={`text-[11px] truncate max-w-[180px] ${
                      resolvedMemberInfo.mode === "inferred" ? "text-violet-400" : "text-emerald-400"
                    }`}
                  >
                    {resolvedMemberInfo.mode === "inferred"
                      ? `识别 → ${resolvedMemberInfo.member.display_name || resolvedMemberInfo.member.user_id}`
                      : `已选 · ${resolvedMemberInfo.member.user_id}`}
                  </span>
                )}
              </div>
              <select
                value={manualMemberId}
                onChange={(e) => setManualMemberId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-lg bg-[var(--surface)] border border-[var(--border)] text-xs text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
              >
                <option value="">{activeSpec.memberAutoLabel}</option>
                {workspaceMembers.length > 0 && (
                  <optgroup label={`当前工作区成员 (${workspaceMembers.length})`}>
                    {workspaceMembers.map((m) => (
                      <option key={m.user_id} value={m.user_id}>
                        {formatMemberDisplay(m)}
                      </option>
                    ))}
                  </optgroup>
                )}
                {otherMembers.length > 0 && (
                  <optgroup label={`其他项目 / 团队成员 (${otherMembers.length})`}>
                    {otherMembers.map((m) => (
                      <option key={m.user_id} value={m.user_id}>
                        {formatMemberDisplay(m)}
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
              <div className="text-[11px] text-[var(--text-muted)] truncate">
                {resolvedMemberInfo.mode === "inferred"
                  ? resolvedMemberInfo.reason
                  : activeSpec.memberMode === "optional"
                    ? "可不选，留空由 AI 自主判断"
                    : "不选则按输入/会话推断，兜底由 AI 确认"}
              </div>
            </div>

            {/* 3. Chat Session Context */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className="text-xs font-medium text-[var(--text-muted)] flex items-center gap-1.5">
                  <History className="w-3.5 h-3.5 text-emerald-400" />
                  关联聊天会话
                  {activeSpec.recommendsSession && !selectedSession && (
                    <span className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-400 text-[10px] font-medium">
                      推荐
                    </span>
                  )}
                </label>
                <button
                  type="button"
                  onClick={() => void fetchOptions(effectiveAgent, activeProjectId, manualWorkspacePath)}
                  className="text-[11px] text-[var(--text-muted)] hover:text-[var(--text)] flex items-center gap-1 cursor-pointer"
                  title="刷新本地最近会话列表"
                >
                  <RefreshCw className={`w-3 h-3 ${loadingOptions ? "animate-spin" : ""}`} />
                  刷新
                </button>
              </div>
              <select
                value={selectedSessionId}
                onChange={(e) => setSelectedSessionId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-lg bg-[var(--surface)] border border-[var(--border)] text-xs text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
              >
                <option value="">
                  新建空白会话（不续接历史）{sessions.length > 0 ? ` · 共 ${sessions.length} 条可选` : ""}
                </option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.workspace_name ? `[${s.workspace_name}] ` : ""}
                    {s.title}
                    {s.updated_at ? ` · ${s.updated_at}` : ""}
                  </option>
                ))}
              </select>
              <div className="text-[11px] truncate">
                {selectedSession ? (
                  willNativeResume ? (
                    <span className="text-emerald-400">
                      将直接续接此 {AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent} 会话（完整上下文）
                    </span>
                  ) : (
                    <span className="text-sky-400">
                      将自动附带该会话最近上下文摘要（纯本机提取）
                    </span>
                  )
                ) : (
                  <span className="text-[var(--text-muted)]">
                    {sessions.length > 0
                      ? activeSpec.recommendsSession
                        ? "选一个正在聊的会话，打包/提审才能带齐上下文"
                        : "可选：绑定已有会话以继承讨论上下文"
                      : `暂未扫到 ${AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent} 的本机历史会话`}
                  </span>
                )}
              </div>
            </div>
          </div>

          {/* Delegate task kind quick chips */}
          {scenario === "delegate_task" && (
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-[var(--text-muted)] w-20 shrink-0">投递类型</span>
              <div className="flex flex-wrap items-center gap-2">
                {TASK_KIND_OPTIONS.map((opt) => {
                  const active = taskKind === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setTaskKind(opt.id)}
                      className={`px-3 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer ${
                        active
                          ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text)]"
                          : "border-[var(--border)] bg-[var(--surface-subtle)]/40 text-[var(--text-muted)] hover:text-[var(--text)]"
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
              <span className="text-xs text-[var(--text-muted)] ml-1">
                {TASK_KIND_OPTIONS.find((k) => k.id === taskKind)?.hint}
              </span>
            </div>
          )}

          {/* Topic / Custom Prompt input */}
          {scenario === "custom" ? (
            <Textarea
              rows={3}
              value={customPrompt}
              onChange={(e) => setCustomPrompt(e.target.value)}
              placeholder={activeSpec.topicPlaceholder}
            />
          ) : (
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-xs font-medium text-[var(--text-muted)] w-20 shrink-0">
                {activeSpec.topicLabel}
              </span>
              <Input
                value={topic}
                onChange={(e) => setTopic(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !launching) void runLaunch();
                }}
                placeholder={activeSpec.topicPlaceholder}
                className="flex-1 min-w-[260px]"
              />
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
                {effectiveAgent === "clipboard" ? (
                  <Copy className="w-3.5 h-3.5" />
                ) : scenario === "delegate_task" || scenario === "submit_review" || scenario === "handoff" ? (
                  <Send className="w-3.5 h-3.5" />
                ) : (
                  <Play className="w-3.5 h-3.5" />
                )}
                {effectiveAgent === "clipboard"
                  ? "复制起手指令"
                  : willNativeResume
                    ? `在所选会话中拉起 ${AGENT_SHORT_LABELS[effectiveAgent] || effectiveAgent}`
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
  description: "8 大高频协作场景一键拉起 Agent，支持工作区/同事智能推断与会话续接",
  icon: Rocket,
  order: 15,
  layout: "full",
  showInRail: true,
  component: LauncherView,
  commands: [
    {
      id: "open-quick-launcher",
      title: "打开「场景快启」发射器",
      keywords: ["launch", "quick", "roleplay", "submit", "review", "bug", "session", "场景", "快启", "提审", "分身", "工作流", "会话"],
      run: (ctx) => ctx.openTab("launcher"),
    },
  ],
};
