import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  BookOpen,
  Bug,
  CheckCircle2,
  ChevronDown,
  Copy,
  Download,
  Edit3,
  FolderGit2,
  Globe,
  Lock,
  Play,
  RefreshCw,
  Save,
  Search,
  ShieldCheck,
  Sparkles,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  Users,
  Wrench,
  X,
} from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner, Textarea } from "@/components/ui/primitives";
import { ConfirmDangerDialog } from "@/components/workbench/ConfirmDangerDialog";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { pickPreferredQuickAgent } from "@/components/workbench/QuickLaunchPanel";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import { sourceCache, tabCache, useDebouncedValue } from "@/core/cache";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import type { WorkspaceItem } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

const PAGE_SIZE = 30;

const KIND_LABELS: Record<string, string> = {
  workflow: "实战操作流",
  guardrail: "避坑硬约束",
  lens: "评审标尺",
};

const VISIBILITY_LABELS: Record<string, { label: string; icon: React.ComponentType<{ className?: string }> }> = {
  project: { label: "同项目共享", icon: Users },
  team: { label: "全团队通用", icon: Globe },
  private: { label: "仅自己可见", icon: Lock },
};

interface MethodsCacheSnapshot {
  items: WorkspaceItem[];
  total: number;
  totalAll: number;
  hasMore: boolean;
  kindCounts: Record<string, number>;
}

function MethodsView({ tab }: ModuleViewProps) {
  const { bootstrap, activeProjectId, dataVersion, refreshOverview, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 280);
  const [kindFilter, setKindFilter] = useState("all");
  const [mineOnly, setMineOnly] = useState(false);
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");

  const [items, setItems] = useState<WorkspaceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [totalAll, setTotalAll] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [kindCountsMap, setKindCountsMap] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  const [selectedBody, setSelectedBody] = useState("");
  const [loadingBody, setLoadingBody] = useState(false);

  const [acting, setActing] = useState(false);
  const [launchingWorkflow, setLaunchingWorkflow] = useState(false);
  const [distilling, setDistilling] = useState(false);
  const [checkingAnchors, setCheckingAnchors] = useState(false);
  const [editing, setEditing] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const reqSeqRef = useRef(0);

  // S4 Promote-to-Repo-Skill panel state
  const [exportOpen, setExportOpen] = useState(false);
  const [exportFormat, setExportFormat] = useState<"skill_md" | "cursor_mdc">("skill_md");
  const [exportPreview, setExportPreview] = useState<{
    suggested_rel_path: string;
    content: string;
  } | null>(null);
  const [exportWorkspace, setExportWorkspace] = useState("");
  const [exporting, setExporting] = useState(false);

  // Edit form state
  const [editTitle, setEditTitle] = useState("");
  const [editSummary, setEditSummary] = useState("");
  const [editKind, setEditKind] = useState("workflow");
  const [editVisibility, setEditVisibility] = useState("project");
  const [editBody, setEditBody] = useState("");

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const cacheKey = useMemo(
    () => `methods:${activeProjectId}:${kindFilter}:${mineOnly ? "1" : "0"}:${debouncedSearch.trim()}:v${dataVersion}`,
    [activeProjectId, kindFilter, mineOnly, debouncedSearch, dataVersion],
  );

  const loadPage = useCallback(
    async (offset: number, append: boolean, bypassCache = false) => {
      if (!activeProjectId) return;
      if (!append && !bypassCache) {
        const cached = tabCache.get<MethodsCacheSnapshot>(cacheKey);
        if (cached) {
          setItems(cached.items);
          setTotal(cached.total);
          setTotalAll(cached.totalAll);
          setHasMore(cached.hasMore);
          setKindCountsMap(cached.kindCounts);
          return;
        }
      }
      const seq = ++reqSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoading(true);
      try {
        const res = await api.teamMethods({
          project: activeProjectId,
          q: debouncedSearch.trim(),
          kind: kindFilter === "all" ? "" : kindFilter,
          mineOnly,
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
          const nextCounts = res.kind_counts || {};
          setItems(deduped);
          setTotal(nextTotal);
          setTotalAll(nextTotalAll);
          setHasMore(nextHasMore);
          setKindCountsMap(nextCounts);
          tabCache.set(cacheKey, {
            items: deduped,
            total: nextTotal,
            totalAll: nextTotalAll,
            hasMore: nextHasMore,
            kindCounts: nextCounts,
          } satisfies MethodsCacheSnapshot);
        }
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [activeProjectId, cacheKey, debouncedSearch, items, kindFilter, mineOnly],
  );

  useEffect(() => {
    void loadPage(0, false, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cacheKey]);

  const kindCounts = useMemo(() => Object.entries(kindCountsMap), [kindCountsMap]);

  const selected = items.find((i) => i.id === selectedId || i.playbook_id === selectedId) || items[0] || null;
  const enabledWorkspaces = useMemo(
    () => (bootstrap?.workspaces || []).filter((w) => w.enabled && w.root_path),
    [bootstrap?.workspaces],
  );

  const loadPlaybookBody = useCallback(
    async (item: WorkspaceItem, bypassCache = false): Promise<string> => {
      if (item.body && !bypassCache) {
        setSelectedBody(item.body);
        return item.body;
      }
      const pbKey = `pb:${activeProjectId}:${item.playbook_id || item.id}`;
      if (!bypassCache) {
        const cached = sourceCache.get(pbKey);
        if (cached) {
          setSelectedBody(cached.content);
          return cached.content;
        }
      }
      setLoadingBody(true);
      try {
        const res = await api.teamSource(activeProjectId, item.id, item.playbook_id || item.canonical_resource_id || "");
        if (res.status === "ok" && typeof res.content === "string") {
          sourceCache.set(pbKey, { content: res.content });
          setSelectedBody(res.content);
          return res.content;
        }
        setSelectedBody(item.text || "");
        return item.text || "";
      } finally {
        setLoadingBody(false);
      }
    },
    [activeProjectId],
  );

  useEffect(() => {
    setEditing(false);
    setDeleteOpen(false);
    setExportOpen(false);
    setExportPreview(null);
    if (!selected || !activeProjectId) {
      setSelectedBody("");
      return;
    }
    void loadPlaybookBody(selected, false);
  }, [selected?.id, activeProjectId, loadPlaybookBody]);

  useEffect(() => {
    if (!exportWorkspace && enabledWorkspaces.length > 0) {
      setExportWorkspace(enabledWorkspaces[0].root_path);
    }
  }, [enabledWorkspaces, exportWorkspace]);

  const startEdit = async () => {
    if (!selected) return;
    const bodyText = selectedBody || (await loadPlaybookBody(selected, false));
    setEditTitle(selected.title || "");
    setEditSummary(selected.text || "");
    setEditKind(selected.playbook_kind || "workflow");
    setEditVisibility(selected.visibility || "project");
    setEditBody(bodyText || selected.text || "");
    setEditing(true);
  };

  const handleManualRefresh = () => {
    tabCache.deletePrefix(`methods:${activeProjectId}:`);
    sourceCache.deletePrefix(`pb:${activeProjectId}:`);
    void loadPage(0, false, true);
  };

  const runAction = async (
    action: "confirm" | "archive" | "restore" | "edit" | "set_visibility" | "delete",
    extra: Record<string, unknown> = {},
  ) => {
    if (!selected) return;
    setActing(true);
    try {
      const res = await api.teamMethodsAction({
        project_id: activeProjectId || "",
        item_id: selected.id,
        playbook_id: selected.playbook_id || selected.canonical_resource_id || "",
        action,
        expected_revision: selected.revision,
        ...extra,
      });
      if (res.status === "ok") {
        const msgMap: Record<string, string> = {
          confirm: "已确认正式共享该实战流程",
          archive: "已归档该实战流程",
          restore: "已恢复该实战流程",
          edit: "已直接写回中央 .md 文件并刷新索引",
          set_visibility: "已更新可见范围",
          delete: "已从中央服物理删除该 .md 文件",
        };
        notify(msgMap[action] || "操作完成", "success");
        setEditing(false);
        setDeleteOpen(false);
        const pbKey = `pb:${activeProjectId}:${selected.playbook_id || selected.id}`;
        sourceCache.delete(pbKey);
        tabCache.deletePrefix(`methods:${activeProjectId}:`);
        if (action === "edit" && typeof extra.body === "string") {
          setSelectedBody(extra.body);
          sourceCache.set(pbKey, { content: extra.body });
        }
        await loadPage(0, false, true);
        void refreshOverview(activeProjectId, false);
      } else {
        notify(String(res.error || res.reason || "操作失败"), "danger");
      }
    } finally {
      setActing(false);
    }
  };

  const handleVote = async (vote: "helpful" | "outdated") => {
    if (!selected || !activeProjectId) return;
    setActing(true);
    try {
      const res = (await api.teamFeedback({
        project_id: activeProjectId,
        item_id: selected.id,
        resource_id: selected.playbook_id || selected.resource_id || selected.canonical_resource_id,
        vote,
      })) as { status?: string; resource_id?: string; signal?: WorkspaceItem["feedback"]; feedback?: WorkspaceItem["feedback"]; error?: string };
      if (res.status === "ok" || res.resource_id) {
        notify(vote === "helpful" ? "已标记为有用（提升 AI 召回权重）" : "已标记为废话/过时（降低召回权重）", "success");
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
                helpful: vote === "helpful" ? cur.helpful + (cur.viewer_vote === "helpful" ? 0 : 1) : cur.helpful,
                outdated: vote === "outdated" ? cur.outdated + (cur.viewer_vote === "outdated" ? 0 : 1) : cur.outdated,
                viewer_vote: vote,
              },
            };
          });
          tabCache.set(cacheKey, { items: next, total, totalAll, hasMore, kindCounts: kindCountsMap } satisfies MethodsCacheSnapshot);
          return next;
        });
      } else {
        notify(String(res.error || "反馈提交失败"), "danger");
      }
    } finally {
      setActing(false);
    }
  };

  const handleDistillNow = async () => {
    setDistilling(true);
    try {
      const res = (await api.distillPlaybooksNow({ dry_run: false, max_sessions: 6 })) as {
        status?: string;
        created?: unknown[];
        updated?: unknown[];
        skipped?: unknown[];
        reason?: string;
      };
      if (res.status === "ok" || res.status === "partial") {
        const c = (res.created || []).length;
        const u = (res.updated || []).length;
        const s = (res.skipped || []).length;
        notify(`扫描提炼完成：新增 ${c} 条、更新 ${u} 条、跳过低信号 ${s} 条`, "success");
        tabCache.deletePrefix(`methods:${activeProjectId}:`);
        await loadPage(0, false, true);
        void refreshOverview(activeProjectId, false);
      } else {
        notify(`提炼未执行：${String(res.reason || res.status || "未知原因")}`, "warning");
      }
    } finally {
      setDistilling(false);
    }
  };

  const handleCheckAnchors = async () => {
    setCheckingAnchors(true);
    try {
      const res = (await api.teamMethodsCheckAnchors({ project_id: activeProjectId || "" })) as {
        status?: string;
        reports_submitted?: number;
        central?: { confirmed_stale_playbooks?: number };
        error?: string;
      };
      if (res.status === "ok") {
        const staleCount = res.central?.confirmed_stale_playbooks || 0;
        notify(
          `锚点巡检完成（对比 origin/HEAD）：核验 ${res.reports_submitted || 0} 条卡片，确认失效锚点 ${staleCount} 条`,
          staleCount > 0 ? "warning" : "success",
        );
        tabCache.deletePrefix(`methods:${activeProjectId}:`);
        await loadPage(0, false, true);
      } else {
        notify(String(res.error || "锚点巡检未执行"), "warning");
      }
    } finally {
      setCheckingAnchors(false);
    }
  };

  const loadExportPreview = async (fmt: "skill_md" | "cursor_mdc") => {
    if (!selected) return;
    setExportFormat(fmt);
    setExportOpen(true);
    setExporting(true);
    try {
      const res = (await api.teamMethodsExportSkill({
        playbook_id: selected.playbook_id || selected.canonical_resource_id || selected.id,
        format: fmt,
        dry_run: true,
      })) as { status?: string; suggested_rel_path?: string; content?: string; error?: string };
      if (res.status === "ok" && res.content) {
        setExportPreview({
          suggested_rel_path: res.suggested_rel_path || "",
          content: res.content,
        });
      } else {
        notify(String(res.error || "生成 Skill 模板失败"), "danger");
      }
    } finally {
      setExporting(false);
    }
  };

  const handleWriteExportedSkill = async (overwrite = false) => {
    if (!selected || !exportPreview) return;
    setExporting(true);
    try {
      const res = (await api.teamMethodsExportSkill({
        playbook_id: selected.playbook_id || selected.canonical_resource_id || selected.id,
        format: exportFormat,
        dry_run: false,
        workspace_path: exportWorkspace,
        rel_path: exportPreview.suggested_rel_path,
        overwrite,
      })) as { status?: string; path?: string; rel_path?: string; reason?: string; error?: string };
      if (res.status === "ok") {
        notify(`已写入仓库：${res.rel_path || exportPreview.suggested_rel_path}`, "success");
        setExportOpen(false);
      } else if (res.status === "conflict") {
        notify("目标文件已存在，如需覆盖请点击「覆盖写入」", "warning");
      } else {
        notify(String(res.error || res.reason || "写入失败"), "danger");
      }
    } finally {
      setExporting(false);
    }
  };

  const handleCopyForAi = async () => {
    if (!selected) return;
    const bodyText = selectedBody || (await loadPlaybookBody(selected, false));
    const text = [
      `请参考团队实战流程「${selected.title}」(playbook_id: ${selected.playbook_id || selected.id})：`,
      selected.skills_used?.length ? `优先加载 Skill/规则：${selected.skills_used.join(", ")}` : "",
      selected.tools_used?.length ? `涉及工具链：${selected.tools_used.join(", ")}` : "",
      "",
      bodyText || selected.text,
    ]
      .filter(Boolean)
      .join("\n");
    try {
      await navigator.clipboard.writeText(text);
      notify("已复制完整实战流程，可直接粘贴给 AI", "success");
    } catch {
      notify("复制失败", "danger");
    }
  };

  const handleRunWithAgent = async () => {
    if (!selected) return;
    setLaunchingWorkflow(true);
    try {
      const agent = pickPreferredQuickAgent(bootstrap);
      const res = await api.quickLaunch({
        scenario: "workflow",
        agent,
        project_id: activeProjectId,
        target_id: selected.playbook_id || selected.id,
        target_name: selected.title,
      });
      if (res.status === "ok") {
        notify(`已拉起 Agent 按《${selected.title}》执行`, "success");
      } else if (res.status === "clipboard_copied" || res.status === "fallback_clipboard") {
        notify("已复制该工作流的起手指令，可直接粘贴给 Agent", "success");
      } else {
        notify(res.error || res.reason || "启动失败", "danger");
      }
    } catch (err) {
      notify(`启动失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setLaunchingWorkflow(false);
    }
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
              placeholder="搜流程、工具名、Skill 或作者…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button
            size="xs"
            variant="secondary"
            loading={distilling}
            onClick={() => void handleDistillNow()}
            title="立即扫描本机近期会话轨迹并提炼实战流程"
          >
            <Play className="w-3.5 h-3.5" /> 提炼
          </Button>
          <Button
            size="xs"
            variant="ghost"
            loading={checkingAnchors}
            onClick={() => void handleCheckAnchors()}
            title="零模型检查所有 Playbook 引用路径在 origin/HEAD 是否仍有效"
          >
            <ShieldCheck className="w-4 h-4" />
          </Button>
          <Button size="xs" variant="ghost" onClick={handleManualRefresh} title="刷新">
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
          </Button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-1.5">
          <div className="flex flex-wrap gap-1">
            <button
              type="button"
              onClick={() => setKindFilter("all")}
              className={`px-2 py-0.5 rounded-md text-xs cursor-pointer ${
                kindFilter === "all"
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              全部 ({totalAll})
            </button>
            {kindCounts.map(([k, count]) => (
              <button
                key={k}
                type="button"
                onClick={() => setKindFilter(k)}
                className={`px-2 py-0.5 rounded-md text-xs cursor-pointer ${
                  kindFilter === k
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {KIND_LABELS[k] || k} ({count})
              </button>
            ))}
          </div>
          <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] cursor-pointer">
            <input type="checkbox" checked={mineOnly} onChange={(e) => setMineOnly(e.target.checked)} />
            仅我的
          </label>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loading && items.length === 0 ? (
          <Spinner label="按页加载实战操作流…" />
        ) : items.length === 0 ? (
          <EmptyState
            icon={<Sparkles className="w-8 h-8" />}
            title="暂无实战操作流"
            description="完成真实带工具链/Skill 的开发或 Demo 会话后会自动提炼，也可点击右上角「提炼」立即扫描"
          />
        ) : (
          <>
            {items.map((item) => {
              const active = selected?.id === item.id;
              const pbKind = item.playbook_kind || "workflow";
              const toolsCount = (item.tools_used || []).length;
              const skillsCount = (item.skills_used || []).length;
              const itemNegVotes = (item.feedback?.outdated || 0) + (item.feedback?.inaccurate || 0);
              const itemHelpfulVotes = item.feedback?.helpful || 0;
              const itemDownvoted = itemNegVotes >= 2 && itemNegVotes > itemHelpfulVotes;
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
                    <Badge tone={item.inferred ? "warning" : "success"}>
                      {item.inferred ? "待审" : "已确认"}
                    </Badge>
                  </div>
                  <div className="text-xs text-[var(--text-muted)] mt-1 flex items-center justify-between gap-2">
                    <span className="truncate">
                      {item.owner_name || item.owner_user_id}
                      {item.owner_role ? `(${item.owner_role})` : ""} · {KIND_LABELS[pbKind] || pbKind}
                    </span>
                    <span className="font-mono shrink-0">{item.date.slice(5)}</span>
                  </div>
                  {(toolsCount > 0 || skillsCount > 0 || itemDownvoted || (item.stale_anchors?.length || 0) > 0 || (item.error_signatures?.length || 0) > 0) && (
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                      {skillsCount > 0 && <span>Skill ×{skillsCount}</span>}
                      {toolsCount > 0 && <span>工具 ×{toolsCount}</span>}
                      {(item.error_signatures?.length || 0) > 0 && (
                        <span className="text-rose-400">报错指纹 ×{item.error_signatures?.length}</span>
                      )}
                      {(item.stale_anchors?.length || 0) > 0 && (
                        <span className="text-[var(--danger)] font-medium">· 锚点失效</span>
                      )}
                      {itemDownvoted && (
                        <span className="text-[var(--warning)] font-medium">· 多人标过时</span>
                      )}
                    </div>
                  )}
                </button>
              );
            })}
            {hasMore && (
              <div className="p-3 flex justify-center bg-[var(--surface-subtle)]/30">
                <Button
                  size="xs"
                  variant="secondary"
                  loading={loadingMore}
                  onClick={() => void loadPage(items.length, true, true)}
                >
                  <ChevronDown className="w-3.5 h-3.5" /> 加载更多（已显示 {items.length} / {total}）
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    </>
  );

  const visInfo = VISIBILITY_LABELS[selected?.visibility || "project"] || VISIBILITY_LABELS.project;
  const VisIcon = visInfo.icon;
  const selectedNegVotes = (selected?.feedback?.outdated || 0) + (selected?.feedback?.inaccurate || 0);
  const selectedHelpfulVotes = selected?.feedback?.helpful || 0;
  const selectedDownvoted = selectedNegVotes >= 2 && selectedNegVotes > selectedHelpfulVotes;

  const rightPane = !selected ? (
    <EmptyState icon={<Sparkles className="w-8 h-8" />} title="选择一条实战流程查看或审阅" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        {/* Header */}
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] pb-5">
          <div className="min-w-0 space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={selected.inferred ? "warning" : "success"}>
                {selected.inferred ? "AI 提炼待审（已可被同项目 AI 参考）" : "作者已确认"}
              </Badge>
              <Badge tone="accent">{KIND_LABELS[selected.playbook_kind || "workflow"] || "实战操作流"}</Badge>
              <Badge tone="neutral">
                <VisIcon className="w-3 h-3" /> {visInfo.label}
              </Badge>
              {selectedDownvoted && (
                <Badge tone="danger">
                  <AlertTriangle className="w-3 h-3" /> 多人标为过时/废话 ({selectedNegVotes})
                </Badge>
              )}
              {(selected.stale_anchors?.length || 0) > 0 && (
                <Badge tone="danger">
                  <AlertTriangle className="w-3 h-3" /> 失效锚点 ({selected.stale_anchors?.length})
                </Badge>
              )}
            </div>
            <h2 className="text-[22px] font-semibold text-[var(--text)] selectable leading-snug">{selected.title}</h2>
            <div className="text-xs font-mono text-[var(--text-muted)] flex flex-wrap items-center gap-3">
              <span>
                作者：{selected.owner_name || selected.owner_user_id}
                {selected.owner_role ? ` (${selected.owner_role})` : ""} · {selected.date}
              </span>
              {selected.rel_path && <span className="opacity-80">MD: {selected.rel_path}</span>}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="primary"
              loading={launchingWorkflow}
              onClick={() => void handleRunWithAgent()}
            >
              <Play className="w-3.5 h-3.5" /> 用 Agent 执行
            </Button>
            <Button size="sm" variant="secondary" onClick={() => void handleCopyForAi()}>
              <Copy className="w-3.5 h-3.5" /> 复制给 AI
            </Button>
            <Button size="sm" variant="secondary" onClick={() => void loadExportPreview(exportFormat)}>
              <Download className="w-3.5 h-3.5" /> 晋升为 Skill
            </Button>
            {selected.is_owner && !editing && (
              <>
                {selected.inferred && (
                  <Button size="sm" variant="primary" loading={acting} onClick={() => void runAction("confirm")}>
                    <CheckCircle2 className="w-4 h-4" /> 确认
                  </Button>
                )}
                <Button size="sm" variant="secondary" onClick={() => void startEdit()}>
                  <Edit3 className="w-3.5 h-3.5" /> 编辑 MD
                </Button>
                <Button size="sm" variant="danger" onClick={() => setDeleteOpen(true)}>
                  <Trash2 className="w-3.5 h-3.5" /> 删除
                </Button>
              </>
            )}
          </div>
        </div>

        {/* S4 Promote-to-Repo-Skill Export Panel */}
        {exportOpen && (
          <Card className="p-5 space-y-3 border-[var(--accent)]/50 bg-[var(--accent-soft)]/15">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text)]">
                <Download className="w-4 h-4 text-[var(--accent)]" /> 晋升为仓库标准 Skill / Rule
              </div>
              <Button size="xs" variant="ghost" onClick={() => setExportOpen(false)}>
                <X className="w-4 h-4" /> 关闭
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <button
                type="button"
                onClick={() => void loadExportPreview("skill_md")}
                className={`px-2.5 py-1 rounded-md cursor-pointer ${
                  exportFormat === "skill_md"
                    ? "bg-[var(--accent)] text-white font-medium"
                    : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-secondary)]"
                }`}
              >
                .agents/skills/*/SKILL.md
              </button>
              <button
                type="button"
                onClick={() => void loadExportPreview("cursor_mdc")}
                className={`px-2.5 py-1 rounded-md cursor-pointer ${
                  exportFormat === "cursor_mdc"
                    ? "bg-[var(--accent)] text-white font-medium"
                    : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-secondary)]"
                }`}
              >
                .cursor/rules/*.mdc
              </button>
              {enabledWorkspaces.length > 0 && (
                <select
                  value={exportWorkspace}
                  onChange={(e) => setExportWorkspace(e.target.value)}
                  className="px-2 py-1 rounded-md bg-[var(--surface)] border border-[var(--border)] text-xs text-[var(--text)]"
                >
                  {enabledWorkspaces.map((w) => (
                    <option key={w.workspace_id} value={w.root_path}>
                      {w.display_name || w.workspace_id} ({w.root_path})
                    </option>
                  ))}
                </select>
              )}
            </div>
            {exportPreview && (
              <>
                <div className="text-xs font-mono text-[var(--text-muted)]">
                  目标相对路径：{exportPreview.suggested_rel_path}
                </div>
                <pre className="max-h-56 overflow-auto rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3 text-xs font-mono text-[var(--text-secondary)] whitespace-pre-wrap selectable">
                  {exportPreview.content}
                </pre>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    size="xs"
                    variant="secondary"
                    onClick={async () => {
                      await navigator.clipboard.writeText(exportPreview.content);
                      notify("已复制 Skill/Rule 模板内容", "success");
                    }}
                  >
                    <Copy className="w-3.5 h-3.5" /> 复制 Markdown
                  </Button>
                  {enabledWorkspaces.length > 0 && (
                    <>
                      <Button
                        size="xs"
                        variant="primary"
                        loading={exporting}
                        onClick={() => void handleWriteExportedSkill(false)}
                      >
                        <Save className="w-3.5 h-3.5" /> 写入本地工作区
                      </Button>
                      <Button
                        size="xs"
                        variant="ghost"
                        loading={exporting}
                        onClick={() => void handleWriteExportedSkill(true)}
                      >
                        覆盖写入
                      </Button>
                    </>
                  )}
                </div>
              </>
            )}
          </Card>
        )}

        {/* Inline Markdown Editor for Owner */}
        {editing ? (
          <Card className="p-6 space-y-4 border-[var(--accent)]/50">
            <div className="flex items-center justify-between">
              <span className="text-sm font-semibold">直接编辑 Markdown 真相文件</span>
              <Button size="xs" variant="ghost" onClick={() => setEditing(false)}>
                <X className="w-4 h-4" /> 取消
              </Button>
            </div>
            <div className="space-y-3">
              <div>
                <label className="text-xs text-[var(--text-muted)] block mb-1">标题</label>
                <Input value={editTitle} onChange={(e) => setEditTitle(e.target.value)} />
              </div>
              <div>
                <label className="text-xs text-[var(--text-muted)] block mb-1">一句话摘要（供 AI 快速评估是否适用）</label>
                <Input value={editSummary} onChange={(e) => setEditSummary(e.target.value)} />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="text-xs text-[var(--text-muted)] block mb-1">类型</label>
                  <select
                    value={editKind}
                    onChange={(e) => setEditKind(e.target.value)}
                    className="w-full h-9 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 text-sm text-[var(--text)]"
                  >
                    <option value="workflow">实战操作流 (workflow)</option>
                    <option value="guardrail">避坑硬约束 (guardrail)</option>
                    <option value="lens">评审标尺 (lens)</option>
                  </select>
                </div>
                <div>
                  <label className="text-xs text-[var(--text-muted)] block mb-1">可见范围</label>
                  <select
                    value={editVisibility}
                    onChange={(e) => setEditVisibility(e.target.value)}
                    className="w-full h-9 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 text-sm text-[var(--text)]"
                  >
                    <option value="project">同项目共享 (project)</option>
                    <option value="team">全团队通用 (team)</option>
                    <option value="private">仅自己可见 (private)</option>
                  </select>
                </div>
              </div>
              <div>
                <label className="text-xs text-[var(--text-muted)] block mb-1">正文（Markdown）</label>
                <Textarea
                  value={editBody}
                  onChange={(e) => setEditBody(e.target.value)}
                  rows={14}
                  className="font-mono text-[13px]"
                />
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>
                取消
              </Button>
              <Button
                size="sm"
                variant="primary"
                loading={acting}
                onClick={() =>
                  void runAction("edit", {
                    title: editTitle,
                    summary: editSummary,
                    kind: editKind,
                    visibility: editVisibility,
                    body: editBody,
                  })
                }
              >
                <Save className="w-3.5 h-3.5" /> 保存并写回 .md
              </Button>
            </div>
          </Card>
        ) : (
          <>
            {/* Concrete Grounding Anchors + S3 Error Signatures + S4 Stale Anchors */}
            {((selected.skills_used?.length || 0) > 0 ||
              (selected.tools_used?.length || 0) > 0 ||
              (selected.touched_patterns?.length || 0) > 0 ||
              (selected.error_signatures?.length || 0) > 0 ||
              (selected.stale_anchors?.length || 0) > 0) && (
              <Card className="p-5 space-y-3 bg-[var(--surface-subtle)]/40">
                {selected.stale_anchors && selected.stale_anchors.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs p-2.5 rounded-lg bg-[var(--danger-soft)]/60 border border-[var(--danger)]/30">
                    <span className="inline-flex items-center gap-1 font-semibold text-[var(--danger)] mr-1">
                      <AlertTriangle className="w-3.5 h-3.5" /> 已确认失效锚点（origin/HEAD 中不存在）：
                    </span>
                    {selected.stale_anchors.map((a) => (
                      <span
                        key={a}
                        className="px-2 py-0.5 rounded-md font-mono bg-[var(--danger)]/15 text-[var(--danger)] border border-[var(--danger)]/30 selectable"
                      >
                        {a}
                      </span>
                    ))}
                  </div>
                )}
                {selected.error_signatures && selected.error_signatures.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="inline-flex items-center gap-1 font-semibold text-rose-400 mr-1">
                      <Bug className="w-3.5 h-3.5" /> 免疫报错指纹：
                    </span>
                    {selected.error_signatures.map((sig) => (
                      <span
                        key={sig}
                        className="px-2 py-0.5 rounded-md font-mono bg-rose-500/10 text-rose-300 border border-rose-500/25 selectable"
                      >
                        {sig}
                      </span>
                    ))}
                  </div>
                )}
                {selected.skills_used && selected.skills_used.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="inline-flex items-center gap-1 font-semibold text-sky-400 mr-1">
                      <BookOpen className="w-3.5 h-3.5" /> 优先加载 Skill/规则：
                    </span>
                    {selected.skills_used.map((s) => {
                      const isUserGlobal = s.startsWith("~/");
                      return (
                        <span
                          key={s}
                          title={isUserGlobal ? "用户全局 Skill（位于个人家目录，不要求存在于仓库）" : "项目仓库 Skill / 规则"}
                          className={`px-2 py-0.5 rounded-md font-mono border selectable ${
                            isUserGlobal
                              ? "bg-violet-500/10 text-violet-300 border-violet-500/25"
                              : "bg-sky-500/10 text-sky-300 border-sky-500/20"
                          }`}
                        >
                          {s}
                        </span>
                      );
                    })}
                  </div>
                )}
                {selected.tools_used && selected.tools_used.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="inline-flex items-center gap-1 font-semibold text-amber-400 mr-1">
                      <Wrench className="w-3.5 h-3.5" /> 涉及工具链：
                    </span>
                    {selected.tools_used.map((t) => (
                      <span
                        key={t}
                        className="px-2 py-0.5 rounded-md font-mono bg-amber-500/10 text-amber-300 border border-amber-500/20 selectable"
                      >
                        {t}
                      </span>
                    ))}
                  </div>
                )}
                {selected.touched_patterns && selected.touched_patterns.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="inline-flex items-center gap-1 font-semibold text-emerald-400 mr-1">
                      <FolderGit2 className="w-3.5 h-3.5" /> 涉及目录模式：
                    </span>
                    {selected.touched_patterns.map((p) => (
                      <span
                        key={p}
                        className="px-2 py-0.5 rounded-md font-mono bg-emerald-500/10 text-emerald-300 border border-emerald-500/20 selectable"
                      >
                        {p}
                      </span>
                    ))}
                  </div>
                )}
              </Card>
            )}

            {/* Full Markdown Body (lazily loaded on selection) */}
            <Card className="p-6 space-y-3">
              {selected.text && selectedBody && selected.text !== selectedBody && (
                <div className="text-sm text-[var(--text-secondary)] border-b border-[var(--border)] pb-3">
                  {selected.text}
                </div>
              )}
              {loadingBody ? (
                <Spinner label="正在加载实战流程正文…" />
              ) : (
                <MarkdownReader
                  content={selectedBody || selected.text || "（暂无正文）"}
                  showToc={false}
                  showModeToggle={false}
                  compact
                />
              )}
            </Card>

            {/* Feedback & Quick Visibility Bar */}
            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <div className="flex items-center gap-2">
                <Button
                  size="xs"
                  variant={selected.feedback?.viewer_vote === "helpful" ? "primary" : "secondary"}
                  loading={acting}
                  onClick={() => void handleVote("helpful")}
                >
                  <ThumbsUp className="w-3.5 h-3.5" /> 有用 ({selected.feedback?.helpful || 0})
                </Button>
                <Button
                  size="xs"
                  variant={selected.feedback?.viewer_vote === "outdated" ? "danger" : "ghost"}
                  loading={acting}
                  onClick={() => void handleVote("outdated")}
                >
                  <ThumbsDown className="w-3.5 h-3.5" /> 废话/过时 (
                  {(selected.feedback?.outdated || 0) + (selected.feedback?.inaccurate || 0)})
                </Button>
              </div>
              {selected.is_owner && (
                <div className="flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
                  <span>可见范围：</span>
                  {(["project", "team", "private"] as const).map((v) => (
                    <button
                      key={v}
                      type="button"
                      disabled={acting}
                      onClick={() => void runAction("set_visibility", { visibility: v })}
                      className={`px-2 py-0.5 rounded-md cursor-pointer ${
                        (selected.visibility || "project") === v
                          ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                          : "hover:bg-[var(--surface-hover)]"
                      }`}
                    >
                      {VISIBILITY_LABELS[v].label}
                    </button>
                  ))}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      <ConfirmDangerDialog
        open={deleteOpen}
        title="物理删除该实战流程 .md 文件？"
        description={`确认删除「${selected.title}」？删除后中央服磁盘上的 Markdown 文件和索引记录都会立刻彻底清除。`}
        confirmLabel="确认删除"
        busy={acting}
        onConfirm={() => void runAction("delete")}
        onCancel={() => setDeleteOpen(false)}
      />
    </div>
  );

  return <SplitWorkspace storageKey="methods" defaultRatio={0.34} left={leftPane} right={rightPane} />;
}

export const methodsModule: WorkbenchModule = {
  id: "methods",
  section: "knowledge",
  title: "实战流程",
  description: "AI-to-AI 团队实战操作流与避坑硬约束（MD 即真相，支持在线编辑与物理删除）",
  icon: Sparkles,
  order: 42,
  layout: "split",
  component: MethodsView,
};
