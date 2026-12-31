import React from "react";
import {
  Activity,
  Command,
  Download,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  RefreshCw,
  Server,
  Sun,
  X,
} from "lucide-react";
import { Badge, Button, Select, StatusDot } from "@/components/ui/primitives";
import { moduleRegistry } from "@/core/module-registry";
import { SECTION_LABELS } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { formatBytes } from "@/lib/utils";
import { CommandPalette } from "./CommandPalette";
import { OnboardingGate } from "./OnboardingGate";

export function WorkbenchShell() {
  const {
    theme,
    toggleTheme,
    services,
    bootstrap,
    loadingBootstrap,
    initializingServices,
    sseConnected,
    projects,
    activeProjectId,
    setActiveProjectId,
    capabilities,
    badges,
    tabs,
    activeTabId,
    openTab,
    closeTab,
    focusTab,
    sidebarOpen,
    setSidebarOpen,
    setCommandPaletteOpen,
    refreshAll,
    toasts,
    dismissToast,
    updateInfo,
    checkingUpdates,
    updating,
    updateProgress,
    updateBannerDismissed,
    dismissUpdateBanner,
    checkUpdates,
    runHotUpdate,
  } = useWorkbench();

  const railModules = moduleRegistry.rail(capabilities);
  const groupedSections = moduleRegistry.grouped(capabilities);
  const activeTab = tabs.find((t) => t.tabId === activeTabId) || tabs[0];
  const activeModule = activeTab ? moduleRegistry.get(activeTab.moduleId) : undefined;

  const sidecarRunning = Boolean(services?.sidecar.running);
  const brokerHost = services?.broker;
  const isUnregistered = Boolean(sidecarRunning && !loadingBootstrap && bootstrap && !bootstrap.identity.exists);
  const onboardingAllowServiceView = activeModule?.id === "services" || activeModule?.id === "settings.updates";
  const needsOnboarding = isUnregistered && !onboardingAllowServiceView;
  const isBootstrappingInitial = !bootstrap && (initializingServices || loadingBootstrap);

  const displayName = bootstrap?.identity.display_name || bootstrap?.identity.user_id || "";
  const initials = displayName ? displayName.slice(0, 2).toUpperCase() : "SC";

  const renderMainContent = () => {
    if (isBootstrappingInitial && !onboardingAllowServiceView) {
      return (
        <div className="h-full w-full flex flex-col items-center justify-center gap-3 p-8 text-center">
          <div className="w-8 h-8 rounded-full border-2 border-[var(--accent)] border-t-transparent animate-spin" />
          <div className="text-sm font-medium text-[var(--text)]">正在启动本机服务并加载账号状态…</div>
          <div className="text-xs text-[var(--text-muted)]">
            首次打开将自动初始化本机 Sidecar 并进入注册引导
          </div>
        </div>
      );
    }
    if (needsOnboarding) {
      return <OnboardingGate />;
    }
    if (!activeModule) {
      return (
        <div className="p-8 text-sm text-[var(--text-muted)]">
          未找到模块：{activeTab?.moduleId}
        </div>
      );
    }
    if (!sidecarRunning && !activeModule.availableWhenSidecarStopped) {
      const ServicesComp = moduleRegistry.get("services")?.component;
      return (
        <div className="h-full flex flex-col">
          <div className="px-6 py-3 bg-[var(--warning-soft)] border-b border-[var(--warning)]/30 flex items-center justify-between gap-3">
            <div className="text-[13.5px] text-[var(--warning)] font-medium">
              本机 Sidecar 服务当前未运行，业务视图暂不可用。你可以直接在下方启动或查看日志。
            </div>
            <Button size="xs" variant="primary" onClick={() => openTab("services")}>
              前往服务与状态
            </Button>
          </div>
          <div className="flex-1 min-h-0">
            {ServicesComp ? <ServicesComp tab={{ tabId: "services", moduleId: "services", title: "服务与状态" }} /> : null}
          </div>
        </div>
      );
    }
    const ActiveComponent = activeModule.component;
    return <ActiveComponent key={activeTab.tabId} tab={activeTab} />;
  };

  return (
    <div className="flex flex-col h-full w-full overflow-hidden bg-[var(--bg)] text-[var(--text)]">
      {/* Main 3-column workbench area */}
      <div className="flex flex-1 min-h-0 overflow-hidden">
        {/* 1. Far-left 56px Activity Rail (hidden during distraction-free first-run registration) */}
        {!needsOnboarding && (
        <aside className="w-14 shrink-0 bg-[var(--rail)] border-r border-[var(--border)] flex flex-col items-center py-2.5 justify-between">
          <div className="flex flex-col items-center gap-1.5 w-full px-1.5">
            <button
              type="button"
              onClick={() => setSidebarOpen(!sidebarOpen)}
              title={sidebarOpen ? "收起侧栏" : "展开侧栏"}
              className="w-10 h-10 rounded-lg flex items-center justify-center text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer mb-1 transition-colors"
            >
              {sidebarOpen ? <PanelLeftClose className="w-[18px] h-[18px]" /> : <PanelLeftOpen className="w-[18px] h-[18px]" />}
            </button>

            {railModules.map((mod) => {
              const Icon = mod.icon;
              const isActive = activeTab?.moduleId === mod.id;
              const badge = mod.badge?.(badges);
              return (
                <button
                  key={mod.id}
                  type="button"
                  onClick={() => openTab(mod.id)}
                  title={mod.title}
                  className={`relative w-10 h-10 rounded-lg flex items-center justify-center cursor-pointer transition-colors ${
                    isActive
                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)]"
                  }`}
                >
                  {isActive && (
                    <span className="absolute left-0 top-2 bottom-2 w-[3px] rounded-r bg-[var(--accent)]" />
                  )}
                  <Icon className="w-[19px] h-[19px]" />
                  {badge?.count ? (
                    <span className="absolute -top-0.5 -right-0.5 min-w-[18px] h-[18px] px-1 rounded-full bg-[var(--accent)] text-white text-[11px] font-semibold flex items-center justify-center leading-none">
                      {badge.count > 99 ? "99+" : badge.count}
                    </span>
                  ) : badge?.dot ? (
                    <span
                      className={`absolute top-1.5 right-1.5 w-2.5 h-2.5 rounded-full ring-2 ring-[var(--rail)] ${
                        badge.tone === "danger"
                          ? "bg-[var(--danger)]"
                          : badge.tone === "warning"
                            ? "bg-[var(--warning)]"
                            : "bg-[var(--success)]"
                      }`}
                    />
                  ) : null}
                </button>
              );
            })}
          </div>

          <div className="flex flex-col items-center gap-1.5 w-full px-1.5">
            <button
              type="button"
              onClick={() => setCommandPaletteOpen(true)}
              title="全局命令面板 (Ctrl+K)"
              className="w-10 h-10 rounded-lg flex items-center justify-center text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
            >
              <Command className="w-[18px] h-[18px]" />
            </button>
            <button
              type="button"
              onClick={toggleTheme}
              title={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
              className="w-10 h-10 rounded-lg flex items-center justify-center text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
            >
              {theme === "dark" ? <Sun className="w-[18px] h-[18px]" /> : <Moon className="w-[18px] h-[18px]" />}
            </button>
          </div>
        </aside>
        )}

        {/* 2. Collapsible Navigation Sidebar */}
        {!needsOnboarding && sidebarOpen && (
          <aside className="w-64 shrink-0 bg-[var(--sidebar)] border-r border-[var(--border)] flex flex-col min-h-0">
            {/* Project switcher & user identity header */}
            <div className="p-3.5 border-b border-[var(--border)] space-y-3">
              <div className="flex items-center justify-between gap-2.5">
                <div className="flex items-center gap-2.5 min-w-0">
                  <div className="w-8 h-8 rounded-lg bg-[var(--accent-soft)] border border-[var(--accent)]/30 text-[var(--accent)] text-xs font-semibold flex items-center justify-center shrink-0">
                    {initials}
                  </div>
                  <div className="min-w-0">
                    <div className="text-[13.5px] font-semibold tracking-tight text-[var(--text)] truncate">
                      {bootstrap?.identity.exists
                        ? bootstrap.identity.display_name || bootstrap.identity.user_id
                        : "Shared Context"}
                    </div>
                    <div className="text-xs text-[var(--text-muted)] font-mono truncate">
                      {bootstrap?.identity.exists ? bootstrap.identity.user_id : "未登记成员"}
                    </div>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void refreshAll(true)}
                  title="刷新全部数据"
                  className="p-1.5 rounded-lg text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer transition-colors"
                >
                  <RefreshCw className="w-4 h-4" />
                </button>
              </div>

              {projects.length > 0 && (
                <Select
                  value={activeProjectId}
                  onChange={(e) => setActiveProjectId(e.target.value)}
                  className="w-full h-8.5 text-[13px] bg-[var(--surface)]"
                >
                  {projects.map((p) => (
                    <option key={p.id} value={p.id}>
                      项目：{p.name}
                    </option>
                  ))}
                </Select>
              )}
            </div>

            {/* Declarative grouped module tree */}
            <nav className="flex-1 overflow-y-auto px-2.5 pt-3.5 pb-8 space-y-5">
              {groupedSections.map(({ section, modules }) => (
                <div key={section}>
                  <div className="px-2.5 mb-1.5 text-[11.5px] font-semibold tracking-wider text-[var(--text-muted)]">
                    {SECTION_LABELS[section]}
                  </div>
                  <div className="space-y-0.5">
                    {modules.map((mod) => {
                      const Icon = mod.icon;
                      const isActive = activeTab?.moduleId === mod.id;
                      const badge = mod.badge?.(badges);
                      return (
                        <button
                          key={mod.id}
                          type="button"
                          onClick={() => openTab(mod.id)}
                          className={`w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg text-[13.5px] cursor-pointer transition-colors ${
                            isActive
                              ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                              : "text-[var(--text-secondary)] hover:bg-[var(--surface-hover)] hover:text-[var(--text)]"
                          }`}
                        >
                          <span className="flex items-center gap-2.5 min-w-0">
                            <Icon className="w-4 h-4 shrink-0" />
                            <span className="truncate">{mod.title}</span>
                          </span>
                          {badge?.count ? (
                            <Badge tone={badge.tone || "accent"}>{badge.count}</Badge>
                          ) : badge?.dot ? (
                            <StatusDot tone={badge.tone === "accent" ? "success" : (badge.tone || "success")} />
                          ) : null}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))}
            </nav>
          </aside>
        )}

        {/* 3. Right Content Column (Multi-Tab Bar + Active Module Surface) */}
        <main className="flex-1 flex flex-col min-w-0 min-h-0 overflow-hidden">
          {/* Top Multi-Tab Strip (replaced with clean banner when unregistered in service view) */}
          {!needsOnboarding && (
          <div
            onWheel={(e) => {
              if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
                e.currentTarget.scrollLeft += e.deltaY;
              }
            }}
            className="h-11 shrink-0 bg-[var(--sidebar)] border-b border-[var(--border)] flex items-center overflow-x-auto no-scrollbar px-2.5 gap-1.5"
          >
            {isUnregistered && (
              <Button
                size="xs"
                variant="primary"
                onClick={() => openTab("overview")}
                className="shrink-0 mr-1"
              >
                ← 返回注册引导
              </Button>
            )}
            {tabs.map((tab) => {
              const mod = moduleRegistry.get(tab.moduleId);
              const Icon = mod?.icon;
              const isActive = tab.tabId === activeTab?.tabId;
              return (
                <div
                  key={tab.tabId}
                  onClick={() => focusTab(tab.tabId)}
                  onMouseDown={(e) => {
                    if (e.button === 1 && !tab.pinned) {
                      e.preventDefault();
                      closeTab(tab.tabId);
                    }
                  }}
                  className={`group relative flex items-center gap-2 h-8 px-3 rounded-lg text-[13px] cursor-pointer shrink-0 max-w-[220px] border transition-colors ${
                    isActive
                      ? "bg-[var(--surface)] text-[var(--text)] border-[var(--border-strong)]/80 font-medium shadow-xs"
                      : "bg-transparent text-[var(--text-muted)] border-transparent hover:bg-[var(--surface-hover)] hover:text-[var(--text)]"
                  }`}
                >
                  {isActive && (
                    <span className="absolute left-2.5 right-2.5 -bottom-[1px] h-[2px] rounded-full bg-[var(--accent)]" />
                  )}
                  {Icon && <Icon className={`w-3.5 h-3.5 shrink-0 ${isActive ? "text-[var(--accent)]" : ""}`} />}
                  <span className="truncate">{tab.title}</span>
                  {!tab.pinned && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        closeTab(tab.tabId);
                      }}
                      className={`p-0.5 rounded hover:bg-[var(--surface-subtle)] text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer transition-opacity ${
                        isActive ? "opacity-60 hover:opacity-100" : "opacity-0 group-hover:opacity-100"
                      }`}
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>
          )}

          {/* Hot-Update Banner */}
          {(updating || (updateInfo?.update_available && !updateBannerDismissed)) && (
            <div className="shrink-0 px-4 py-2 bg-[var(--accent-soft)] border-b border-[var(--accent)]/30 flex items-center justify-between gap-3 text-xs">
              <div className="flex items-center gap-2.5 min-w-0">
                <Download className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
                {updating && updateProgress ? (
                  <div className="flex items-center gap-3 min-w-0">
                    <span className="font-medium text-[var(--text)] truncate">
                      {updateProgress.message} ({updateProgress.percent}%)
                    </span>
                    <div className="w-32 h-1.5 rounded-full bg-[var(--surface)] overflow-hidden shrink-0">
                      <div
                        className="h-full bg-[var(--accent)] transition-all duration-200"
                        style={{ width: `${Math.min(100, Math.max(4, updateProgress.percent))}%` }}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="flex items-center gap-2 min-w-0 truncate">
                    <span className="font-semibold text-[var(--text)] shrink-0">
                      发现新版本 v{updateInfo?.remote?.version || "1.0.0"} (Build #{updateInfo?.remote?.build_number})
                    </span>
                    <span className="text-[var(--text-secondary)] shrink-0">
                      {[
                        updateInfo?.workbench_needs_update ? "工作台" : "",
                        updateInfo?.client_needs_update ? "客户端" : "",
                      ]
                        .filter(Boolean)
                        .join(" + ")}
                      {updateInfo?.download_bytes ? ` · ${formatBytes(updateInfo.download_bytes)}` : ""}
                    </span>
                    {updateInfo?.remote?.notes && (
                      <span className="text-[var(--text-muted)] truncate">
                        — {updateInfo.remote.notes}
                      </span>
                    )}
                  </div>
                )}
              </div>
              {!updating && (
                <div className="flex items-center gap-1.5 shrink-0">
                  <Button size="xs" variant="primary" onClick={() => void runHotUpdate()}>
                    <Download className="w-3 h-3" /> 立即热更
                  </Button>
                  <button
                    type="button"
                    onClick={dismissUpdateBanner}
                    title="稍后再说"
                    className="p-1 rounded text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              )}
            </div>
          )}

          {/* Module Content Area */}
          <div className="flex-1 min-h-0 min-w-0 overflow-hidden relative">
            {renderMainContent()}
          </div>
        </main>
      </div>

      {/* 4. Bottom Status Bar — Clickable Service Lamps jump straight to Services Panel */}
      <footer className="h-8 shrink-0 bg-[var(--rail)] border-t border-[var(--border)] px-3.5 flex items-center justify-between text-xs text-[var(--text-muted)]">
        <div className="flex items-center gap-4 min-w-0">
          <button
            type="button"
            onClick={() => openTab("services")}
            title="点击打开「服务与状态」面板，查看日志或启动/停止/重启服务"
            className="inline-flex items-center gap-1.5 hover:text-[var(--text)] cursor-pointer transition-colors"
          >
            <StatusDot tone={sidecarRunning ? "success" : "danger"} pulse={sidecarRunning && sseConnected} />
            <Activity className="w-3.5 h-3.5" />
            <span>
              Sidecar {sidecarRunning ? `运行中 :${services?.sidecar.port || ""}` : "已停止（点此管理）"}
            </span>
          </button>

          {brokerHost?.is_host ? (
            <button
              type="button"
              onClick={() => openTab("services")}
              title="点击管理本机托管的中央 Broker 服务"
              className="inline-flex items-center gap-1.5 hover:text-[var(--text)] cursor-pointer transition-colors"
            >
              <StatusDot tone={brokerHost.running ? "success" : "warning"} />
              <Server className="w-3.5 h-3.5" />
              <span>
                主机中央服 {brokerHost.running ? `在线 :${brokerHost.port || 8766}` : "已停止"}
              </span>
            </button>
          ) : (
            <span className="inline-flex items-center gap-1.5">
              <StatusDot tone={capabilities.brokerReachable ? "success" : "warning"} />
              <span>中央服 {capabilities.brokerReachable ? "在线" : "未连接"}</span>
            </span>
          )}

          {badges.unreadInbox > 0 && (
            <button
              type="button"
              onClick={() => openTab("inbox")}
              className="text-[var(--accent)] hover:underline cursor-pointer font-medium"
            >
              {badges.unreadInbox} 条待处理同步
            </button>
          )}
        </div>

        <div className="flex items-center gap-4 shrink-0">
          <button
            type="button"
            onClick={() => setCommandPaletteOpen(true)}
            className="inline-flex items-center gap-1.5 hover:text-[var(--text)] cursor-pointer"
          >
            <kbd className="font-mono text-[11px] px-1.5 py-0.5 rounded bg-[var(--surface-subtle)] border border-[var(--border)]">
              Ctrl+K
            </kbd>
            <span>命令</span>
          </button>
          <button
            type="button"
            onClick={toggleTheme}
            className="inline-flex items-center gap-1.5 hover:text-[var(--text)] cursor-pointer"
          >
            {theme === "dark" ? <Sun className="w-3.5 h-3.5" /> : <Moon className="w-3.5 h-3.5" />}
            <span>{theme === "dark" ? "浅色" : "深色"}</span>
          </button>
          {updateInfo?.update_available ? (
            <button
              type="button"
              disabled={updating}
              onClick={() => openTab("settings.updates")}
              title={`发现 Build #${updateInfo.remote?.build_number}，点击前往「版本与更新」`}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--accent)] text-white font-mono text-[11px] font-medium hover:bg-[var(--accent-hover)] cursor-pointer"
            >
              <Download className="w-3 h-3" />
              <span>{updating ? "热更中…" : `更新 b${updateInfo.remote?.build_number}`}</span>
            </button>
          ) : (
            <button
              type="button"
              disabled={checkingUpdates}
              onClick={() => openTab("settings.updates")}
              title="点击打开「版本与更新」页面"
              className="font-mono opacity-80 hover:opacity-100 hover:text-[var(--text)] cursor-pointer"
            >
              {checkingUpdates
                ? "检查更新…"
                : `v${bootstrap?.version || updateInfo?.local?.workbench_version || "1.0.0"}${
                    updateInfo?.local?.workbench_build_number &&
                    updateInfo.local.workbench_build_number < 1_000_000
                      ? ` · b${updateInfo.local.workbench_build_number}`
                      : ""
                  }`}
            </button>
          )}
        </div>
      </footer>

      {/* Actionable Toast Notifications */}
      {toasts.length > 0 && (
        <div className="fixed bottom-11 right-5 z-50 flex flex-col gap-2.5 max-w-md">
          {toasts.map((t) => {
            const borderTone =
              t.tone === "success"
                ? "border-[var(--success)]/45"
                : t.tone === "warning"
                  ? "border-[var(--warning)]/45"
                  : t.tone === "danger"
                    ? "border-[var(--danger)]/45"
                    : "border-[var(--accent)]/45";
            return (
              <div
                key={t.id}
                className={`rounded-xl bg-[var(--surface)] border ${borderTone} shadow-2xl px-4 py-3 flex items-center justify-between gap-3`}
              >
                <span className="text-[13px] text-[var(--text)] leading-snug">{t.message}</span>
                <div className="flex items-center gap-2 shrink-0">
                  {t.actionLabel && t.onAction && (
                    <Button
                      size="xs"
                      variant="primary"
                      onClick={() => {
                        dismissToast(t.id);
                        t.onAction?.();
                      }}
                    >
                      {t.actionLabel}
                    </Button>
                  )}
                  <button
                    type="button"
                    onClick={() => dismissToast(t.id)}
                    className="text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer"
                  >
                    <X className="w-4 h-4" />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      <CommandPalette />
    </div>
  );
}
