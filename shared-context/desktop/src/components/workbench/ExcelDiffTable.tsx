import React, { useState } from "react";
import { ArrowRight, FileSpreadsheet } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import type { ExcelDiffSheet } from "@/core/types";

export function ExcelDiffTable({
  fileName,
  sheets,
  markdown,
}: {
  fileName: string;
  sheets: ExcelDiffSheet[];
  markdown: string;
}) {
  const [activeSheetIdx, setActiveSheetIdx] = useState(0);
  const [showRaw, setShowRaw] = useState(false);
  const current = sheets[activeSheetIdx] || sheets[0];

  return (
    <div className="rounded-md border border-[var(--border)] bg-[var(--surface)] overflow-hidden">
      <div className="flex items-center justify-between gap-2 px-3 py-2 border-b border-[var(--border)] bg-[var(--surface-subtle)]/70">
        <div className="flex items-center gap-2 min-w-0">
          <FileSpreadsheet className="w-3.5 h-3.5 text-[var(--success)] shrink-0" />
          <span className="text-xs font-mono font-medium truncate selectable">{fileName}</span>
          <Badge tone="neutral">{sheets.length} Sheet</Badge>
        </div>
        <Button size="xs" variant="ghost" onClick={() => setShowRaw((v) => !v)}>
          {showRaw ? "表格视图" : "原始 Markdown"}
        </Button>
      </div>

      {showRaw || !current ? (
        <pre className="p-3 text-[11.5px] font-mono overflow-x-auto max-h-[380px] overflow-y-auto whitespace-pre-wrap text-[var(--text-secondary)] bg-[var(--bg)] selectable">
          {markdown}
        </pre>
      ) : (
        <div>
          {sheets.length > 1 && (
            <div className="flex items-center gap-1 px-2.5 py-1.5 border-b border-[var(--border)] bg-[var(--sidebar)] overflow-x-auto">
              {sheets.map((s, idx) => (
                <button
                  key={`${s.name}-${idx}`}
                  type="button"
                  onClick={() => setActiveSheetIdx(idx)}
                  className={`px-2 py-1 rounded text-[11px] font-medium cursor-pointer transition-colors ${
                    idx === activeSheetIdx
                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "text-[var(--text-muted)] hover:text-[var(--text)]"
                  }`}
                >
                  {s.name}
                </button>
              ))}
            </div>
          )}

          <div className="px-3 py-2 border-b border-[var(--border)] flex flex-wrap items-center gap-2 bg-[var(--surface)]">
            <span className="text-xs font-semibold font-mono">{current.name}</span>
            {current.summary && <span className="text-[11px] text-[var(--text-muted)]">{current.summary}</span>}
          </div>

          {current.notes.length > 0 && (
            <div className="px-3 py-1.5 bg-[var(--warning-soft)] text-[var(--warning)] text-[11px] border-b border-[var(--border)]">
              {current.notes.map((n, i) => (
                <div key={i}>{n}</div>
              ))}
            </div>
          )}

          <div className="divide-y divide-[var(--border)] max-h-[420px] overflow-y-auto">
            {current.rows.length === 0 ? (
              <div className="px-3 py-4 text-xs text-[var(--text-muted)]">无具体单元格变更行</div>
            ) : (
              current.rows.map((row, rIdx) => {
                const rowTone =
                  row.kind === "added"
                    ? "bg-[var(--diff-add-bg)]/50"
                    : row.kind === "deleted"
                      ? "bg-[var(--diff-del-bg)]/50"
                      : "";
                const badgeTone =
                  row.kind === "added"
                    ? "success"
                    : row.kind === "deleted"
                      ? "danger"
                      : "warning";
                const tag = row.kind === "added" ? "+ 新增" : row.kind === "deleted" ? "- 删除" : "~ 修改";

                return (
                  <div key={rIdx} className={`px-4 py-3 text-[13px] ${rowTone} selectable`}>
                    <div className="flex items-center gap-2 mb-2">
                      <Badge tone={badgeTone}>{tag}</Badge>
                      <span className="font-mono text-xs font-semibold text-[var(--text)]">
                        {row.label}
                      </span>
                    </div>
                    <div className="flex flex-wrap gap-2">
                      {row.cells.map((cell, cIdx) => (
                        <div
                          key={cIdx}
                          className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-[var(--border)] bg-[var(--bg)] font-mono text-xs"
                        >
                          {cell.column && (
                            <span className="text-[var(--text-muted)]">{cell.column}:</span>
                          )}
                          {row.kind === "modified" ? (
                            <>
                              <span className="line-through text-[var(--danger)] opacity-85">
                                {cell.old_value || "(空)"}
                              </span>
                              <ArrowRight className="w-3 h-3 text-[var(--text-muted)] shrink-0" />
                              <span className="text-[var(--success)] font-medium">
                                {cell.new_value || "(空)"}
                              </span>
                            </>
                          ) : row.kind === "deleted" ? (
                            <span className="line-through text-[var(--danger)]">{cell.old_value}</span>
                          ) : (
                            <span className="text-[var(--success)]">{cell.new_value}</span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}
