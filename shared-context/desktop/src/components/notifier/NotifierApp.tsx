import React, { useCallback, useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  ArrowUpRight,
  Check,
  ChevronLeft,
  ChevronRight,
  FileDiff,
  Inbox,
  MessageSquareReply,
  ShieldAlert,
  X,
} from "lucide-react";

interface PopupNotification {
  event_key: string;
  event_type: string;
  target_module: string;
  selected_id: string;
  sender: string;
  tag: string;
  tone: string;
  title: string;
  summary: string;
  meta: string;
  timestamp: string;
  collaboration_mode: string;
  is_preview: boolean;
  raw_notification: Record<string, unknown>;
}

interface NotifierStatePayload {
  items: PopupNotification[];
  theme: "dark" | "light";
}

function applyThemeClass(theme: string) {
  const root = document.documentElement;
  if (theme === "light") {
    root.classList.remove("dark");
  } else {
    root.classList.add("dark");
  }
}

export function NotifierApp() {
  const [items, setItems] = useState<PopupNotification[]>([]);
  const [index, setIndex] = useState(0);
  const [acking, setAcking] = useState(false);
  const cardRef = useRef<HTMLDivElement>(null);

  const syncState = useCallback((payload: NotifierStatePayload) => {
    applyThemeClass(payload.theme || "dark");
    const next = Array.isArray(payload.items) ? payload.items : [];
    setItems(next);
    setIndex((cur) => (next.length === 0 ? 0 : Math.min(cur, next.length - 1)));
  }, []);

  useEffect(() => {
    let active = true;
    void invoke<NotifierStatePayload>("notifier_get_state")
      .then((res) => {
        if (active && res) syncState(res);
      })
      .catch(() => {});

    let unlistenState: (() => void) | undefined;
    let unlistenTheme: (() => void) | undefined;
    void listen<NotifierStatePayload>("notifier-state", (ev) => {
      if (active && ev.payload) syncState(ev.payload);
    }).then((fn) => {
      unlistenState = fn;
    });
    void listen<{ theme: string }>("notifier-theme", (ev) => {
      if (active && ev.payload?.theme) applyThemeClass(ev.payload.theme);
    }).then((fn) => {
      unlistenTheme = fn;
    });

    return () => {
      active = false;
      unlistenState?.();
      unlistenTheme?.();
    };
  }, [syncState]);

  const card = items[index] || items[0] || null;

  // Auto-resize floating window height cleanly to exact card height (zero clipping or dead space)
  useEffect(() => {
    const el = cardRef.current;
    if (!el || !card) return;
    const notifySize = () => {
      const h = Math.ceil(el.getBoundingClientRect().height);
      if (h >= 160 && h <= 420) {
        void invoke("notifier_resize", { height: h }).catch(() => {});
      }
    };
    notifySize();
    const obs = new ResizeObserver(notifySize);
    obs.observe(el);
    return () => obs.disconnect();
  }, [card?.event_key, items.length]);

  // Escape key dismisses current card
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && card) {
        void invoke("notifier_dismiss", { eventKey: card.event_key });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [card]);

  if (!card) {
    return <div className="h-screen w-screen bg-[var(--surface)]" />;
  }

  const openInWorkbench = () => {
    void invoke("notifier_open_in_workbench", {
      moduleId: card.target_module || "inbox",
      selectedId: card.selected_id || null,
      eventKey: card.event_key,
    });
  };

  const dismissCurrent = (e?: React.MouseEvent) => {
    e?.stopPropagation();
    void invoke("notifier_dismiss", { eventKey: card.event_key });
  };

  const quickAck = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (card.is_preview || !card.selected_id || card.target_module !== "inbox") {
      dismissCurrent();
      return;
    }
    setAcking(true);
    try {
      await invoke("sidecar_request", {
        method: "POST",
        path: "/desktop/team/inbox/status",
        body: { handoff_id: card.selected_id, status: "acknowledged" },
      });
    } catch {
      // still dismiss locally
    } finally {
      setAcking(false);
      dismissCurrent();
    }
  };

  const accentBar =
    card.tone === "warning"
      ? "from-amber-400 via-orange-400 to-amber-500"
      : card.tone === "success"
        ? "from-emerald-400 via-teal-400 to-emerald-500"
        : card.tone === "danger"
          ? "from-rose-400 via-red-400 to-rose-500"
          : "from-indigo-500 via-violet-500 to-sky-500";

  const badgeStyle =
    card.tone === "warning"
      ? "bg-[var(--warning-soft)] text-[var(--warning)]"
      : card.tone === "success"
        ? "bg-[var(--success-soft)] text-[var(--success)]"
        : card.tone === "danger"
          ? "bg-[var(--danger-soft)] text-[var(--danger)]"
          : "bg-[var(--accent-soft)] text-[var(--accent)]";

  const EventIcon =
    card.event_type === "conflict_review_request"
      ? ShieldAlert
      : card.event_type === "work_intent_reply"
        ? MessageSquareReply
        : card.tag.includes("变更包")
          ? FileDiff
          : Inbox;

  const avatarLetters = (card.sender || "SC").slice(0, 2).toUpperCase();

  return (
    <div className="w-screen min-h-screen bg-[var(--surface)] text-[var(--text)] select-none overflow-hidden">
      <div
        ref={cardRef}
        className="w-full flex flex-col bg-[var(--surface)] border border-[var(--border-strong)]/70"
      >
        {/* Top Colored Accent Hairline */}
        <div className={`h-[3px] w-full bg-gradient-to-r ${accentBar}`} />

        {/* Header Strip */}
        <div className="px-4 pt-3 pb-2 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-7 h-7 rounded-lg bg-[var(--accent-soft)] border border-[var(--accent)]/30 text-[var(--accent)] text-[11px] font-semibold flex items-center justify-center shrink-0">
              {avatarLetters}
            </div>
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-[13.5px] font-semibold text-[var(--text)] truncate">
                {card.sender || "同事"}
              </span>
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium shrink-0 ${badgeStyle}`}
              >
                <EventIcon className="w-3 h-3" />
                {card.tag}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {items.length > 1 && (
              <div className="inline-flex items-center rounded-md border border-[var(--border)] bg-[var(--bg)]/80 px-1 py-0.5 text-[11px] font-mono text-[var(--text-secondary)]">
                <button
                  type="button"
                  onClick={() => setIndex((i) => (i - 1 + items.length) % items.length)}
                  className="p-0.5 hover:text-[var(--text)] cursor-pointer"
                  title="上一条"
                >
                  <ChevronLeft className="w-3.5 h-3.5" />
                </button>
                <span className="px-1">
                  {index + 1}/{items.length}
                </span>
                <button
                  type="button"
                  onClick={() => setIndex((i) => (i + 1) % items.length)}
                  className="p-0.5 hover:text-[var(--text)] cursor-pointer"
                  title="下一条"
                >
                  <ChevronRight className="w-3.5 h-3.5" />
                </button>
              </div>
            )}
            <button
              type="button"
              onClick={dismissCurrent}
              title="关闭此条通知 (Esc)"
              className="p-1 rounded-md text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Clickable Body — Click anywhere to open Workbench & select this exact item */}
        <button
          type="button"
          onClick={openInWorkbench}
          title="点击打开 Shared Context 工作台并直接定位该条目"
          className="group mx-2.5 px-3 py-2.5 rounded-xl text-left hover:bg-[var(--surface-hover)]/80 cursor-pointer transition-colors space-y-1.5"
        >
          <div className="text-[15px] font-semibold text-[var(--text)] leading-snug line-clamp-2 group-hover:text-[var(--accent)] transition-colors">
            {card.title}
          </div>
          {card.summary && (
            <p className="text-[13px] text-[var(--text-secondary)] leading-relaxed line-clamp-2">
              {card.summary}
            </p>
          )}
          <div className="flex items-center justify-between gap-2 pt-1">
            {card.meta ? (
              <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md bg-[var(--bg)] border border-[var(--border)] text-[11.5px] font-mono text-[var(--text-muted)] truncate max-w-[260px]">
                {card.meta}
              </span>
            ) : (
              <span className="text-[11.5px] text-[var(--text-muted)]">点击卡片直接定位详情</span>
            )}
            <span className="text-[11px] font-mono text-[var(--text-muted)] shrink-0">
              {card.timestamp ? card.timestamp.slice(11, 16) || card.timestamp : "刚刚"}
            </span>
          </div>
        </button>

        {/* Footer Action Bar */}
        <div className="px-4 py-3 mt-1 border-t border-[var(--border)] bg-[var(--sidebar)]/80 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={dismissCurrent}
              className="px-2.5 py-1.5 rounded-lg text-xs text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
            >
              稍后处理
            </button>
            {card.target_module === "inbox" && (
              <button
                type="button"
                disabled={acking}
                onClick={(e) => void quickAck(e)}
                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs text-[var(--text-secondary)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] border border-[var(--border)] cursor-pointer transition-colors"
              >
                <Check className="w-3.5 h-3.5 text-[var(--success)]" />
                {acking ? "确认中…" : "知道了"}
              </button>
            )}
          </div>

          <button
            type="button"
            onClick={openInWorkbench}
            className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-[13px] font-medium bg-[var(--accent)] hover:bg-[var(--accent-hover)] text-white shadow-xs cursor-pointer transition-colors"
          >
            <span>在工作台查看</span>
            <ArrowUpRight className="w-4 h-4" />
          </button>
        </div>
      </div>
    </div>
  );
}
