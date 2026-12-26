import React, { useEffect, useMemo, useState } from "react";
import { CheckCircle2, Compass, Lightbulb, RefreshCw, Search, Sparkles, XCircle } from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner } from "@/components/ui/primitives";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

const CONTEXT_LABELS: Record<string, string> = {
  technology: "技术实践",
  product: "产品玩法",
  production_collaboration: "生产协作",
};

function MethodsView({ tab }: ModuleViewProps) {
  const { workspaceData, loadingWorkspace, activeProjectId, refreshWorkspace, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const [contextFilter, setContextFilter] = useState("all");
  const [mineOnly, setMineOnly] = useState(false);
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");
  const [acting, setActing] = useState(false);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const allMethods = useMemo(
    () => (workspaceData?.items || []).filter((i) => i.kind === "methods" && (!mineOnly || i.is_owner)),
    [workspaceData?.items, mineOnly],
  );

  const contexts = useMemo(() => {
    const map = new Map<string, number>();
    for (const m of allMethods) {
      const c = m.context || "other";
      map.set(c, (map.get(c) || 0) + 1);
    }
    return Array.from(map.entries());
  }, [allMethods]);

  const items = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allMethods.filter((i) => {
      if (contextFilter !== "all" && (i.context || "other") !== contextFilter) return false;
      if (!q) return true;
      return (
        i.title.toLowerCase().includes(q) ||
        i.text.toLowerCase().includes(q) ||
        (i.advice || "").toLowerCase().includes(q) ||
        i.owner_user_id.toLowerCase().includes(q)
      );
    });
  }, [allMethods, contextFilter, search]);

  const selected = items.find((i) => i.id === selectedId) || items[0] || null;

  const runAction = async (action: "confirm" | "revoke") => {
    if (!selected || !activeProjectId) return;
    setActing(true);
    try {
      const res = await api.teamMethodsAction({
        project_id: activeProjectId,
        item_id: selected.id,
        canonical_resource_id: selected.canonical_resource_id,
        action,
      });
      if (res.status === "ok") {
        notify(action === "confirm" ? "已确认正式共享该方法卡" : "已撤回共享该方法卡", "success");
        await refreshWorkspace();
      } else {
        notify(String(res.error || "操作失败"), "danger");
      }
    } finally {
      setActing(false);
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
              placeholder="搜索个人蒸馏方法卡…"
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
              className={`px-2 py-0.5 rounded-md text-xs cursor-pointer ${
                contextFilter === "all"
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              全部 ({allMethods.length})
            </button>
            {contexts.map(([ctx, count]) => (
              <button
                key={ctx}
                type="button"
                onClick={() => setContextFilter(ctx)}
                className={`px-2 py-0.5 rounded-md text-xs cursor-pointer ${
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
            <input type="checkbox" checked={mineOnly} onChange={(e) => setMineOnly(e.target.checked)} />
            仅我的
          </label>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loadingWorkspace && items.length === 0 ? (
          <Spinner label="加载个人蒸馏经验…" />
        ) : items.length === 0 ? (
          <EmptyState icon={<Sparkles className="w-8 h-8" />} title="暂无共享经验卡片" />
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
                  <Badge tone={item.inferred ? "warning" : "success"}>
                    {item.inferred ? "AI 提炼" : "已确认"}
                  </Badge>
                </div>
                <div className="text-xs text-[var(--text-muted)] mt-1 flex items-center justify-between">
                  <span>{item.owner_user_id} · {CONTEXT_LABELS[item.context || ""] || item.context}</span>
                  <span className="font-mono">{item.date.slice(5)}</span>
                </div>
              </button>
            );
          })
        )}
      </div>
    </>
  );

  const rightPane = !selected ? (
    <EmptyState icon={<Sparkles className="w-8 h-8" />} title="选择一张共享方法卡查看详情" />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] pb-5">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 mb-2">
              <Badge tone={selected.inferred ? "warning" : "success"}>
                {selected.inferred ? "AI 提炼待确认" : "作者已确认"}
              </Badge>
              <Badge tone="neutral">{CONTEXT_LABELS[selected.context || ""] || selected.context || "共享经验"}</Badge>
              <span className="text-xs font-mono text-[var(--text-muted)]">
                作者：{selected.owner_user_id} · {selected.date}
              </span>
            </div>
            <h2 className="text-[22px] font-semibold text-[var(--text)] selectable leading-snug">{selected.title}</h2>
          </div>
          {selected.is_owner && (
            <div className="flex items-center gap-2">
              {selected.inferred && (
                <Button size="sm" variant="primary" loading={acting} onClick={() => void runAction("confirm")}>
                  <CheckCircle2 className="w-4 h-4" /> 确认正式共享
                </Button>
              )}
              <Button size="sm" variant="danger" loading={acting} onClick={() => void runAction("revoke")}>
                <XCircle className="w-4 h-4" /> 撤回共享
              </Button>
            </div>
          )}
        </div>

        <Card className="p-6 space-y-3">
          <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text)]">
            <Compass className="w-4 h-4 text-[var(--accent)]" /> 核心做法与适用原则
          </div>
          <MarkdownReader content={selected.text} showToc={false} showModeToggle={false} compact />
        </Card>

        {selected.advice && (
          <Card className="p-6 space-y-3 border-[var(--accent)]/30 bg-[var(--accent-soft)]/25">
            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text)]">
              <Lightbulb className="w-4 h-4 text-amber-400" /> 个人特色经验 / 踩坑差异点
            </div>
            <MarkdownReader content={selected.advice} showToc={false} showModeToggle={false} compact />
          </Card>
        )}
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="methods" defaultRatio={0.34} left={leftPane} right={rightPane} />;
}

export const methodsModule: WorkbenchModule = {
  id: "methods",
  section: "knowledge",
  title: "个人蒸馏",
  description: "查看团队共享方法卡片，作者本人一键确认或撤回",
  icon: Sparkles,
  order: 42,
  layout: "split",
  component: MethodsView,
};
