import React, { useCallback, useEffect, useRef, useState } from "react";

interface SplitWorkspaceProps {
  storageKey: string;
  defaultRatio?: number;
  minLeftPx?: number;
  minRightPx?: number;
  left: React.ReactNode;
  right: React.ReactNode;
}

export function SplitWorkspace({
  storageKey,
  defaultRatio = 0.36,
  minLeftPx = 260,
  minRightPx = 360,
  left,
  right,
}: SplitWorkspaceProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [ratio, setRatio] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem(`sc_split_${storageKey}`));
      if (Number.isFinite(saved) && saved >= 0.2 && saved <= 0.72) return saved;
    } catch {
      // ignore
    }
    return defaultRatio;
  });
  const draggingRef = useRef(false);

  const onMouseDown = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    draggingRef.current = true;
    document.body.style.cursor = "col-resize";
  }, []);

  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      if (!draggingRef.current || !containerRef.current) return;
      const rect = containerRef.current.getBoundingClientRect();
      if (rect.width <= 0) return;
      const clampedX = Math.max(minLeftPx, Math.min(rect.width - minRightPx, e.clientX - rect.left));
      const next = clampedX / rect.width;
      setRatio(next);
      try {
        localStorage.setItem(`sc_split_${storageKey}`, next.toFixed(4));
      } catch {
        // ignore
      }
    };
    const onUp = () => {
      if (!draggingRef.current) return;
      draggingRef.current = false;
      document.body.style.cursor = "";
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [minLeftPx, minRightPx, storageKey]);

  return (
    <div ref={containerRef} className="flex h-full w-full min-h-0 min-w-0 overflow-hidden">
      <div
        style={{ width: `${(ratio * 100).toFixed(2)}%` }}
        className="flex flex-col min-w-0 h-full overflow-hidden bg-[var(--sidebar)] border-r border-[var(--border)] shrink-0"
      >
        {left}
      </div>
      <div
        onMouseDown={onMouseDown}
        title="拖拽调整分栏宽度"
        className="w-1 shrink-0 cursor-col-resize bg-transparent hover:bg-[var(--accent)]/60 transition-colors"
      />
      <div className="flex-1 flex flex-col min-w-0 h-full overflow-hidden bg-[var(--bg)]">
        {right}
      </div>
    </div>
  );
}
