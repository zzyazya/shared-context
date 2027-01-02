import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type {
  AccountRenameResponse,
  AutoUpdateEventPayload,
  BootstrapSnapshot,
  BundlePreviewData,
  BundleProbeData,
  CentralUserEntry,
  HandoffDetail,
  LocalStorageStats,
  ManagedProjectsResponse,
  PagedDesignsResponse,
  PagedDocsResponse,
  PagedInboxResponse,
  PagedMembersResponse,
  PagedMethodsResponse,
  ProjectOverviewData,
  QuickLaunchOptionsResponse,
  QuickLaunchResponse,
  ServicesStatusSnapshot,
  TeamProjectSummary,
  TeamWorkspaceData,
  UpdateCheckResult,
  UpdateProgressPayload,
  ValueSummaryResponse,
} from "./types";

declare global {
  interface Window {
    __TAURI_INTERNALS__?: unknown;
  }
}

export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && Boolean(window.__TAURI_INTERNALS__);
}

export async function sidecarGet<T = Record<string, unknown>>(path: string): Promise<T> {
  if (isTauriRuntime()) {
    return invoke<T>("sidecar_request", { method: "GET", path, body: null });
  }
  const resp = await fetch(path);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return (await resp.json()) as T;
}

export async function sidecarPost<T = Record<string, unknown>>(
  path: string,
  body: Record<string, unknown> = {},
): Promise<T> {
  if (isTauriRuntime()) {
    return invoke<T>("sidecar_request", { method: "POST", path, body });
  }
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return (await resp.json()) as T;
}

export async function fetchMediaDataUrl(
  handoffId: string,
  mediaId: string,
): Promise<{ status: string; mime: string; size_bytes: number; data_url: string }> {
  return invoke("sidecar_media_data_url", { handoffId, mediaId });
}

// ------------------------------------------------------------------
// Direct Rust-shell Service Control (works even when Sidecar is stopped!)
// ------------------------------------------------------------------
export async function fetchServiceStatus(): Promise<ServicesStatusSnapshot> {
  if (!isTauriRuntime()) {
    return {
      status: "ok",
      close_to_tray: true,
      launch_on_login: true,
      sidecar: {
        running: false,
        status: "browser_preview",
        autostart: true,
        log_path: "",
        home: "",
        team_home: "",
        client_available: false,
      },
      broker: { is_host: false, running: false, status: "not_host" },
    };
  }
  return invoke<ServicesStatusSnapshot>("service_status");
}

export async function controlService(
  target: "sidecar" | "broker",
  action: "start" | "stop" | "restart",
): Promise<{ control: Record<string, unknown>; services: ServicesStatusSnapshot }> {
  return invoke("service_control", { target, action });
}

export async function setServiceAutostart(
  target: "sidecar" | "broker",
  enabled: boolean,
): Promise<Record<string, unknown>> {
  return invoke("service_set_autostart", { target, enabled });
}

export async function fetchServiceLogs(
  target: "sidecar" | "broker",
  lines = 180,
): Promise<{ status: string; target: string; log_path: string; exists: boolean; lines: string[] }> {
  if (isTauriRuntime()) {
    return invoke("service_logs", { target, lines });
  }
  return sidecarGet(`/desktop/logs?target=${encodeURIComponent(target)}&lines=${lines}`);
}

export async function runHostBrokerAction(
  action: string,
  payload?: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  if (isTauriRuntime()) {
    return invoke("host_broker_action", { action, payload: payload ?? null });
  }
  return sidecarPost("/desktop/host/action", { action, ...(payload ?? {}) });
}

export async function setCloseToTray(enabled: boolean): Promise<Record<string, unknown>> {
  return invoke("set_close_to_tray", { enabled });
}

export async function setLaunchOnLogin(enabled: boolean): Promise<Record<string, unknown>> {
  if (!isTauriRuntime()) return { status: "browser_preview", launch_on_login: enabled };
  return invoke("set_launch_on_login", { enabled });
}

export async function setAutoUpdate(enabled: boolean): Promise<Record<string, unknown>> {
  if (!isTauriRuntime()) return { status: "browser_preview", auto_update: enabled };
  return invoke("set_auto_update", { enabled });
}

export async function setWindowTheme(theme: "dark" | "light"): Promise<void> {
  if (!isTauriRuntime()) return;
  try {
    await invoke("set_window_theme", { theme });
  } catch {
    // ignore on non-Windows
  }
}

export async function openLocalPath(path: string): Promise<Record<string, unknown>> {
  return invoke("open_local_path", { path });
}

export async function createDesktopShortcut(): Promise<{ status: string; shortcut_path?: string; target?: string }> {
  return invoke("create_desktop_shortcut");
}

export async function checkForUpdates(): Promise<UpdateCheckResult> {
  if (!isTauriRuntime()) {
    return { status: "browser_preview", update_available: false };
  }
  return invoke<UpdateCheckResult>("check_for_updates");
}

export async function applyHotUpdate(): Promise<Record<string, unknown>> {
  return invoke<Record<string, unknown>>("apply_hot_update");
}

export async function getStorageStats(): Promise<LocalStorageStats | null> {
  if (!isTauriRuntime()) return null;
  return invoke<LocalStorageStats>("get_storage_stats");
}

export async function pruneLocalReleases(): Promise<{
  status: string;
  removed_dirs: number;
  freed_bytes: number;
  storage?: LocalStorageStats;
}> {
  return invoke("prune_local_releases");
}

export async function takeInitialNavigation(): Promise<{
  moduleId?: string;
  params?: Record<string, string>;
  unityProject?: string;
} | null> {
  if (!isTauriRuntime()) return null;
  try {
    const res = await invoke<{
      moduleId?: string;
      params?: Record<string, string>;
      unityProject?: string;
    } | null>("take_initial_navigation");
    return res && (res.moduleId || res.unityProject) ? res : null;
  } catch {
    return null;
  }
}

export async function previewDesktopPopup(payload?: Record<string, unknown>): Promise<void> {
  if (!isTauriRuntime()) return;
  await invoke("notifier_preview_popup", { payload: payload ?? null });
}

// ------------------------------------------------------------------
// Typed Desktop API Helpers
// ------------------------------------------------------------------
export const api = {
  bootstrap: (force = false) =>
    sidecarGet<BootstrapSnapshot>(`/desktop/bootstrap${force ? "?force=1" : ""}`),
  onboarding: (body: Record<string, unknown>) =>
    sidecarPost<{ status: string; bootstrap?: BootstrapSnapshot; reason?: string; ai_message?: string; existing_devices?: Array<Record<string, unknown>> }>("/desktop/onboarding", body),
  updateProfile: (body: { display_name?: string; job_title?: string }) =>
    sidecarPost("/desktop/profile", body),
  accountUsers: () =>
    sidecarGet<{ status: string; viewer: string; is_admin: boolean; users: CentralUserEntry[]; error?: string }>(
      "/desktop/account/users",
    ),
  renameAccount: (body: { new_user_id: string; target_user_id?: string; dry_run?: boolean }) =>
    sidecarPost<AccountRenameResponse>("/desktop/account/rename", body),
  switchAccount: (body: {
    action: "preview" | "apply";
    new_user_id?: string;
    new_display_name?: string;
    new_job_title?: string;
    plan_digest?: string;
    confirmed?: boolean;
  }) => sidecarPost<Record<string, unknown>>("/desktop/account/switch", body),
  listAgents: () => sidecarGet("/desktop/agents"),
  manageAgents: (body: { target: string; action: "install" | "uninstall" | "repair"; workspace_path?: string }) =>
    sidecarPost("/desktop/agents", body),
  updatePolicies: (body: Record<string, unknown>) => sidecarPost("/desktop/policies", body),
  getLlmSettings: () => sidecarGet("/desktop/llm-settings"),
  manageLlmSettings: (body: Record<string, unknown>) => sidecarPost("/desktop/llm-settings", body),
  getWorkspaces: () => sidecarGet("/desktop/workspaces"),
  manageWorkspaces: (body: Record<string, unknown>) => sidecarPost("/desktop/workspaces", body),
  getNotifications: (all = false) => sidecarGet(`/desktop/notifications?all=${all ? "1" : "0"}`),
  notificationAction: (body: Record<string, unknown>) => sidecarPost("/desktop/notifications/action", body),
  localCleanup: (body: Record<string, unknown>) => sidecarPost("/desktop/cleanup", body),

  // Team (tab-scoped & paginated)
  teamProjects: (refresh = false) =>
    sidecarGet<{ status: string; projects: TeamProjectSummary[]; error?: string }>(
      `/desktop/team/projects${refresh ? "?refresh=1" : ""}`,
    ),
  teamProjectsManage: () =>
    sidecarGet<ManagedProjectsResponse>("/desktop/team/projects/manage"),
  teamProjectsManageAction: (body: Record<string, unknown>) =>
    sidecarPost<{ status: string; reason?: string; management?: ManagedProjectsResponse; migrated?: Record<string, number> }>(
      "/desktop/team/projects/manage",
      body,
    ),
  teamOverview: (projectId = "", refresh = false) =>
    sidecarGet<{ status: string; viewer: string; projects: TeamProjectSummary[]; current: ProjectOverviewData | null; error?: string }>(
      `/desktop/team/overview?project=${encodeURIComponent(projectId)}&refresh=${refresh ? "1" : "0"}`,
    ),
  teamDocs: (params: {
    project?: string;
    q?: string;
    type?: string;
    owner?: string;
    includeArchived?: boolean;
    offset?: number;
    limit?: number;
  }) =>
    sidecarGet<PagedDocsResponse>(
      `/desktop/team/docs?project=${encodeURIComponent(params.project || "")}` +
        `&q=${encodeURIComponent(params.q || "")}` +
        `&type=${encodeURIComponent(params.type || "")}` +
        `&owner=${encodeURIComponent(params.owner || "")}` +
        `&include_archived=${params.includeArchived ? "1" : "0"}` +
        `&offset=${Math.max(0, params.offset || 0)}` +
        `&limit=${Math.max(1, params.limit || 30)}`,
    ),
  teamDesigns: (params: {
    project?: string;
    q?: string;
    context?: string;
    owner?: string;
    includeArchived?: boolean;
    offset?: number;
    limit?: number;
  }) =>
    sidecarGet<PagedDesignsResponse>(
      `/desktop/team/designs?project=${encodeURIComponent(params.project || "")}` +
        `&q=${encodeURIComponent(params.q || "")}` +
        `&context=${encodeURIComponent(params.context || "")}` +
        `&owner=${encodeURIComponent(params.owner || "")}` +
        `&include_archived=${params.includeArchived ? "1" : "0"}` +
        `&offset=${Math.max(0, params.offset || 0)}` +
        `&limit=${Math.max(1, params.limit || 30)}`,
    ),
  teamMethods: (params: {
    project?: string;
    q?: string;
    kind?: string;
    mineOnly?: boolean;
    owner?: string;
    offset?: number;
    limit?: number;
  }) =>
    sidecarGet<PagedMethodsResponse>(
      `/desktop/team/methods?project=${encodeURIComponent(params.project || "")}` +
        `&q=${encodeURIComponent(params.q || "")}` +
        `&kind=${encodeURIComponent(params.kind || "")}` +
        `&mine_only=${params.mineOnly ? "1" : "0"}` +
        `&owner=${encodeURIComponent(params.owner || "")}` +
        `&offset=${Math.max(0, params.offset || 0)}` +
        `&limit=${Math.max(1, params.limit || 30)}`,
    ),
  teamMembers: (params: {
    project?: string;
    user?: string;
    kind?: string;
    q?: string;
    offset?: number;
    limit?: number;
  }) =>
    sidecarGet<PagedMembersResponse>(
      `/desktop/team/members?project=${encodeURIComponent(params.project || "")}` +
        `&user=${encodeURIComponent(params.user || "")}` +
        `&kind=${encodeURIComponent(params.kind || "all")}` +
        `&q=${encodeURIComponent(params.q || "")}` +
        `&offset=${Math.max(0, params.offset || 0)}` +
        `&limit=${Math.max(1, params.limit || 20)}`,
    ),
  teamWorkspace: (projectId = "", query = "") =>
    sidecarGet<{ status: string; viewer: string; projects: TeamProjectSummary[]; current: TeamWorkspaceData | null; error?: string }>(
      `/desktop/team/workspace?project=${encodeURIComponent(projectId)}&q=${encodeURIComponent(query)}`,
    ),
  teamSource: (projectId: string, itemId: string, playbookId = "") =>
    sidecarGet<{ status: string; content?: string; outline?: Array<{ title: string; changes: Array<{ title: string; change: string; reason: string }> }>; error?: string }>(
      `/desktop/team/source?project=${encodeURIComponent(projectId)}&id=${encodeURIComponent(itemId)}${playbookId ? `&playbook_id=${encodeURIComponent(playbookId)}` : ""}`,
    ),
  teamInbox: (params?: {
    direction?: "all" | "received" | "sent";
    status?: string;
    hasReplies?: boolean;
    archived?: "active" | "archived" | "all";
    q?: string;
    offset?: number;
    limit?: number;
    summaryOnly?: boolean;
  }) => {
    const p = params || {};
    const direction = p.direction || "received";
    const status = p.status && p.status !== "all" ? p.status : "";
    const archived = p.archived || "active";
    const limit = p.limit !== undefined ? p.limit : 30;
    return sidecarGet<PagedInboxResponse>(
      `/desktop/team/inbox?direction=${encodeURIComponent(direction)}` +
        `&status=${encodeURIComponent(status)}` +
        `&has_replies=${p.hasReplies ? "1" : "0"}` +
        `&archived=${encodeURIComponent(archived)}` +
        `&q=${encodeURIComponent(p.q || "")}` +
        `&offset=${Math.max(0, p.offset || 0)}` +
        `&limit=${Math.max(0, limit)}` +
        `&summary_only=${p.summaryOnly ? "1" : "0"}`,
    );
  },
  teamHandoffDetail: (handoffId: string) =>
    sidecarGet<HandoffDetail>(`/desktop/team/handoff/detail?handoff_id=${encodeURIComponent(handoffId)}`),
  teamBundlePreview: (handoffId: string) =>
    sidecarGet<BundlePreviewData>(`/desktop/team/handoff/bundle-preview?handoff_id=${encodeURIComponent(handoffId)}`),
  teamBundleProbe: (handoffId: string) =>
    sidecarGet<BundleProbeData>(`/desktop/team/handoff/bundle-probe?handoff_id=${encodeURIComponent(handoffId)}`),
  teamInboxStatus: (body: { handoff_id: string; status: string; note?: string }) =>
    sidecarPost("/desktop/team/inbox/status", body),
  teamInboxArchive: (body: {
    handoff_id?: string;
    handoff_ids?: string[];
    archived?: boolean;
    archive_resolved?: boolean;
    direction?: "all" | "received" | "sent";
  }) =>
    sidecarPost<{
      status: string;
      archived?: boolean;
      archived_at?: string;
      handoff_ids?: string[];
      updated_count?: number;
      error?: string;
    }>("/desktop/team/inbox/archive", body),
  teamInboxReply: (body: { handoff_id: string; summary: string; details?: string; status_hint?: string }) =>
    sidecarPost("/desktop/team/inbox/reply", body),
  teamInboxLaunchCli: (body: { handoff_id: string; agent: string; auto_reply?: boolean; permission_mode?: string; mode?: string }) =>
    sidecarPost("/desktop/team/inbox/launch-cli", body),
  teamChanges: (params: {
    project?: string;
    allRepos?: boolean;
    user?: string;
    repo?: string;
    includeStale?: boolean;
    summaryOnly?: boolean;
  }) =>
    sidecarGet(
      `/desktop/team/changes?project=${encodeURIComponent(params.project || "")}` +
        `&all_repos=${params.allRepos ? "1" : "0"}` +
        `&user=${encodeURIComponent(params.user || "")}` +
        `&repo=${encodeURIComponent(params.repo || "")}` +
        `&include_stale=${params.includeStale === false ? "0" : "1"}` +
        `&summary_only=${params.summaryOnly ? "1" : "0"}`,
    ),
  teamChangesMutate: (body: Record<string, unknown>) => sidecarPost("/desktop/team/changes/mutate", body),
  teamConflictsReview: (body: Record<string, unknown>) => sidecarPost("/desktop/team/conflicts/review", body),
  teamConflictsRespond: (body: Record<string, unknown>) => sidecarPost("/desktop/team/conflicts/respond", body),
  teamFeedback: (body: Record<string, unknown>) => sidecarPost("/desktop/team/feedback", body),
  teamDesignAction: (body: Record<string, unknown>) => sidecarPost("/desktop/team/design/action", body),
  teamMethodsAction: (body: Record<string, unknown>) => sidecarPost("/desktop/team/methods/action", body),
  teamMethodsStaleSummary: (projectId = "", limit = 10) =>
    sidecarGet(`/desktop/team/methods/stale-summary?project=${encodeURIComponent(projectId)}&limit=${limit}`),
  teamMethodsCheckAnchors: (body: Record<string, unknown> = {}) =>
    sidecarPost("/desktop/team/methods/check-anchors", body),
  teamMethodsExportSkill: (body: Record<string, unknown>) =>
    sidecarPost("/desktop/team/methods/export-skill", body),
  distillPlaybooksNow: (body: Record<string, unknown> = {}) => sidecarPost("/desktop/playbooks/distill", body),
  teamPlanesStatus: () => sidecarGet("/desktop/team/planes/status"),
  teamPlanesReindex: (plane = "all") => sidecarPost("/desktop/team/planes/reindex", { plane }),
  teamPlanesReset: (body: { plane: string; project_id?: string; confirmed: boolean }) =>
    sidecarPost("/desktop/team/planes/reset", body),
  teamBrief: (projectId: string, moduleTopic: string) =>
    sidecarGet<{ status: string; brief_markdown?: string; counts?: Record<string, number>; error?: string }>(
      `/desktop/team/brief?project=${encodeURIComponent(projectId)}&module=${encodeURIComponent(moduleTopic)}`,
    ),
  teamDiagnostics: () => sidecarGet("/desktop/team/diagnostics"),
  valueSummary: (days = 7) =>
    sidecarGet<ValueSummaryResponse>(`/desktop/value-summary?days=${Math.max(1, Math.min(30, days))}`),
  quickLaunchOptions: (params?: {
    agent?: string;
    project?: string;
    workspacePath?: string;
    limit?: number;
  }) => {
    const p = params || {};
    return sidecarGet<QuickLaunchOptionsResponse>(
      `/desktop/quick-launch/options?agent=${encodeURIComponent(p.agent || "codex")}` +
        `&project=${encodeURIComponent(p.project || "")}` +
        `&workspace_path=${encodeURIComponent(p.workspacePath || "")}` +
        `&limit=${Math.max(1, Math.min(50, p.limit || 20))}`,
    );
  },
  quickLaunch: (body: {
    scenario: string;
    agent?: string;
    project_id?: string;
    workspace_path?: string;
    workspace_name?: string;
    target_id?: string;
    target_name?: string;
    task_kind?: "bug" | "optimize" | "feature" | string;
    topic?: string;
    prompt?: string;
    session_id?: string;
    session_agent?: string;
    session_title?: string;
    permission_mode?: string;
    dry_run?: boolean;
  }) => sidecarPost<QuickLaunchResponse>("/desktop/quick-launch", body),
};

export async function subscribeTauriEvents(handlers: {
  onSidecarEvent?: (payload: { event: string; data: Record<string, unknown> }) => void;
  onSidecarConnection?: (payload: { connected: boolean; port?: number }) => void;
  onNavigate?: (payload: { moduleId: string; params?: Record<string, string> }) => void;
  onUnityProjectHint?: (payload: { projectPath: string }) => void;
  onUpdateProgress?: (payload: UpdateProgressPayload) => void;
  onAutoUpdateEvent?: (payload: AutoUpdateEventPayload) => void;
}): Promise<() => void> {
  if (!isTauriRuntime()) return () => {};
  const unlisteners: UnlistenFn[] = [];
  if (handlers.onSidecarEvent) {
    unlisteners.push(await listen("sidecar-event", (ev) => handlers.onSidecarEvent?.(ev.payload as never)));
  }
  if (handlers.onSidecarConnection) {
    unlisteners.push(await listen("sidecar-connection", (ev) => handlers.onSidecarConnection?.(ev.payload as never)));
  }
  if (handlers.onNavigate) {
    unlisteners.push(await listen("workbench-navigate", (ev) => handlers.onNavigate?.(ev.payload as never)));
  }
  if (handlers.onUnityProjectHint) {
    unlisteners.push(await listen("unity-project-hint", (ev) => handlers.onUnityProjectHint?.(ev.payload as never)));
  }
  if (handlers.onUpdateProgress) {
    unlisteners.push(await listen("update-progress", (ev) => handlers.onUpdateProgress?.(ev.payload as never)));
  }
  if (handlers.onAutoUpdateEvent) {
    unlisteners.push(await listen("auto-update-event", (ev) => handlers.onAutoUpdateEvent?.(ev.payload as never)));
  }
  return () => {
    for (const un of unlisteners) un();
  };
}
