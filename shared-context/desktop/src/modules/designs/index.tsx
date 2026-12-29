import React, { useEffect, useMemo, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  FileText,
  GitCommitHorizontal,
  Lightbulb,
  Pin,
  PinOff,
  RefreshCw,
  Search,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner } from "@/components/ui/primitives";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

const CONTEXT_LABELS: Record<string, string> = {
  technology: "技术架构",
  product: "玩法与产品",
  art: "美术体系",
  production_collaboration: "生产协作",
};

function DesignsView({ tab }: ModuleViewProps) {
  const { workspaceData, loadingWorkspace, activeProjectId, refreshWorkspace, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const [contextFilter, setContextFilter] = useState("all");
  const [showArchived, setShowArchived] = useState(false);
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");
  const [sourceText, setSourceText] = useState("");
  const [outline, setOutline] = useState<
    Array<{ title: string; changes: Array<{ title: string; change: string; reason: string }> }>
  >([]);
  const [loadingSource, setLoadingSource] = useState(false);
  const [detailTab, setDetailTab] = useState<"outline" | "source" | "docs">("outline");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<number, boolean>>({});
  const [childContent, setChildContent] = useState<{
    id: string;
    title: string;
    path?: string;
    content: string;
  } | null>(null);
  const [loadingChild, setLoadingChild] = useState(false);
  const [acting, setActing] = useState(false);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const allDesigns = useMemo(
    () => (workspaceData?.items || []).filter((i) => i.kind === "designs" && (showArchived || !i.feedback?.archived)),
    [workspaceData?.items, showArchived],
  );

  const contexts = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of allDesigns) {
      const ctx = item.context || "other";
      map.set(ctx, (map.get(ctx) || 0) + 1);
    }
    return Array.from(map.entries());
  }, [allDesigns]);

  const items = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allDesigns
      .filter((i) => {
        if (contextFilter !== "all" && (i.context || "other") !== contextFilter) return false;
        if (!q) return true;
        return (
          i.title.toLowerCase().includes(q) ||
          i.text.toLowerCase().includes(q) ||
          (i.context || "").toLowerCase().includes(q)
        );
      })
      .sort((a, b) => Number(Boolean(b.feedback?.pinned)) - Number(Boolean(a.feedback?.pinned)));
  }, [allDesigns, contextFilter, search]);

  const selected = items.find((i) => i.id === selectedId) || items[0] || null;

  useEffect(() => {
    setSourceText("");
    setOutline([]);
    setChildContent(null);
    setCollapsedGroups({});
    if (!selected || !activeProjectId) return;
    setLoadingSource(true);
    void api
      .teamSource(activeProjectId, selected.id)
      .then((res) => {
        if (res.status === "ok") {
          const nextOutline = res.outline || [];
          setSourceText(res.content || "");
          setOutline(nextOutline);
          setDetailTab(nextOutline.length > 0 ? "outline" : "source");
          // Collapse groups beyond the first 2 by default so user never faces a giant wall of text
          if (nextOutline.length > 2) {
            const initCollapsed: Record<number, boolean> = {};
            nextOutline.forEach((_g, idx) => {
              if (idx >= 2) initCollapsed[idx] = true;
            });
            setCollapsedGroups(initCollapsed);
          }
        }
      })
      .finally(() => setLoadingSource(false));
  }, [selected?.id, activeProjectId]);

  const openChildDoc = async (docId: string, title: string, docPath?: string) => {
    if (!activeProjectId) return;
    setLoadingChild(true);
    try {
      const res = await api.teamSource(activeProjectId, docId);
      if (res.status === "ok" && res.content) {
        setChildContent({ id: docId, title, path: docPath, content: res.content });
      } else {
        notify(res.error || "暂无法读取子文档原文", "warning");
      }
    } finally {
      setLoadingChild(false);
    }
  };

  const vote = async (v: "helpful" | "outdated" | "inaccurate") => {
    if (!selected || !activeProjectId) return;
    setActing(true);
    try {
      await api.teamFeedback({
        project_id: activeProjectId,
        item_id: selected.id,
        resource_id: selected.resource_id,
        vote: v,
      });
      notify("已提交质量反馈", "success");
      await refreshWorkspace();
    } finally {
      setActing(false);
    }
  };

  const curate = async (action: "archive" | "unarchive" | "pin" | "unpin") => {
    if (!selected || !activeProjectId) return;
    setActing(true);
    try {
      await api.teamDesignAction({
        project_id: activeProjectId,
        item_id: selected.id,
        resource_id: selected.resource_id,
        action,
      });
      notify("已更新设计状态", "success");
      await refreshWorkspace();
    } finally {
      setActing(false);
    }
  };

  const allExpanded = outline.length > 0 && outline.every((_g, i) => !collapsedGroups[i]);
  const toggleAllGroups = () => {
    const next: Record<number, boolean> = {};
    if (allExpanded) {
      outline.forEach((_g, i) => {
        next[i] = true;
      });
    }
    setCollapsedGroups(next);
  };

  const totalOutlineChanges = outline.reduce((acc, g) => acc + g.changes.length, 0);
  const subDocs = selected?.documents || [];

  const leftPane = (
    <>
      <div className="p-3 border-b border-[var(--border)] space-y-2.5">
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索设计方案、模块…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={() => void refreshWorkspace()} title="刷新">
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-1.5">
          <div className="flex flex-wrap gap-1">
            <button
              type="button"
              onClick={() => setContextFilter("all")}
              className={`px-2 py-0.5 rounded-md text-xs cursor-pointer transition-colors ${
                contextFilter === "all"
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              全部 ({allDesigns.length})
            </button>
            {contexts.map(([ctx, count]) => (
              <button
                key={ctx}
                type="button"
                onClick={() => setContextFilter(ctx)}
                className={`px-2 py-0.5 rounded-md text-xs cursor-pointer transition-colors ${
                  contextFilter === ctx
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {CONTEXT_LABELS[ctx] || ctx} ({count})
              </button>
            ))}
          </div>
          <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] cursor-pointer">
            <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} />
            含归档
          </label>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loadingWorkspace && items.length === 0 ? (
          <Spinner label="加载设计演进…" />
        ) : items.length === 0 ? (
          <EmptyState icon={<Lightbulb className="w-8 h-8" />} title="暂无设计演进记录" />
        ) : (
          items.map((item) => {
            const active = selected?.id === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setSelectedId(item.id)}
                className={`relative w-full text-left px-4 py-3.5 cursor-pointer transition-colors ${
                  active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
                }`}
              >
                {active && (
                  <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                )}
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                  <div className="flex items-center gap-1 shrink-0">
                    {item.feedback?.pinned && <Badge tone="accent">置顶</Badge>}
                    {item.feedback?.archived && <Badge tone="neutral">已归档</Badge>}
                  </div>
                </div>
                <div className="text-xs text-[var(--text-muted)] mt-1 flex items-center justify-between gap-2">
                  <span className="truncate">{CONTEXT_LABELS[item.context || ""] || item.context || "设计方案"}</span>
                  <span className="font-mono shrink-0">{item.date.slice(5)}</span>
                </div>
                <p className="text-[12.5px] text-[var(--text-muted)] line-clamp-1 mt-1.5">{item.text}</p>
              </button>
            );
          })
        )}
      </div>
    </>
  );

  const rightPane = !selected ? (
    <EmptyState icon={<Lightbulb className="w-8 h-8" />} title="选择一条设计演进查看详情" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        {/* Clean Header */}
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] pb-5">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 mb-2">
              <Badge tone="accent">{selected.snapshot ? "AI 汇总演进" : "设计文档"}</Badge>
              {selected.context && (
                <Badge tone="neutral">{CONTEXT_LABELS[selected.context] || selected.context}</Badge>
              )}
              <span className="text-xs text-[var(--text-muted)] font-mono">{selected.date}</span>
            </div>
            <h2 className="text-[22px] font-semibold text-[var(--text)] selectable leading-snug">{selected.title}</h2>
            {selected.text && (
              <p className="text-[13.5px] text-[var(--text-muted)] mt-2 leading-relaxed line-clamp-3">
                {selected.text}
              </p>
            )}
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <Button size="xs" variant="ghost" disabled={acting} onClick={() => void vote("helpful")}>
              <ThumbsUp className="w-3.5 h-3.5" /> 有用 ({selected.feedback?.helpful || 0})
            </Button>
            <Button size="xs" variant="ghost" disabled={acting} onClick={() => void vote("outdated")}>
              <ThumbsDown className="w-3.5 h-3.5" /> 过时 ({selected.feedback?.outdated || 0})
            </Button>
            {selected.can_curate && (
              <>
                <Button
                  size="xs"
                  variant="secondary"
                  disabled={acting}
                  onClick={() => void curate(selected.feedback?.pinned ? "unpin" : "pin")}
                >
                  {selected.feedback?.pinned ? <PinOff className="w-3.5 h-3.5" /> : <Pin className="w-3.5 h-3.5" />}
                  {selected.feedback?.pinned ? "取消置顶" : "置顶"}
                </Button>
                <Button
                  size="xs"
                  variant="secondary"
                  disabled={acting}
                  onClick={() => void curate(selected.feedback?.archived ? "unarchive" : "archive")}
                >
                  {selected.feedback?.archived ? (
                    <ArchiveRestore className="w-3.5 h-3.5" />
                  ) : (
                    <Archive className="w-3.5 h-3.5" />
                  )}
                  {selected.feedback?.archived ? "恢复" : "归档"}
                </Button>
              </>
            )}
          </div>
        </div>

        {/* Segmented Content Switcher — prevents endless vertical wall-of-text stacking */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="inline-flex rounded-xl border border-[var(--border)] bg-[var(--sidebar)] p-1 gap-1">
            {outline.length > 0 && (
              <button
                type="button"
                onClick={() => setDetailTab("outline")}
                className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                  detailTab === "outline"
                    ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <GitCommitHorizontal className="w-4 h-4 text-[var(--accent)]" />
                演进脉络 ({outline.length} 组 · {totalOutlineChanges} 条)
              </button>
            )}
            <button
              type="button"
              onClick={() => setDetailTab("source")}
              className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                detailTab === "source"
                  ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              <FileText className="w-4 h-4 text-sky-400" />
              完整原文
            </button>
            {subDocs.length > 0 && (
              <button
                type="button"
                onClick={() => setDetailTab("docs")}
                className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                  detailTab === "docs"
                    ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                关联文档 ({subDocs.length})
              </button>
            )}
          </div>

          {detailTab === "outline" && outline.length > 1 && (
            <Button size="xs" variant="ghost" onClick={toggleAllGroups}>
              {allExpanded ? <ChevronsDownUp className="w-3.5 h-3.5" /> : <ChevronsUpDown className="w-3.5 h-3.5" />}
              {allExpanded ? "全部折叠" : "全部展开"}
            </Button>
          )}
        </div>

        {loadingSource ? (
          <Card className="p-6">
            <Spinner label="正在加载设计脉络与原文…" />
          </Card>
        ) : detailTab === "outline" && outline.length > 0 ? (
          <div className="space-y-3.5">
            {outline.map((group, idx) => {
              const isCollapsed = Boolean(collapsedGroups[idx]);
              return (
                <Card key={idx} className="overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setCollapsedGroups((prev) => ({ ...prev, [idx]: !prev[idx] }))}
                    className="w-full px-5 py-3.5 bg-[var(--surface-subtle)]/55 hover:bg-[var(--surface-hover)]/60 flex items-center justify-between gap-3 cursor-pointer transition-colors text-left"
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      {isCollapsed ? (
                        <ChevronRight className="w-4 h-4 text-[var(--text-muted)] shrink-0" />
                      ) : (
                        <ChevronDown className="w-4 h-4 text-[var(--accent)] shrink-0" />
                      )}
                      <span className="text-[15px] font-semibold text-[var(--text)] truncate">{group.title}</span>
                    </div>
                    <Badge tone="accent">{group.changes.length} 项变更</Badge>
                  </button>

                  {!isCollapsed && (
                    <div className="divide-y divide-[var(--border)]">
                      {group.changes.map((c, ci) => (
                        <div key={ci} className="px-5 py-4 space-y-2.5">
                          <div className="flex items-center gap-2.5">
                            <span className="w-2 h-2 rounded-full bg-[var(--accent)] shrink-0" />
                            <span className="text-[14.5px] font-semibold text-[var(--text)] selectable">
                              {c.title}
                            </span>
                          </div>
                          <div className="pl-4.5 grid grid-cols-1 gap-2">
                            <div className="flex items-start gap-2.5 text-[13.5px] leading-relaxed">
                              <span className="shrink-0 mt-0.5 px-2 py-0.5 rounded text-[11px] font-medium bg-[var(--accent-soft)] text-[var(--accent)]">
                                变更
                              </span>
                              <span className="text-[var(--text-secondary)] selectable">{c.change}</span>
                            </div>
                            {c.reason && (
                              <div className="flex items-start gap-2.5 text-[13px] leading-relaxed">
                                <span className="shrink-0 mt-0.5 px-2 py-0.5 rounded text-[11px] font-medium bg-[var(--surface-subtle)] text-[var(--text-muted)]">
                                  原因
                                </span>
                                <span className="text-[var(--text-muted)] selectable">{c.reason}</span>
                              </div>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </Card>
              );
            })}
          </div>
        ) : detailTab === "docs" && subDocs.length > 0 ? (
          <div className="space-y-4">
            <div className="flex flex-wrap gap-2">
              {subDocs.map((doc, idx) => {
                const isPicked = childContent?.id === doc.id;
                const showFilename =
                  Boolean(doc.filename) &&
                  doc.filename !== doc.title &&
                  !doc.title.includes(doc.filename || "");
                return (
                  <Button
                    key={doc.id || idx}
                    size="sm"
                    variant={isPicked ? "primary" : "secondary"}
                    disabled={!doc.id}
                    title={doc.path || doc.filename || doc.title}
                    onClick={() => doc.id && void openChildDoc(doc.id, doc.title, doc.path || doc.filename)}
                  >
                    <FileText className="w-3.5 h-3.5 shrink-0" />
                    <span>{doc.title}</span>
                    {showFilename && (
                      <span className="font-mono text-[11px] opacity-75">({doc.filename})</span>
                    )}
                  </Button>
                );
              })}
            </div>
            {loadingChild ? (
              <Card className="p-6">
                <Spinner label="正在读取子文档原文…" />
              </Card>
            ) : childContent ? (
              <Card className="p-6">
                <div className="mb-4">
                  <div className="text-[16px] font-semibold text-[var(--text)]">{childContent.title}</div>
                  {childContent.path && (
                    <div className="text-xs font-mono text-[var(--text-muted)] mt-1 selectable">
                      {childContent.path}
                    </div>
                  )}
                </div>
                <MarkdownReader content={childContent.content} onCopied={() => notify("代码已复制", "success")} />
              </Card>
            ) : (
              <Card className="p-6">
                <EmptyState title="点击上方关联文档按钮即可展开阅读" />
              </Card>
            )}
          </div>
        ) : (
          <Card className="p-6">
            <MarkdownReader
              content={sourceText || selected.text || "（暂无内容）"}
              onCopied={() => notify("代码已复制", "success")}
            />
          </Card>
        )}
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="designs" defaultRatio={0.33} left={leftPane} right={rightPane} />;
}

export const designsModule: WorkbenchModule = {
  id: "designs",
  section: "workspace",
  title: "设计演进",
  description: "浏览项目设计决策、演进脉络、关联子文档并治理归档",
  icon: Lightbulb,
  order: 35,
  layout: "split",
  showInRail: true,
  component: DesignsView,
};
