import React, { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, RefreshCw, Search, UserCheck, Users } from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner } from "@/components/ui/primitives";
import { pickPreferredQuickAgent } from "@/components/workbench/QuickLaunchPanel";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import { tabCache, useDebouncedValue } from "@/core/cache";
import type { WorkbenchModule } from "@/core/module-types";
import type { WorkspaceItem, WorkspaceMember } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

const KIND_META: Record<string, { label: string; mod: string; tone: "accent" | "success" | "warning" | "neutral" }> = {
  designs: { label: "设计演进", mod: "designs", tone: "accent" },
  docs: { label: "项目知识", mod: "docs", tone: "neutral" },
  methods: { label: "实战流程", mod: "methods", tone: "success" },
};

const PAGE_SIZE = 20;

interface MembersCacheSnapshot {
  members: WorkspaceMember[];
  selectedUser: string;
  items: WorkspaceItem[];
  total: number;
  hasMore: boolean;
  kindCounts: Record<string, number>;
}

function MembersView() {
  const { bootstrap, activeProjectId, projectOverview, dataVersion, openTab, notify } = useWorkbench();
  const [members, setMembers] = useState<WorkspaceMember[]>(projectOverview?.members || []);
  const [launchingRoleplay, setLaunchingRoleplay] = useState(false);
  const [selectedUser, setSelectedUser] = useState("");
  const [kindFilter, setKindFilter] = useState<"all" | "docs" | "designs" | "methods">("all");
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebouncedValue(search, 280);

  const [items, setItems] = useState<WorkspaceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [kindCounts, setKindCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const reqSeqRef = useRef(0);

  useEffect(() => {
    if (projectOverview?.members && projectOverview.members.length > 0 && members.length === 0) {
      setMembers(projectOverview.members);
    }
  }, [projectOverview?.members, members.length]);

  // Reset selected member when switching project
  useEffect(() => {
    setSelectedUser("");
    setKindFilter("all");
    setSearch("");
    setItems([]);
    setMembers(projectOverview?.members || []);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeProjectId]);

  const effectiveUser = selectedUser || members[0]?.user || "";
  const cacheKey = `members:${activeProjectId}:${effectiveUser}:${kindFilter}:${debouncedSearch.trim()}:v${dataVersion}`;

  const loadPage = useCallback(
    async (offset: number, append: boolean, bypassCache = false) => {
      if (!activeProjectId) return;
      if (!append && !bypassCache) {
        const cached = tabCache.get<MembersCacheSnapshot>(cacheKey);
        if (cached) {
          setMembers(cached.members);
          if (!selectedUser && cached.selectedUser) setSelectedUser(cached.selectedUser);
          setItems(cached.items);
          setTotal(cached.total);
          setHasMore(cached.hasMore);
          setKindCounts(cached.kindCounts);
          return;
        }
      }
      const seq = ++reqSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoading(true);
      try {
        const res = await api.teamMembers({
          project: activeProjectId,
          user: effectiveUser,
          kind: kindFilter,
          q: debouncedSearch.trim(),
          offset,
          limit: PAGE_SIZE,
        });
        if (seq !== reqSeqRef.current) return;
        if (res.status === "ok") {
          const nextMembers = res.members?.length ? res.members : members;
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
          const nextHasMore = Boolean(res.has_more);
          const nextCounts = res.kind_counts || {};
          setMembers(nextMembers);
          if (!selectedUser && res.selected_user) setSelectedUser(res.selected_user);
          setItems(deduped);
          setTotal(nextTotal);
          setHasMore(nextHasMore);
          setKindCounts(nextCounts);
          tabCache.set(cacheKey, {
            members: nextMembers,
            selectedUser: res.selected_user || effectiveUser,
            items: deduped,
            total: nextTotal,
            hasMore: nextHasMore,
            kindCounts: nextCounts,
          } satisfies MembersCacheSnapshot);
        }
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [activeProjectId, cacheKey, debouncedSearch, effectiveUser, items, kindFilter, members, selectedUser],
  );

  useEffect(() => {
    void loadPage(0, false, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cacheKey]);

  const current = members.find((m) => m.user === effectiveUser) || members[0] || null;
  const totalAllKinds =
    (kindCounts.docs || 0) + (kindCounts.designs || 0) + (kindCounts.methods || 0) || total;

  const handleLaunchRoleplay = async () => {
    if (!current) return;
    setLaunchingRoleplay(true);
    try {
      const agent = pickPreferredQuickAgent(bootstrap);
      const res = await api.quickLaunch({
        scenario: "roleplay",
        agent,
        project_id: activeProjectId,
        target_id: current.user,
        target_name: current.user,
      });
      if (res.status === "ok") {
        notify(`已拉起 Agent：请 ${current.user} 分身审方案`, "success");
      } else if (res.status === "clipboard_copied" || res.status === "fallback_clipboard") {
        notify(`已复制请 ${current.user} 分身审方案的起手指令到剪贴板`, "success");
      } else {
        notify(res.error || res.reason || "启动失败", "danger");
      }
    } catch (err) {
      notify(`启动失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setLaunchingRoleplay(false);
    }
  };

  const leftPane = (
    <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
      {members.length === 0 ? (
        loading ? <Spinner label="加载项目成员…" /> : <EmptyState icon={<Users className="w-7 h-7" />} title="暂无成员信息" />
      ) : (
        members.map((m) => {
          const active = current?.user === m.user;
          return (
            <button
              key={m.id}
              type="button"
              onClick={() => {
                setSelectedUser(m.user);
                setKindFilter("all");
                setSearch("");
              }}
              className={`relative w-full text-left px-4 py-3.5 flex items-center justify-between gap-2.5 cursor-pointer transition-colors ${
                active ? "bg-[var(--accent-soft)]" : "hover:bg-[var(--surface-hover)]"
              }`}
            >
              {active && (
                <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
              )}
              <div className="flex items-center gap-3 min-w-0">
                <div className="w-8 h-8 rounded-lg bg-[var(--surface-subtle)] border border-[var(--border)] text-xs font-mono font-semibold text-[var(--accent)] flex items-center justify-center shrink-0">
                  {m.user.slice(-2).toUpperCase()}
                </div>
                <div className="min-w-0">
                  <div className="text-[14px] font-medium font-mono text-[var(--text)] truncate">{m.user}</div>
                  <div className="text-xs text-[var(--text-muted)] mt-0.5 truncate">{m.role}</div>
                </div>
              </div>
              {typeof m.item_count === "number" && m.item_count > 0 && (
                <Badge tone="neutral">{m.item_count}</Badge>
              )}
            </button>
          );
        })
      )}
    </div>
  );

  const rightPane = !current ? (
    <EmptyState icon={<Users className="w-8 h-8" />} title="选择一位成员查看近期贡献" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--border)] pb-5">
          <div className="flex items-center gap-3.5">
            <div className="w-11 h-11 rounded-xl bg-[var(--accent-soft)] border border-[var(--accent)]/30 text-sm font-mono font-semibold text-[var(--accent)] flex items-center justify-center shrink-0">
              {current.user.slice(-2).toUpperCase()}
            </div>
            <div>
              <div className="flex items-center gap-2.5">
                <h2 className="text-[21px] font-semibold font-mono text-[var(--text)]">{current.user}</h2>
                <Badge tone="accent">{current.role}</Badge>
              </div>
              <p className="text-[13px] text-[var(--text-muted)] mt-1">
                当前页签按需加载 {totalAllKinds} 条记录
                {kindCounts.docs ? ` · 知识 ${kindCounts.docs}` : ""}
                {kindCounts.designs ? ` · 设计 ${kindCounts.designs}` : ""}
                {kindCounts.methods ? ` · 实战流 ${kindCounts.methods}` : ""}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="secondary"
              loading={launchingRoleplay}
              onClick={() => void handleLaunchRoleplay()}
            >
              <UserCheck className="w-3.5 h-3.5" /> 请 TA 分身审方案
            </Button>
            <div className="relative w-64">
              <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
              <Input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="服务端筛选该成员的条目…"
                className="pl-9 h-8.5"
              />
            </div>
            <Button
              size="xs"
              variant="ghost"
              title="刷新"
              onClick={() => {
                tabCache.deletePrefix(`members:${activeProjectId}:`);
                void loadPage(0, false, true);
              }}
            >
              <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
            </Button>
          </div>
        </div>

        {/* Kind Filter Pills */}
        <div className="flex flex-wrap gap-1.5">
          <button
            type="button"
            onClick={() => setKindFilter("all")}
            className={`px-3 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
              kindFilter === "all"
                ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
          >
            全部 ({totalAllKinds})
          </button>
          {(["docs", "designs", "methods"] as const)
            .filter((k) => (kindCounts[k] || 0) > 0 || kindFilter === k)
            .map((k) => (
              <button
                key={k}
                type="button"
                onClick={() => setKindFilter(k)}
                className={`px-3 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                  kindFilter === k
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {KIND_META[k].label} ({kindCounts[k] || 0})
              </button>
            ))}
        </div>

        {loading && items.length === 0 ? (
          <Spinner label="加载成员贡献…" />
        ) : items.length === 0 ? (
          <EmptyState title="该成员在当前筛选下暂无关联条目" />
        ) : (
          <div className="space-y-3">
            <Card className="divide-y divide-[var(--border)] overflow-hidden">
              {items.map((item) => {
                const meta = KIND_META[item.kind] || { label: item.kind, mod: "docs", tone: "neutral" as const };
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => openTab(meta.mod, { selected: item.id })}
                    className="w-full text-left px-5 py-3.5 hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
                  >
                    <div className="flex items-center justify-between gap-2.5">
                      <div className="flex items-center gap-2 min-w-0">
                        <Badge tone={meta.tone}>{meta.label}</Badge>
                        <span className="text-[14px] font-medium text-[var(--text)] truncate">{item.title}</span>
                      </div>
                      <span className="text-xs font-mono text-[var(--text-muted)] shrink-0">{item.date.slice(5)}</span>
                    </div>
                    <p className="text-[13px] text-[var(--text-muted)] truncate mt-1">{item.text}</p>
                  </button>
                );
              })}
            </Card>

            {hasMore && (
              <div className="flex justify-center pt-1">
                <Button
                  size="sm"
                  variant="secondary"
                  loading={loadingMore}
                  onClick={() => void loadPage(items.length, true, true)}
                >
                  <ChevronDown className="w-4 h-4" /> 加载更多（已显示 {items.length} / {total}）
                </Button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="members" defaultRatio={0.28} left={leftPane} right={rightPane} />;
}

export const membersModule: WorkbenchModule = {
  id: "members",
  section: "knowledge",
  title: "成员与动态",
  description: "查看项目成员角色及每人近期贡献与共享记录",
  icon: Users,
  order: 46,
  layout: "split",
  component: MembersView,
};
