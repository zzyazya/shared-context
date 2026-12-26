import React from "react";
import { AlertTriangle, X } from "lucide-react";
import { Button } from "@/components/ui/primitives";

export function ConfirmDangerDialog({
  open,
  title,
  description,
  details,
  confirmLabel = "确认执行",
  busy = false,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  title: string;
  description: string;
  details?: string[];
  confirmLabel?: string;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-[2px] p-4">
      <div className="w-full max-w-lg rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] shadow-2xl overflow-hidden">
        <div className="flex items-center justify-between px-4 py-3 border-b border-[var(--border)]">
          <div className="flex items-center gap-2 text-[var(--danger)]">
            <AlertTriangle className="w-4 h-4" />
            <span className="text-sm font-semibold">{title}</span>
          </div>
          <button
            type="button"
            onClick={onCancel}
            className="text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="p-4 space-y-3">
          <p className="text-xs text-[var(--text-secondary)] leading-relaxed">{description}</p>
          {details && details.length > 0 && (
            <div className="rounded-md bg-[var(--bg)] border border-[var(--border)] p-2.5 max-h-48 overflow-y-auto font-mono text-[11px] text-[var(--text-muted)] space-y-1 selectable">
              {details.map((line, i) => (
                <div key={i}>{line}</div>
              ))}
            </div>
          )}
        </div>
        <div className="flex items-center justify-end gap-2 px-4 py-3 border-t border-[var(--border)] bg-[var(--surface-subtle)]/40">
          <Button variant="ghost" onClick={onCancel} disabled={busy}>
            取消
          </Button>
          <Button variant="danger" onClick={onConfirm} loading={busy}>
            {confirmLabel}
          </Button>
        </div>
      </div>
    </div>
  );
}
