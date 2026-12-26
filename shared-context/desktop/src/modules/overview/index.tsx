import React from "react";
import {
  Activity,
  AlertCircle,
  BookOpen,
  Cpu,
  FileDiff,
  GitBranch,
  Inbox,
  LayoutDashboard,
  Lightbulb,
  ListTodo,
  RefreshCw,
  ScrollText,
  Users,
} from "lucide-react";
import { Badge, Button, Card, EmptyState, Spinner } from "@/components/ui/primitives";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

function OverviewView() {
  const {
    bootstrap,
    workspaceData,
    loadingWorkspace,
    inboxItems,
    notifications,
    openTab,
    refreshAll,
  } = useWorkbench();

  const items = workspaceData?.items || [];
  const workItems = items.filter((i) => i.kind === "work");
  const blockedCount = workItems.filter((i) => i.status === "已阻塞" || i.blocker).length;
  const designCount = items.filter((i) => i.kind === "designs" && !i.feedback?.archived).length;
  const docCount = items.filter((i) => i.kind === "docs" && !i.feedback?.archived).length;
  const methodCount = items.filter((i) => i.kind === "methods").length;
  const pendingInbox = inboxItems.filter((i) => i.recipient_status === "pending");

  const stats = [
    {
      label: "待处理同步",
      value: pendingInbox.length,
      sub: `共 ${inboxItems.length} 条交接`,
      icon: Inbox,
      tone: pendingInbox.length > 0 ? "text-[var(--accent)]" : "text-[var(--text-muted)]",
      onClick: () => openTab("inbox"),
    },
    {
      label: "工作进度项",
      value: workItems.length,
      sub: blockedCount > 0 ? `${blockedCount} 项阻塞` : "无阻塞项",
      icon: ListTodo,
      tone: blockedCount > 0 ? "text-[var(--warning)]" : "text-[var(--success)]",
      onClick: () => openTab("work"),
    },
    {
      label: "设计演进",
      value: designCount,
      sub: "当前方案与脉络",
      icon: Lightbulb,
      tone: "text-amber-400",
      onClick: () => openTab("designs"),
    },
    {
      label: "项目知识",
      value: docCount,
      sub: `${methodCount} 张共享经验`,
      icon: BookOpen,
      tone: "text-sky-400",
      onClick: () => openTab("docs"),
    },
  ];

  const recentItems = items.slice(0, 6);
  const inboxDisplayItems = (pendingInbox.length > 0 ? pendingInbox : inboxItems).slice(0, 6);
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
                {workspaceData?.name || "团队协作工作台"}
              </h1>
              {workspaceData?.governance && (
                <Badge tone={workspaceData.governance === "public" ? "success" : "neutral"}>
                  {workspaceData.governance === "public" ? "公共治理项目" : "私有项目"}
                </Badge>
              )}
            </div>
            <p className="text-[13.5px] text-[var(--text-muted)] mt-1">
              欢迎回来，{bootstrap?.identity.display_name || bootstrap?.identity.user_id || "成员"}
              {bootstrap?.identity.job_title ? ` · ${bootstrap.identity.job_title}` : ""}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="secondary" onClick={() => openTab("brief")}>
              <ScrollText className="w-4 h-4" /> 生成模块简报
            </Button>
            <Button size="sm" variant="secondary" onClick={() => openTab("changes")}>
              <GitBranch className="w-4 h-4" /> 改动冲突雷达
            </Button>
            <Button size="sm" variant="ghost" onClick={() => void refreshAll()}>
              <RefreshCw className="w-4 h-4" /> 刷新
            </Button>
          </div>
        </div>

        {/* Pending notification highlight */}
        {notifications.length > 0 && (
          <Card className="px-5 py-4 border-[var(--accent)]/40 bg-[var(--accent-soft)] flex items-center justify-between gap-4">
            <div className="flex items-center gap-3 min-w-0">
              <Inbox className="w-5 h-5 text-[var(--accent)] shrink-0" />
              <div className="text-sm text-[var(--text)] truncate">
                你有 <span className="font-semibold">{notifications.length}</span> 条未处理的实时协作通知（交接单 / 回传 / 冲突预审）
              </div>
            </div>
            <Button size="sm" variant="primary" onClick={() => openTab("inbox")}>
              立即查看
            </Button>
          </Card>
        )}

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
                  {pendingInbox.length > 0 ? "待处理「同步给我」" : "近期「同步给我」"}
                </span>
                {pendingInbox.length === 0 && inboxItems.length > 0 && (
                  <Badge tone="success">已全部处理</Badge>
                )}
              </div>
              <Button size="xs" variant="ghost" onClick={() => openTab("inbox")}>
                全部 ({inboxItems.length})
              </Button>
            </div>
            {inboxDisplayItems.length === 0 ? (
              <EmptyState title="暂无同步记录" description="有同事向你投递任务、改动包或提问时会实时出现在这里" />
            ) : (
              <div className="divide-y divide-[var(--border)]">
                {inboxDisplayItems.map((item) => {
                  const st = inboxStatusLabel[item.recipient_status] || {
                    label: item.recipient_status,
                    tone: "neutral" as const,
                  };
                  return (
                    <button
                      key={item.handoff_id}
                      type="button"
                      onClick={() => openTab("inbox", { selected: item.handoff_id })}
                      className="w-full px-5 py-3.5 text-left hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
                    >
                      <div className="flex items-center justify-between gap-2.5">
                        <div className="flex items-center gap-2 min-w-0">
                          <Badge tone={st.tone}>{st.label}</Badge>
                          <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {item.has_change_bundle && (
                            <Badge tone="accent">
                              <FileDiff className="w-3 h-3" /> 变更包
                            </Badge>
                          )}
                          <span className="text-xs text-[var(--text-muted)] font-mono">{item.date.slice(5)}</span>
                        </div>
                      </div>
                      <div className="text-[13px] text-[var(--text-muted)] truncate mt-1">
                        {item.sender_display_name || item.sender} · {item.next_action || item.text}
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
                {workspaceData?.members.length || 0} 位成员
              </span>
            </div>
            {loadingWorkspace ? (
              <Spinner label="加载项目动态…" />
            ) : recentItems.length === 0 ? (
              <EmptyState title="暂无项目记录" description="请先在「工作区与清理」启用项目目录或在左上角切换项目" />
            ) : (
              <div className="divide-y divide-[var(--border)]">
                {recentItems.map((item) => {
                  const kindMap: Record<string, { label: string; mod: string }> = {
                    work: { label: "进度", mod: "work" },
                    designs: { label: "设计", mod: "designs" },
                    docs: { label: "知识", mod: "docs" },
                    methods: { label: "经验", mod: "methods" },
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

        {workspaceData?.warnings && workspaceData.warnings.length > 0 && (
          <div className="rounded-xl border border-[var(--warning)]/35 bg-[var(--warning-soft)] px-5 py-3.5 text-[13px] text-[var(--warning)] space-y-1">
            <div className="font-semibold flex items-center gap-2">
              <AlertCircle className="w-4 h-4" /> 同步提示
            </div>
            {workspaceData.warnings.map((w, i) => (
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
