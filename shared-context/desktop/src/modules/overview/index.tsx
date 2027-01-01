import React from "react";
import {
  Activity,
  AlertCircle,
  Award,
  BookOpen,
  Cpu,
  FileDiff,
  GitBranch,
  Inbox,
  LayoutDashboard,
  Lightbulb,
  RefreshCw,
  Rocket,
  ScrollText,
  Sparkles,
  Users,
} from "lucide-react";
import { Badge, Button, Card, EmptyState, Spinner } from "@/components/ui/primitives";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { PendingNotificationItem } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

function describeNotification(item: PendingNotificationItem): { label: string; detail: string } {
  const n = item.notification || {};
  const et = String(n.event_type || "");
  if (et === "work_intent_reply") {
    const who = String(n.author_display_name || n.author_user_id || "同事");
    const summary = String(n.summary || n.handoff_title || "收到新回传");
    return { label: "新回传", detail: `${who}：${summary}` };
  }
  if (et === "conflict_review_request") {
    const who = String(n.requester_display_name || n.requester_user_id || "同事");
    const goal = String(n.goal || "请求改动冲突预审");
    return { label: "冲突预审", detail: `${who}：${goal}` };
  }
  const who = String(n.sender_display_name || n.sender_user_id || "同事");
  const title = String(n.title || "新的协作交接");
  return { label: "新交接", detail: `${who}：${title}` };
}

function OverviewView() {
  const {
    bootstrap,
    activeProject,
    projectOverview,
    loadingOverview,
    inboxUnreadCount,
    inboxTotalCount,
    recentInboxItems,
    notifications,
    openTab,
    refreshAll,
    refreshNotifications,
    notify,
  } = useWorkbench();

  const openLatestNotification = async () => {
    const latest = notifications[0];
    if (!latest) {
      openTab("inbox");
      return;
    }
    const n = latest.notification || {};
    const et = String(n.event_type || "");
    const hid = String(n.handoff_id || "");
    const rid = String(n.reply_id || "");
    if (et === "conflict_review_request") {
      openTab("changes");
      return;
    }
    if (et === "work_intent_reply") {
      try {
        await api.notificationAction({
          action: "acknowledge",
          event_key: latest.event_key,
          event_type: "work_intent_reply",
          handoff_id: hid,
        });
        await refreshNotifications();
      } catch {
        // ignore
      }
      openTab(
        "inbox",
        hid ? (rid ? { selected: hid, focusReply: rid } : { selected: hid }) : undefined,
      );
      return;
    }
    openTab("inbox", hid ? { selected: hid } : undefined);
  };

  const dismissAllNotifications = async () => {
    const keys = notifications.map((item) => item.event_key).filter(Boolean);
    if (keys.length === 0) return;
    try {
      await api.notificationAction({ action: "dismiss", event_keys: keys });
      await refreshNotifications();
      notify("已清空未读实时通知", "info");
    } catch {
      notify("清空通知失败，请稍后重试", "warning");
    }
  };

  const counts = projectOverview?.counts;
  const designCount = counts?.designs ?? 0;
  const docCount = counts?.docs ?? 0;
  const methodCount = counts?.methods ?? 0;
  const confirmedMethods = counts?.confirmed_methods ?? 0;
  const memberCount = counts?.members ?? projectOverview?.members.length ?? 0;
  const inboxReceivedTotal = counts?.inbox_received_total ?? inboxTotalCount;
  const inboxSentTotal = counts?.inbox_sent_total ?? 0;

  const stats = [
    {
      label: "待处理同步",
      value: inboxUnreadCount,
      sub:
        inboxSentTotal > 0
          ? `收到 ${inboxReceivedTotal} · 我发出 ${inboxSentTotal}`
          : `共 ${inboxTotalCount} 条协作`,
      icon: Inbox,
      tone: inboxUnreadCount > 0 ? "text-[var(--accent)]" : "text-[var(--text-muted)]",
      onClick: () => openTab("inbox"),
    },
    {
      label: "实战操作流",
      value: methodCount,
      sub: `${confirmedMethods} 条已确认 · 供 AI 自动参考`,
      icon: Sparkles,
      tone: "text-emerald-400",
      onClick: () => openTab("methods"),
    },
    {
      label: "设计演进",
      value: designCount,
      sub: "MD 演进文档与脉络",
      icon: Lightbulb,
      tone: "text-amber-400",
      onClick: () => openTab("designs"),
    },
    {
      label: "项目知识",
      value: docCount,
      sub: "规则 / Skill / Workflow",
      icon: BookOpen,
      tone: "text-sky-400",
      onClick: () => openTab("docs"),
    },
  ];

  const recentItems = (projectOverview?.recent_items || []).slice(0, 6);
  const inboxDisplayItems = recentInboxItems.slice(0, 6);
  const inboxStatusLabel: Record<string, { label: string; tone: "warning" | "accent" | "success" | "neutral" }> = {
    pending: { label: "待处理", tone: "warning" },
    acknowledged: { label: "已确认", tone: "accent" },
    resolved: { label: "已解决", tone: "success" },
  };

  return (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-6xl mx-auto space-y-6 pb-12">
        {/* Header */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--border)] pb-5">
          <div>
            <div className="flex items-center gap-3">
              <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text)]">
                {projectOverview?.name || activeProject?.name || "团队协作工作台"}
              </h1>
              {(projectOverview?.governance || activeProject?.governance) && (
                <Badge tone={(projectOverview?.governance || activeProject?.governance) === "public" ? "success" : "neutral"}>
                  {(projectOverview?.governance || activeProject?.governance) === "public" ? "公共治理项目" : "私有项目"}
                </Badge>
              )}
            </div>
            <p className="text-[13.5px] text-[var(--text-muted)] mt-1">
              欢迎回来，{bootstrap?.identity.display_name || bootstrap?.identity.user_id || "成员"}
              {bootstrap?.identity.job_title ? ` · ${bootstrap.identity.job_title}` : ""}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="primary" onClick={() => openTab("launcher")}>
              <Rocket className="w-4 h-4" /> 场景快启
            </Button>
            <Button size="sm" variant="secondary" onClick={() => openTab("insights")}>
              <Award className="w-4 h-4" /> 共享战报
            </Button>
            <Button size="sm" variant="secondary" onClick={() => openTab("brief")}>
              <ScrollText className="w-4 h-4" /> 生成模块简报
            </Button>
            <Button size="sm" variant="secondary" onClick={() => openTab("changes")}>
              <GitBranch className="w-4 h-4" /> 改动冲突雷达
            </Button>
            <Button size="sm" variant="ghost" onClick={() => void refreshAll(true)}>
              <RefreshCw className="w-4 h-4" /> 刷新
            </Button>
          </div>
        </div>

        {/* Pending notification highlight */}
        {notifications.length > 0 && (() => {
          const latestDesc = describeNotification(notifications[0]);
          return (
            <Card className="px-5 py-4 border-[var(--accent)]/40 bg-[var(--accent-soft)] flex flex-wrap items-center justify-between gap-4">
              <div className="flex items-center gap-3 min-w-0 flex-1">
                <Inbox className="w-5 h-5 text-[var(--accent)] shrink-0" />
                <div className="min-w-0 text-sm text-[var(--text)]">
                  <div className="flex items-center gap-2 flex-wrap">
                    <Badge tone="accent">{latestDesc.label}</Badge>
                    <span className="truncate font-medium">{latestDesc.detail}</span>
                    {notifications.length > 1 && (
                      <span className="text-xs text-[var(--text-muted)]">
                        （共 {notifications.length} 条未读实时通知）
                      </span>
                    )}
                  </div>
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <Button size="sm" variant="ghost" onClick={() => void dismissAllNotifications()}>
                  标为已读
                </Button>
                <Button size="sm" variant="primary" onClick={() => void openLatestNotification()}>
                  立即查看
                </Button>
              </div>
            </Card>
          );
        })()}

        {/* Metric grid */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
          {stats.map((s) => {
            const Icon = s.icon;
            return (
              <button
                key={s.label}
                type="button"
                onClick={s.onClick}
                className="text-left rounded-xl border border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]/60 p-5 transition-colors cursor-pointer shadow-xs"
              >
                <div className="flex items-center justify-between">
                  <span className="text-[13px] font-medium text-[var(--text-muted)]">{s.label}</span>
                  <Icon className={`w-5 h-5 ${s.tone}`} />
                </div>
                <div className="text-3xl font-semibold font-mono mt-2 text-[var(--text)]">
                  {s.value}
                </div>
                <div className="text-xs text-[var(--text-muted)] mt-1.5">{s.sub}</div>
              </button>
            );
          })}
        </div>

        {/* Two-column body */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
          <Card className="overflow-hidden flex flex-col">
            <div className="flex items-center justify-between px-5 py-3.5 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50">
              <div className="flex items-center gap-2">
                <span className="text-[14.5px] font-semibold flex items-center gap-2">
                  <Inbox className="w-4 h-4 text-[var(--accent)]" />
                  {inboxUnreadCount > 0 ? "待处理「同步协作」" : "近期「同步协作」"}
                </span>
                {inboxUnreadCount === 0 && inboxTotalCount > 0 && (
                  <Badge tone="success">收件已清空</Badge>
                )}
              </div>
              <Button size="xs" variant="ghost" onClick={() => openTab("inbox")}>
                全部 ({inboxTotalCount})
              </Button>
            </div>
            {inboxDisplayItems.length === 0 ? (
              <EmptyState title="暂无同步记录" description="同事向你投递或你发出的任务交接、改动包与回传会实时展示在这里" />
            ) : (
              <div className="divide-y divide-[var(--border)]">
                {inboxDisplayItems.map((item) => {
                  const st = inboxStatusLabel[item.recipient_status] || {
                    label: item.recipient_status,
                    tone: "neutral" as const,
                  };
                  const isSent = item.direction === "sent";
                  const replyTotal = item.thread_reply_count ?? item.reply_count ?? 0;
                  const recipientNames = (item.recipients || [])
                    .map((r) => r.display_name || r.user_id)
                    .filter(Boolean);
                  const personLine = isSent
                    ? recipientNames.length > 2
                      ? `发给 ${recipientNames.slice(0, 2).join("、")} 等 ${recipientNames.length} 人`
                      : `发给 ${recipientNames.join("、") || "同事"}`
                    : `来自 ${item.sender_display_name || item.sender}`;
                  return (
                    <button
                      key={item.handoff_id}
                      type="button"
                      onClick={() => openTab("inbox", { selected: item.handoff_id })}
                      className="w-full px-5 py-3.5 text-left hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
                    >
                      <div className="flex items-center justify-between gap-2.5">
                        <div className="flex items-center gap-2 min-w-0">
                          <Badge tone={isSent ? "accent" : "neutral"}>{isSent ? "我发出" : "收到"}</Badge>
                          <Badge tone={st.tone}>{st.label}</Badge>
                          <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {replyTotal > 0 && <Badge tone="success">回传 {replyTotal}</Badge>}
                          {item.has_change_bundle && (
                            <Badge tone="accent">
                              <FileDiff className="w-3 h-3" /> 变更包
                            </Badge>
                          )}
                          <span className="text-xs text-[var(--text-muted)] font-mono">
                            {(item.last_activity_at || item.date).slice(5, 16).replace("T", " ")}
                          </span>
                        </div>
                      </div>
                      <div className="text-[13px] text-[var(--text-muted)] truncate mt-1">
                        {personLine} · {item.latest_reply ? `回复：${item.latest_reply.summary}` : item.next_action || item.text}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </Card>

          <Card className="overflow-hidden flex flex-col">
            <div className="flex items-center justify-between px-5 py-3.5 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50">
              <span className="text-[14.5px] font-semibold flex items-center gap-2">
                <Users className="w-4 h-4 text-sky-400" /> 项目近期更新
              </span>
              <span className="text-xs text-[var(--text-muted)]">
                {memberCount} 位成员
              </span>
            </div>
            {loadingOverview && recentItems.length === 0 ? (
              <Spinner label="加载项目动态…" />
            ) : recentItems.length === 0 ? (
              <EmptyState title="暂无项目记录" description="请先在「工作区与清理」启用项目目录或在左上角切换项目" />
            ) : (
              <div className="divide-y divide-[var(--border)]">
                {recentItems.map((item) => {
                  const kindMap: Record<string, { label: string; mod: string }> = {
                    designs: { label: "设计", mod: "designs" },
                    docs: { label: "知识", mod: "docs" },
                    methods: { label: "实战流", mod: "methods" },
                  };
                  const info = kindMap[item.kind] || { label: item.kind, mod: "docs" };
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => openTab(info.mod, { selected: item.id })}
                      className="w-full px-5 py-3.5 text-left hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
                    >
                      <div className="flex items-center justify-between gap-2.5">
                        <div className="flex items-center gap-2 min-w-0">
                          <Badge tone="neutral">{info.label}</Badge>
                          <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                        </div>
                        <span className="text-xs font-mono text-[var(--text-muted)] shrink-0">
                          {item.date.slice(5)}
                        </span>
                      </div>
                      <div className="text-[13px] text-[var(--text-muted)] truncate mt-1">{item.text}</div>
                    </button>
                  );
                })}
              </div>
            )}
          </Card>
        </div>

        {/* Quick local control strip */}
        <Card className="px-5 py-4 flex flex-wrap items-center justify-between gap-3">
          <div className="text-[13.5px] text-[var(--text-secondary)]">
            本机快捷状态：Agent 已接入{" "}
            <span className="font-mono font-semibold text-[var(--text)]">
              {(bootstrap?.agents || []).filter((a) => a.mcp_installed).length}
            </span>{" "}
            个 · 已启用工作区{" "}
            <span className="font-mono font-semibold text-[var(--text)]">
              {(bootstrap?.workspaces || []).filter((w) => w.enabled).length}
            </span>{" "}
            个
          </div>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="secondary" onClick={() => openTab("settings.agents")}>
              <Cpu className="w-3.5 h-3.5" /> Agent 接入
            </Button>
            <Button size="sm" variant="secondary" onClick={() => openTab("services")}>
              <Activity className="w-3.5 h-3.5" /> 服务与日志
            </Button>
          </div>
        </Card>

        {projectOverview?.warnings && projectOverview.warnings.length > 0 && (
          <div className="rounded-xl border border-[var(--warning)]/35 bg-[var(--warning-soft)] px-5 py-3.5 text-[13px] text-[var(--warning)] space-y-1">
            <div className="font-semibold flex items-center gap-2">
              <AlertCircle className="w-4 h-4" /> 同步提示
            </div>
            {projectOverview.warnings.map((w, i) => (
              <div key={i} className="opacity-95">· {w}</div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

export const overviewModule: WorkbenchModule = {
  id: "overview",
  section: "workspace",
  title: "项目概览",
  description: "项目进展指标、待办未读与近期动态",
  icon: LayoutDashboard,
  order: 10,
  layout: "full",
  pinned: true,
  showInRail: true,
  component: OverviewView,
};
