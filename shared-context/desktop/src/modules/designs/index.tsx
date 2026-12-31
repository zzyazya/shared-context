import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import { sourceCache, tabCache, useDebouncedValue } from "@/core/cache";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import type { WorkspaceItem } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

const PAGE_SIZE = 30;

const CONTEXT_LABELS: Record<string, string> = {
  technology: "技术架构",
  product: "玩法与产品",
  art: "美术体系",
  production_collaboration: "生产协作",
};

interface DesignsCacheSnapshot {
  items: WorkspaceItem[];
  total: number;
  totalAll: number;
  hasMore: boolean;
  contextCounts: Record<string, number>;
  truncated: boolean;
}

function DesignsView({ tab }: ModuleViewProps) {
  const { activeProjectId, dataVersion, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 280);
  const [contextFilter, setContextFilter] = useState("all");
  const [showArchived, setShowArchived] = useState(false);
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");

  const [items, setItems] = useState<WorkspaceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [totalAll, setTotalAll] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [contextCounts, setContextCounts] = useState<Record<string, number>>({});
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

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
  const reqSeqRef = useRef(0);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const cacheKey = useMemo(
    () => `designs:${activeProjectId}:${contextFilter}:${showArchived ? "1" : "0"}:${debouncedSearch.trim()}:v${dataVersion}`,
    [activeProjectId, contextFilter, showArchived, debouncedSearch, dataVersion],
  );

  const loadPage = useCallback(
    async (offset: number, append: boolean, bypassCache = false) => {
      if (!activeProjectId) return;
      if (!append && !bypassCache) {
        const cached = tabCache.get<DesignsCacheSnapshot>(cacheKey);
        if (cached) {
          setItems(cached.items);
          setTotal(cached.total);
          setTotalAll(cached.totalAll);
          setHasMore(cached.hasMore);
          setContextCounts(cached.contextCounts);
          setTruncated(cached.truncated);
          return;
        }
      }
      const seq = ++reqSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoading(true);
      try {
        const res = await api.teamDesigns({
          project: activeProjectId,
          q: debouncedSearch.trim(),
          context: contextFilter === "all" ? "" : contextFilter,
          includeArchived: showArchived,
          offset,
          limit: PAGE_SIZE,
        });
        if (seq !== reqSeqRef.current) return;
        if (res.status === "ok") {
          const nextItems = append ? [...items, ...(res.items || [])] : res.items || [];
          const deduped: WorkspaceItem[] = [];
          const seen = new Set<string>();
          for (const it of nextItems) {
            if (!seen.has(it.id)) {
              seen.add(it.id);
              deduped.push(it);
            }
          }
          const nextTotal = res.total || deduped.length;
          const nextTotalAll = res.total_all || nextTotal;
          const nextHasMore = Boolean(res.has_more);
          const nextCounts = res.context_counts || {};
          const nextTrunc = Boolean(res.truncated);
          setItems(deduped);
          setTotal(nextTotal);
          setTotalAll(nextTotalAll);
          setHasMore(nextHasMore);
          setContextCounts(nextCounts);
          setTruncated(nextTrunc);
          tabCache.set(cacheKey, {
            items: deduped,
            total: nextTotal,
            totalAll: nextTotalAll,
            hasMore: nextHasMore,
            contextCounts: nextCounts,
            truncated: nextTrunc,
          } satisfies DesignsCacheSnapshot);
        }
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [activeProjectId, cacheKey, contextFilter, debouncedSearch, items, showArchived],
  );

  useEffect(() => {
    void loadPage(0, false, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cacheKey]);

  const contexts = useMemo(() => Object.entries(contextCounts), [contextCounts]);
  const selected = items.find((i) => i.id === selectedId) || items[0] || null;

  useEffect(() => {
    setSourceText("");
    setOutline([]);
    setChildContent(null);
    setCollapsedGroups({});
    if (!selected || !activeProjectId) return;
    const srcKey = `src:${activeProjectId}:${selected.id}`;
    const cached = sourceCache.get(srcKey);
    if (cached) {
      const nextOutline = cached.outline || [];
      setSourceText(cached.content || "");
      setOutline(nextOutline);
      setDetailTab(nextOutline.length > 0 ? "outline" : "source");
      if (nextOutline.length > 2) {
        const initCollapsed: Record<number, boolean> = {};
        nextOutline.forEach((_g, idx) => {
          if (idx >= 2) initCollapsed[idx] = true;
        });
        setCollapsedGroups(initCollapsed);
      }
      return;
    }
    setLoadingSource(true);
    void api
      .teamSource(activeProjectId, selected.id)
      .then((res) => {
        if (res.status === "ok") {
          const nextOutline = res.outline || [];
          const nextContent = res.content || "";
          setSourceText(nextContent);
          setOutline(nextOutline);
          sourceCache.set(srcKey, { content: nextContent, outline: nextOutline });
          setDetailTab(nextOutline.length > 0 ? "outline" : "source");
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
    const srcKey = `src:${activeProjectId}:${docId}`;
    const cached = sourceCache.get(srcKey);
    if (cached) {
      setChildContent({ id: docId, title, path: docPath, content: cached.content });
      return;
    }
    setLoadingChild(true);
    try {
      const res = await api.teamSource(activeProjectId, docId);
      if (res.status === "ok" && res.content) {
        sourceCache.set(srcKey, { content: res.content });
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
      const res = (await api.teamFeedback({
        project_id: activeProjectId,
        item_id: selected.id,
        resource_id: selected.resource_id,
        vote: v,
      })) as { signal?: WorkspaceItem["feedback"]; feedback?: WorkspaceItem["feedback"] };
      notify("已提交质量反馈", "success");
      const updatedSignal = res.signal || res.feedback;
      setItems((prev) => {
        const next = prev.map((it) => {
          if (it.id !== selected.id) return it;
          const cur = it.feedback || { helpful: 0, outdated: 0, inaccurate: 0, archived: false, pinned: false, viewer_vote: "" };
          if (updatedSignal) return { ...it, feedback: { ...cur, ...updatedSignal } };
          return {
            ...it,
            feedback: {
              ...cur,
              helpful: v === "helpful" ? cur.helpful + (cur.viewer_vote === "helpful" ? 0 : 1) : cur.helpful,
              outdated: v === "outdated" ? cur.outdated + (cur.viewer_vote === "outdated" ? 0 : 1) : cur.outdated,
              viewer_vote: v,
            },
          };
        });
        tabCache.set(cacheKey, { items: next, total, totalAll, hasMore, contextCounts, truncated } satisfies DesignsCacheSnapshot);
        return next;
      });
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
      tabCache.deletePrefix(`designs:${activeProjectId}:`);
      setItems((prev) => {
        let next = prev.map((it) => {
          if (it.id !== selected.id) return it;
          const cur = it.feedback || { helpful: 0, outdated: 0, inaccurate: 0, archived: false, pinned: false, viewer_vote: "" };
          return {
            ...it,
            feedback: {
              ...cur,
              archived: action === "archive" ? true : action === "unarchive" ? false : cur.archived,
              pinned: action === "pin" ? true : action === "unpin" ? false : cur.pinned,
            },
          };
        });
        if (action === "archive" && !showArchived) {
          next = next.filter((it) => it.id !== selected.id);
          setTotal((t) => Math.max(0, t - 1));
          setTotalAll((t) => Math.max(0, t - 1));
        } else if (action === "pin" || action === "unpin") {
          next = [...next].sort((a, b) => Number(Boolean(b.feedback?.pinned)) - Number(Boolean(a.feedback?.pinned)));
        }
        return next;
      });
    } finally {
      setActing(false);
    }
  };

  const handleManualRefresh = () => {
    tabCache.deletePrefix(`designs:${activeProjectId}:`);
    sourceCache.deletePrefix(`src:${activeProjectId}:`);
    void loadPage(0, false, true);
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
          <Button size="xs" variant="ghost" onClick={handleManualRefresh} title="刷新">
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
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
              全部 ({totalAll})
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
        {loading && items.length === 0 ? (
          <Spinner label="按页加载设计演进…" />
        ) : items.length === 0 ? (
          <EmptyState icon={<Lightbulb className="w-8 h-8" />} title="暂无设计演进记录" />
        ) : (
          <>
            {items.map((item) => {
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
            })}
            {(hasMore || truncated) && (
              <div className="p-3 flex flex-col items-center gap-1.5 bg-[var(--surface-subtle)]/30">
                {hasMore ? (
                  <Button
                    size="xs"
                    variant="secondary"
                    loading={loadingMore}
                    onClick={() => void loadPage(items.length, true, true)}
                  >
                    <ChevronDown className="w-3.5 h-3.5" /> 加载更多（已显示 {items.length} / {total}）
                  </Button>
                ) : (
                  <span className="text-[11.5px] text-[var(--text-muted)]">
                    已显示前 {items.length} 条，输入关键词可直连服务端检索
                  </span>
                )}
              </div>
            )}
          </>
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
