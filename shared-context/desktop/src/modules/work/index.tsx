import React, { useEffect, useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, FileText, ListTodo, RefreshCw, Search } from "lucide-react";
import { Badge, Button, Card, EmptyState, Input, Spinner } from "@/components/ui/primitives";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SplitWorkspace } from "@/components/workbench/SplitWorkspace";
import { api } from "@/core/api";
import type { ModuleViewProps, WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

function WorkView({ tab }: ModuleViewProps) {
  const { workspaceData, loadingWorkspace, activeProjectId, refreshWorkspace, notify } = useWorkbench();
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [selectedId, setSelectedId] = useState(tab.params?.selected || "");
  const [sourceText, setSourceText] = useState("");
  const [loadingSource, setLoadingSource] = useState(false);

  useEffect(() => {
    if (tab.params?.selected) setSelectedId(tab.params.selected);
  }, [tab.params?.selected]);

  const allWork = useMemo(
    () => (workspaceData?.items || []).filter((item) => item.kind === "work"),
    [workspaceData?.items],
  );

  const items = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allWork.filter((item) => {
      if (statusFilter === "blocked" && item.status !== "已阻塞" && !item.blocker) return false;
      if (statusFilter === "in_progress" && item.status !== "进行中") return false;
      if (statusFilter === "verify" && item.status !== "待验证") return false;
      if (statusFilter === "done" && item.status !== "已完成") return false;
      if (!q) return true;
      return (
        item.title.toLowerCase().includes(q) ||
        item.text.toLowerCase().includes(q) ||
        (item.blocker || "").toLowerCase().includes(q)
      );
    });
  }, [allWork, search, statusFilter]);

  const selected = items.find((i) => i.id === selectedId) || items[0] || null;

  useEffect(() => {
    setSourceText("");
    if (!selected || selected.source_format !== "text" || !activeProjectId) return;
    setLoadingSource(true);
    void api
      .teamSource(activeProjectId, selected.id)
      .then((res) => {
        if (res.status === "ok" && res.content) setSourceText(res.content);
      })
      .finally(() => setLoadingSource(false));
  }, [selected?.id, selected?.source_format, activeProjectId]);

  const statusTone = (status?: string) => {
    if (status === "已阻塞" || status === "验证未通过") return "danger" as const;
    if (status === "待验证") return "warning" as const;
    if (status === "已完成") return "success" as const;
    if (status === "进行中") return "accent" as const;
    return "neutral" as const;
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
              placeholder="搜索工作包、特性、阻塞…"
              className="pl-9 h-8.5"
            />
          </div>
          <Button size="xs" variant="ghost" onClick={() => void refreshWorkspace()} title="刷新">
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>
        <div className="flex flex-wrap gap-1">
          {[
            ["all", `全部 (${allWork.length})`],
            ["in_progress", "进行中"],
            ["blocked", "阻塞"],
            ["verify", "待验证"],
            ["done", "已完成"],
          ].map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setStatusFilter(key)}
              className={`px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
                statusFilter === key
                  ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                  : "text-[var(--text-muted)] hover:text-[var(--text)]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-[var(--border)]">
        {loadingWorkspace && items.length === 0 ? (
          <Spinner label="加载工作进度…" />
        ) : items.length === 0 ? (
          <EmptyState
            icon={<ListTodo className="w-8 h-8" />}
            title="暂无匹配工作项"
            description="当成员通过 AI 上报特性进度、阻塞或待验收项时会实时汇总到此处。"
          />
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
                  <Badge tone={statusTone(item.status)}>{item.status || "未标注"}</Badge>
                </div>
                <div className="flex items-center justify-between gap-2 text-xs text-[var(--text-muted)] mt-1.5">
                  <span>{item.context} · {item.owner_user_id}</span>
                  <span className="font-mono">{item.date.slice(5)}</span>
                </div>
                {item.blocker && (
                  <div className="text-xs text-[var(--danger)] mt-1.5 truncate">
                    阻塞：{item.blocker}
                  </div>
                )}
              </button>
            );
          })
        )}
      </div>
    </>
  );

  const rightPane = !selected ? (
    <EmptyState
      icon={<ListTodo className="w-8 h-8" />}
      title="选择一项工作进度查看详情"
      description={
        allWork.length === 0
          ? `当前项目（${workspaceData?.name || "未选择"}）尚未上报工作进度项；可在左上角切换其他项目，或通过 Agent 的 update_project_progress 工具上报进展。`
          : "在左侧列表中点击任意工作项以查看阻塞说明和完整记录。"
      }
    />
  ) : (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-5 pb-12">
        <div className="border-b border-[var(--border)] pb-5">
          <div className="flex flex-wrap items-center gap-2 mb-2">
            <Badge tone={statusTone(selected.status)}>{selected.status || "未标注"}</Badge>
            <Badge tone="neutral">{selected.context}</Badge>
            <span className="text-xs text-[var(--text-muted)]">
              负责人：{selected.owner_user_id} · 更新于 {selected.date}
            </span>
          </div>
          <h2 className="text-[22px] font-semibold text-[var(--text)] selectable">{selected.title}</h2>
        </div>

        {selected.blocker && (
          <Card className="p-5 border-[var(--danger)]/40 bg-[var(--danger-soft)]/50">
            <div className="text-sm font-semibold text-[var(--danger)] flex items-center gap-2 mb-2">
              <AlertTriangle className="w-4 h-4" /> 当前阻塞
            </div>
            <MarkdownReader content={selected.blocker} showToc={false} showModeToggle={false} compact />
          </Card>
        )}

        <Card className="p-6">
          <div className="text-sm font-semibold text-[var(--text)] mb-3 flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 text-[var(--accent)]" /> 进展摘要
          </div>
          <MarkdownReader content={selected.text || "（暂无摘要）"} showToc={false} showModeToggle={false} compact />
        </Card>

        {selected.source_format === "text" && (
          <Card className="p-6">
            <div className="text-sm font-semibold text-[var(--text)] mb-3 flex items-center gap-2">
              <FileText className="w-4 h-4 text-[var(--accent)]" /> 完整工作包记录
            </div>
            {loadingSource ? (
              <Spinner label="读取工作包全文…" />
            ) : sourceText ? (
              <MarkdownReader content={sourceText} onCopied={() => notify("代码已复制", "success")} />
            ) : (
              <div className="text-sm text-[var(--text-muted)]">暂无额外全文内容</div>
            )}
          </Card>
        )}
      </div>
    </div>
  );

  return <SplitWorkspace storageKey="work" defaultRatio={0.34} left={leftPane} right={rightPane} />;
}

export const workModule: WorkbenchModule = {
  id: "work",
  section: "workspace",
  title: "工作进度",
  description: "查看公共项目的特性、工作包、阻塞与待验收边界",
  icon: ListTodo,
  order: 30,
  layout: "split",
  component: WorkView,
};
