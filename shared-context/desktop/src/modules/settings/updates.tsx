import React, { useCallback, useEffect, useState } from "react";
import {
  CheckCircle2,
  Download,
  FolderOpen,
  HardDrive,
  Package,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { Badge, Button, Card, Switch } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { getStorageStats, openLocalPath, pruneLocalReleases, setAutoUpdate } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { LocalStorageStats } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { formatBytes, shortTime } from "@/lib/utils";

function formatBuildLabel(buildNumber?: number): string {
  const n = Number(buildNumber || 0);
  if (n > 0 && n < 1_000_000) return `Build #${n}`;
  return "未标记";
}

function UpdatesSettingsView() {
  const {
    notify,
    updateInfo,
    checkingUpdates,
    updating,
    updateProgress,
    checkUpdates,
    runHotUpdate,
  } = useWorkbench();

  const [storageStats, setStorageStats] = useState<LocalStorageStats | null>(
    updateInfo?.storage || null,
  );
  const [pruning, setPruning] = useState(false);
  const [togglingAutoUpdate, setTogglingAutoUpdate] = useState(false);
  const autoUpdateEnabled = updateInfo?.auto_update !== false;

  const handleToggleAutoUpdate = async (enabled: boolean) => {
    setTogglingAutoUpdate(true);
    try {
      await setAutoUpdate(enabled);
      notify(
        enabled
          ? "已开启静默自动热更：启动时及每 2 分钟自动检查并静默升级"
          : "已暂停自动热更，你仍可随时点击「一键热更」手动更新",
        "success",
      );
      await checkUpdates(false);
    } catch (err) {
      notify(`保存失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setTogglingAutoUpdate(false);
    }
  };

  const loadStorage = useCallback(async () => {
    try {
      const stats = await getStorageStats();
      if (stats) setStorageStats(stats);
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void loadStorage();
  }, [loadStorage]);

  useEffect(() => {
    if (updateInfo?.storage) setStorageStats(updateInfo.storage);
  }, [updateInfo?.storage]);

  const handlePruneCache = async () => {
    setPruning(true);
    try {
      const res = await pruneLocalReleases();
      if (res.storage) setStorageStats(res.storage);
      if (res.removed_dirs > 0 || res.freed_bytes > 0) {
        notify(
          `已清理 ${res.removed_dirs} 个旧版本目录，释放 ${formatBytes(res.freed_bytes)} 空间`,
          "success",
        );
      } else {
        notify("本地仅保留当前在用与回滚版本，无需清理", "info");
      }
    } catch (err) {
      notify(`清理失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setPruning(false);
    }
  };

  const remote = updateInfo?.remote;
  const local = updateInfo?.local;
  const wbArt = remote?.artifacts?.workbench;
  const cliArt = remote?.artifacts?.client;

  return (
    <SettingPage
      title="版本与更新"
      description="从团队中央服按组件增量热更工作台（~6 MB）与客户端（~27 MB），无需重新拉取 Unity 工程；同时管理本机 MCP 发布包缓存空间。"
      actions={
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            loading={checkingUpdates}
            disabled={updating}
            onClick={() => void checkUpdates(true)}
          >
            <RefreshCw className="w-3.5 h-3.5" /> 检查更新
          </Button>
          {updateInfo?.update_available && (
            <Button size="sm" variant="primary" loading={updating} onClick={() => void runHotUpdate()}>
              <Download className="w-3.5 h-3.5" /> 一键热更
              {updateInfo.download_bytes ? ` (${formatBytes(updateInfo.download_bytes)})` : ""}
            </Button>
          )}
        </div>
      }
    >
      {/* Hot-update status & components */}
      <SettingSection
        title="中央服增量热更"
        description="按组件比对 SHA-256，只下载实际发生变化的组件；工作台固定在统一路径，热更后任务栏图标与快捷方式不变。"
        badge={
          updateInfo?.update_available ? (
            <Badge tone="accent">可热更 · Build #{remote?.build_number}</Badge>
          ) : updateInfo?.status === "ok" ? (
            <Badge tone="success">
              <CheckCircle2 className="w-3 h-3" /> 已是最新
            </Badge>
          ) : updateInfo?.status === "no_release" ? (
            <Badge tone="neutral">中央服暂未发版</Badge>
          ) : undefined
        }
      >
        {updating && updateProgress && (
          <div className="px-5 py-3.5 bg-[var(--accent-soft)]/50 border-b border-[var(--accent)]/25 space-y-2">
            <div className="flex items-center justify-between text-xs font-medium text-[var(--text)]">
              <span>{updateProgress.message}</span>
              <span className="font-mono">{updateProgress.percent}%</span>
            </div>
            <div className="w-full h-2 rounded-full bg-[var(--surface)] overflow-hidden">
              <div
                className="h-full bg-[var(--accent)] transition-all duration-200"
                style={{ width: `${Math.min(100, Math.max(4, updateProgress.percent))}%` }}
              />
            </div>
          </div>
        )}

        {updateInfo?.auto_update_paused && updateInfo?.update_available && (
          <div className="px-5 py-3 bg-amber-500/10 border-b border-amber-500/30 text-xs text-amber-300">
            自动热更检测到连续重试已触发防循环保护，请点击右上角「一键热更」手动重试一次。
          </div>
        )}

        <SettingRow
          label="静默自动热更"
          description="启动时立即比对中央服版本号，运行与托盘后台期间每 2 分钟自动检测；有新版本时静默下载校验并自动完成更新（托盘状态下重启不弹窗打扰）。"
          control={
            <Switch
              checked={autoUpdateEnabled}
              disabled={togglingAutoUpdate}
              onChange={(next) => void handleToggleAutoUpdate(next)}
            />
          }
        />

        <SettingRow
          label="中央服最新版本"
          description={
            remote ? (
              <span>
                {remote.notes || "无更新说明"}
                {remote.published_at ? ` · 发布于 ${shortTime(remote.published_at)}` : ""}
              </span>
            ) : (
              <span>点击右上角「检查更新」向团队中央服查询最新版本</span>
            )
          }
          control={
            <span className="font-mono text-xs text-[var(--text)]">
              {remote ? `v${remote.version} · Build #${remote.build_number}` : "—"}
            </span>
          }
        />

        <SettingRow
          label="桌面工作台（Workbench）"
          description={
            <span className="font-mono text-xs">
              {local?.workbench_using_fixed_path
                ? "固定路径已启用（任务栏图标持久锁定）"
                : local?.workbench_exe || "等待同步到固定路径"}
            </span>
          }
          control={
            <div className="flex items-center gap-2">
              <span className="font-mono text-xs text-[var(--text-muted)]">
                {formatBuildLabel(local?.workbench_build_number)}
              </span>
              {wbArt && (
                <Badge tone={updateInfo?.workbench_needs_update ? "accent" : "success"}>
                  {updateInfo?.workbench_needs_update
                    ? `待更新 · ${formatBytes(wbArt.size_bytes)}`
                    : "最新"}
                </Badge>
              )}
            </div>
          }
        />

        <SettingRow
          label="本机插件客户端（Sidecar / MCP / Hook）"
          description={
            <span className="font-mono text-xs truncate max-w-md inline-block">
              {local?.client_installed
                ? "热更后自动平滑重启 Sidecar，无需重启工作台窗口"
                : "未检测到冻结版客户端"}
            </span>
          }
          control={
            <div className="flex items-center gap-2">
              <span className="font-mono text-xs text-[var(--text-muted)]">
                {formatBuildLabel(local?.client_build_number)}
              </span>
              {cliArt && local?.client_installed && (
                <Badge tone={updateInfo?.client_needs_update ? "accent" : "success"}>
                  {updateInfo?.client_needs_update
                    ? `待更新 · ${formatBytes(cliArt.size_bytes)}`
                    : "最新"}
                </Badge>
              )}
            </div>
          }
        />
      </SettingSection>

      {/* Local release cache stats & cleaner */}
      <SettingSection
        title="本机发布包缓存空间"
        description="每次更新会自动回收旧版本目录（默认仅保留当前在用 + 最近 1 个回滚备份），你也可以随时在此手动清理。"
        actions={
          <div className="flex items-center gap-2">
            {storageStats?.mcp_root && (
              <Button size="sm" variant="outline" onClick={() => void openLocalPath(storageStats.mcp_root)}>
                <FolderOpen className="w-3.5 h-3.5" /> 打开缓存目录
              </Button>
            )}
            <Button size="sm" variant="secondary" loading={pruning} onClick={() => void handlePruneCache()}>
              <Trash2 className="w-3.5 h-3.5" /> 一键清理旧版本
            </Button>
          </div>
        }
      >
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3.5 p-5 bg-[var(--bg)]/50">
          <Card className="p-3.5">
            <div className="text-xs text-[var(--text-muted)] flex items-center gap-1.5">
              <HardDrive className="w-3.5 h-3.5" /> 总缓存占用
            </div>
            <div className="font-mono text-lg font-semibold mt-1.5 text-[var(--text)]">
              {storageStats ? formatBytes(storageStats.total_bytes) : "—"}
            </div>
          </Card>
          <Card className="p-3.5">
            <div className="text-xs text-[var(--text-muted)] flex items-center gap-1.5">
              <Package className="w-3.5 h-3.5" /> Unity 解压目录
            </div>
            <div className="font-mono text-lg font-semibold mt-1.5 text-[var(--text)]">
              {storageStats ? `${storageStats.release_dirs} 个` : "—"}
            </div>
            <div className="text-[11px] font-mono text-[var(--text-muted)] mt-0.5">
              {storageStats ? formatBytes(storageStats.releases_bytes) : ""}
            </div>
          </Card>
          <Card className="p-3.5">
            <div className="text-xs text-[var(--text-muted)]">客户端热更目录</div>
            <div className="font-mono text-lg font-semibold mt-1.5 text-[var(--text)]">
              {storageStats ? `${storageStats.client_release_dirs} 个` : "—"}
            </div>
            <div className="text-[11px] font-mono text-[var(--text-muted)] mt-0.5">
              {storageStats ? formatBytes(storageStats.client_releases_bytes) : ""}
            </div>
          </Card>
          <Card className="p-3.5">
            <div className="text-xs text-[var(--text-muted)]">可回收旧版本</div>
            <div className="font-mono text-lg font-semibold mt-1.5 text-[var(--text)]">
              {storageStats ? formatBytes(storageStats.reclaimable_bytes) : "—"}
            </div>
            <div className="text-[11px] font-mono text-[var(--text-muted)] mt-0.5">
              {storageStats
                ? storageStats.reclaimable_dirs > 0
                  ? `${storageStats.reclaimable_dirs} 个目录可清理`
                  : "已保持精简"
                : ""}
            </div>
          </Card>
        </div>
      </SettingSection>
    </SettingPage>
  );
}

export const updatesSettingsModule: WorkbenchModule = {
  id: "settings.updates",
  section: "settings",
  title: "版本与更新",
  description: "中央服增量热更工作台与客户端，以及本机发布包缓存空间管理",
  icon: Download,
  order: 66,
  layout: "settings",
  availableWhenSidecarStopped: true,
  badge: (snap) => (snap.updateAvailable ? { dot: true, tone: "accent" } : null),
  component: UpdatesSettingsView,
  commands: [
    {
      id: "open-updates",
      title: "检查版本更新与缓存清理",
      keywords: ["update", "hotfix", "release", "版本", "热更", "更新", "缓存", "清理"],
      run: (ctx) => {
        ctx.openTab("settings.updates");
      },
    },
  ],
};
