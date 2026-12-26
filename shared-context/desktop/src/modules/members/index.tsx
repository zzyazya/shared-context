import React, { useEffect, useMemo, useState } from "react";
import { ChevronDown, Search, Users } from "lucide-react";
import { Badge, Button, Card, EmptyState, Input } from "@/components/ui/primitives";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

const KIND_META: Record<string, { label: string; mod: string; tone: "accent" | "success" | "warning" | "neutral" }> = {
  work: { label: "工作进度", mod: "work", tone: "warning" },
  designs: { label: "设计演进", mod: "designs", tone: "accent" },
  docs: { label: "项目知识", mod: "docs", tone: "neutral" },
  methods: { label: "个人蒸馏", mod: "methods", tone: "success" },
};

const PAGE_SIZE = 20;

function MembersView() {
  const { workspaceData, openTab } = useWorkbench();
  const members = workspaceData?.members || [];
  const [selectedUser, setSelectedUser] = useState("");
  const [kindFilter, setKindFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE);

  const current = members.find((m) => m.user === selectedUser) || members[0] || null;

  useEffect(() => {
    setVisibleCount(PAGE_SIZE);
    setKindFilter("all");
    setSearch("");
  }, [current?.user]);

  const allMemberItems = useMemo(() => {
    if (!current || !workspaceData?.items) return [];
    return workspaceData.items.filter((i) => i.owner_user_id === current.user);
  }, [current, workspaceData?.items]);

  const kindCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const item of allMemberItems) {
      counts[item.kind] = (counts[item.kind] || 0) + 1;
    }
    return counts;
  }, [allMemberItems]);

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allMemberItems.filter((i) => {
      if (kindFilter !== "all" && i.kind !== kindFilter) return false;
      if (!q) return true;
      return i.title.toLowerCase().includes(q) || i.text.toLowerCase().includes(q);
    });
  }, [allMemberItems, kindFilter, search]);

  const pagedItems = filteredItems.slice(0, visibleCount);
  const remaining = Math.max(0, filteredItems.length - pagedItems.length);

  const leftPane = (
    <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
      {members.length === 0 ? (
        <EmptyState icon={<Users className="w-7 h-7" />} title="暂无成员信息" />
      ) : (
        members.map((m) => {
          const active = current?.user === m.user;
          const count = (workspaceData?.items || []).filter((i) => i.owner_user_id === m.user).length;
          return (
            <button
              key={m.id}
              type="button"
              onClick={() => setSelectedUser(m.user)}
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
              <Badge tone="neutral">{count}</Badge>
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
                共关联 {allMemberItems.length} 条记录
                {kindCounts.docs ? ` · 知识 ${kindCounts.docs}` : ""}
                {kindCounts.designs ? ` · 设计 ${kindCounts.designs}` : ""}
                {kindCounts.methods ? ` · 经验 ${kindCounts.methods}` : ""}
                {kindCounts.work ? ` · 进度 ${kindCounts.work}` : ""}
              </p>
            </div>
          </div>

          <div className="relative w-64">
            <Search className="w-4 h-4 text-[var(--text-muted)] absolute left-2.5 top-2.5" />
            <Input
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setVisibleCount(PAGE_SIZE);
              }}
              placeholder="筛选该成员的条目…"
              className="pl-9 h-8.5"
            />
          </div>
        </div>

        {/* Kind Filter Pills */}
        <div className="flex flex-wrap gap-1.5">
          <button
            type="button"
            onClick={() => {
              setKindFilter("all");
              setVisibleCount(PAGE_SIZE);
            }}
            className={`px-3 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
              kindFilter === "all"
                ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text)]"
            }`}
          >
            全部 ({allMemberItems.length})
          </button>
          {(["docs", "designs", "methods", "work"] as const)
            .filter((k) => (kindCounts[k] || 0) > 0)
            .map((k) => (
              <button
                key={k}
                type="button"
                onClick={() => {
                  setKindFilter(k);
                  setVisibleCount(PAGE_SIZE);
                }}
                className={`px-3 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                  kindFilter === k
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "bg-[var(--surface)] border border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {KIND_META[k].label} ({kindCounts[k]})
              </button>
            ))}
        </div>

        {pagedItems.length === 0 ? (
          <EmptyState title="该成员在当前筛选下暂无关联条目" />
        ) : (
          <div className="space-y-3">
            <Card className="divide-y divide-[var(--border)] overflow-hidden">
              {pagedItems.map((item) => {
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

            {remaining > 0 && (
              <div className="flex justify-center pt-1">
                <Button size="sm" variant="secondary" onClick={() => setVisibleCount((n) => n + PAGE_SIZE)}>
                  <ChevronDown className="w-4 h-4" /> 加载更多（剩余 {remaining} 条）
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
