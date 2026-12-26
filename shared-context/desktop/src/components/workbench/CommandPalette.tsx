import React, { useEffect, useMemo, useRef, useState } from "react";
import { Command, Search, SunMoon, RefreshCw } from "lucide-react";
import { moduleRegistry } from "@/core/module-registry";
import { useWorkbench } from "@/core/workbench-context";

interface PaletteItem {
  id: string;
  group: string;
  title: string;
  subtitle?: string;
  keywords: string;
  run: () => void;
}

export function CommandPalette() {
  const {
    commandPaletteOpen,
    setCommandPaletteOpen,
    capabilities,
    workspaceData,
    openTab,
    toggleTheme,
    refreshAll,
    actionContext,
  } = useWorkbench();
  const [query, setQuery] = useState("");
  const [selectedIdx, setSelectedIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (commandPaletteOpen) {
      setQuery("");
      setSelectedIdx(0);
      setTimeout(() => inputRef.current?.focus(), 10);
    }
  }, [commandPaletteOpen]);

  const items = useMemo<PaletteItem[]>(() => {
    const list: PaletteItem[] = [];

    // 1. All visible registered modules
    for (const mod of moduleRegistry.visible(capabilities)) {
      list.push({
        id: `mod:${mod.id}`,
        group: "打开模块",
        title: mod.title,
        subtitle: mod.description,
        keywords: `${mod.id} ${mod.title} ${mod.description || ""}`.toLowerCase(),
        run: () => openTab(mod.id),
      });
    }

    // 2. Module-contributed commands
    for (const { moduleId, command } of moduleRegistry.commands(capabilities)) {
      list.push({
        id: `cmd:${moduleId}:${command.id}`,
        group: "快捷命令",
        title: command.title,
        subtitle: command.subtitle,
        keywords: `${command.title} ${(command.keywords || []).join(" ")}`.toLowerCase(),
        run: () => void command.run(actionContext),
      });
    }

    // 3. Global commands
    list.push({
      id: "global:theme",
      group: "快捷命令",
      title: "切换深色 / 浅色外观主题",
      subtitle: "Toggle Dark / Light Theme",
      keywords: "theme dark light 主题 深色 浅色",
      run: () => toggleTheme(),
    });
    list.push({
      id: "global:refresh",
      group: "快捷命令",
      title: "立即刷新全部工作台数据",
      subtitle: "重新拉取服务状态、收件箱与当前项目资料",
      keywords: "refresh reload 刷新 同步",
      run: () => void refreshAll(),
    });

    // 4. Current workspace items (top 30)
    if (workspaceData?.items) {
      const kindToModule: Record<string, string> = {
        work: "work",
        designs: "designs",
        docs: "docs",
        methods: "methods",
      };
      for (const item of workspaceData.items.slice(0, 60)) {
        const modId = kindToModule[item.kind];
        if (!modId) continue;
        list.push({
          id: `item:${item.id}`,
          group: `当前项目 · ${workspaceData.name}`,
          title: item.title,
          subtitle: item.text.slice(0, 80),
          keywords: `${item.title} ${item.text} ${item.context || ""}`.toLowerCase(),
          run: () => openTab(modId, { selected: item.id }),
        });
      }
    }
    return list;
  }, [capabilities, workspaceData, openTab, toggleTheme, refreshAll, actionContext]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items.slice(0, 18);
    return items.filter((item) => item.keywords.includes(q) || item.title.toLowerCase().includes(q)).slice(0, 24);
  }, [items, query]);

  if (!commandPaletteOpen) return null;

  const execute = (item: PaletteItem | undefined) => {
    if (!item) return;
    setCommandPaletteOpen(false);
    item.run();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center pt-[12vh] bg-black/55 backdrop-blur-[2px] p-4"
      onClick={() => setCommandPaletteOpen(false)}
    >
      <div
        className="w-full max-w-xl rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] shadow-2xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-3 px-4 py-3 border-b border-[var(--border)]">
          <Search className="w-4 h-4 text-[var(--text-muted)] shrink-0" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelectedIdx(0);
            }}
            onKeyDown={(e) => {
              if (e.key === "Escape") setCommandPaletteOpen(false);
              else if (e.key === "ArrowDown") {
                e.preventDefault();
                setSelectedIdx((i) => Math.min(filtered.length - 1, i + 1));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setSelectedIdx((i) => Math.max(0, i - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                execute(filtered[selectedIdx]);
              }
            }}
            placeholder="搜索模块、项目知识、设计演进、工作项或快捷命令……"
            className="flex-1 bg-transparent text-sm text-[var(--text)] placeholder:text-[var(--text-muted)] focus:outline-none selectable"
          />
          <kbd className="px-1.5 py-0.5 text-[11px] rounded border border-[var(--border)] text-[var(--text-muted)] font-mono">
            ESC
          </kbd>
        </div>

        <div className="max-h-96 overflow-y-auto py-1.5">
          {filtered.length === 0 ? (
            <div className="py-10 text-center text-sm text-[var(--text-muted)]">未找到匹配项</div>
          ) : (
            filtered.map((item, idx) => (
              <button
                key={item.id}
                type="button"
                onMouseEnter={() => setSelectedIdx(idx)}
                onClick={() => execute(item)}
                className={`w-full px-4 py-2.5 flex items-center justify-between gap-3 text-left cursor-pointer ${
                  idx === selectedIdx ? "bg-[var(--accent-soft)] text-[var(--text)]" : "text-[var(--text-secondary)]"
                }`}
              >
                <div className="min-w-0">
                  <div className="text-[13.5px] font-medium truncate text-[var(--text)]">{item.title}</div>
                  {item.subtitle && (
                    <div className="text-xs text-[var(--text-muted)] truncate mt-0.5">{item.subtitle}</div>
                  )}
                </div>
                <span className="text-[11px] px-2 py-0.5 rounded bg-[var(--surface-subtle)] text-[var(--text-muted)] shrink-0">
                  {item.group}
                </span>
              </button>
            ))
          )}
        </div>
        <div className="px-3.5 py-2 border-t border-[var(--border)] bg-[var(--sidebar)] flex items-center justify-between text-[11px] text-[var(--text-muted)]">
          <span className="inline-flex items-center gap-1">
            <Command className="w-3 h-3" /> ↑↓ 选择 · Enter 打开
          </span>
          <div className="flex items-center gap-3">
            <span className="inline-flex items-center gap-1"><SunMoon className="w-3 h-3" /> 深/浅主题</span>
            <span className="inline-flex items-center gap-1"><RefreshCw className="w-3 h-3" /> 刷新数据</span>
          </div>
        </div>
      </div>
    </div>
  );
}
