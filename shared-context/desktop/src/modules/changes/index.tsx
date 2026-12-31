import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Copy,
  FileSpreadsheet,
  Flame,
  GitBranch,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldAlert,
  Trash2,
  Users,
} from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Select, Spinner, StatusDot } from "@/components/ui/primitives";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import { tabCache } from "@/core/cache";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { copyText, shortTime } from "@/lib/utils";

interface RawRepoFile {
  rel_path: string;
  path_key?: string;
  change_kind?: string;
  hotness?: "hot" | "warm" | "stale" | string;
  provenance?: string;
  mtime_epoch?: number;
  updated_at?: string;
  meta_tag?: string;
  is_excel?: boolean;
  auto_noise_suspect?: boolean;
  auto_noise_reason?: string;
  user_id: string;
  display_name?: string;
  online?: boolean;
  is_owner?: boolean;
  repo_root?: string;
  branch?: string;
  overlap_count?: number;
  overlap_others?: Array<{ user_id: string; display_name?: string }>;
}

interface RawRepoGroup {
  repo_key: string;
  repo_name: string;
  origin_url?: string;
  primary_root?: string;
  branches?: string[];
  user_count?: number;
  file_count?: number;
  substantive_count?: number;
  auto_noise_count?: number;
  overlap_file_count?: number;
  has_own_files?: boolean;
  files?: RawRepoFile[];
}

interface RawChangeUser {
  user_id: string;
  display_name?: string;
  online?: boolean;
  is_self?: boolean;
  file_count: number;
  substantive_file_count?: number;
  auto_noise_file_count?: number;
  repo_count?: number;
}

interface ChangesSummary {
  total_files: number;
  substantive_files: number;
  auto_noise_files: number;
  total_repos: number;
  overlap_files: number;
  my_files: number;
  my_substantive_files: number;
  suppressed_count: number;
}

interface ChangedFileRow extends RawRepoFile {
  repo_key: string;
  repo_name: string;
  origin_url?: string;
  is_mine: boolean;
}

const PAGE_SIZE = 35;

function formatEpoch(epoch?: number, fallbackIso?: string): string {
  if (epoch && Number.isFinite(epoch) && epoch > 0) {
    const d = new Date(epoch * 1000);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}`;
  }
  return shortTime(fallbackIso) || "—";
}

function hotnessMeta(h?: string): { label: string; tone: "danger" | "warning" | "neutral"; rank: number } {
  if (h === "hot") return { label: "刚修改", tone: "danger", rank: 3 };
  if (h === "warm") return { label: "近期", tone: "warning", rank: 2 };
  return { label: "较久", tone: "neutral", rank: 1 };
}

function splitFilePath(relPath: string): { fileName: string; dirName: string } {
  const norm = relPath.replace(/\\/g, "/");
  const idx = norm.lastIndexOf("/");
  if (idx < 0) return { fileName: norm, dirName: "" };
  return { fileName: norm.slice(idx + 1), dirName: norm.slice(0, idx) };
}

function ChangesView() {
  const { activeProjectId, bootstrap, dataVersion, notifications, refreshNotifications, setConflictFileCount, notify } =
    useWorkbench();
  const [allRepos, setAllRepos] = useState(false);
  const [includeStale, setIncludeStale] = useState(true);
  const [showNoise, setShowNoise] = useState(false);
  const [quickMode, setQuickMode] = useState<"all" | "collisions" | "mine">("all");
  const [repoFilter, setRepoFilter] = useState("all");
  const [userFilter, setUserFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE);

  const [loading, setLoading] = useState(false);
  const [files, setFiles] = useState<ChangedFileRow[]>([]);
  const [repos, setRepos] = useState<RawRepoGroup[]>([]);
  const [users, setUsers] = useState<RawChangeUser[]>([]);
  const [summary, setSummary] = useState<ChangesSummary | null>(null);
  const [selectedKey, setSelectedKey] = useState("");

  const [newPath, setNewPath] = useState("");
  const [newRepoKey, setNewRepoKey] = useState("");
  const [showManualAdd, setShowManualAdd] = useState(false);
  const [mutating, setMutating] = useState(false);
  const [rememberGrantByKey, setRememberGrantByKey] = useState<Record<string, boolean>>({});

  const myUserId = bootstrap?.identity.user_id || "";

  const changesCacheKey = `changes:${activeProjectId}:${allRepos ? "1" : "0"}:${includeStale ? "1" : "0"}:v${dataVersion}`;

  const load = useCallback(async (bypassCache = false) => {
    if (!bypassCache) {
      const cached = tabCache.get<{
        files: ChangedFileRow[];
        repos: RawRepoGroup[];
        users: RawChangeUser[];
        summary: ChangesSummary | null;
      }>(changesCacheKey, 30_000);
      if (cached) {
        setFiles(cached.files);
        setRepos(cached.repos);
        setUsers(cached.users);
        setSummary(cached.summary);
        if (cached.summary && typeof cached.summary.overlap_files === "number") {
          setConflictFileCount(cached.summary.overlap_files);
        }
        return;
      }
    }
    setLoading(true);
    try {
      const res = (await api.teamChanges({
        project: activeProjectId,
        allRepos,
        includeStale,
      })) as {
        status?: string;
        repos?: RawRepoGroup[];
        files?: ChangedFileRow[];
        items?: ChangedFileRow[];
        users?: RawChangeUser[];
        summary?: ChangesSummary;
      };

      const repoList = Array.isArray(res.repos) ? res.repos : [];
      const userList = Array.isArray(res.users) ? res.users : [];
      const nextSummary = res.summary || null;
      setRepos(repoList);
      setUsers(userList);
      setSummary(nextSummary);

      const flattened: ChangedFileRow[] = [];
      if (repoList.length > 0) {
        for (const repo of repoList) {
          for (const f of repo.files || []) {
            flattened.push({
              ...f,
              repo_key: repo.repo_key,
              repo_name: repo.repo_name || repo.repo_key,
              origin_url: repo.origin_url,
              is_mine: Boolean(f.is_owner || (myUserId && f.user_id === myUserId)),
            });
          }
        }
      } else {
        for (const r of res.files || res.items || []) {
          flattened.push({
            ...r,
            is_mine: Boolean(r.is_owner || (myUserId && r.user_id === myUserId)),
          });
        }
      }
      setFiles(flattened);
      tabCache.set(changesCacheKey, {
        files: flattened,
        repos: repoList,
        users: userList,
        summary: nextSummary,
      });

      if (nextSummary && typeof nextSummary.overlap_files === "number") {
        setConflictFileCount(nextSummary.overlap_files);
      } else {
        const byFile = new Map<string, Set<string>>();
        for (const r of flattened) {
          const k = `${r.repo_key}::${(r.path_key || r.rel_path).toLowerCase()}`;
          const set = byFile.get(k) || new Set<string>();
          set.add(r.user_id);
          byFile.set(k, set);
        }
        setConflictFileCount(Array.from(byFile.values()).filter((s) => s.size > 1).length);
      }
    } catch {
      setFiles([]);
      setRepos([]);
      setUsers([]);
      setSummary(null);
    } finally {
      setLoading(false);
    }
  }, [activeProjectId, allRepos, changesCacheKey, includeStale, myUserId, setConflictFileCount]);

  useEffect(() => {
    void load(false);
  }, [load]);

  // Reset pagination when filters change
  useEffect(() => {
    setVisibleCount(PAGE_SIZE);
  }, [quickMode, repoFilter, userFilter, search, showNoise, allRepos, includeStale]);

  // Group rows by unique (repo_key, path_key)
  const allGroupedFiles = useMemo(() => {
    const map = new Map<
      string,
      {
        key: string;
        repo_key: string;
        repo_name: string;
        rel_path: string;
        is_excel: boolean;
        has_mine: boolean;
        all_noise: boolean;
        max_hot_rank: number;
        max_mtime: number;
        entries: ChangedFileRow[];
        user_ids: string[];
      }
    >();
    for (const row of files) {
      const k = `${row.repo_key}::${(row.path_key || row.rel_path).toLowerCase()}`;
      const existing = map.get(k) || {
        key: k,
        repo_key: row.repo_key,
        repo_name: row.repo_name || row.repo_key,
        rel_path: row.rel_path,
        is_excel: Boolean(row.is_excel),
        has_mine: false,
        all_noise: true,
        max_hot_rank: 0,
        max_mtime: 0,
        entries: [],
        user_ids: [],
      };
      existing.entries.push(row);
      if (row.is_excel) existing.is_excel = true;
      if (row.is_mine) existing.has_mine = true;
      if (!row.auto_noise_suspect) existing.all_noise = false;
      const hr = hotnessMeta(row.hotness).rank;
      if (hr > existing.max_hot_rank) existing.max_hot_rank = hr;
      if ((row.mtime_epoch || 0) > existing.max_mtime) existing.max_mtime = row.mtime_epoch || 0;
      if (!existing.user_ids.includes(row.user_id)) existing.user_ids.push(row.user_id);
      map.set(k, existing);
    }
    return Array.from(map.values()).sort((a, b) => {
      const aCol = a.user_ids.length > 1 ? 1 : 0;
      const bCol = b.user_ids.length > 1 ? 1 : 0;
      if (bCol !== aCol) return bCol - aCol;
      if (b.max_hot_rank !== a.max_hot_rank) return b.max_hot_rank - a.max_hot_rank;
      if (b.max_mtime !== a.max_mtime) return b.max_mtime - a.max_mtime;
      return a.rel_path.localeCompare(b.rel_path);
    });
  }, [files]);

  const collisionGroups = useMemo(
    () => allGroupedFiles.filter((g) => g.user_ids.length > 1 && (showNoise || !g.all_noise)),
    [allGroupedFiles, showNoise],
  );
  const substantiveGroups = useMemo(
    () => allGroupedFiles.filter((g) => showNoise || !g.all_noise),
    [allGroupedFiles, showNoise],
  );
  const myGroups = useMemo(
    () => substantiveGroups.filter((g) => g.has_mine),
    [substantiveGroups],
  );

  const filteredGroups = useMemo(() => {
    const q = search.trim().toLowerCase();
    return substantiveGroups.filter((g) => {
      if (quickMode === "collisions" && g.user_ids.length <= 1) return false;
      if (quickMode === "mine" && !g.has_mine) return false;
      if (repoFilter !== "all" && g.repo_key !== repoFilter) return false;
      if (userFilter !== "all" && !g.user_ids.includes(userFilter)) return false;
      if (!q) return true;
      return (
        g.rel_path.toLowerCase().includes(q) ||
        g.repo_name.toLowerCase().includes(q) ||
        g.entries.some(
          (e) =>
            e.user_id.toLowerCase().includes(q) ||
            (e.display_name || "").toLowerCase().includes(q) ||
            (e.branch || "").toLowerCase().includes(q),
        )
      );
    });
  }, [substantiveGroups, quickMode, repoFilter, userFilter, search]);

  const pagedGroups = filteredGroups.slice(0, visibleCount);
  const remainingCount = Math.max(0, filteredGroups.length - pagedGroups.length);
  const selected = filteredGroups.find((g) => g.key === selectedKey) || filteredGroups[0] || null;
  const conflictNotifs = notifications.filter(
    (n) => String(n.notification?.event_type || "") === "conflict_review_request",
  );
  const noiseCount = summary?.auto_noise_files ?? allGroupedFiles.filter((g) => g.all_noise).length;

  const handleRemove = async (repoKey: string, relPath: string) => {
    setMutating(true);
    try {
      const res = await api.teamChangesMutate({ action: "remove_file", repo_key: repoKey, rel_path: relPath });
      if (res.status === "ok") {
        notify("已从我的改动列表移除该文件", "success");
        tabCache.deletePrefix(`changes:${activeProjectId}:`);
        await load(true);
      } else {
        notify(String(res.error || "操作失败"), "danger");
      }
    } finally {
      setMutating(false);
    }
  };

  const handleAdd = async () => {
    if (!newPath.trim()) return;
    setMutating(true);
    try {
      const targetRepo = newRepoKey.trim() || selected?.repo_key || repos[0]?.repo_key || "manual";
      const targetRepoObj = repos.find((r) => r.repo_key === targetRepo);
      const res = await api.teamChangesMutate({
        action: "add_file",
        project_id: activeProjectId,
        repo_key: targetRepo,
        repo_name: targetRepoObj?.repo_name || selected?.repo_name || targetRepo,
        rel_path: newPath.trim(),
        change_kind: "M",
      });
      if (res.status === "ok") {
        setNewPath("");
        notify("已登记到我的改动列表", "success");
        tabCache.deletePrefix(`changes:${activeProjectId}:`);
        await load(true);
      } else {
        notify(String(res.error || "添加失败"), "danger");
      }
    } finally {
      setMutating(false);
    }
  };

  const handleConflictRespond = async (
    eventKey: string,
    notif: Record<string, unknown>,
    responseMode: string,
  ) => {
    const rememberGrant =
      (responseMode === "excel_diff" || responseMode === "patch") &&
      Boolean(rememberGrantByKey[eventKey]);
    setMutating(true);
    try {
      const res = await api.notificationAction({
        action: "conflict_respond",
        event_key: eventKey,
        review_id: notif.review_id,
        response_mode: responseMode,
        ...(rememberGrant ? { remember_grant: true } : {}),
      });
      if (res.status === "ok") {
        const grantSuffix = rememberGrant ? "（2 小时内同人同文件自动放行）" : "";
        notify(
          responseMode === "excel_diff"
            ? `已零模型秒发 Excel 结构化差异${grantSuffix}`
            : responseMode === "patch"
              ? `已发送本地 Diff 补丁${grantSuffix}`
              : responseMode === "ai_summary"
                ? "已拉起本机 AI 查验并回传摘要"
                : "已响应冲突预审请求",
          "success",
        );
        await refreshNotifications();
      } else if (res.status === "fallback_required") {
        notify(String(res.hint || "表格超限或无法直解，请改用「本机 AI 查验」"), "warning");
      } else {
        notify(String(res.reason || res.error || "响应失败"), "warning");
      }
    } finally {
      setMutating(false);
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
              placeholder="筛选文件名、仓库、成员…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={() => void load(true)} title="刷新全队改动雷达">
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
          </Button>
        </div>

        {/* Quick Mode Filter Tabs */}
        <div className="flex flex-wrap gap-1">
          <button
            type="button"
            onClick={() => setQuickMode("all")}
            className={`px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
              quickMode === "all"
                ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                : "text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
          >
            全部 ({substantiveGroups.length})
          </button>
          <button
            type="button"
            onClick={() => setQuickMode("collisions")}
            className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
              quickMode === "collisions"
                ? "bg-[var(--danger-soft)] text-[var(--danger)] font-medium"
                : collisionGroups.length > 0
                  ? "text-[var(--danger)] hover:bg-[var(--danger-soft)]/60"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
          >
            <AlertTriangle className="w-3 h-3" />
            撞车 ({collisionGroups.length})
          </button>
          <button
            type="button"
            onClick={() => setQuickMode("mine")}
            className={`px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
              quickMode === "mine"
                ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                : "text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
          >
            仅我的 ({myGroups.length})
          </button>
        </div>

        {/* Compact Repo & Member Dropdowns */}
        <div className="grid grid-cols-2 gap-1.5">
          <Select
            value={repoFilter}
            onChange={(e) => setRepoFilter(e.target.value)}
            className="h-8 text-xs"
          >
            <option value="all">全部仓库 ({repos.length})</option>
            {repos.map((r) => (
              <option key={r.repo_key} value={r.repo_key}>
                {r.repo_name} ({r.substantive_count ?? r.file_count ?? 0}
                {(r.overlap_file_count || 0) > 0 ? ` · ${r.overlap_file_count}撞` : ""})
              </option>
            ))}
          </Select>
          <Select
            value={userFilter}
            onChange={(e) => setUserFilter(e.target.value)}
            className="h-8 text-xs"
          >
            <option value="all">全部成员 ({users.length})</option>
            {users.map((u) => (
              <option key={u.user_id} value={u.user_id}>
                {u.display_name || u.user_id} ({u.substantive_file_count ?? u.file_count})
              </option>
            ))}
          </Select>
        </div>

        {/* Scope Toggles */}
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
          <label className="inline-flex items-center gap-1.5 cursor-pointer">
            <input type="checkbox" checked={allRepos} onChange={(e) => setAllRepos(e.target.checked)} />
            跨全部仓库
          </label>
          <label className="inline-flex items-center gap-1.5 cursor-pointer">
            <input type="checkbox" checked={includeStale} onChange={(e) => setIncludeStale(e.target.checked)} />
            含较久未动
          </label>
          {noiseCount > 0 && (
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input type="checkbox" checked={showNoise} onChange={(e) => setShowNoise(e.target.checked)} />
              含噪音 ({noiseCount})
            </label>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loading && files.length === 0 ? (
          <Spinner label="扫描全队活跃改动…" />
        ) : pagedGroups.length === 0 ? (
          <EmptyState
            icon={<GitBranch className="w-8 h-8" />}
            title="当前筛选下无改动文件"
            description={!allRepos ? "可勾选上方「跨全部仓库」查看所有关联仓库改动" : undefined}
          />
        ) : (
          <>
            {pagedGroups.map((g) => {
              const colliding = g.user_ids.length > 1;
              const active = selected?.key === g.key;
              const { fileName, dirName } = splitFilePath(g.rel_path);
              const isHot = g.max_hot_rank === 3;
              return (
                <button
                  key={g.key}
                  type="button"
                  onClick={() => setSelectedKey(g.key)}
                  className={`relative w-full text-left px-4 py-3 cursor-pointer transition-colors ${
                    active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
                  }`}
                >
                  {active && (
                    <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                  )}
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      {isHot && <Flame className="w-3.5 h-3.5 text-orange-400 shrink-0" />}
                      {g.is_excel && <FileSpreadsheet className="w-3.5 h-3.5 text-emerald-400 shrink-0" />}
                      <span className="font-mono text-[13.5px] font-medium text-[var(--text)] truncate">
                        {fileName}
                      </span>
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      {colliding && (
                        <Badge tone="danger">
                          <AlertTriangle className="w-3 h-3" /> {g.user_ids.length} 人撞车
                        </Badge>
                      )}
                      {!colliding && g.has_mine && <Badge tone="accent">我</Badge>}
                    </div>
                  </div>
                  {dirName && (
                    <div className="font-mono text-[11.5px] text-[var(--text-muted)] truncate mt-0.5">
                      {dirName}
                    </div>
                  )}
                  <div className="flex items-center justify-between gap-2 text-xs text-[var(--text-muted)] mt-1.5">
                    <span className="px-1.5 py-0.5 rounded bg-[var(--surface-subtle)] text-[11px] font-mono truncate max-w-[140px]">
                      {g.repo_name}
                    </span>
                    <span className="truncate">
                      {Array.from(new Set(g.entries.map((e) => e.display_name || e.user_id))).join("、")}
                    </span>
                  </div>
                </button>
              );
            })}
            {remainingCount > 0 && (
              <div className="p-3 flex justify-center bg-[var(--sidebar)]">
                <Button size="xs" variant="secondary" onClick={() => setVisibleCount((n) => n + PAGE_SIZE)}>
                  <ChevronDown className="w-3.5 h-3.5" /> 加载更多（剩余 {remainingCount} 个文件）
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    </>
  );

  const rightPane = (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        {/* Clickable 4-Card Radar Summary Strip */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3.5">
          <button
            type="button"
            onClick={() => setQuickMode(quickMode === "collisions" ? "all" : "collisions")}
            className={`text-left rounded-xl border p-4 transition-colors cursor-pointer ${
              quickMode === "collisions"
                ? "border-[var(--danger)] bg-[var(--danger-soft)]/50"
                : "border-[var(--border)] bg-[var(--surface)] hover:border-[var(--danger)]/60"
            }`}
          >
            <div className="text-xs text-[var(--text-muted)]">多人同时修改（撞车）</div>
            <div
              className={`font-mono text-2xl font-semibold mt-1 ${
                collisionGroups.length > 0 ? "text-[var(--danger)]" : "text-[var(--success)]"
              }`}
            >
              {collisionGroups.length}
            </div>
            <div className="text-[11px] text-[var(--text-muted)] mt-1">
              {collisionGroups.length > 0 ? "点击只看撞车文件" : "当前无重叠冲突"}
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setQuickMode("all");
              setRepoFilter("all");
              setUserFilter("all");
            }}
            className="text-left rounded-xl border border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]/60 p-4 transition-colors cursor-pointer"
          >
            <div className="text-xs text-[var(--text-muted)]">活跃改动文件</div>
            <div className="font-mono text-2xl font-semibold mt-1 text-[var(--text)]">
              {substantiveGroups.length}
            </div>
            <div className="text-[11px] text-[var(--text-muted)] mt-1">
              {repos.length} 个仓库{noiseCount > 0 ? ` · 已过滤 ${noiseCount} 噪音` : ""}
            </div>
          </button>

          <button
            type="button"
            onClick={() => setQuickMode(quickMode === "mine" ? "all" : "mine")}
            className={`text-left rounded-xl border p-4 transition-colors cursor-pointer ${
              quickMode === "mine"
                ? "border-[var(--accent)] bg-[var(--accent-soft)]/50"
                : "border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]/60"
            }`}
          >
            <div className="text-xs text-[var(--text-muted)]">我的本地改动</div>
            <div className="font-mono text-2xl font-semibold mt-1 text-[var(--accent)]">{myGroups.length}</div>
            <div className="text-[11px] text-[var(--text-muted)] mt-1">点击只看我的改动</div>
          </button>

          <Card className="p-4">
            <div className="text-xs text-[var(--text-muted)]">待响应冲突预审</div>
            <div
              className={`font-mono text-2xl font-semibold mt-1 ${
                conflictNotifs.length > 0 ? "text-[var(--warning)]" : "text-[var(--text-muted)]"
              }`}
            >
              {conflictNotifs.length}
            </div>
            <div className="text-[11px] text-[var(--text-muted)] mt-1">
              {users.length} 位成员在线同步
            </div>
          </Card>
        </div>

        {/* Active Teammates Filter Strip */}
        {users.length > 0 && (
          <Card className="px-4 py-3 flex flex-wrap items-center gap-2">
            <span className="text-xs font-medium text-[var(--text-muted)] inline-flex items-center gap-1.5 mr-1">
              <Users className="w-3.5 h-3.5" /> 活跃成员：
            </span>
            <button
              type="button"
              onClick={() => setUserFilter("all")}
              className={`px-2.5 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                userFilter === "all"
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "bg-[var(--bg)] border border-[var(--border)] text-[var(--text-secondary)] hover:text-[var(--text)]"
              }`}
            >
              全部
            </button>
            {users.map((u) => {
              const active = userFilter === u.user_id;
              return (
                <button
                  key={u.user_id}
                  type="button"
                  onClick={() => setUserFilter(active ? "all" : u.user_id)}
                  className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                    active
                      ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium border border-[var(--accent)]/40"
                      : "bg-[var(--bg)] border border-[var(--border)] text-[var(--text-secondary)] hover:text-[var(--text)]"
                  }`}
                >
                  <StatusDot tone={u.online ? "success" : "neutral"} />
                  <span>{u.display_name || u.user_id}</span>
                  <span className="font-mono text-[11px] opacity-75">
                    {u.substantive_file_count ?? u.file_count}
                  </span>
                </button>
              );
            })}
          </Card>
        )}

        {/* Pending incoming conflict review requests */}
        {conflictNotifs.length > 0 && (
          <Card className="p-4 border-[var(--danger)]/40 bg-[var(--danger-soft)]/50 space-y-3">
            <div className="text-sm font-semibold text-[var(--danger)] flex items-center gap-2">
              <ShieldAlert className="w-4 h-4" /> 待你响应的冲突预审请求 ({conflictNotifs.length})
            </div>
            {conflictNotifs.map((item) => {
              const n = item.notification;
              const reqName = String(n.requester_display_name || n.requester_user_id || "同事");
              const overlap = Array.isArray(n.files) ? (n.files as string[]) : [];
              return (
                <div
                  key={item.event_key}
                  className="rounded-lg bg-[var(--surface)] border border-[var(--border)] p-4 space-y-2.5"
                >
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-medium text-[var(--text)]">{reqName} 请求对比重叠文件改动</span>
                    <span className="font-mono text-xs text-[var(--text-muted)]">{String(n.review_id || "")}</span>
                  </div>
                  {overlap.length > 0 && (
                    <div className="font-mono text-xs text-[var(--text-muted)]">{overlap.join("、")}</div>
                  )}
                  <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-secondary)] cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={Boolean(rememberGrantByKey[item.event_key])}
                      onChange={(e) =>
                        setRememberGrantByKey((prev) => ({
                          ...prev,
                          [item.event_key]: e.target.checked,
                        }))
                      }
                    />
                    <span>2 小时内免打扰（同人同文件再次预审自动秒发差异，不再弹窗）</span>
                  </label>
                  <div className="flex flex-wrap gap-2 pt-1">
                    {Boolean(n.has_excel) || String(n.recommended_mode || "") === "excel_diff" ? (
                      <Button
                        size="xs"
                        variant="primary"
                        loading={mutating}
                        onClick={() => void handleConflictRespond(item.event_key, n, "excel_diff")}
                      >
                        秒发 Excel 差异（零模型）
                      </Button>
                    ) : (
                      <Button
                        size="xs"
                        variant="primary"
                        loading={mutating}
                        onClick={() => void handleConflictRespond(item.event_key, n, "patch")}
                      >
                        发送本地 Diff 补丁
                      </Button>
                    )}
                    <Button
                      size="xs"
                      variant="secondary"
                      loading={mutating}
                      onClick={() => void handleConflictRespond(item.event_key, n, "ai_summary")}
                    >
                      本机 AI 查验回传
                    </Button>
                    <Button
                      size="xs"
                      variant="ghost"
                      loading={mutating}
                      onClick={() => void handleConflictRespond(item.event_key, n, "declined")}
                    >
                      暂不共享
                    </Button>
                  </div>
                </div>
              );
            })}
          </Card>
        )}

        {/* Selected file detail */}
        {selected ? (
          <Card className="overflow-hidden">
            <div className="px-5 py-4 border-b border-[var(--border)] bg-[var(--surface-subtle)]/50 flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2 mb-1.5">
                  <Badge tone="neutral">{selected.repo_name}</Badge>
                  {selected.is_excel && <Badge tone="success">Excel 配表</Badge>}
                  {selected.user_ids.length > 1 && (
                    <Badge tone="danger">
                      <AlertTriangle className="w-3 h-3" /> {selected.user_ids.length} 人同时修改
                    </Badge>
                  )}
                </div>
                <div className="font-mono text-[15px] font-semibold text-[var(--text)] break-all selectable">
                  {selected.rel_path}
                </div>
              </div>
              <Button
                size="xs"
                variant="ghost"
                onClick={async () => {
                  if (await copyText(selected.rel_path)) notify("文件路径已复制", "success");
                }}
              >
                <Copy className="w-3.5 h-3.5" /> 复制路径
              </Button>
            </div>

            <div className="divide-y divide-[var(--border)]">
              {selected.entries.map((entry, idx) => {
                const hot = hotnessMeta(entry.hotness);
                const name = entry.display_name || entry.user_id;
                return (
                  <div
                    key={`${entry.user_id}-${idx}`}
                    className="px-5 py-4 flex flex-wrap items-center justify-between gap-3"
                  >
                    <div className="flex items-start gap-3 min-w-0">
                      <div className="w-9 h-9 rounded-lg bg-[var(--accent-soft)] border border-[var(--accent)]/25 text-xs font-semibold text-[var(--accent)] flex items-center justify-center shrink-0 mt-0.5">
                        {name.slice(0, 2).toUpperCase()}
                      </div>
                      <div className="min-w-0 space-y-1">
                        <div className="text-[14px] font-medium text-[var(--text)] flex flex-wrap items-center gap-2">
                          <StatusDot tone={entry.online ? "success" : "neutral"} />
                          <span>{name}</span>
                          <span className="font-mono text-xs text-[var(--text-muted)]">{entry.user_id}</span>
                          {entry.change_kind && <Badge tone="neutral">{entry.change_kind}</Badge>}
                          {entry.branch && <Badge tone="accent">{entry.branch}</Badge>}
                          <Badge tone={hot.tone}>{hot.label}</Badge>
                          {entry.auto_noise_suspect && <Badge tone="warning">疑似自动噪音</Badge>}
                        </div>
                        <div className="text-xs text-[var(--text-muted)] font-mono flex flex-wrap items-center gap-x-3 gap-y-0.5">
                          <span>修改时间：{formatEpoch(entry.mtime_epoch, entry.updated_at)}</span>
                          {entry.repo_root && <span className="truncate selectable">{entry.repo_root}</span>}
                        </div>
                        {entry.auto_noise_reason && (
                          <div className="text-xs text-[var(--warning)]">{entry.auto_noise_reason}</div>
                        )}
                      </div>
                    </div>

                    {entry.is_mine && (
                      <Button
                        size="xs"
                        variant="ghost"
                        loading={mutating}
                        onClick={() => void handleRemove(entry.repo_key, entry.rel_path)}
                      >
                        <Trash2 className="w-3.5 h-3.5" /> 移除
                      </Button>
                    )}
                  </div>
                );
              })}
            </div>
          </Card>
        ) : (
          <Card className="p-6">
            <EmptyState icon={<GitBranch className="w-8 h-8" />} title="从左侧选择一个改动文件查看详情" />
          </Card>
        )}

        {/* Collapsible manual add / restore own changed file */}
        <Card className="overflow-hidden">
          <div className="px-5 py-3.5 flex items-center justify-between gap-2 bg-[var(--surface-subtle)]/40">
            <button
              type="button"
              onClick={() => setShowManualAdd((v) => !v)}
              className="inline-flex items-center gap-2 text-sm font-semibold text-[var(--text)] cursor-pointer"
            >
              {showManualAdd ? (
                <ChevronDown className="w-4 h-4 text-[var(--accent)]" />
              ) : (
                <ChevronRight className="w-4 h-4 text-[var(--text-muted)]" />
              )}
              手动登记或恢复我的改动文件
            </button>
            <Button
              size="xs"
              variant="ghost"
              onClick={async () => {
                await api.teamChangesMutate({ action: "restore_suppressed" });
                notify("已恢复被忽略的自动扫描文件", "success");
                tabCache.deletePrefix(`changes:${activeProjectId}:`);
                void load(true);
              }}
            >
              <RotateCcw className="w-3.5 h-3.5" /> 恢复已隐藏项
              {(summary?.suppressed_count || 0) > 0 ? ` (${summary?.suppressed_count})` : ""}
            </Button>
          </div>
          {showManualAdd && (
            <div className="p-5 border-t border-[var(--border)] space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                <Select
                  value={newRepoKey}
                  onChange={(e) => setNewRepoKey(e.target.value)}
                  className="font-mono"
                >
                  <option value="">沿用当前仓库 ({selected?.repo_name || repos[0]?.repo_name || "自动"})</option>
                  {repos.map((r) => (
                    <option key={r.repo_key} value={r.repo_key}>
                      {r.repo_name}
                    </option>
                  ))}
                </Select>
                <Input
                  value={newPath}
                  onChange={(e) => setNewPath(e.target.value)}
                  placeholder="相对路径，如 Lua/Combat/Skill.lua"
                  className="font-mono sm:col-span-2"
                />
              </div>
              <div className="flex justify-end">
                <Button
                  size="sm"
                  variant="secondary"
                  loading={mutating}
                  disabled={!newPath.trim()}
                  onClick={() => void handleAdd()}
                >
                  <Plus className="w-4 h-4" /> 添加到团队改动雷达
                </Button>
              </div>
            </div>
          )}
        </Card>
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="changes" defaultRatio={0.38} left={leftPane} right={rightPane} />;
}

export const changesModule: WorkbenchModule = {
  id: "changes",
  section: "workspace",
  title: "改动文件 & 冲突",
  description: "实时追踪全队 Git 改动、高亮撞车文件并处理冲突预审",
  icon: GitBranch,
  order: 25,
  layout: "split",
  showInRail: true,
  badge: (snap) => (snap.conflictFiles > 0 ? { count: snap.conflictFiles, tone: "danger" } : null),
  component: ChangesView,
};
