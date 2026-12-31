import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, BookOpen, ChevronDown, Copy, RefreshCw, Search, ThumbsDown, ThumbsUp } from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner } from "@/components/ui/primitives";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import { sourceCache, tabCache, useDebouncedValue } from "@/core/cache";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import type { WorkspaceItem } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { copyText } from "@/lib/utils";

const PAGE_SIZE = 30;

const TYPE_LABELS: Record<string, string> = {
  skill: "技能",
  project_skill: "技能",
  rule: "规范",
  rules: "规范",
  project_rule: "规范",
  workflow: "工作流",
  project_workflow: "工作流",
  doc: "文档",
  project_doc: "项目文档",
  design_doc: "设计文档",
  knowledge: "知识",
};

interface DocsCacheSnapshot {
  items: WorkspaceItem[];
  total: number;
  totalAll: number;
  hasMore: boolean;
  typeCounts: Record<string, number>;
  truncated: boolean;
}

function DocsView({ tab }: ModuleViewProps) {
  const { activeProjectId, dataVersion, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 280);
  const [typeFilter, setTypeFilter] = useState("all");
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");

  const [items, setItems] = useState<WorkspaceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [totalAll, setTotalAll] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [typeCounts, setTypeCounts] = useState<Record<string, number>>({});
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  const [sourceText, setSourceText] = useState("");
  const [sourceError, setSourceError] = useState("");
  const [loadingSource, setLoadingSource] = useState(false);
  const [voting, setVoting] = useState(false);
  const reqSeqRef = useRef(0);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const cacheKey = useMemo(
    () => `docs:${activeProjectId}:${typeFilter}:${debouncedSearch.trim()}:v${dataVersion}`,
    [activeProjectId, typeFilter, debouncedSearch, dataVersion],
  );

  const loadPage = useCallback(
    async (offset: number, append: boolean, bypassCache = false) => {
      if (!activeProjectId) return;
      if (!append && !bypassCache) {
        const cached = tabCache.get<DocsCacheSnapshot>(cacheKey);
        if (cached) {
          setItems(cached.items);
          setTotal(cached.total);
          setTotalAll(cached.totalAll);
          setHasMore(cached.hasMore);
          setTypeCounts(cached.typeCounts);
          setTruncated(cached.truncated);
          return;
        }
      }
      const seq = ++reqSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoading(true);
      try {
        const res = await api.teamDocs({
          project: activeProjectId,
          q: debouncedSearch.trim(),
          type: typeFilter === "all" ? "" : typeFilter,
          includeArchived: false,
          offset,
          limit: PAGE_SIZE,
        });
        if (seq !== reqSeqRef.current) return;
        if (res.status === "ok") {
          const nextItems = append ? [...items, ...(res.items || [])] : res.items || [];
          // Deduplicate by id in case server order shifted between pages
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
          const nextCounts = res.type_counts || {};
          const nextTrunc = Boolean(res.truncated);
          setItems(deduped);
          setTotal(nextTotal);
          setTotalAll(nextTotalAll);
          setHasMore(nextHasMore);
          setTypeCounts(nextCounts);
          setTruncated(nextTrunc);
          tabCache.set(cacheKey, {
            items: deduped,
            total: nextTotal,
            totalAll: nextTotalAll,
            hasMore: nextHasMore,
            typeCounts: nextCounts,
            truncated: nextTrunc,
          } satisfies DocsCacheSnapshot);
        }
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [activeProjectId, cacheKey, debouncedSearch, items, typeFilter],
  );

  // Trigger initial/filter load on tab mount, project switch, or debounced search/type change
  useEffect(() => {
    void loadPage(0, false, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cacheKey]);

  const resourceTypes = useMemo(
    () => Object.entries(typeCounts).sort((a, b) => b[1] - a[1]),
    [typeCounts],
  );

  const selected = items.find((i) => i.id === selectedId) || items[0] || null;

  const fetchDocSource = useCallback(async (projectId: string, itemId: string, bypassCache = false) => {
    const srcKey = `src:${projectId}:${itemId}`;
    if (!bypassCache) {
      const cached = sourceCache.get(srcKey);
      if (cached) {
        setSourceText(cached.content);
        setSourceError("");
        return;
      }
    }
    setSourceText("");
    setSourceError("");
    if (!itemId || !projectId) return;
    setLoadingSource(true);
    try {
      const res = await api.teamSource(projectId, itemId);
      if (res.status === "ok" && res.content) {
        setSourceText(res.content);
        sourceCache.set(srcKey, { content: res.content });
      } else {
        setSourceError(String(res.error || "暂时只能查看摘要，原文回源不可用"));
      }
    } catch (err) {
      setSourceError(err instanceof Error ? err.message : "暂时只能查看摘要，原文回源失败");
    } finally {
      setLoadingSource(false);
    }
  }, []);

  useEffect(() => {
    if (!selected || !activeProjectId) {
      setSourceText("");
      setSourceError("");
      return;
    }
    void fetchDocSource(activeProjectId, selected.id, false);
  }, [selected?.id, activeProjectId, fetchDocSource]);

  const sendVote = async (vote: "helpful" | "outdated") => {
    if (!selected || !activeProjectId) return;
    setVoting(true);
    try {
      const res = (await api.teamFeedback({
        project_id: activeProjectId,
        item_id: selected.id,
        resource_id: selected.resource_id,
        vote,
      })) as { status?: string; signal?: WorkspaceItem["feedback"]; feedback?: WorkspaceItem["feedback"] };
      notify("已记录你的反馈", "success");
      const updatedSignal = res.signal || res.feedback;
      setItems((prev) => {
        const next = prev.map((it) => {
          if (it.id !== selected.id) return it;
          if (updatedSignal) {
            return { ...it, feedback: { ...(it.feedback || { helpful: 0, outdated: 0, inaccurate: 0, archived: false, pinned: false, viewer_vote: "" }), ...updatedSignal } };
          }
          const cur = it.feedback || { helpful: 0, outdated: 0, inaccurate: 0, archived: false, pinned: false, viewer_vote: "" };
          return {
            ...it,
            feedback: {
              ...cur,
              helpful: vote === "helpful" ? cur.helpful + (cur.viewer_vote === "helpful" ? 0 : 1) : cur.helpful,
              outdated: vote === "outdated" ? cur.outdated + (cur.viewer_vote === "outdated" ? 0 : 1) : cur.outdated,
              viewer_vote: vote,
            },
          };
        });
        tabCache.set(cacheKey, { items: next, total, totalAll, hasMore, typeCounts, truncated } satisfies DocsCacheSnapshot);
        return next;
      });
    } finally {
      setVoting(false);
    }
  };

  const handleManualRefresh = () => {
    tabCache.deletePrefix(`docs:${activeProjectId}:`);
    sourceCache.deletePrefix(`src:${activeProjectId}:`);
    void loadPage(0, false, true);
  };

  const leftPane = (
    <>
      <div className="p-3 border-b border-[var(--border)] space-y-2.5">
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={`服务端检索${totalAll > 0 ? ` ${totalAll} 篇` : ""} Skill / Rules / 项目文档…`}
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={handleManualRefresh} title="刷新项目知识">
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
          </Button>
        </div>

        {resourceTypes.length > 1 && (
          <div className="flex flex-wrap gap-1">
            <button
              type="button"
              onClick={() => setTypeFilter("all")}
              className={`px-2 py-0.5 rounded-md text-xs cursor-pointer transition-colors ${
                typeFilter === "all"
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              全部 ({totalAll})
            </button>
            {resourceTypes.map(([rt, count]) => (
              <button
                key={rt}
                type="button"
                onClick={() => setTypeFilter(rt)}
                className={`px-2 py-0.5 rounded-md text-xs cursor-pointer transition-colors ${
                  typeFilter === rt
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {TYPE_LABELS[rt] || rt} ({count})
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loading && items.length === 0 ? (
          <Spinner label="按页加载项目知识…" />
        ) : items.length === 0 ? (
          <EmptyState icon={<BookOpen className="w-8 h-8" />} title="暂无匹配的项目知识" />
        ) : (
          <>
            {items.map((item) => {
              const active = selected?.id === item.id;
              const rt = item.resource_type || "";
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setSelectedId(item.id)}
                  className={`relative w-full text-left px-4 py-3 cursor-pointer transition-colors ${
                    active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
                  }`}
                >
                  {active && (
                    <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                  )}
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13.5px] font-medium text-[var(--text)] truncate">{item.title}</span>
                    {rt && <Badge tone="neutral">{TYPE_LABELS[rt] || rt}</Badge>}
                  </div>
                  <p className="text-[12.5px] text-[var(--text-muted)] line-clamp-1 mt-1">{item.text}</p>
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
                    已显示前 {items.length} 条，输入关键词可直连服务端检索全库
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
    <EmptyState icon={<BookOpen className="w-8 h-8" />} title="选择一篇项目知识查看原文" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] pb-5">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 mb-2">
              {selected.resource_type && (
                <Badge tone="accent">{TYPE_LABELS[selected.resource_type] || selected.resource_type}</Badge>
              )}
              {!loadingSource && sourceText && <Badge tone="success">已拉取原文</Badge>}
              {!loadingSource && !sourceText && sourceError && <Badge tone="warning">仅展示摘要</Badge>}
              <span className="text-xs text-[var(--text-muted)] font-mono">
                {selected.owner_user_id} · {selected.date}
              </span>
            </div>
            <h2 className="text-[22px] font-semibold text-[var(--text)] selectable leading-snug">{selected.title}</h2>
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <Button size="xs" variant="ghost" disabled={voting} onClick={() => void sendVote("helpful")}>
              <ThumbsUp className="w-3.5 h-3.5" /> 有用 ({selected.feedback?.helpful || 0})
            </Button>
            <Button size="xs" variant="ghost" disabled={voting} onClick={() => void sendVote("outdated")}>
              <ThumbsDown className="w-3.5 h-3.5" /> 过时 ({selected.feedback?.outdated || 0})
            </Button>
            <Button
              size="xs"
              variant="secondary"
              onClick={async () => {
                if (await copyText(sourceText || selected.text)) notify("已复制原文", "success");
              }}
            >
              <Copy className="w-3.5 h-3.5" /> 复制全文
            </Button>
          </div>
        </div>

        {!loadingSource && !sourceText && sourceError && (
          <Card className="px-4 py-3 border-[var(--warning)]/40 bg-[var(--warning-soft)]/45 flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--warning)]">
            <div className="flex items-center gap-2 min-w-0">
              <AlertCircle className="w-4 h-4 shrink-0" />
              <span>当前仅展示索引摘要（未拉取跨机原文）：{sourceError}</span>
            </div>
            <Button
              size="xs"
              variant="secondary"
              onClick={() => activeProjectId && void fetchDocSource(activeProjectId, selected.id, true)}
            >
              <RefreshCw className="w-3 h-3" /> 重试回源
            </Button>
          </Card>
        )}

        <Card className="p-6">
          {loadingSource ? (
            <Spinner label="正在回源拉取全文…" />
          ) : (
            <MarkdownReader
              content={sourceText || selected.text || "（暂无摘要内容）"}
              onCopied={() => notify("代码已复制", "success")}
            />
          )}
        </Card>
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="docs" defaultRatio={0.34} left={leftPane} right={rightPane} />;
}

export const docsModule: WorkbenchModule = {
  id: "docs",
  section: "knowledge",
  title: "项目知识",
  description: "检索项目 Skill、Rules、Workflow 与文档并回源精读",
  icon: BookOpen,
  order: 40,
  layout: "split",
  showInRail: true,
  component: DocsView,
};
