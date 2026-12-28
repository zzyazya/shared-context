import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Copy,
  FolderOpen,
  Play,
  RefreshCw,
  RotateCw,
  Server,
  Square,
  Terminal,
} from "lucide-react";
import { Badge, Button, Card, StatusDot, Switch } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import {
  controlService,
  fetchServiceLogs,
  openLocalPath,
  setServiceAutostart,
} from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { copyText, shortTime } from "@/lib/utils";

function ServicesView() {
  const { services, refreshServices, refreshAll, notify } = useWorkbench();
  const [busyKey, setBusyKey] = useState("");
  const [logTarget, setLogTarget] = useState<"sidecar" | "broker">("sidecar");
  const [logLines, setLogLines] = useState<string[]>([]);
  const [logPath, setLogPath] = useState("");
  const [loadingLogs, setLoadingLogs] = useState(false);
  const [autoRefreshLogs, setAutoRefreshLogs] = useState(false);

  const loadLogs = useCallback(async (target: "sidecar" | "broker") => {
    setLoadingLogs(true);
    try {
      const res = await fetchServiceLogs(target, 200);
      setLogLines(res.lines || []);
      setLogPath(res.log_path || "");
    } catch (err) {
      setLogLines([`日志读取失败：${err instanceof Error ? err.message : String(err)}`]);
    } finally {
      setLoadingLogs(false);
    }
  }, []);

  useEffect(() => {
    void loadLogs(logTarget);
  }, [logTarget, loadLogs]);

  useEffect(() => {
    if (!autoRefreshLogs) return;
    const id = window.setInterval(() => {
      void loadLogs(logTarget);
      void refreshServices();
    }, 3000);
    return () => window.clearInterval(id);
  }, [autoRefreshLogs, logTarget, loadLogs, refreshServices]);

  const runAction = async (target: "sidecar" | "broker", action: "start" | "stop" | "restart") => {
    const key = `${target}:${action}`;
    setBusyKey(key);
    try {
      const res = await controlService(target, action);
      const label = target === "sidecar" ? "本机 Sidecar" : "中央服 Broker";
      const actLabel = action === "start" ? "启动" : action === "stop" ? "停止" : "重启";
      const ctrl = (res?.control || {}) as Record<string, unknown>;
      const ctrlStatus = String(ctrl.status || "");
      const okStatuses = new Set(["ok", "started", "already_running", "running", "stopped"]);
      const nested = (ctrl.start || ctrl.result || {}) as Record<string, unknown>;
      const reason = String(nested.reason || ctrl.reason || "");
      if (ctrlStatus && !okStatuses.has(ctrlStatus)) {
        notify(`${label}${actLabel}未完成（${ctrlStatus}${reason ? `: ${reason}` : ""}）`, "danger");
      } else {
        notify(`${label} 已执行${actLabel}`, "success");
      }
      await refreshAll();
      await loadLogs(logTarget);
    } catch (err) {
      notify(`操作失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setBusyKey("");
    }
  };

  const toggleAutostart = async (target: "sidecar" | "broker", next: boolean) => {
    try {
      await setServiceAutostart(target, next);
      await refreshServices();
      notify(
        `${target === "sidecar" ? "本机 Sidecar" : "中央服 Broker"} 随应用自动启动已${next ? "开启" : "关闭"}`,
        "success",
      );
    } catch (err) {
      notify(`保存失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    }
  };

  const sc = services?.sidecar;
  const bk = services?.broker;

  return (
    <SettingPage
      title="服务与状态"
      description="随时查看本机 Sidecar 与（主机可见）中央服 Broker 的实时状态、PID、端口与日志，并手动启动、停止或重启。所有控制由桌面外壳直管，即使服务已停止也可随时恢复。"
      actions={
        <Button size="sm" variant="secondary" onClick={() => { void refreshServices(); void loadLogs(logTarget); }}>
          <RefreshCw className="w-4 h-4" /> 刷新状态
        </Button>
      }
    >
      {/* Local Sidecar Card */}
      <SettingSection
        title="本机插件服务（Local Sidecar）"
        description="负责本机工作区索引、Hook 监听、跨端通知与代理访问团队中央服"
        badge={
          <Badge tone={sc?.running ? "success" : "danger"}>
            <StatusDot tone={sc?.running ? "success" : "danger"} />
            {sc?.running ? `运行中 · ${sc.status}` : "已停止"}
          </Badge>
        }
        actions={
          <div className="flex items-center gap-2">
            {!sc?.running ? (
              <Button
                size="sm"
                variant="primary"
                loading={busyKey === "sidecar:start"}
                disabled={Boolean(busyKey)}
                onClick={() => void runAction("sidecar", "start")}
              >
                <Play className="w-3.5 h-3.5" /> 启动服务
              </Button>
            ) : (
              <>
                <Button
                  size="sm"
                  variant="secondary"
                  loading={busyKey === "sidecar:restart"}
                  disabled={Boolean(busyKey)}
                  onClick={() => void runAction("sidecar", "restart")}
                >
                  <RotateCw className="w-3.5 h-3.5" /> 重启
                </Button>
                <Button
                  size="sm"
                  variant="danger"
                  loading={busyKey === "sidecar:stop"}
                  disabled={Boolean(busyKey)}
                  onClick={() => void runAction("sidecar", "stop")}
                >
                  <Square className="w-3.5 h-3.5" /> 停止
                </Button>
              </>
            )}
          </div>
        }
      >
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 p-5 bg-[var(--bg)]/50">
          <div>
            <div className="text-xs text-[var(--text-muted)]">进程 PID</div>
            <div className="font-mono text-[15px] font-semibold mt-1 text-[var(--text)] selectable">
              {sc?.pid ?? "—"}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--text-muted)]">监听地址</div>
            <div className="font-mono text-[15px] font-semibold mt-1 text-[var(--text)] selectable">
              {sc?.port ? `${sc.host || "127.0.0.1"}:${sc.port}` : "—"}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--text-muted)]">启动时间</div>
            <div className="font-mono text-sm mt-1 text-[var(--text-secondary)]">
              {shortTime(sc?.started_at) || "—"}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--text-muted)]">运行环境</div>
            <div className="text-sm mt-1 text-[var(--text-secondary)]">
              {sc?.client_available ? "本机客户端就绪" : "未检测到客户端"}
            </div>
          </div>
        </div>
        <SettingRow
          label="打开工作台时自动启动本机 Sidecar"
          description="默认开启；关闭后你仍可随时点击上方「启动服务」手动拉起。"
          control={
            <Switch
              checked={sc?.autostart ?? true}
              onChange={(next) => void toggleAutostart("sidecar", next)}
            />
          }
        />
        <SettingRow
          label="状态与日志目录"
          description={<span className="font-mono text-xs selectable">{sc?.home || "—"}</span>}
          control={
            <div className="flex items-center gap-2">
              {sc?.log_path && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setLogTarget("sidecar");
                    void loadLogs("sidecar");
                  }}
                >
                  <Terminal className="w-3.5 h-3.5" /> 看日志
                </Button>
              )}
              {sc?.home && (
                <Button size="sm" variant="outline" onClick={() => void openLocalPath(sc.home)}>
                  <FolderOpen className="w-3.5 h-3.5" /> 打开目录
                </Button>
              )}
            </div>
          }
        />
      </SettingSection>

      {/* Host-Only Central Broker Card */}
      {bk?.is_host && (
        <SettingSection
          title="中央服主机服务（Team Broker）"
          description="仅当前已注册为中央服主机的机器可见，向全队提供共享知识库、收件箱与冲突雷达"
          badge={
            <Badge tone={bk.running ? "success" : "warning"}>
              <StatusDot tone={bk.running ? "success" : "warning"} />
              {bk.running ? `在线 · ${bk.status}` : "已停止"}
            </Badge>
          }
          actions={
            <div className="flex items-center gap-2">
              {!bk.running ? (
                <Button
                  size="sm"
                  variant="primary"
                  loading={busyKey === "broker:start"}
                  disabled={Boolean(busyKey)}
                  onClick={() => void runAction("broker", "start")}
                >
                  <Play className="w-3.5 h-3.5" /> 启动中央服
                </Button>
              ) : (
                <>
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={busyKey === "broker:restart"}
                    disabled={Boolean(busyKey)}
                    onClick={() => void runAction("broker", "restart")}
                  >
                    <RotateCw className="w-3.5 h-3.5" /> 重启
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    loading={busyKey === "broker:stop"}
                    disabled={Boolean(busyKey)}
                    onClick={() => void runAction("broker", "stop")}
                  >
                    <Square className="w-3.5 h-3.5" /> 停止
                  </Button>
                </>
              )}
            </div>
          }
        >
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 p-5 bg-[var(--bg)]/50">
            <div>
              <div className="text-xs text-[var(--text-muted)]">进程 PID</div>
              <div className="font-mono text-[15px] font-semibold mt-1 text-[var(--text)] selectable">
                {bk.pid ?? "—"}
              </div>
            </div>
            <div>
              <div className="text-xs text-[var(--text-muted)]">监听地址</div>
              <div className="font-mono text-[15px] font-semibold mt-1 text-[var(--text)] selectable">
                {bk.bind_host || "0.0.0.0"}:{bk.port || 8766}
              </div>
            </div>
            <div>
              <div className="text-xs text-[var(--text-muted)]">团队访问地址</div>
              <div className="font-mono text-sm truncate mt-1 text-[var(--text-secondary)] selectable">
                {bk.central_url || "—"}
              </div>
            </div>
            <div>
              <div className="text-xs text-[var(--text-muted)]">启动时间</div>
              <div className="font-mono text-sm mt-1 text-[var(--text-secondary)]">
                {shortTime(bk.started_at) || "—"}
              </div>
            </div>
          </div>
          <SettingRow
            label="随工作台自动启动中央服 Broker"
            description="关闭后启动工作台不会自动拉起中央服，适合临时维护或换机托管。"
            control={
              <Switch
                checked={bk.autostart ?? true}
                onChange={(next) => void toggleAutostart("broker", next)}
              />
            }
          />
          <SettingRow
            label="中央数据目录"
            description={<span className="font-mono text-xs selectable">{bk.team_home || "—"}</span>}
            control={
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setLogTarget("broker");
                    void loadLogs("broker");
                  }}
                >
                  <Server className="w-3.5 h-3.5" /> 看中央服日志
                </Button>
                {bk.team_home && (
                  <Button size="sm" variant="outline" onClick={() => void openLocalPath(bk.team_home!)}>
                    <FolderOpen className="w-3.5 h-3.5" /> 打开目录
                  </Button>
                )}
              </div>
            }
          />
        </SettingSection>
      )}

      {/* Live Service Logs Viewer */}
      <Card className="overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 border-b border-[var(--border)] bg-[var(--surface-subtle)]/55">
          <div className="flex items-center gap-3">
            <Terminal className="w-4 h-4 text-[var(--accent)]" />
            <span className="text-[15px] font-semibold">实时运行日志</span>
            <div className="inline-flex rounded-lg border border-[var(--border)] overflow-hidden">
              <button
                type="button"
                onClick={() => setLogTarget("sidecar")}
                className={`px-3 py-1 text-xs font-mono cursor-pointer ${
                  logTarget === "sidecar"
                    ? "bg-[var(--accent)] text-white font-medium"
                    : "bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                sidecar.log
              </button>
              {bk?.is_host && (
                <button
                  type="button"
                  onClick={() => setLogTarget("broker")}
                  className={`px-3 py-1 text-xs font-mono cursor-pointer ${
                    logTarget === "broker"
                      ? "bg-[var(--accent)] text-white font-medium"
                      : "bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)]"
                  }`}
                >
                  broker.log
                </button>
              )}
            </div>
          </div>

          <div className="flex items-center gap-2.5">
            <label className="inline-flex items-center gap-1.5 text-xs text-[var(--text-secondary)] cursor-pointer">
              <input
                type="checkbox"
                checked={autoRefreshLogs}
                onChange={(e) => setAutoRefreshLogs(e.target.checked)}
              />
              每 3 秒自动刷新
            </label>
            <Button
              size="xs"
              variant="ghost"
              onClick={async () => {
                if (await copyText(logLines.join("\n"))) notify("日志已复制到剪贴板", "success");
              }}
            >
              <Copy className="w-3.5 h-3.5" /> 复制
            </Button>
            {logPath && (
              <Button size="xs" variant="ghost" onClick={() => void openLocalPath(logPath)}>
                <FolderOpen className="w-3.5 h-3.5" /> 定位文件
              </Button>
            )}
            <Button size="xs" variant="secondary" loading={loadingLogs} onClick={() => void loadLogs(logTarget)}>
              刷新
            </Button>
          </div>
        </div>
        <pre className="p-4 bg-[var(--bg)] font-mono text-[12.5px] leading-6 text-[var(--text-secondary)] max-h-[380px] overflow-auto whitespace-pre-wrap selectable">
          {logLines.length > 0 ? logLines.join("\n") : "（日志文件为空或尚未生成）"}
        </pre>
      </Card>
    </SettingPage>
  );
}

export const servicesModule: WorkbenchModule = {
  id: "services",
  section: "settings",
  title: "服务与状态",
  description: "查看本机 Sidecar 与主机中央服状态、日志，随时启动/停止/重启",
  icon: Activity,
  order: 50,
  layout: "full",
  showInRail: true,
  availableWhenSidecarStopped: true,
  badge: (snap) => {
    if (!snap.sidecarRunning) return { dot: true, tone: "danger" };
    if (snap.isBrokerHost && !snap.brokerHostRunning) return { dot: true, tone: "warning" };
    return { dot: true, tone: "success" };
  },
  component: ServicesView,
  commands: [
    {
      id: "restart-sidecar",
      title: "重启本机 Sidecar 服务",
      keywords: ["sidecar", "restart", "重启", "服务"],
      run: async (ctx) => {
        await controlService("sidecar", "restart");
        ctx.notify("本机 Sidecar 已重启", "success");
        await ctx.refreshAll();
      },
    },
  ],
};
