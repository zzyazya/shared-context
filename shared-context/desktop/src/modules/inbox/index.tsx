import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Check,
  CheckCircle2,
  ExternalLink,
  FileArchive,
  FileDiff,
  FolderOpen,
  Image as ImageIcon,
  Inbox,
  MessageSquareReply,
  PackageOpen,
  Play,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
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
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import type { BundlePreviewData, BundleProbeData, HandoffDetail } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { formatBytes, shortTime } from "@/lib/utils";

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

function InboxView({ tab }: ModuleViewProps) {
  const { bootstrap, inboxItems, loadingInbox, refreshInbox, notify } = useWorkbench();
  const [filter, setFilter] = useState<"all" | "pending" | "acknowledged" | "resolved">("all");
  const [search, setSearch] = useState("");
  const [selectedId, setSelectedId] = useState<string>(tab.params?.selected || "");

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
  const [sendingReply, setSendingReply] = useState(false);
  const [updatingStatus, setUpdatingStatus] = useState("");

  // CLI Launch controls
  const [launchAgent, setLaunchAgent] = useState("codex");
  const [fullAccess, setFullAccess] = useState(
    (bootstrap?.policies.collaboration_cli_permission_mode || "full_access") === "full_access",
  );
  const [autoReply, setAutoReply] = useState(false);
  const [launching, setLaunching] = useState(false);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return inboxItems.filter((item) => {
      if (filter !== "all" && item.recipient_status !== filter) return false;
      if (!q) return true;
      return (
        item.title.toLowerCase().includes(q) ||
        item.sender.toLowerCase().includes(q) ||
        (item.sender_display_name || "").toLowerCase().includes(q) ||
        item.next_action.toLowerCase().includes(q)
      );
    });
  }, [inboxItems, filter, search]);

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
    setDetailTab("overview");
    try {
      const res = await api.teamHandoffDetail(handoffId);
      if (res.status === "ok") {
        setDetail(res);
        setAutoReply(
          res.collaboration_mode === "quick_query" || res.collaboration_mode === "collaborate",
        );
        // Auto-load Change Bundle preview when attached!
        if (res.change_bundle || res.materials.some((m) => m.kind === "bundle")) {
          setLoadingBundle(true);
          try {
            const preview = await api.teamBundlePreview(handoffId);
            if (preview.status === "ok") {
              setBundle(preview);
              if (preview.patches.length > 0) setBundleTab("patches");
              else if (preview.excel_diffs.length > 0) setBundleTab("excel");
              else setBundleTab("summary");
              // Fire zero-pollution local git merge-file probe asynchronously (never blocks Diff paint!)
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
        // Load inline images securely via Rust IPC (Bearer token stays in Rust!)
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

  const handleStatus = async (nextStatus: "acknowledged" | "resolved") => {
    if (!selectedId) return;
    setUpdatingStatus(nextStatus);
    try {
      const res = await api.teamInboxStatus({ handoff_id: selectedId, status: nextStatus });
      if (res.status === "ok") {
        notify(nextStatus === "resolved" ? "已标记为已解决" : "已确认接收", "success");
        await Promise.all([refreshInbox(), loadDetail(selectedId)]);
      } else {
        notify(String(res.error || "更新状态失败"), "danger");
      }
    } finally {
      setUpdatingStatus("");
    }
  };

  const handleSendReply = async () => {
    if (!selectedId || !replyText.trim()) return;
    setSendingReply(true);
    try {
      const res = await api.teamInboxReply({
        handoff_id: selectedId,
        summary: replyText.trim(),
        details: replyText.trim(),
      });
      if (res.status === "ok") {
        setReplyText("");
        notify("回复已发送给对方", "success");
        await Promise.all([refreshInbox(), loadDetail(selectedId)]);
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

  const leftPane = (
    <>
      <div className="p-3 border-b border-[var(--border)] space-y-2.5">
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索同步标题、发送人…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={() => void refreshInbox()} title="刷新收件箱">
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>
        <div className="flex items-center gap-1">
          {(["all", "pending", "acknowledged", "resolved"] as const).map((f) => {
            const labels = { all: "全部", pending: "待处理", acknowledged: "已确认", resolved: "已解决" };
            return (
              <button
                key={f}
                type="button"
                onClick={() => setFilter(f)}
                className={`px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
                  filter === f
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {labels[f]}
              </button>
            );
          })}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loadingInbox && inboxItems.length === 0 ? (
          <Spinner label="加载收件箱…" />
        ) : filtered.length === 0 ? (
          <EmptyState icon={<Inbox className="w-8 h-8" />} title="暂无匹配的同步记录" />
        ) : (
          filtered.map((item) => {
            const active = item.handoff_id === selectedId;
            const st = STATUS_META[item.recipient_status] || { label: item.recipient_status, tone: "neutral" as const };
            return (
              <button
                key={item.handoff_id}
                type="button"
                onClick={() => setSelectedId(item.handoff_id)}
                className={`relative w-full text-left px-4 py-3.5 cursor-pointer transition-colors ${
                  active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
                }`}
              >
                {active && (
                  <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                )}
                <div className="flex items-start justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    {item.recipient_status === "pending" && (
                      <span className="w-2 h-2 rounded-full bg-[var(--accent)] shrink-0" />
                    )}
                    <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                  </div>
                  <span className="text-xs font-mono text-[var(--text-muted)] shrink-0">{item.date.slice(5)}</span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5 mt-2">
                  <Badge tone={st.tone}>{st.label}</Badge>
                  <Badge tone="neutral">{MODE_LABELS[item.collaboration_mode] || item.collaboration_mode}</Badge>
                  {item.has_change_bundle && (
                    <Badge tone="accent">
                      <FileDiff className="w-3 h-3" /> 变更包
                    </Badge>
                  )}
                  <span className="text-xs text-[var(--text-muted)] ml-auto truncate">
                    {item.sender_display_name || item.sender}
                  </span>
                </div>
                {item.next_action && (
                  <p className="text-[13px] text-[var(--text-muted)] line-clamp-2 mt-1.5 leading-relaxed">
                    {item.next_action}
                  </p>
                )}
              </button>
            );
          })
        )}
      </div>
    </>
  );

  const isActionable = detail && detail.collaboration_mode !== "notify";

  const rightPane = !selectedId ? (
    <EmptyState
      icon={<Inbox className="w-8 h-8" />}
      title="选择一条同步记录查看详情"
      description="支持直接审阅对方打包的代码 Patch、Excel 配表差异，并一键启动本地 Agent 接手处理。"
    />
  ) : loadingDetail ? (
    <Spinner label="加载交接详情与变更包…" />
  ) : !detail ? (
    <EmptyState title="无法读取该交接记录" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        {/* Title & Status Bar */}
        <div className="space-y-2 border-b border-[var(--border)] pb-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2 mb-2">
                <Badge tone={(STATUS_META[detail.recipient_status] || STATUS_META.pending).tone}>
                  {(STATUS_META[detail.recipient_status] || STATUS_META.pending).label}
                </Badge>
                <Badge tone="neutral">
                  {MODE_LABELS[detail.collaboration_mode] || detail.collaboration_mode}
                </Badge>
                <span className="text-xs font-mono text-[var(--text-muted)] selectable">
                  {detail.handoff_id}
                </span>
              </div>
              <h2 className="text-[20px] font-semibold text-[var(--text)] selectable leading-snug">{detail.title}</h2>
              <div className="text-[13px] text-[var(--text-muted)] mt-1.5">
                发送人：<span className="text-[var(--text-secondary)] font-medium">{detail.sender_display_name || detail.sender_user_id}</span>
                {" · "}
                {shortTime(detail.created_at)}
              </div>
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              {detail.recipient_status !== "acknowledged" && detail.recipient_status !== "resolved" && (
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
            </div>
          </div>
        </div>

        {/* One-click CLI Launch Bar */}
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

        {/* Segmented detail switcher when Bundle or Attachments exist (avoids giant multi-screen scroll) */}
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

              {/* Compact bundle callout banner on Overview tab so users notice attached diffs immediately */}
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
                      {/* S2 Zero-Pollution Local Git Merge-File Dry-Run Traffic Light */}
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

              {/* Tab 1: Structured Sections + Thread Replies */}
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
                  </Card>

                  <Card className="overflow-hidden">
                    <div className="px-5 py-3 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50 text-sm font-semibold flex items-center gap-2">
                      <MessageSquareReply className="w-4 h-4 text-[var(--accent)]" />
                      协作回传记录 ({detail.thread_replies.length})
                    </div>
                    {detail.thread_replies.length > 0 && (
                      <div className="divide-y divide-[var(--border)]">
                        {detail.thread_replies.map((r, i) => (
                          <div key={r.reply_id || i} className="p-5 space-y-2">
                            <div className="flex items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
                              <span className="font-medium text-[var(--text-secondary)]">
                                {r.author_display_name || r.author_user_id || "成员"}
                                {r.execution_agent ? ` · via ${r.execution_agent}` : ""}
                              </span>
                              <span className="font-mono">{shortTime(r.created_at)}</span>
                            </div>
                            <MarkdownReader
                              content={r.details || r.summary || ""}
                              showToc={false}
                              showModeToggle={false}
                              compact
                              onCopied={() => notify("代码已复制", "success")}
                            />
                          </div>
                        ))}
                      </div>
                    )}
                    <div className="p-4 bg-[var(--sidebar)] border-t border-[var(--border)] space-y-2.5">
                      <Textarea
                        rows={3}
                        value={replyText}
                        onChange={(e) => setReplyText(e.target.value)}
                        placeholder="输入审核意见或回复内容，发送后将实时通知发送人…"
                      />
                      <div className="flex justify-end">
                        <Button
                          size="sm"
                          variant="primary"
                          loading={sendingReply}
                          disabled={!replyText.trim()}
                          onClick={() => void handleSendReply()}
                        >
                          <Send className="w-4 h-4" /> 发送回复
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

  return <SplitWorkspace storageKey="inbox" defaultRatio={0.34} left={leftPane} right={rightPane} />;
}

export const inboxModule: WorkbenchModule = {
  id: "inbox",
  section: "workspace",
  title: "同步给我",
  description: "审阅同事发来的交接、代码变更包 Diff 与 Excel 差异，一键启动 Agent",
  icon: Inbox,
  order: 20,
  layout: "split",
  showInRail: true,
  badge: (snap) => (snap.unreadInbox > 0 ? { count: snap.unreadInbox, tone: "accent" } : null),
  component: InboxView,
};
