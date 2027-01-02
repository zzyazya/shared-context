import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  ArrowDownLeft,
  ArrowLeft,
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  ChevronDown,
  CornerDownRight,
  ExternalLink,
  FileArchive,
  FileDiff,
  FolderOpen,
  Image as ImageIcon,
  Inbox,
  Link2,
  MessageSquareReply,
  PackageOpen,
  Play,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  Users,
} from "lucide-react";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  Input,
  Select,
  Spinner,
  Textarea,
} from "@/components/ui/primitives";
import { DiffViewer } from "@/components/workbench/DiffViewer";
import { ExcelDiffTable } from "@/components/workbench/ExcelDiffTable";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api, fetchMediaDataUrl, openLocalPath } from "@/core/api";
import { tabCache, useDebouncedValue } from "@/core/cache";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import type {
  BundlePreviewData,
  BundleProbeData,
  HandoffDetail,
  InboxItem,
  InboxRecipientInfo,
  ThreadHandoffNode,
} from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { formatBytes, shortTime } from "@/lib/utils";

const PAGE_SIZE = 30;
const HANDOFF_ID_RE = /\bwork-handoff_[a-zA-Z0-9_-]{6,}\b/g;

type DirectionFilter = "all" | "received" | "sent";
type StatusFilter = "all" | "pending" | "acknowledged" | "resolved";

interface InboxCacheSnapshot {
  items: InboxItem[];
  total: number;
  hasMore: boolean;
  counts: { all: number; pending: number; acknowledged: number; resolved: number; replied: number; archived: number };
  directionCounts: { all: number; received: number; sent: number };
  receivedPendingCount: number;
}

const STATUS_META: Record<string, { label: string; tone: "warning" | "accent" | "success" | "neutral" }> = {
  pending: { label: "待处理", tone: "warning" },
  acknowledged: { label: "已确认", tone: "accent" },
  resolved: { label: "已解决", tone: "success" },
};

const MODE_LABELS: Record<string, string> = {
  handoff: "任务交接",
  collaborate: "双向协作",
  quick_query: "轻量问答",
  notify: "通知留言",
};

function formatRecipientsShort(recipients?: InboxRecipientInfo[]): string {
  const list = recipients || [];
  if (list.length === 0) return "未指定";
  const names = list.map((r) => r.display_name || r.user_id).filter(Boolean);
  if (names.length <= 2) return names.join("、");
  return `${names.slice(0, 2).join("、")} 等 ${names.length} 人`;
}

function extractMentionedHandoffIds(text: string | undefined, excludeId: string): string[] {
  if (!text) return [];
  const matches = text.match(HANDOFF_ID_RE) || [];
  const unique: string[] = [];
  for (const id of matches) {
    if (id !== excludeId && !unique.includes(id)) {
      unique.push(id);
    }
  }
  return unique;
}

function InboxView({ tab }: ModuleViewProps) {
  const {
    bootstrap,
    inboxVersion,
    notifications,
    setInboxCounts,
    refreshInboxSummary,
    refreshNotifications,
    notify,
  } = useWorkbench();
  const initialDirection: DirectionFilter =
    tab.params?.direction === "received" || tab.params?.direction === "sent"
      ? tab.params.direction
      : "all";
  const [direction, setDirection] = useState<DirectionFilter>(initialDirection);
  const [filter, setFilter] = useState<StatusFilter>("all");
  const [hasRepliesOnly, setHasRepliesOnly] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 280);
  const [selectedId, setSelectedId] = useState<string>(tab.params?.selected || "");
  const [jumpHistory, setJumpHistory] = useState<string[]>([]);

  const [items, setItems] = useState<InboxItem[]>([]);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [counts, setCounts] = useState({ all: 0, pending: 0, acknowledged: 0, resolved: 0, replied: 0, archived: 0 });
  const [directionCounts, setDirectionCounts] = useState({ all: 0, received: 0, sent: 0 });
  const [receivedPendingCount, setReceivedPendingCount] = useState(0);
  const [loadingInbox, setLoadingInbox] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [archivingId, setArchivingId] = useState("");
  const [archivingResolved, setArchivingResolved] = useState(false);
  const reqSeqRef = useRef(0);

  const [detail, setDetail] = useState<HandoffDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const [bundle, setBundle] = useState<BundlePreviewData | null>(null);
  const [loadingBundle, setLoadingBundle] = useState(false);
  const [bundleProbe, setBundleProbe] = useState<BundleProbeData | null>(null);
  const [probingBundle, setProbingBundle] = useState(false);
  const [bundleTab, setBundleTab] = useState<"patches" | "excel" | "summary" | "blobs">("patches");
  const [detailTab, setDetailTab] = useState<"overview" | "bundle" | "attachments">("overview");

  const [imageUrls, setImageUrls] = useState<Record<string, string>>({});
  const [replyText, setReplyText] = useState("");
  const [resolveOnReply, setResolveOnReply] = useState(false);
  const [sendingReply, setSendingReply] = useState(false);
  const [updatingStatus, setUpdatingStatus] = useState("");

  // Reply focus / highlight refs for chain jumping
  const pendingFocusReplyRef = useRef<string>(tab.params?.focusReply || "");
  const [highlightedReplyId, setHighlightedReplyId] = useState<string>("");
  const [focusTrigger, setFocusTrigger] = useState(0);
  const replyRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const highlightTimerRef = useRef<number | null>(null);

  // CLI Launch controls
  const [launchAgent, setLaunchAgent] = useState("codex");
  const [fullAccess, setFullAccess] = useState(
    (bootstrap?.policies.collaboration_cli_permission_mode || "full_access") === "full_access",
  );
  const [autoReply, setAutoReply] = useState(false);
  const [launching, setLaunching] = useState(false);

  const triggerHighlightReply = useCallback((replyId: string) => {
    if (!replyId) return;
    setHighlightedReplyId(replyId);
    if (highlightTimerRef.current) {
      window.clearTimeout(highlightTimerRef.current);
    }
    highlightTimerRef.current = window.setTimeout(() => {
      setHighlightedReplyId((cur) => (cur === replyId ? "" : cur));
    }, 3200);
  }, []);

  useEffect(() => {
    return () => {
      if (highlightTimerRef.current) window.clearTimeout(highlightTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (tab.params?.direction === "all" || tab.params?.direction === "received" || tab.params?.direction === "sent") {
      setDirection(tab.params.direction);
    }
  }, [tab.params?.direction]);

  useEffect(() => {
    if (tab.params?.focusReply) {
      pendingFocusReplyRef.current = tab.params.focusReply;
      setDetailTab("overview");
      setFocusTrigger((n) => n + 1);
    }
    if (tab.params?.selected) {
      setSelectedId(tab.params.selected);
      setDirection("all");
      setFilter("all");
      setHasRepliesOnly(false);
      setShowArchived(false);
    }
  }, [tab.params?.selected, tab.params?.focusReply]);

  const jumpToHandoff = useCallback(
    (targetHandoffId: string, focusReplyId?: string, pushHistory = true) => {
      if (!targetHandoffId) return;
      if (focusReplyId) {
        pendingFocusReplyRef.current = focusReplyId;
      }
      setDetailTab("overview");
      if (targetHandoffId === selectedId) {
        if (focusReplyId) {
          setFocusTrigger((n) => n + 1);
        }
        return;
      }
      if (pushHistory && selectedId) {
        setJumpHistory((prev) => {
          if (prev[prev.length - 1] === selectedId) return prev;
          return [...prev.slice(-9), selectedId];
        });
      }
      setSelectedId(targetHandoffId);
    },
    [selectedId],
  );

  const goBackHistory = useCallback(() => {
    setJumpHistory((prev) => {
      if (prev.length === 0) return prev;
      const previousId = prev[prev.length - 1];
      setSelectedId(previousId);
      return prev.slice(0, -1);
    });
  }, []);

  const cacheKey = useMemo(
    () =>
      `inbox:${direction}:${showArchived ? "archived" : filter}:r${hasRepliesOnly ? 1 : 0}:${debouncedSearch.trim()}:v${inboxVersion}`,
    [direction, showArchived, filter, hasRepliesOnly, debouncedSearch, inboxVersion],
  );

  const loadInboxPage = useCallback(
    async (offset: number, append: boolean, bypassCache = false) => {
      if (!append && !bypassCache) {
        const cached = tabCache.get<InboxCacheSnapshot>(cacheKey);
        if (cached) {
          setItems(cached.items);
          setTotal(cached.total);
          setHasMore(cached.hasMore);
          setCounts(cached.counts);
          setDirectionCounts(cached.directionCounts);
          setReceivedPendingCount(cached.receivedPendingCount);
          return;
        }
      }
      const seq = ++reqSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoadingInbox(true);
      try {
        const res = await api.teamInbox({
          direction,
          status: showArchived ? "all" : filter,
          hasReplies: showArchived ? false : hasRepliesOnly,
          archived: showArchived ? "archived" : "active",
          q: debouncedSearch.trim(),
          offset,
          limit: PAGE_SIZE,
        });
        if (seq !== reqSeqRef.current) return;
        if (res.status === "ok") {
          const nextItems = append ? [...items, ...(res.items || [])] : res.items || [];
          const deduped: InboxItem[] = [];
          const seen = new Set<string>();
          for (const it of nextItems) {
            if (!seen.has(it.handoff_id)) {
              seen.add(it.handoff_id);
              deduped.push(it);
            }
          }
          const nextTotal = res.total || deduped.length;
          const nextHasMore = Boolean(res.has_more);
          const nextCounts = {
            all: res.total_all ?? nextTotal,
            pending: res.pending_count ?? 0,
            acknowledged: res.acknowledged_count ?? 0,
            resolved: res.resolved_count ?? 0,
            replied: res.replied_count ?? 0,
            archived: res.archived_count ?? 0,
          };
          const nextDirCounts = {
            all: res.direction_counts?.all ?? nextCounts.all,
            received: res.direction_counts?.received ?? (direction === "received" ? nextCounts.all : 0),
            sent: res.direction_counts?.sent ?? (direction === "sent" ? nextCounts.all : 0),
          };
          const nextReceivedPending = res.received_pending_count ?? (direction === "received" ? nextCounts.pending : 0);

          setItems(deduped);
          setTotal(nextTotal);
          setHasMore(nextHasMore);
          setCounts(nextCounts);
          setDirectionCounts(nextDirCounts);
          setReceivedPendingCount(nextReceivedPending);
          setInboxCounts(
            nextReceivedPending,
            nextDirCounts.all,
            !showArchived && direction === "all" && filter === "all" && !hasRepliesOnly && !debouncedSearch.trim()
              ? deduped.slice(0, 6)
              : undefined,
          );
          tabCache.set(cacheKey, {
            items: deduped,
            total: nextTotal,
            hasMore: nextHasMore,
            counts: nextCounts,
            directionCounts: nextDirCounts,
            receivedPendingCount: nextReceivedPending,
          } satisfies InboxCacheSnapshot);
        }
      } finally {
        if (seq === reqSeqRef.current) {
          setLoadingInbox(false);
          setLoadingMore(false);
        }
      }
    },
    [cacheKey, direction, debouncedSearch, filter, hasRepliesOnly, showArchived, items, setInboxCounts],
  );

  useEffect(() => {
    void loadInboxPage(0, false, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cacheKey]);

  const refreshInbox = useCallback(async () => {
    tabCache.deletePrefix("inbox:");
    await Promise.all([loadInboxPage(0, false, true), refreshInboxSummary()]);
  }, [loadInboxPage, refreshInboxSummary]);

  const filtered = items;

  useEffect(() => {
    if (!selectedId && filtered.length > 0) {
      setSelectedId(filtered[0].handoff_id);
    }
  }, [filtered, selectedId]);

  const loadDetail = useCallback(async (handoffId: string) => {
    if (!handoffId) {
      setDetail(null);
      setBundle(null);
      return;
    }
    setLoadingDetail(true);
    setBundle(null);
    setBundleProbe(null);
    setImageUrls({});
    setResolveOnReply(false);
    setDetailTab("overview");
    try {
      const res = await api.teamHandoffDetail(handoffId);
      if (res.status === "ok") {
        setDetail(res);
        setAutoReply(
          res.collaboration_mode === "quick_query" || res.collaboration_mode === "collaborate",
        );
        if (res.change_bundle || res.materials.some((m) => m.kind === "bundle")) {
          setLoadingBundle(true);
          try {
            const preview = await api.teamBundlePreview(handoffId);
            if (preview.status === "ok") {
              setBundle(preview);
              if (preview.patches.length > 0) setBundleTab("patches");
              else if (preview.excel_diffs.length > 0) setBundleTab("excel");
              else setBundleTab("summary");
              setProbingBundle(true);
              void api
                .teamBundleProbe(handoffId)
                .then((probeRes) => {
                  if (probeRes && probeRes.status === "ok") {
                    setBundleProbe(probeRes);
                  }
                })
                .catch(() => {})
                .finally(() => setProbingBundle(false));
            }
          } finally {
            setLoadingBundle(false);
          }
        }
        for (const m of res.materials) {
          if (m.kind === "image" && m.media_id) {
            void fetchMediaDataUrl(handoffId, m.media_id)
              .then((img) => {
                if (img.status === "ok" && img.data_url) {
                  setImageUrls((prev) => ({ ...prev, [m.media_id!]: img.data_url }));
                }
              })
              .catch(() => {});
          }
        }
      } else {
        setDetail(null);
      }
    } catch {
      setDetail(null);
    } finally {
      setLoadingDetail(false);
    }
  }, []);

  useEffect(() => {
    void loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  // Execute deferred scroll & highlight when target reply renders in the detail pane
  useEffect(() => {
    const targetReplyId = pendingFocusReplyRef.current;
    if (!targetReplyId || !detail || detailTab !== "overview") return;
    const node = replyRefs.current[targetReplyId];
    if (!node) return;
    pendingFocusReplyRef.current = "";
    window.requestAnimationFrame(() => {
      node.scrollIntoView({ behavior: "smooth", block: "center" });
      triggerHighlightReply(targetReplyId);
    });
  }, [detail, detailTab, focusTrigger, triggerHighlightReply]);

  // Clear matching local pending reply notifications once the user opens that handoff
  useEffect(() => {
    if (!selectedId || notifications.length === 0) return;
    const matchingReplies = notifications.filter((item) => {
      const n = item.notification || {};
      return (
        String(n.event_type || "") === "work_intent_reply" &&
        String(n.handoff_id || "") === selectedId
      );
    });
    if (matchingReplies.length === 0) return;
    void Promise.all(
      matchingReplies.map((item) =>
        api.notificationAction({
          action: "acknowledge",
          event_key: item.event_key,
          event_type: "work_intent_reply",
          handoff_id: selectedId,
        }),
      ),
    ).then(() => refreshNotifications());
  }, [selectedId, notifications, refreshNotifications]);

  const dismissHandoffNotifications = useCallback(
    async (handoffId: string) => {
      const keys = notifications
        .filter((item) => String(item.notification?.handoff_id || "") === handoffId)
        .map((item) => item.event_key)
        .filter(Boolean);
      if (keys.length === 0) return;
      try {
        await api.notificationAction({ action: "dismiss", event_keys: keys, handoff_id: handoffId });
        await refreshNotifications();
      } catch {
        // ignore
      }
    },
    [notifications, refreshNotifications],
  );

  const handleStatus = async (nextStatus: "acknowledged" | "resolved") => {
    if (!selectedId) return;
    setUpdatingStatus(nextStatus);
    try {
      const res = await api.teamInboxStatus({ handoff_id: selectedId, status: nextStatus });
      if (res.status === "ok") {
        notify(nextStatus === "resolved" ? "已标记为已解决" : "已确认接收", "success");
        await Promise.all([refreshInbox(), loadDetail(selectedId), dismissHandoffNotifications(selectedId)]);
      } else {
        notify(String(res.error || "更新状态失败"), "danger");
      }
    } finally {
      setUpdatingStatus("");
    }
  };

  const handleArchive = async (handoffId: string, nextArchived: boolean) => {
    if (!handoffId) return;
    setArchivingId(handoffId);
    try {
      const res = await api.teamInboxArchive({ handoff_id: handoffId, archived: nextArchived });
      if (res.status === "ok") {
        // Advance selection smoothly if the archived/unarchived item disappears from current view
        if (handoffId === selectedId && ((nextArchived && !showArchived) || (!nextArchived && showArchived))) {
          const idx = items.findIndex((it) => it.handoff_id === handoffId);
          const remaining = items.filter((it) => it.handoff_id !== handoffId);
          const nextItem = remaining[idx] || remaining[idx - 1] || null;
          setSelectedId(nextItem ? nextItem.handoff_id : "");
        }
        notify(
          nextArchived ? "已归档该协作记录（仅影响本人视图）" : "已取消归档，恢复到主列表",
          "success",
          nextArchived
            ? { label: "撤销", onClick: () => void handleArchive(handoffId, false) }
            : undefined,
        );
        await Promise.all([
          refreshInbox(),
          handoffId === selectedId && ((nextArchived && showArchived) || (!nextArchived && !showArchived))
            ? loadDetail(handoffId)
            : Promise.resolve(),
          nextArchived ? dismissHandoffNotifications(handoffId) : Promise.resolve(),
        ]);
      } else {
        notify(String(res.error || "归档操作失败"), "danger");
      }
    } finally {
      setArchivingId("");
    }
  };

  const handleArchiveResolved = async () => {
    if (archivingResolved || counts.resolved <= 0) return;
    setArchivingResolved(true);
    try {
      const res = await api.teamInboxArchive({ archive_resolved: true, direction });
      if (res.status === "ok") {
        const n = res.updated_count ?? 0;
        const archivedSet = new Set(res.handoff_ids || []);
        if (selectedId && archivedSet.has(selectedId)) {
          const remaining = items.filter((it) => !archivedSet.has(it.handoff_id));
          setSelectedId(remaining[0]?.handoff_id || "");
        }
        notify(
          n > 0 ? `已批量归档 ${n} 条已解决协作记录` : "当前没有可归档的已解决记录",
          n > 0 ? "success" : "info",
          n > 0
            ? {
                label: "查看已归档",
                onClick: () => {
                  setFilter("all");
                  setHasRepliesOnly(false);
                  setShowArchived(true);
                },
              }
            : undefined,
        );
        await Promise.all([refreshInbox(), refreshNotifications()]);
      } else {
        notify(String(res.error || "批量归档失败"), "danger");
      }
    } finally {
      setArchivingResolved(false);
    }
  };

  const handleSendReply = async () => {
    if (!selectedId || !replyText.trim()) return;
    setSendingReply(true);
    try {
      const res = (await api.teamInboxReply({
        handoff_id: selectedId,
        summary: replyText.trim(),
        details: replyText.trim(),
        status_hint: resolveOnReply ? "resolved" : "replied",
      })) as { status?: string; reply_id?: string; error?: string; reason?: string };
      if (res.status === "ok") {
        setReplyText("");
        setResolveOnReply(false);
        if (res.reply_id) {
          pendingFocusReplyRef.current = res.reply_id;
        }
        notify(
          detail?.is_sender && !detail?.is_recipient ? "补充消息已发送给接收人" : "回复已发送给对方",
          "success",
        );
        await Promise.all([refreshInbox(), loadDetail(selectedId), dismissHandoffNotifications(selectedId)]);
      } else {
        notify(String(res.error || res.reason || "发送回复失败"), "danger");
      }
    } finally {
      setSendingReply(false);
    }
  };

  const handleLaunchCli = async () => {
    if (!selectedId) return;
    setLaunching(true);
    try {
      const res = await api.teamInboxLaunchCli({
        handoff_id: selectedId,
        agent: launchAgent,
        auto_reply: autoReply,
        permission_mode: fullAccess ? "full_access" : "default",
      });
      if (res.status === "ok") {
        notify(`已启动 ${launchAgent} CLI 接手处理`, "success");
        await refreshInbox();
      } else if (res.status === "fallback_clipboard") {
        notify("已将完整任务提示词复制到剪贴板，请直接粘贴到 Agent", "info");
      } else {
        notify(String(res.hint || res.error || res.reason || "启动失败"), "warning");
      }
    } catch (err) {
      notify(`启动失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setLaunching(false);
    }
  };

  const myUserId = bootstrap?.identity.user_id || "";

  const threadHandoffs = useMemo<ThreadHandoffNode[]>(
    () => detail?.thread_handoffs || [],
    [detail?.thread_handoffs],
  );

  const handoffById = useMemo(() => {
    const map = new Map<string, ThreadHandoffNode>();
    for (const node of threadHandoffs) {
      map.set(node.handoff_id, node);
    }
    return map;
  }, [threadHandoffs]);

  // Unified chronological chain entries (interleaving sibling handoffs + all replies when chain has >1 handoff)
  const chainTimeline = useMemo(() => {
    if (!detail) return [];
    type Entry =
      | { kind: "handoff"; ts: string; key: string; node: ThreadHandoffNode }
      | { kind: "reply"; ts: string; key: string; reply: HandoffDetail["thread_replies"][number] };

    const list: Entry[] = [];
    if (threadHandoffs.length > 1) {
      for (const h of threadHandoffs) {
        list.push({
          kind: "handoff",
          ts: h.created_at || "",
          key: `h:${h.handoff_id}`,
          node: h,
        });
      }
    }
    for (let i = 0; i < detail.thread_replies.length; i += 1) {
      const r = detail.thread_replies[i];
      list.push({
        kind: "reply",
        ts: r.created_at || "",
        key: `r:${r.reply_id || i}`,
        reply: r,
      });
    }
    list.sort((a, b) => {
      if (a.ts !== b.ts) return a.ts.localeCompare(b.ts);
      if (a.kind !== b.kind) return a.kind === "handoff" ? -1 : 1;
      return a.key.localeCompare(b.key);
    });
    return list;
  }, [detail, threadHandoffs]);

  const mentionedInSections = useMemo(() => {
    if (!detail) return [];
    const found: string[] = [];
    for (const sec of detail.sections) {
      for (const id of extractMentionedHandoffIds(sec.content, detail.handoff_id)) {
        if (!found.includes(id)) found.push(id);
      }
    }
    return found;
  }, [detail]);

  const leftPane = (
    <>
      <div className="p-3 border-b border-[var(--border)] space-y-2.5">
        {/* Direction segmented switcher: 全部 / 同步给我 / 我发出的 */}
        <div className="grid grid-cols-3 rounded-lg border border-[var(--border)] bg-[var(--sidebar)] p-0.5 gap-0.5">
          {(
            [
              { key: "all", label: "全部", count: directionCounts.all, icon: Inbox },
              { key: "received", label: "同步给我", count: directionCounts.received, icon: ArrowDownLeft },
              { key: "sent", label: "我发出的", count: directionCounts.sent, icon: ArrowUpRight },
            ] as const
          ).map((tabItem) => {
            const Icon = tabItem.icon;
            const active = direction === tabItem.key;
            return (
              <button
                key={tabItem.key}
                type="button"
                onClick={() => setDirection(tabItem.key)}
                className={`relative flex items-center justify-center gap-1 py-1.5 px-1.5 rounded-md text-xs cursor-pointer transition-colors ${
                  active
                    ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5 shrink-0" />
                <span className="truncate">{tabItem.label}</span>
                <span className="font-mono text-[11px] opacity-80">({tabItem.count})</span>
                {tabItem.key === "received" && receivedPendingCount > 0 && (
                  <span
                    className="w-1.5 h-1.5 rounded-full bg-[var(--accent)] shrink-0"
                    title={`${receivedPendingCount} 条待处理`}
                  />
                )}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索标题、发送人、接收人、回复…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={() => void refreshInbox()} title="刷新列表">
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>

        <div className="flex items-center gap-1 flex-wrap">
          {(["all", "pending", "acknowledged", "resolved"] as const).map((f) => {
            const labels = {
              all: `全部 (${counts.all})`,
              pending: `待处理 (${counts.pending})`,
              acknowledged: `已确认 (${counts.acknowledged})`,
              resolved: `已解决 (${counts.resolved})`,
            };
            const isActive = !showArchived && !hasRepliesOnly && filter === f;
            return (
              <button
                key={f}
                type="button"
                onClick={() => {
                  setShowArchived(false);
                  setHasRepliesOnly(false);
                  setFilter(f);
                }}
                className={`px-2 py-1 rounded-md text-xs cursor-pointer transition-colors ${
                  isActive
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {labels[f]}
              </button>
            );
          })}
          <button
            type="button"
            onClick={() => {
              if (!showArchived && hasRepliesOnly) {
                setHasRepliesOnly(false);
              } else {
                setShowArchived(false);
                setFilter("all");
                setHasRepliesOnly(true);
              }
            }}
            className={`px-2 py-1 rounded-md text-xs cursor-pointer transition-colors inline-flex items-center gap-1 ${
              !showArchived && hasRepliesOnly
                ? "bg-emerald-500/15 text-emerald-400 font-medium"
                : "text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
            title="只看有回传/回复的记录"
          >
            <MessageSquareReply className="w-3 h-3" />
            有回复 ({counts.replied})
          </button>
          <button
            type="button"
            onClick={() => {
              if (showArchived) {
                setShowArchived(false);
              } else {
                setFilter("all");
                setHasRepliesOnly(false);
                setShowArchived(true);
              }
            }}
            className={`px-2 py-1 rounded-md text-xs cursor-pointer transition-colors inline-flex items-center gap-1 ${
              showArchived
                ? "bg-amber-500/15 text-amber-400 font-medium"
                : "text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
            title="查看已归档的历史协作记录（随时可恢复）"
          >
            <Archive className="w-3 h-3" />
            已归档 ({counts.archived})
          </button>
          {!showArchived && counts.resolved > 0 && (
            <button
              type="button"
              disabled={archivingResolved}
              onClick={() => void handleArchiveResolved()}
              className="ml-auto px-2 py-1 rounded-md text-[11px] text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] transition-colors inline-flex items-center gap-1 cursor-pointer disabled:opacity-50"
              title="将当前方向下所有已解决的协作记录一键归档"
            >
              <Archive className="w-3 h-3" />
              {archivingResolved ? "归档中…" : "归档已解决"}
            </button>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loadingInbox && filtered.length === 0 ? (
          <Spinner label="按页加载同步记录…" />
        ) : filtered.length === 0 ? (
          <EmptyState
            icon={showArchived ? <Archive className="w-8 h-8" /> : <Inbox className="w-8 h-8" />}
            title={
              showArchived
                ? "暂无已归档的同步记录"
                : direction === "sent" && filter === "all" && !hasRepliesOnly && !search.trim()
                  ? "暂无我发出的同步记录"
                  : hasRepliesOnly
                    ? "暂无包含回复的同步记录"
                    : filter === "pending"
                      ? "当前没有待处理的同步记录"
                      : "暂无匹配的同步记录"
            }
            action={
              showArchived || filter !== "all" || hasRepliesOnly || search.trim() ? (
                <Button
                  size="xs"
                  variant="secondary"
                  onClick={() => {
                    setShowArchived(false);
                    setFilter("all");
                    setHasRepliesOnly(false);
                    setSearch("");
                  }}
                >
                  返回活跃列表
                </Button>
              ) : undefined
            }
          />
        ) : (
          <>
            {filtered.map((item) => {
              const active = item.handoff_id === selectedId;
              const isSentOnly = item.direction === "sent";
              const isBoth = item.direction === "both";
              const st = STATUS_META[item.recipient_status] || {
                label: item.recipient_status,
                tone: "neutral" as const,
              };
              const recSum = item.recipient_summary;
              const handledCount = recSum ? recSum.acknowledged + recSum.resolved : 0;
              const multiSentLabel =
                isSentOnly && recSum && recSum.total > 1
                  ? recSum.resolved === recSum.total
                    ? `全部已解决 (${recSum.total}/${recSum.total})`
                    : handledCount > 0
                      ? `已处理 ${handledCount}/${recSum.total}`
                      : `待处理 0/${recSum.total}`
                  : st.label;

              const replyTotal = item.thread_reply_count ?? item.reply_count ?? 0;
              const chainNodes = item.thread_handoff_count ?? 1;
              const activityTime = (item.last_activity_at || item.date || "")
                .slice(5, 16)
                .replace("T", " ");
              const showUnreadDot = Boolean(item.is_recipient !== false && !isSentOnly && item.recipient_status === "pending");

              return (
                <div
                  key={item.handoff_id}
                  role="button"
                  tabIndex={0}
                  onClick={() => jumpToHandoff(item.handoff_id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      jumpToHandoff(item.handoff_id);
                    }
                  }}
                  className={`group/row relative w-full text-left px-4 py-3.5 cursor-pointer transition-colors outline-none ${
                    active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
                  }`}
                >
                  {active && (
                    <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                  )}
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      {showUnreadDot && !item.archived && (
                        <span className="w-2 h-2 rounded-full bg-[var(--accent)] shrink-0" />
                      )}
                      <span
                        className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10.5px] font-medium shrink-0 ${
                          isSentOnly
                            ? "bg-sky-500/15 text-sky-400"
                            : isBoth
                              ? "bg-violet-500/15 text-violet-400"
                              : "bg-emerald-500/12 text-emerald-400"
                        }`}
                      >
                        {isSentOnly ? (
                          <>
                            <ArrowUpRight className="w-3 h-3" /> 我发出
                          </>
                        ) : isBoth ? (
                          "自发自收"
                        ) : (
                          <>
                            <ArrowDownLeft className="w-3 h-3" /> 收到
                          </>
                        )}
                      </span>
                      <span className="text-[14px] font-medium text-[var(--text)] truncate">
                        {item.title}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <button
                        type="button"
                        disabled={archivingId === item.handoff_id}
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleArchive(item.handoff_id, !item.archived);
                        }}
                        className="opacity-0 group-hover/row:opacity-100 focus:opacity-100 p-1 rounded hover:bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)] transition-opacity cursor-pointer disabled:opacity-40"
                        title={item.archived ? "取消归档（恢复到主列表）" : "归档此记录"}
                      >
                        {item.archived ? (
                          <ArchiveRestore className="w-3.5 h-3.5 text-amber-400" />
                        ) : (
                          <Archive className="w-3.5 h-3.5" />
                        )}
                      </button>
                      <span className="text-xs font-mono text-[var(--text-muted)]">
                        {activityTime}
                      </span>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5 mt-2">
                    <Badge tone={st.tone}>{multiSentLabel}</Badge>
                    {item.archived && <Badge tone="warning">已归档</Badge>}
                    <Badge tone="neutral">
                      {MODE_LABELS[item.collaboration_mode] || item.collaboration_mode}
                    </Badge>
                    {item.has_change_bundle && (
                      <Badge tone="accent">
                        <FileDiff className="w-3 h-3" /> 变更包
                      </Badge>
                    )}
                    {chainNodes > 1 && (
                      <Badge tone="accent">
                        <Link2 className="w-3 h-3" /> 链 ×{chainNodes}
                      </Badge>
                    )}
                    {replyTotal > 0 && (
                      <Badge tone="success">
                        <MessageSquareReply className="w-3 h-3" /> {replyTotal}
                      </Badge>
                    )}
                    <span className="text-xs text-[var(--text-muted)] ml-auto truncate max-w-[160px]">
                      {isSentOnly
                        ? `发给 ${formatRecipientsShort(item.recipients)}`
                        : `来自 ${item.sender_display_name || item.sender}`}
                    </span>
                  </div>

                  {item.next_action && (
                    <p
                      className={`text-[13px] text-[var(--text-muted)] mt-1.5 leading-relaxed ${
                        item.latest_reply ? "line-clamp-1" : "line-clamp-2"
                      }`}
                    >
                      {item.next_action}
                    </p>
                  )}

                  {item.latest_reply && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        jumpToHandoff(
                          item.latest_reply?.handoff_id || item.handoff_id,
                          item.latest_reply?.reply_id,
                        );
                      }}
                      className="mt-2 w-full flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-[var(--border)] bg-[var(--surface)]/80 hover:border-[var(--accent)]/60 hover:bg-[var(--surface)] text-left transition-colors cursor-pointer group"
                      title="点击直达该条回复"
                    >
                      <CornerDownRight className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                      <span className="text-[11.5px] font-medium text-[var(--text-secondary)] shrink-0">
                        {item.latest_reply.author_display_name || item.latest_reply.author_user_id}：
                      </span>
                      <span className="text-[11.5px] text-[var(--text-muted)] truncate flex-1">
                        {item.latest_reply.summary}
                      </span>
                      <span className="text-[11px] text-[var(--accent)] opacity-80 group-hover:opacity-100 inline-flex items-center gap-0.5 shrink-0">
                        跳转
                        <ArrowUpRight className="w-3 h-3" />
                      </span>
                    </button>
                  )}
                </div>
              );
            })}
            {hasMore && (
              <div className="p-3 flex justify-center bg-[var(--surface-subtle)]/30">
                <Button
                  size="xs"
                  variant="secondary"
                  loading={loadingMore}
                  onClick={() => void loadInboxPage(filtered.length, true, true)}
                >
                  <ChevronDown className="w-3.5 h-3.5" /> 加载更多（已显示 {filtered.length} / {total}）
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    </>
  );

  const isActionable = Boolean(
    detail && detail.collaboration_mode !== "notify" && detail.is_recipient !== false,
  );
  const isSentOnlyDetail = Boolean(detail && detail.is_sender && !detail.is_recipient);
  const detailRecipients = detail?.recipients || [];
  const latestThreadReply =
    detail && detail.thread_replies.length > 0
      ? detail.thread_replies[detail.thread_replies.length - 1]
      : null;

  const rightPane = !selectedId ? (
    <EmptyState
      icon={<Inbox className="w-8 h-8" />}
      title="选择一条同步记录查看详情"
      description="支持查看「同步给我」与「我发出的」完整双向协作链、接收人进度、代码变更包 Diff，并可点击任意回复或节点链式跳转。"
    />
  ) : loadingDetail ? (
    <Spinner label="加载交接详情与协作链…" />
  ) : !detail ? (
    <EmptyState title="无法读取该交接记录" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        {/* Back button when user jumped from another handoff node */}
        {jumpHistory.length > 0 && (
          <div className="flex items-center justify-between gap-2">
            <Button size="xs" variant="ghost" onClick={goBackHistory}>
              <ArrowLeft className="w-3.5 h-3.5" /> 返回上一个交接节点
            </Button>
            <span className="text-[11.5px] text-[var(--text-muted)]">
              跳转路径深度：{jumpHistory.length}
            </span>
          </div>
        )}

        {/* Title & Status Bar */}
        <div className="space-y-2 border-b border-[var(--border)] pb-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2 mb-2">
                <Badge tone={isSentOnlyDetail ? "accent" : "neutral"}>
                  {isSentOnlyDetail
                    ? "我发出"
                    : detail.direction === "both"
                      ? "自发自收"
                      : "同步给我"}
                </Badge>
                <Badge tone={(STATUS_META[detail.recipient_status] || STATUS_META.pending).tone}>
                  {(STATUS_META[detail.recipient_status] || STATUS_META.pending).label}
                </Badge>
                {detail.archived && <Badge tone="warning">已归档</Badge>}
                <Badge tone="neutral">
                  {MODE_LABELS[detail.collaboration_mode] || detail.collaboration_mode}
                </Badge>
                <span className="text-xs font-mono text-[var(--text-muted)] selectable">
                  {detail.handoff_id}
                </span>
              </div>
              <h2 className="text-[20px] font-semibold text-[var(--text)] selectable leading-snug">
                {detail.title}
              </h2>
              <div className="text-[13px] text-[var(--text-muted)] mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1">
                <span>
                  发送人：
                  <span className="text-[var(--text-secondary)] font-medium">
                    {detail.sender_display_name || detail.sender_user_id}
                  </span>
                </span>
                {detailRecipients.length > 0 && (
                  <>
                    <ArrowRight className="w-3.5 h-3.5 inline text-[var(--text-muted)]" />
                    <span>
                      接收人：
                      <span className="text-[var(--text-secondary)] font-medium">
                        {formatRecipientsShort(detailRecipients)}
                      </span>
                    </span>
                  </>
                )}
                <span>·</span>
                <span>{shortTime(detail.created_at)}</span>
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              {detail.is_recipient !== false && (
                <>
                  {detail.recipient_status !== "acknowledged" &&
                    detail.recipient_status !== "resolved" && (
                      <Button
                        size="sm"
                        variant="secondary"
                        loading={updatingStatus === "acknowledged"}
                        onClick={() => void handleStatus("acknowledged")}
                      >
                        <Check className="w-3.5 h-3.5" /> 确认接收
                      </Button>
                    )}
                  {detail.recipient_status !== "resolved" && (
                    <Button
                      size="sm"
                      variant="primary"
                      loading={updatingStatus === "resolved"}
                      onClick={() => void handleStatus("resolved")}
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" /> 标记已解决
                    </Button>
                  )}
                </>
              )}
              <Button
                size="sm"
                variant="secondary"
                loading={archivingId === detail.handoff_id}
                onClick={() => void handleArchive(detail.handoff_id, !detail.archived)}
                title={detail.archived ? "恢复到活跃协作列表" : "归档收纳（仅影响本人视图，有新回复会自动重新浮现）"}
              >
                {detail.archived ? (
                  <>
                    <ArchiveRestore className="w-3.5 h-3.5" /> 取消归档
                  </>
                ) : (
                  <>
                    <Archive className="w-3.5 h-3.5" /> 归档
                  </>
                )}
              </Button>
            </div>
          </div>
        </div>

        {/* Recipient Status Tracking Card (essential for sent & multi-recipient handoffs) */}
        {detailRecipients.length > 0 && (detail.is_sender || detailRecipients.length > 1) && (
          <Card className="p-4 bg-[var(--surface)] space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold text-[var(--text)] flex items-center gap-1.5">
                <Users className="w-3.5 h-3.5 text-sky-400" />
                接收人处理进度 ({detailRecipients.length} 人)
              </div>
              {detail.recipient_summary && (
                <div className="flex items-center gap-1.5 text-[11.5px]">
                  <Badge tone="success">已解决 {detail.recipient_summary.resolved}</Badge>
                  <Badge tone="accent">已确认 {detail.recipient_summary.acknowledged}</Badge>
                  <Badge tone="warning">待处理 {detail.recipient_summary.pending}</Badge>
                </div>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              {detailRecipients.map((rec) => {
                const st = STATUS_META[rec.status] || STATUS_META.pending;
                return (
                  <div
                    key={rec.user_id}
                    className="inline-flex flex-wrap items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-[var(--border)] bg-[var(--sidebar)] text-xs"
                    title={rec.note || undefined}
                  >
                    <span className="font-medium text-[var(--text)]">
                      {rec.display_name || rec.user_id}
                    </span>
                    <Badge tone={st.tone}>{st.label}</Badge>
                    {rec.updated_at && (
                      <span className="text-[11px] font-mono text-[var(--text-muted)]">
                        {shortTime(rec.updated_at)}
                      </span>
                    )}
                    {rec.note && (
                      <span className="text-[11px] text-[var(--text-muted)] max-w-[200px] truncate">
                        · {rec.note}
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          </Card>
        )}

        {/* Interactive Chain Strip (when thread has multiple handoffs or replies) */}
        {(threadHandoffs.length > 1 || detail.thread_replies.length > 0) && (
          <Card className="p-3.5 bg-[var(--surface)] border-[var(--accent)]/30 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text)]">
                <Link2 className="w-3.5 h-3.5 text-[var(--accent)]" />
                <span>协作链</span>
                <Badge tone="neutral">
                  {Math.max(1, threadHandoffs.length)} 节点 · {detail.thread_replies.length} 条回传
                </Badge>
                <span className="text-[11px] font-mono text-[var(--text-muted)] hidden sm:inline">
                  thread: {detail.thread_id}
                </span>
              </div>
              {latestThreadReply?.reply_id && (
                <Button
                  size="xs"
                  variant="secondary"
                  onClick={() =>
                    jumpToHandoff(
                      latestThreadReply.handoff_id || detail.handoff_id,
                      latestThreadReply.reply_id,
                    )
                  }
                >
                  <CornerDownRight className="w-3.5 h-3.5" /> 跳到最新回复
                </Button>
              )}
            </div>

            {threadHandoffs.length > 1 && (
              <div className="flex items-center gap-1.5 overflow-x-auto pb-1">
                {threadHandoffs.map((node, idx) => {
                  const isCurrent = node.handoff_id === detail.handoff_id;
                  const st = STATUS_META[node.recipient_status] || STATUS_META.pending;
                  return (
                    <React.Fragment key={node.handoff_id}>
                      {idx > 0 && (
                        <ArrowRight className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
                      )}
                      <button
                        type="button"
                        onClick={() => jumpToHandoff(node.handoff_id)}
                        className={`shrink-0 max-w-[240px] text-left px-2.5 py-1.5 rounded-lg border text-xs transition-colors cursor-pointer ${
                          isCurrent
                            ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text)]"
                            : "border-[var(--border)] bg-[var(--sidebar)] hover:border-[var(--accent)]/60 text-[var(--text-secondary)]"
                        }`}
                      >
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-[10.5px] opacity-75">#{idx + 1}</span>
                          <span className="font-medium truncate">{node.title}</span>
                        </div>
                        <div className="flex items-center gap-1.5 mt-0.5 text-[11px] text-[var(--text-muted)]">
                          <span className="truncate">
                            {node.sender_display_name || node.sender_user_id} →{" "}
                            {formatRecipientsShort(node.recipients)}
                          </span>
                          <span className="shrink-0">· {st.label}</span>
                        </div>
                      </button>
                    </React.Fragment>
                  );
                })}
              </div>
            )}
          </Card>
        )}

        {/* One-click CLI Launch Bar (only for actionable received handoffs) */}
        {isActionable && (
          <Card className="p-3.5 bg-[var(--surface)] border-[var(--accent)]/30">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2.5">
                <span className="text-xs font-semibold text-[var(--text)]">一键启动 Agent 处理</span>
                <Select
                  value={launchAgent}
                  onChange={(e) => setLaunchAgent(e.target.value)}
                  className="h-7 text-xs w-36"
                >
                  <option value="codex">Codex CLI</option>
                  <option value="codemaker">CodeMaker CLI</option>
                  <option value="claude-code">Claude Code CLI</option>
                  <option value="antigravity">Antigravity</option>
                </Select>
                <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-secondary)] cursor-pointer">
                  <input
                    type="checkbox"
                    checked={fullAccess}
                    onChange={(e) => setFullAccess(e.target.checked)}
                  />
                  <span>全权限免确认</span>
                </label>
                <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-secondary)] cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoReply}
                    onChange={(e) => setAutoReply(e.target.checked)}
                  />
                  <span>完成后自动回传</span>
                </label>
              </div>
              <Button size="sm" variant="primary" loading={launching} onClick={() => void handleLaunchCli()}>
                <Play className="w-3.5 h-3.5" /> 立即启动
              </Button>
            </div>
            {fullAccess && (
              <div className="mt-2 text-[11px] text-[var(--text-muted)] flex items-center gap-1">
                <ShieldAlert className="w-3 h-3 text-[var(--warning)]" />
                将跳过沙箱与逐条命令确认（Codex `--dangerously-bypass-approvals-and-sandbox` / CodeMaker `--auto` / Claude `--dangerously-skip-permissions`）
              </div>
            )}
          </Card>
        )}

        {/* Segmented detail switcher when Bundle or Attachments exist */}
        {(() => {
          const hasBundle = Boolean(loadingBundle || bundle || detail.change_bundle);
          const extraMedia = detail.materials.filter((m) => m.kind !== "bundle");
          const hasMedia = extraMedia.length > 0;
          const showTabs = hasBundle || hasMedia;
          return (
            <>
              {showTabs && (
                <div className="inline-flex rounded-xl border border-[var(--border)] bg-[var(--sidebar)] p-1 gap-1">
                  <button
                    type="button"
                    onClick={() => setDetailTab("overview")}
                    className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                      detailTab === "overview"
                        ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                        : "text-[var(--text-muted)] hover:text-[var(--text)]"
                    }`}
                  >
                    <MessageSquareReply className="w-4 h-4 text-[var(--accent)]" />
                    正文与回传 ({detail.thread_replies.length})
                  </button>
                  {hasBundle && (
                    <button
                      type="button"
                      onClick={() => setDetailTab("bundle")}
                      className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                        detailTab === "bundle"
                          ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                          : "text-[var(--text-muted)] hover:text-[var(--text)]"
                      }`}
                    >
                      <PackageOpen className="w-4 h-4 text-emerald-400" />
                      代码变更包
                      {detail.change_bundle && (
                        <Badge tone="accent">{detail.change_bundle.total_files} 文件</Badge>
                      )}
                    </button>
                  )}
                  {hasMedia && (
                    <button
                      type="button"
                      onClick={() => setDetailTab("attachments")}
                      className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] cursor-pointer transition-colors ${
                        detailTab === "attachments"
                          ? "bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs"
                          : "text-[var(--text-muted)] hover:text-[var(--text)]"
                      }`}
                    >
                      <ImageIcon className="w-4 h-4 text-sky-400" />
                      附件与链接 ({extraMedia.length})
                    </button>
                  )}
                </div>
              )}

              {/* Compact bundle callout banner on Overview tab */}
              {detailTab === "overview" && hasBundle && (
                <Card className="px-4 py-3 border-[var(--accent)]/35 bg-[var(--accent-soft)]/35 flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-2.5 text-[13.5px]">
                    <PackageOpen className="w-4 h-4 text-[var(--accent)] shrink-0" />
                    <span className="font-medium text-[var(--text)]">附带本地变更包</span>
                    {detail.change_bundle && (
                      <span className="text-xs text-[var(--text-muted)] font-mono">
                        {detail.change_bundle.total_files} 文件 · {formatBytes(detail.change_bundle.size_bytes)}
                      </span>
                    )}
                  </div>
                  <Button size="xs" variant="primary" onClick={() => setDetailTab("bundle")}>
                    <FileDiff className="w-3.5 h-3.5" /> 审阅 Diff 与配表差异
                  </Button>
                </Card>
              )}

              {/* Tab 2: Flagship Inline Change Bundle Review */}
              {detailTab === "bundle" && hasBundle && (
                <Card className="overflow-hidden border-[var(--accent)]/35">
                  <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-[var(--border)] bg-[var(--accent-soft)]/40">
                    <div className="flex items-center gap-2">
                      <PackageOpen className="w-4 h-4 text-[var(--accent)]" />
                      <span className="text-sm font-semibold text-[var(--text)]">本地变更包审阅</span>
                      {detail.change_bundle && (
                        <Badge tone="accent">
                          {detail.change_bundle.total_files} 文件 · {formatBytes(detail.change_bundle.size_bytes)}
                        </Badge>
                      )}
                    </div>
                    {bundle?.extracted_dir && (
                      <Button size="xs" variant="outline" onClick={() => void openLocalPath(bundle.extracted_dir)}>
                        <FolderOpen className="w-3.5 h-3.5" /> 打开解包目录
                      </Button>
                    )}
                  </div>

                  {loadingBundle ? (
                    <Spinner label="正在下载并解包变更包（提取 Git 补丁与 Excel 差异）…" />
                  ) : bundle ? (
                    <div>
                      <div className="px-4 py-2.5 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50 space-y-2">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2 text-xs">
                            <span className="font-medium text-[var(--text-secondary)]">本地无污染试合预演：</span>
                            {probingBundle ? (
                              <Badge tone="neutral">正在试合…</Badge>
                            ) : bundleProbe ? (
                              <>
                                <Badge
                                  tone={
                                    bundleProbe.verdict === "clean"
                                      ? "success"
                                      : bundleProbe.verdict === "conflict"
                                        ? "danger"
                                        : bundleProbe.verdict === "warning"
                                          ? "warning"
                                          : "neutral"
                                  }
                                >
                                  {bundleProbe.verdict === "clean"
                                    ? "绿灯 · 可直接合入"
                                    : bundleProbe.verdict === "conflict"
                                      ? "红灯 · 存在冲突"
                                      : bundleProbe.verdict === "warning"
                                        ? "黄灯 · 需核对"
                                        : "无文本补丁"}
                                </Badge>
                                <span className="text-[var(--text-secondary)]">{bundleProbe.verdict_label}</span>
                                {typeof bundleProbe.elapsed_ms === "number" && (
                                  <span className="font-mono text-[11px] text-[var(--text-muted)]">
                                    ({bundleProbe.elapsed_ms}ms{bundleProbe.cached ? " · 缓存" : ""})
                                  </span>
                                )}
                              </>
                            ) : (
                              <span className="text-[var(--text-muted)]">未执行</span>
                            )}
                          </div>
                          <Button
                            size="xs"
                            variant="ghost"
                            loading={probingBundle}
                            onClick={() => {
                              if (!selectedId) return;
                              setProbingBundle(true);
                              void api
                                .teamBundleProbe(selectedId)
                                .then((probeRes) => {
                                  if (probeRes && probeRes.status === "ok") setBundleProbe(probeRes);
                                })
                                .finally(() => setProbingBundle(false));
                            }}
                          >
                            <RefreshCw className="w-3 h-3" /> 重新试合
                          </Button>
                        </div>
                        {bundleProbe?.repos &&
                          bundleProbe.repos.some((r) => (r.conflict_file_count || 0) > 0 || r.status === "repo_not_found") && (
                            <div className="flex flex-wrap gap-1.5 text-[11.5px] font-mono">
                              {bundleProbe.repos.flatMap((repo) =>
                                repo.status === "repo_not_found"
                                  ? [
                                      <span
                                        key={`missing-${repo.repo_key || repo.repo_name}`}
                                        className="px-2 py-0.5 rounded bg-[var(--warning-soft)] text-[var(--warning)]"
                                      >
                                        本机未找到仓库：{repo.repo_name}
                                      </span>,
                                    ]
                                  : repo.files
                                      .filter((f) => f.merge_status === "conflict" || f.merge_status === "patch_apply_failed")
                                      .slice(0, 8)
                                      .map((f) => (
                                        <span
                                          key={`${repo.repo_name}:${f.rel_path}`}
                                          className="px-2 py-0.5 rounded bg-[var(--danger-soft)] text-[var(--danger)]"
                                        >
                                          冲突：{repo.repo_name}/{f.rel_path}
                                          {f.conflict_hunks ? ` (${f.conflict_hunks} 处)` : ""}
                                        </span>
                                      )),
                              )}
                            </div>
                          )}
                      </div>

                      <div className="flex items-center gap-1 px-3 py-2 border-b border-[var(--border)] bg-[var(--sidebar)]">
                        <button
                          type="button"
                          onClick={() => setBundleTab("patches")}
                          className={`px-3 py-1 rounded-md text-xs cursor-pointer ${
                            bundleTab === "patches"
                              ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                              : "text-[var(--text-muted)] hover:text-[var(--text)]"
                          }`}
                        >
                          代码补丁 ({bundle.patches.length})
                        </button>
                        <button
                          type="button"
                          onClick={() => setBundleTab("excel")}
                          className={`px-3 py-1 rounded-md text-xs cursor-pointer ${
                            bundleTab === "excel"
                              ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                              : "text-[var(--text-muted)] hover:text-[var(--text)]"
                          }`}
                        >
                          Excel 配表差异 ({bundle.excel_diffs.length})
                        </button>
                        <button
                          type="button"
                          onClick={() => setBundleTab("summary")}
                          className={`px-3 py-1 rounded-md text-xs cursor-pointer ${
                            bundleTab === "summary"
                              ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                              : "text-[var(--text-muted)] hover:text-[var(--text)]"
                          }`}
                        >
                          变更清单
                        </button>
                        {bundle.blobs.length > 0 && (
                          <button
                            type="button"
                            onClick={() => setBundleTab("blobs")}
                            className={`px-3 py-1 rounded-md text-xs cursor-pointer ${
                              bundleTab === "blobs"
                                ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                                : "text-[var(--text-muted)] hover:text-[var(--text)]"
                            }`}
                          >
                            资源附件 ({bundle.blobs.length})
                          </button>
                        )}
                      </div>

                      <div className="p-4 space-y-4">
                        {bundleTab === "patches" &&
                          (bundle.patches.length === 0 ? (
                            <div className="text-sm text-[var(--text-muted)]">该变更包无文本代码补丁。</div>
                          ) : (
                            bundle.patches.map((p) => (
                              <DiffViewer
                                key={p.path}
                                title={`${p.repo_slug} (${p.path})`}
                                patchText={p.content}
                                truncated={p.truncated}
                              />
                            ))
                          ))}
                        {bundleTab === "excel" &&
                          (bundle.excel_diffs.length === 0 ? (
                            <div className="text-sm text-[var(--text-muted)]">该变更包无 Excel 表格变更。</div>
                          ) : (
                            bundle.excel_diffs.map((d) => (
                              <ExcelDiffTable
                                key={d.path}
                                fileName={d.file_name}
                                sheets={d.sheets}
                                markdown={d.markdown}
                              />
                            ))
                          ))}
                        {bundleTab === "summary" && (
                          <MarkdownReader
                            content={bundle.summary_md || "（无 SUMMARY.md）"}
                            showToc={false}
                            onCopied={() => notify("代码已复制", "success")}
                          />
                        )}
                        {bundleTab === "blobs" && (
                          <div className="divide-y divide-[var(--border)] rounded-lg border border-[var(--border)]">
                            {bundle.blobs.map((b) => (
                              <div key={b.path} className="px-3.5 py-2.5 flex items-center justify-between gap-2 text-xs">
                                <span className="font-mono flex items-center gap-2 truncate selectable">
                                  <FileArchive className="w-4 h-4 text-[var(--text-muted)] shrink-0" />
                                  {b.path}
                                </span>
                                <div className="flex items-center gap-2 shrink-0">
                                  <span className="text-xs text-[var(--text-muted)] font-mono">
                                    {formatBytes(b.size_bytes)}
                                  </span>
                                  <Button size="xs" variant="ghost" onClick={() => void openLocalPath(b.local_path)}>
                                    定位
                                  </Button>
                                </div>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  ) : (
                    <div className="p-4 text-sm text-[var(--text-muted)]">变更包预览暂不可用</div>
                  )}
                </Card>
              )}

              {/* Tab 3: Attachments & External Links */}
              {detailTab === "attachments" && hasMedia && (
                <Card className="p-5 space-y-4">
                  <div className="text-sm font-semibold text-[var(--text)] flex items-center gap-2">
                    <ImageIcon className="w-4 h-4 text-[var(--accent)]" /> 附件与参考链接 ({extraMedia.length})
                  </div>
                  <div className="space-y-3">
                    {extraMedia.map((m, idx) => {
                      if (m.kind === "image" && m.media_id && imageUrls[m.media_id]) {
                        return (
                          <div key={idx} className="space-y-1.5">
                            <div className="text-xs font-mono text-[var(--text-muted)]">{m.title}</div>
                            <img
                              src={imageUrls[m.media_id]}
                              alt={m.title}
                              className="max-h-96 rounded-lg border border-[var(--border)] bg-[var(--bg)]"
                            />
                          </div>
                        );
                      }
                      return (
                        <a
                          key={idx}
                          href={m.url}
                          target="_blank"
                          rel="noreferrer"
                          className="flex items-center justify-between px-4 py-3 rounded-lg border border-[var(--border)] bg-[var(--bg)] hover:border-[var(--accent)] text-sm text-[var(--accent)]"
                        >
                          <span className="truncate">{m.title}</span>
                          <ExternalLink className="w-4 h-4 shrink-0" />
                        </a>
                      );
                    })}
                  </div>
                </Card>
              )}

              {/* Tab 1: Structured Sections + Unified Chain & Replies Timeline */}
              {detailTab === "overview" && (
                <>
                  <Card className="divide-y divide-[var(--border)] overflow-hidden">
                    {detail.sections.map((sec, idx) => (
                      <div key={idx} className="p-5">
                        <div className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)] mb-2">
                          {sec.title}
                        </div>
                        <MarkdownReader
                          content={sec.content}
                          showToc={false}
                          showModeToggle={sec.content.length > 400}
                          compact
                          onCopied={() => notify("代码已复制", "success")}
                        />
                      </div>
                    ))}
                    {mentionedInSections.length > 0 && (
                      <div className="px-5 py-3 bg-[var(--surface-subtle)]/40 flex flex-wrap items-center gap-2 text-xs">
                        <span className="text-[var(--text-muted)] inline-flex items-center gap-1">
                          <Link2 className="w-3.5 h-3.5" /> 正文提及的关联交接：
                        </span>
                        {mentionedInSections.map((refId) => (
                          <button
                            key={refId}
                            type="button"
                            onClick={() => jumpToHandoff(refId)}
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)]/50 text-[var(--accent)] hover:bg-[var(--accent-soft)] font-mono cursor-pointer transition-colors"
                          >
                            {refId}
                            <ArrowUpRight className="w-3 h-3" />
                          </button>
                        ))}
                      </div>
                    )}
                  </Card>

                  {/* Chain Timeline & Replies */}
                  <Card className="overflow-hidden">
                    <div className="px-5 py-3 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50 text-sm font-semibold flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <MessageSquareReply className="w-4 h-4 text-[var(--accent)]" />
                        <span>
                          {threadHandoffs.length > 1
                            ? `协作链与回传记录 (${threadHandoffs.length} 节点 · ${detail.thread_replies.length} 回复)`
                            : `协作回传记录 (${detail.thread_replies.length})`}
                        </span>
                      </div>
                      {detail.thread_replies.length === 0 && isSentOnlyDetail && (
                        <span className="text-xs font-normal text-[var(--text-muted)]">
                          暂未收到对方回传
                        </span>
                      )}
                    </div>

                    {chainTimeline.length > 0 ? (
                      <div className="p-5">
                        <div className="relative pl-6 space-y-4 before:content-[''] before:absolute before:left-[9px] before:top-2 before:bottom-2 before:w-[2px] before:bg-[var(--border)]">
                          {chainTimeline.map((entry) => {
                            if (entry.kind === "handoff") {
                              const node = entry.node;
                              const isCurrent = node.handoff_id === detail.handoff_id;
                              const st = STATUS_META[node.recipient_status] || STATUS_META.pending;
                              return (
                                <div key={entry.key} className="relative">
                                  <span
                                    className={`absolute -left-6 top-3 w-5 h-5 rounded-full border-2 flex items-center justify-center ${
                                      isCurrent
                                        ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                                        : "border-[var(--border-strong)] bg-[var(--surface)] text-[var(--text-muted)]"
                                    }`}
                                  >
                                    <Link2 className="w-2.5 h-2.5" />
                                  </span>
                                  <div
                                    className={`rounded-xl border p-3.5 transition-colors ${
                                      isCurrent
                                        ? "border-[var(--accent)]/60 bg-[var(--accent-soft)]/30"
                                        : "border-[var(--border)] bg-[var(--sidebar)] hover:border-[var(--accent)]/50"
                                    }`}
                                  >
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                      <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                                        <Badge tone={isCurrent ? "accent" : "neutral"}>
                                          {isCurrent ? "当前交接" : "链上交接"}
                                        </Badge>
                                        <Badge tone={st.tone}>{st.label}</Badge>
                                        {node.has_change_bundle && (
                                          <Badge tone="accent">
                                            <FileDiff className="w-3 h-3" /> 变更包
                                          </Badge>
                                        )}
                                        <span className="text-[13px] font-medium text-[var(--text)] truncate">
                                          {node.title}
                                        </span>
                                      </div>
                                      <div className="flex items-center gap-2 shrink-0">
                                        <span className="text-xs font-mono text-[var(--text-muted)]">
                                          {shortTime(node.created_at)}
                                        </span>
                                        {!isCurrent && (
                                          <Button
                                            size="xs"
                                            variant="secondary"
                                            onClick={() => jumpToHandoff(node.handoff_id)}
                                          >
                                            切换查看 <ArrowUpRight className="w-3 h-3" />
                                          </Button>
                                        )}
                                      </div>
                                    </div>
                                    <div className="text-xs text-[var(--text-muted)] mt-1.5">
                                      {node.sender_display_name || node.sender_user_id} →{" "}
                                      {formatRecipientsShort(node.recipients)}
                                      {node.next_action ? ` · ${node.next_action}` : ""}
                                    </div>
                                  </div>
                                </div>
                              );
                            }

                            const r = entry.reply;
                            const rid = r.reply_id || entry.key;
                            const isHighlighted = Boolean(rid && highlightedReplyId === rid);
                            const isOwnReply = Boolean(myUserId && r.author_user_id === myUserId);
                            const replyHandoffId = r.handoff_id || detail.handoff_id;
                            const belongsToOtherHandoff = replyHandoffId !== detail.handoff_id;
                            const parentNode = handoffById.get(replyHandoffId);
                            const mentionedIds = extractMentionedHandoffIds(
                              `${r.summary || ""}\n${r.details || ""}`,
                              detail.handoff_id,
                            );

                            return (
                              <div
                                key={entry.key}
                                ref={(el) => {
                                  if (r.reply_id) {
                                    replyRefs.current[r.reply_id] = el;
                                  }
                                }}
                                className="relative"
                              >
                                <span
                                  className={`absolute -left-6 top-3.5 w-5 h-5 rounded-full border-2 flex items-center justify-center ${
                                    isHighlighted
                                      ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                                      : "border-emerald-500/60 bg-[var(--surface)] text-emerald-400"
                                  }`}
                                >
                                  <MessageSquareReply className="w-2.5 h-2.5" />
                                </span>
                                <div
                                  className={`rounded-xl border p-4 space-y-2 transition-all ${
                                    isHighlighted
                                      ? "border-[var(--accent)] ring-2 ring-[var(--accent)]/40 bg-[var(--accent-soft)]/35"
                                      : "border-[var(--border)] bg-[var(--surface)]"
                                  }`}
                                >
                                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                      <span className="font-medium text-[var(--text)]">
                                        {r.author_display_name || r.author_user_id || "成员"}
                                      </span>
                                      {isOwnReply && <Badge tone="neutral">我</Badge>}
                                      {r.execution_agent && (
                                        <Badge tone="accent">via {r.execution_agent}</Badge>
                                      )}
                                      {r.status_hint === "resolved" && (
                                        <Badge tone="success">已解决</Badge>
                                      )}
                                      {belongsToOtherHandoff && (
                                        <button
                                          type="button"
                                          onClick={() => jumpToHandoff(replyHandoffId, r.reply_id)}
                                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)]/40 text-[var(--accent)] hover:bg-[var(--accent-soft)] cursor-pointer transition-colors"
                                          title="跳转到这条回复所属的交接单"
                                        >
                                          所属交接：{parentNode?.title || replyHandoffId}
                                          <ArrowUpRight className="w-3 h-3" />
                                        </button>
                                      )}
                                    </div>
                                    <span className="font-mono">{shortTime(r.created_at)}</span>
                                  </div>

                                  <MarkdownReader
                                    content={r.details || r.summary || ""}
                                    showToc={false}
                                    showModeToggle={false}
                                    compact
                                    onCopied={() => notify("代码已复制", "success")}
                                  />

                                  {mentionedIds.length > 0 && (
                                    <div className="pt-1.5 border-t border-[var(--border)]/60 flex flex-wrap items-center gap-1.5 text-xs">
                                      <span className="text-[var(--text-muted)]">提及交接：</span>
                                      {mentionedIds.map((refId) => (
                                        <button
                                          key={refId}
                                          type="button"
                                          onClick={() => jumpToHandoff(refId)}
                                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)]/40 text-[var(--accent)] hover:bg-[var(--accent-soft)] font-mono cursor-pointer transition-colors"
                                        >
                                          {refId}
                                          <ArrowUpRight className="w-3 h-3" />
                                        </button>
                                      ))}
                                    </div>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    ) : (
                      <div className="px-5 py-6 text-center text-xs text-[var(--text-muted)]">
                        {isSentOnlyDetail
                          ? "对方暂未回传，你可以在下方继续补充说明或追问，消息将实时送达接收人。"
                          : "暂无协作回传，可在下方直接回复对方。"}
                      </div>
                    )}

                    <div className="p-4 bg-[var(--sidebar)] border-t border-[var(--border)] space-y-2.5">
                      <Textarea
                        rows={3}
                        value={replyText}
                        onChange={(e) => setReplyText(e.target.value)}
                        placeholder={
                          isSentOnlyDetail
                            ? "补充说明或继续追问，发送后将实时通知接收人…"
                            : "输入审核意见或回复内容，发送后将实时通知对方…"
                        }
                      />
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        {detail.is_recipient !== false && detail.recipient_status !== "resolved" ? (
                          <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-secondary)] cursor-pointer">
                            <input
                              type="checkbox"
                              checked={resolveOnReply}
                              onChange={(e) => setResolveOnReply(e.target.checked)}
                            />
                            <span>回复并标记已解决</span>
                          </label>
                        ) : (
                          <span className="text-[11.5px] text-[var(--text-muted)]">
                            {isSentOnlyDetail
                              ? `将通知 ${formatRecipientsShort(detailRecipients)}`
                              : `将通知 ${detail.sender_display_name || detail.sender_user_id}`}
                          </span>
                        )}
                        <Button
                          size="sm"
                          variant="primary"
                          loading={sendingReply}
                          disabled={!replyText.trim()}
                          onClick={() => void handleSendReply()}
                        >
                          <Send className="w-4 h-4" />{" "}
                          {isSentOnlyDetail ? "发送补充" : "发送回复"}
                        </Button>
                      </div>
                    </div>
                  </Card>
                </>
              )}
            </>
          );
        })()}
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="inbox" defaultRatio={0.35} left={leftPane} right={rightPane} />;
}

export const inboxModule: WorkbenchModule = {
  id: "inbox",
  section: "workspace",
  title: "同步协作",
  description: "查看同步给我与我发出的交接、接收人进度、回复回传与完整协作链，审阅 Diff 并一键启动 Agent",
  icon: Inbox,
  order: 20,
  layout: "split",
  showInRail: true,
  badge: (snap) => (snap.unreadInbox > 0 ? { count: snap.unreadInbox, tone: "accent" } : null),
  component: InboxView,
};
