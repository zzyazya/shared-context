import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  applyHotUpdate,
  checkForUpdates,
  fetchServiceStatus,
  setWindowTheme,
  subscribeTauriEvents,
  takeInitialNavigation,
} from "./api";
import { moduleRegistry } from "./module-registry";
import type {
  AppCapabilities,
  BadgeSnapshot,
  WorkbenchActionContext,
  WorkbenchTabState,
} from "./module-types";
import type {
  BootstrapSnapshot,
  InboxItem,
  PendingNotificationItem,
  ServicesStatusSnapshot,
  TeamProjectSummary,
  TeamWorkspaceData,
  UpdateCheckResult,
  UpdateProgressPayload,
} from "./types";

export interface ToastMessage {
  id: string;
  message: string;
  tone: "info" | "success" | "warning" | "danger";
  actionLabel?: string;
  onAction?: () => void;
}

export interface WorkbenchContextValue {
  theme: "dark" | "light";
  toggleTheme: () => void;
  setTheme: (theme: "dark" | "light") => void;

  services: ServicesStatusSnapshot | null;
  bootstrap: BootstrapSnapshot | null;
  loadingBootstrap: boolean;
  initializingServices: boolean;
  bootstrapError: string;
  sseConnected: boolean;
  unityProjectHint: string;

  projects: TeamProjectSummary[];
  activeProjectId: string;
  setActiveProjectId: (pid: string) => void;
  workspaceData: TeamWorkspaceData | null;
  loadingWorkspace: boolean;
  workspaceQuery: string;
  setWorkspaceQuery: (q: string) => void;

  inboxItems: InboxItem[];
  loadingInbox: boolean;
  notifications: PendingNotificationItem[];
  conflictFileCount: number;
  setConflictFileCount: (n: number) => void;

  capabilities: AppCapabilities;
  badges: BadgeSnapshot;

  tabs: WorkbenchTabState[];
  activeTabId: string;
  openTab: (moduleId: string, params?: Record<string, string>, customTitle?: string) => void;
  closeTab: (tabId: string) => void;
  focusTab: (tabId: string) => void;

  sidebarOpen: boolean;
  setSidebarOpen: (open: boolean) => void;
  commandPaletteOpen: boolean;
  setCommandPaletteOpen: (open: boolean) => void;

  refreshServices: () => Promise<ServicesStatusSnapshot | null>;
  refreshBootstrap: () => Promise<BootstrapSnapshot | null>;
  refreshWorkspace: (projectId?: string, query?: string) => Promise<void>;
  refreshInbox: () => Promise<void>;
  refreshNotifications: () => Promise<void>;
  refreshAll: () => Promise<void>;

  toasts: ToastMessage[];
  notify: (
    message: string,
    tone?: "info" | "success" | "warning" | "danger",
    action?: { label: string; onClick: () => void },
  ) => void;
  dismissToast: (id: string) => void;
  actionContext: WorkbenchActionContext;

  updateInfo: UpdateCheckResult | null;
  checkingUpdates: boolean;
  updating: boolean;
  updateProgress: UpdateProgressPayload | null;
  updateBannerDismissed: boolean;
  dismissUpdateBanner: () => void;
  checkUpdates: (manual?: boolean) => Promise<UpdateCheckResult | null>;
  runHotUpdate: () => Promise<void>;
}

const THEME_STORAGE_KEY = "sc_workbench_theme_v1";
const TABS_STORAGE_KEY = "sc_workbench_tabs_v1";
const PROJECT_STORAGE_KEY = "sc_workbench_project_v1";

const WorkbenchContext = createContext<WorkbenchContextValue | null>(null);

function loadInitialTheme(): "dark" | "light" {
  try {
    const saved = localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // ignore
  }
  return "dark";
}

function loadInitialTabs(): WorkbenchTabState[] {
  try {
    const raw = localStorage.getItem(TABS_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as WorkbenchTabState[];
      if (Array.isArray(parsed) && parsed.length > 0) {
        const valid = parsed
          .filter((t) => t && typeof t.moduleId === "string" && typeof t.tabId === "string")
          .map((t) => {
            const mod = moduleRegistry.get(t.moduleId);
            if (!mod) return null;
            return { ...t, title: mod.title };
          })
          .filter((t): t is WorkbenchTabState => t !== null);
        if (valid.length > 0) return valid;
      }
    }
  } catch {
    // ignore
  }
  return [{ tabId: "overview", moduleId: "overview", title: "项目概览", pinned: true }];
}

export function WorkbenchProvider({ children }: { children: React.ReactNode }) {
  const [theme, setThemeState] = useState<"dark" | "light">(loadInitialTheme);
  const [services, setServices] = useState<ServicesStatusSnapshot | null>(null);
  const [bootstrap, setBootstrap] = useState<BootstrapSnapshot | null>(null);
  const [loadingBootstrap, setLoadingBootstrap] = useState(true);
  const [initializingServices, setInitializingServices] = useState(true);
  const [bootstrapError, setBootstrapError] = useState("");
  const [sseConnected, setSseConnected] = useState(false);
  const [unityProjectHint, setUnityProjectHint] = useState("");

  const [projects, setProjects] = useState<TeamProjectSummary[]>([]);
  const [activeProjectId, setActiveProjectIdState] = useState<string>(() => {
    try {
      return localStorage.getItem(PROJECT_STORAGE_KEY) || "";
    } catch {
      return "";
    }
  });
  const [workspaceData, setWorkspaceData] = useState<TeamWorkspaceData | null>(null);
  const [loadingWorkspace, setLoadingWorkspace] = useState(false);
  const [workspaceQuery, setWorkspaceQuery] = useState("");

  const [inboxItems, setInboxItems] = useState<InboxItem[]>([]);
  const [loadingInbox, setLoadingInbox] = useState(false);
  const [notifications, setNotifications] = useState<PendingNotificationItem[]>([]);
  const [conflictFileCount, setConflictFileCount] = useState(0);

  const [tabs, setTabs] = useState<WorkbenchTabState[]>(loadInitialTabs);
  const [activeTabId, setActiveTabId] = useState<string>(() => loadInitialTabs()[0]?.tabId || "overview");
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  const [toasts, setToasts] = useState<ToastMessage[]>([]);
  const [updateInfo, setUpdateInfo] = useState<UpdateCheckResult | null>(null);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [updating, setUpdating] = useState(false);
  const [updateProgress, setUpdateProgress] = useState<UpdateProgressPayload | null>(null);
  const [updateBannerDismissed, setUpdateBannerDismissed] = useState(false);

  const activeProjectRef = useRef(activeProjectId);
  activeProjectRef.current = activeProjectId;
  const workspaceQueryRef = useRef(workspaceQuery);
  workspaceQueryRef.current = workspaceQuery;

  // Apply theme class on document root & sync native Windows DWM titlebar
  useEffect(() => {
    const root = document.documentElement;
    if (theme === "dark") {
      root.classList.add("dark");
    } else {
      root.classList.remove("dark");
    }
    void setWindowTheme(theme);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore
    }
  }, [theme]);

  // Persist open tabs
  useEffect(() => {
    try {
      localStorage.setItem(TABS_STORAGE_KEY, JSON.stringify(tabs.slice(0, 14)));
    } catch {
      // ignore
    }
  }, [tabs]);

  const setTheme = useCallback((next: "dark" | "light") => setThemeState(next), []);
  const toggleTheme = useCallback(() => setThemeState((t) => (t === "dark" ? "light" : "dark")), []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const notify = useCallback(
    (
      message: string,
      tone: "info" | "success" | "warning" | "danger" = "info",
      action?: { label: string; onClick: () => void },
    ) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      setToasts((prev) => [
        ...prev.slice(-4),
        { id, message, tone, actionLabel: action?.label, onAction: action?.onClick },
      ]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((item) => item.id !== id));
      }, action ? 8000 : 4200);
    },
    [],
  );

  const openTab = useCallback(
    (moduleId: string, params?: Record<string, string>, customTitle?: string) => {
      const mod = moduleRegistry.get(moduleId);
      const tabId = moduleId;
      const title = customTitle || mod?.title || moduleId;
      setTabs((prev) => {
        const exists = prev.find((t) => t.tabId === tabId);
        if (exists) {
          return prev.map((t) =>
            t.tabId === tabId
              ? { ...t, title: customTitle || t.title, params: params ? { ...(t.params || {}), ...params } : t.params }
              : t,
          );
        }
        return [...prev, { tabId, moduleId, title, params, pinned: mod?.pinned }];
      });
      setActiveTabId(tabId);
    },
    [],
  );

  const closeTab = useCallback((tabId: string) => {
    setTabs((prev) => {
      const target = prev.find((t) => t.tabId === tabId);
      if (!target || target.pinned) return prev;
      const idx = prev.findIndex((t) => t.tabId === tabId);
      const next = prev.filter((t) => t.tabId !== tabId);
      if (next.length === 0) {
        const fallback = [{ tabId: "overview", moduleId: "overview", title: "项目概览", pinned: true }];
        setActiveTabId("overview");
        return fallback;
      }
      setActiveTabId((cur) => {
        if (cur !== tabId) return cur;
        const pick = next[Math.min(idx, next.length - 1)];
        return pick.tabId;
      });
      return next;
    });
  }, []);

  const focusTab = useCallback((tabId: string) => {
    setActiveTabId(tabId);
  }, []);

  const setActiveProjectId = useCallback((pid: string) => {
    setActiveProjectIdState(pid);
    try {
      localStorage.setItem(PROJECT_STORAGE_KEY, pid);
    } catch {
      // ignore
    }
  }, []);

  const refreshServices = useCallback(async () => {
    try {
      const snap = await fetchServiceStatus();
      setServices(snap);
      if (snap.sidecar.running) {
        setInitializingServices(false);
      }
      return snap;
    } catch {
      return null;
    }
  }, []);

  const refreshBootstrap = useCallback(async () => {
    setLoadingBootstrap(true);
    try {
      const snap = await api.bootstrap();
      setBootstrap(snap);
      setBootstrapError("");
      return snap;
    } catch (err) {
      setBootstrapError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setLoadingBootstrap(false);
    }
  }, []);

  const refreshWorkspace = useCallback(async (projectId?: string, query?: string) => {
    const pid = projectId !== undefined ? projectId : activeProjectRef.current;
    const q = query !== undefined ? query : workspaceQueryRef.current;
    setLoadingWorkspace(true);
    try {
      const res = await api.teamWorkspace(pid, q);
      if (res.status === "ok") {
        setProjects(res.projects || []);
        setWorkspaceData(res.current || null);
        if (res.current && res.current.id && res.current.id !== activeProjectRef.current) {
          setActiveProjectId(res.current.id);
        }
      }
    } catch {
      // handled gracefully by status indicators
    } finally {
      setLoadingWorkspace(false);
    }
  }, [setActiveProjectId]);

  const refreshInbox = useCallback(async () => {
    setLoadingInbox(true);
    try {
      const res = await api.teamInbox();
      if (res.status === "ok") {
        setInboxItems(res.items || []);
      }
    } catch {
      // ignore
    } finally {
      setLoadingInbox(false);
    }
  }, []);

  const refreshNotifications = useCallback(async () => {
    try {
      const res = await api.getNotifications(false) as { items?: PendingNotificationItem[] };
      if (Array.isArray(res.items)) {
        setNotifications(res.items);
      }
    } catch {
      // ignore
    }
  }, []);

  const refreshConflictCount = useCallback(async (projectId?: string) => {
    const pid = projectId !== undefined ? projectId : activeProjectRef.current;
    try {
      const res = (await api.teamChanges({ project: pid, allRepos: false, includeStale: true })) as {
        summary?: { overlap_files?: number };
      };
      if (res.summary && typeof res.summary.overlap_files === "number") {
        setConflictFileCount(res.summary.overlap_files);
      }
    } catch {
      // ignore
    }
  }, []);

  const refreshAll = useCallback(async () => {
    const svc = await refreshServices();
    if (svc && !svc.sidecar.running) {
      setLoadingBootstrap(false);
      return;
    }
    const boot = await refreshBootstrap();
    if (boot?.identity.exists) {
      await Promise.all([refreshWorkspace(), refreshInbox(), refreshNotifications(), refreshConflictCount()]);
    }
  }, [refreshServices, refreshBootstrap, refreshWorkspace, refreshInbox, refreshNotifications, refreshConflictCount]);

  const checkUpdates = useCallback(
    async (manual = false): Promise<UpdateCheckResult | null> => {
      setCheckingUpdates(true);
      try {
        const res = await checkForUpdates();
        setUpdateInfo(res);
        if (res.update_available) {
          setUpdateBannerDismissed(false);
        }
        if (manual) {
          if (res.status === "ok" && res.update_available) {
            const bn = res.remote?.build_number ? `Build #${res.remote.build_number}` : "新版";
            notify(`发现新版本 ${res.remote?.version || ""} (${bn})，点击顶部横幅即可热更`, "info");
          } else if (res.status === "ok") {
            notify("当前工作台与客户端均为最新版本", "success");
          } else if (res.status === "no_release") {
            notify("中央服暂未发布热更包", "info");
          } else if (res.status !== "browser_preview") {
            notify(`检查更新失败：${res.reason || res.status}`, "warning");
          }
        }
        return res;
      } catch (err) {
        if (manual) {
          notify(`检查更新失败：${err instanceof Error ? err.message : String(err)}`, "warning");
        }
        return null;
      } finally {
        setCheckingUpdates(false);
      }
    },
    [notify],
  );

  const runHotUpdate = useCallback(async () => {
    if (updating) return;
    setUpdating(true);
    setUpdateProgress({ stage: "checking", message: "正在准备热更…", percent: 5 });
    try {
      const res = await applyHotUpdate();
      if (res.status === "relaunching") {
        notify("新版工作台校验通过，正在自动切换并重启…", "success");
        return;
      }
      if (res.status === "up_to_date") {
        notify("当前已是最新版本", "info");
      } else {
        notify(
          `热更完成（Build #${String(res.build_number || "")}），本机 Sidecar 已重启生效！`,
          "success",
        );
      }
      setUpdateProgress(null);
      await Promise.all([refreshAll(), checkUpdates(false)]);
    } catch (err) {
      notify(`热更失败：${err instanceof Error ? err.message : String(err)}`, "danger");
      setUpdateProgress(null);
    } finally {
      setUpdating(false);
    }
  }, [updating, notify, refreshAll, checkUpdates]);

  const dismissUpdateBanner = useCallback(() => {
    setUpdateBannerDismissed(true);
  }, []);

  // Check Central Broker release feed shortly after startup and every 5 min (UI state sync; Rust handles silent auto-update every 2 min)
  useEffect(() => {
    const initial = window.setTimeout(() => {
      void checkUpdates(false);
    }, 2500);
    const interval = window.setInterval(() => {
      void checkUpdates(false);
    }, 5 * 60 * 1000);
    return () => {
      window.clearTimeout(initial);
      window.clearInterval(interval);
    };
  }, [checkUpdates]);

  // Initial load + cold-start CLI navigation (--module / --selected / --unity-project) + periodic gentle service heartbeat
  useEffect(() => {
    void refreshAll();
    void takeInitialNavigation().then((nav) => {
      if (nav?.unityProject) {
        setUnityProjectHint(nav.unityProject);
      }
      if (nav?.moduleId) {
        openTab(nav.moduleId, nav.params);
      }
    });
    // Allow brief startup grace while Rust autostart brings Sidecar up on fresh launch
    const startupGrace = window.setTimeout(() => {
      setInitializingServices(false);
    }, 4500);
    const timer = window.setInterval(() => {
      void refreshServices();
    }, 15000);
    return () => {
      window.clearTimeout(startupGrace);
      window.clearInterval(timer);
    };
  }, [openTab, refreshAll, refreshServices]);

  // Reload workspace & conflict count when project switcher changes
  useEffect(() => {
    if (bootstrap?.identity.exists && activeProjectId) {
      void refreshWorkspace(activeProjectId, workspaceQuery);
      void refreshConflictCount(activeProjectId);
    }
  }, [activeProjectId, bootstrap?.identity.exists]); // eslint-disable-line react-hooks/exhaustive-deps

  // Subscribe to Tauri SSE & Navigation events
  useEffect(() => {
    let disposed = false;
    let cleanup: (() => void) | undefined;
    void subscribeTauriEvents({
      onSidecarConnection: ({ connected }) => {
        if (disposed) return;
        setSseConnected(connected);
        void refreshServices();
        if (connected) {
          void refreshAll();
        }
      },
      onSidecarEvent: ({ event, data }) => {
        if (disposed) return;
        if (event === "service_changed") {
          void refreshAll();
          return;
        }
        if (event === "notification") {
          void refreshNotifications();
          void refreshInbox();
          const notif = (data.notification as Record<string, unknown>) || data;
          const et = String(notif.event_type || "");
          if (et === "work_intent_handoff") {
            const sender = String(notif.sender_display_name || notif.sender_user_id || "同事");
            const title = String(notif.title || "新的协作交接");
            const hid = String(notif.handoff_id || "");
            notify(`同步给你（${sender}）：${title}`, "info", {
              label: "立即审阅",
              onClick: () => openTab("inbox", hid ? { selected: hid } : undefined),
            });
          } else if (et === "work_intent_reply") {
            const sender = String(notif.author_display_name || notif.author_user_id || "同事");
            const summary = String(notif.summary || "收到回传");
            notify(`收到回传（${sender}）：${summary.slice(0, 60)}`, "success", {
              label: "查看",
              onClick: () => openTab("inbox"),
            });
          } else if (et === "conflict_review_request") {
            const req = String(notif.requester_display_name || notif.requester_user_id || "同事");
            notify(`冲突预审请求（${req}）`, "warning", {
              label: "去处理",
              onClick: () => openTab("changes"),
            });
          }
          return;
        }
        if (event === "state_changed") {
          void refreshBootstrap();
          const scope = String(data.scope || "");
          if (scope === "inbox" || scope === "notifications") {
            void refreshInbox();
            void refreshNotifications();
          }
          if (scope === "host_broker") {
            void refreshServices();
          }
        }
      },
      onNavigate: ({ moduleId, params }) => {
        if (!disposed) openTab(moduleId, params);
      },
      onUnityProjectHint: ({ projectPath }) => {
        if (!disposed && projectPath) {
          setUnityProjectHint(projectPath);
          notify(`已从 Unity 工程唤起：${projectPath}`, "info");
        }
      },
      onUpdateProgress: (payload) => {
        if (!disposed) setUpdateProgress(payload);
      },
      onAutoUpdateEvent: (payload) => {
        if (disposed) return;
        if (payload.status === "started") {
          setUpdating(true);
        } else if (payload.status === "relaunching") {
          const bn = payload.build_number ? `Build #${payload.build_number}` : "新版";
          notify(`已自动下载 ${bn}，正在平滑切换并重启工作台…`, "info");
        } else if (payload.status === "updated") {
          setUpdating(false);
          setUpdateProgress(null);
          const bn = payload.build_number ? `Build #${payload.build_number}` : "最新版本";
          notify(`已自动静默热更本机客户端至 ${bn}`, "success");
          void Promise.all([refreshAll(), checkUpdates(false)]);
        } else if (payload.status === "error" || payload.status === "paused_loop_guard") {
          setUpdating(false);
          setUpdateProgress(null);
          void checkUpdates(false);
        }
      },
    }).then((fn) => {
      cleanup = fn;
    });
    return () => {
      disposed = true;
      cleanup?.();
    };
  }, [checkUpdates, notify, openTab, refreshAll, refreshBootstrap, refreshInbox, refreshNotifications, refreshServices]);

  // Global keyboard shortcuts (Ctrl+K, Ctrl+W)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCommandPaletteOpen((v) => !v);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "w") {
        e.preventDefault();
        closeTab(activeTabId);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeTabId, closeTab]);

  const capabilities = useMemo<AppCapabilities>(() => {
    const sidecarRunning = services ? services.sidecar.running : Boolean(bootstrap);
    const isBrokerHost = Boolean(services?.broker.is_host || bootstrap?.is_broker_host);
    return {
      hasIdentity: Boolean(bootstrap?.identity.exists),
      isBrokerHost,
      sidecarRunning,
      brokerReachable: Boolean(bootstrap?.central.reachable),
      activeProjectId: activeProjectId || null,
    };
  }, [services, bootstrap, activeProjectId]);

  const badges = useMemo<BadgeSnapshot>(() => {
    const unreadInbox = inboxItems.filter((i) => i.recipient_status === "pending").length;
    return {
      unreadInbox,
      pendingNotifications: notifications.length,
      conflictFiles: conflictFileCount,
      sidecarRunning: capabilities.sidecarRunning,
      brokerHostRunning: Boolean(services?.broker.running),
      isBrokerHost: capabilities.isBrokerHost,
      updateAvailable: Boolean(updateInfo?.update_available),
    };
  }, [inboxItems, notifications, conflictFileCount, capabilities, services, updateInfo]);

  const actionContext = useMemo<WorkbenchActionContext>(
    () => ({
      openTab,
      closeTab,
      refreshAll,
      toggleTheme,
      notify: (msg, tone) => notify(msg, tone),
    }),
    [openTab, closeTab, refreshAll, toggleTheme, notify],
  );

  const value = useMemo<WorkbenchContextValue>(
    () => ({
      theme,
      toggleTheme,
      setTheme,
      services,
      bootstrap,
      loadingBootstrap,
      initializingServices,
      bootstrapError,
      sseConnected,
      unityProjectHint,
      projects,
      activeProjectId,
      setActiveProjectId,
      workspaceData,
      loadingWorkspace,
      workspaceQuery,
      setWorkspaceQuery,
      inboxItems,
      loadingInbox,
      notifications,
      conflictFileCount,
      setConflictFileCount,
      capabilities,
      badges,
      tabs,
      activeTabId,
      openTab,
      closeTab,
      focusTab,
      sidebarOpen,
      setSidebarOpen,
      commandPaletteOpen,
      setCommandPaletteOpen,
      refreshServices,
      refreshBootstrap,
      refreshWorkspace,
      refreshInbox,
      refreshNotifications,
      refreshAll,
      toasts,
      notify,
      dismissToast,
      actionContext,
      updateInfo,
      checkingUpdates,
      updating,
      updateProgress,
      updateBannerDismissed,
      dismissUpdateBanner,
      checkUpdates,
      runHotUpdate,
    }),
    [
      theme, toggleTheme, setTheme, services, bootstrap, loadingBootstrap, initializingServices,
      bootstrapError, sseConnected, unityProjectHint,
      projects, activeProjectId, setActiveProjectId, workspaceData, loadingWorkspace, workspaceQuery,
      inboxItems, loadingInbox, notifications, conflictFileCount, capabilities, badges,
      tabs, activeTabId, openTab, closeTab, focusTab, sidebarOpen, commandPaletteOpen,
      refreshServices, refreshBootstrap, refreshWorkspace, refreshInbox, refreshNotifications, refreshAll,
      toasts, notify, dismissToast, actionContext,
      updateInfo, checkingUpdates, updating, updateProgress, updateBannerDismissed,
      dismissUpdateBanner, checkUpdates, runHotUpdate,
    ],
  );

  return <WorkbenchContext.Provider value={value}>{children}</WorkbenchContext.Provider>;
}

export function useWorkbench(): WorkbenchContextValue {
  const ctx = useContext(WorkbenchContext);
  if (!ctx) throw new Error("useWorkbench must be used inside WorkbenchProvider");
  return ctx;
}
