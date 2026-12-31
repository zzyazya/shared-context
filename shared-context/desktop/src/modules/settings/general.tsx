import React, { useEffect, useState } from "react";
import { BellRing, FolderOpen, Monitor, Moon, Save, Settings, Sun } from "lucide-react";
import { Badge, Button, Input, Switch } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import {
  api,
  createDesktopShortcut,
  openLocalPath,
  previewDesktopPopup,
  setCloseToTray,
  setLaunchOnLogin,
} from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";

function GeneralSettingsView() {
  const { bootstrap, services, recentInboxItems, theme, setTheme, refreshBootstrap, refreshServices, notify } = useWorkbench();
  const [displayName, setDisplayName] = useState(bootstrap?.identity.display_name || "");
  const [jobTitle, setJobTitle] = useState(bootstrap?.identity.job_title || "");
  const [saving, setSaving] = useState(false);
  const [shortcutBusy, setShortcutBusy] = useState(false);

  useEffect(() => {
    setDisplayName(bootstrap?.identity.display_name || "");
    setJobTitle(bootstrap?.identity.job_title || "");
  }, [bootstrap?.identity.display_name, bootstrap?.identity.job_title]);

  const saveProfile = async () => {
    setSaving(true);
    try {
      const res = await api.updateProfile({ display_name: displayName.trim(), job_title: jobTitle.trim() });
      if (res.status === "ok") {
        notify("个人资料已保存并同步", "success");
        await refreshBootstrap();
      } else {
        notify(String(res.reason || "保存失败"), "danger");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleShortcut = async () => {
    setShortcutBusy(true);
    try {
      const res = await createDesktopShortcut();
      if (res.status === "ok") {
        notify(`已创建桌面快捷方式：${res.shortcut_path || ""}`, "success");
      } else {
        notify("创建快捷方式未成功", "warning");
      }
    } catch (err) {
      notify(`创建失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setShortcutBusy(false);
    }
  };

  return (
    <SettingPage
      title="本机与身份"
      description="管理你的团队成员名片、外观主题、系统托盘行为以及桌面快捷方式。"
    >
      <SettingSection
        title="成员身份与设备绑定"
        description="本机采用免密设备凭据直连中央服；老用户升级后自动沿用原工号与设备 ID。"
        badge={
          bootstrap?.identity.exists ? (
            <Badge tone="success">已绑定 · {bootstrap.identity.user_id}</Badge>
          ) : (
            <Badge tone="warning">未绑定</Badge>
          )
        }
      >
        <SettingRow
          label="成员工号 & 设备 ID"
          description={
            <span className="font-mono selectable">
              {bootstrap?.identity.user_id || "—"} · {bootstrap?.identity.local_device_id || "—"}
            </span>
          }
          control={<Badge tone="neutral">{bootstrap?.identity.team_id || "default-team"}</Badge>}
        />
        <SettingRow
          label="姓名 / 昵称"
          description="展示在收件箱、改动冲突雷达和协作通知卡片中"
          control={
            <Input
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="输入姓名或昵称"
              className="w-64"
            />
          }
        />
        <SettingRow
          label="岗位角色"
          description="如 客户端程序 / 服务端 / 战斗策划 / 美术"
          control={
            <div className="flex items-center gap-2">
              <Input
                value={jobTitle}
                onChange={(e) => setJobTitle(e.target.value)}
                placeholder="输入岗位"
                className="w-52"
              />
              <Button variant="primary" size="sm" loading={saving} onClick={() => void saveProfile()}>
                <Save className="w-3.5 h-3.5" /> 保存
              </Button>
            </div>
          }
        />
      </SettingSection>

      <SettingSection title="外观与桌面体验" description="工作台默认深色主题，可随时切换浅色主题。">
        <SettingRow
          label="界面主题"
          description="自动持久化在本机，下次打开保持一致"
          control={
            <div className="inline-flex rounded-md border border-[var(--border)] overflow-hidden">
              <button
                type="button"
                onClick={() => setTheme("dark")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 text-xs cursor-pointer ${
                  theme === "dark"
                    ? "bg-[var(--accent)] text-white"
                    : "bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <Moon className="w-3.5 h-3.5" /> 深色（默认）
              </button>
              <button
                type="button"
                onClick={() => setTheme("light")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 text-xs cursor-pointer ${
                  theme === "light"
                    ? "bg-[var(--accent)] text-white"
                    : "bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <Sun className="w-3.5 h-3.5" /> 浅色
              </button>
            </div>
          }
        />
        <SettingRow
          label="开机自动启动"
          description="默认开启：随 Windows 登录静默启动到系统托盘，自动拉起本机插件服（Sidecar），确保右下角跨端通知与冲突预审弹窗随时就绪。"
          control={
            <Switch
              checked={services?.launch_on_login ?? true}
              onChange={async (next) => {
                try {
                  await setLaunchOnLogin(next);
                  await refreshServices();
                  notify(
                    next
                      ? "已开启开机自动启动（登录 Windows 后静默驻留托盘并拉起插件服）"
                      : "已关闭开机自动启动",
                    "success",
                  );
                } catch (err) {
                  notify(
                    `设置开机自启失败：${err instanceof Error ? err.message : String(err)}`,
                    "danger",
                  );
                }
              }}
            />
          }
        />
        <SettingRow
          label="关闭窗口时最小化到系统托盘"
          description="开启后点击右上角 × 会驻留在托盘继续接收跨端通知；可从托盘菜单彻底退出。"
          control={
            <Switch
              checked={services?.close_to_tray ?? true}
              onChange={async (next) => {
                await setCloseToTray(next);
                await refreshServices();
                notify(next ? "已开启关闭最小化到托盘" : "关闭窗口将直接退出工作台", "success");
              }}
            />
          }
        />
        <SettingRow
          label="桌面右下角通知弹窗"
          description="当工作台在后台或托盘时，收到同事同步或冲突预审会弹出桌面悬浮卡片；点击卡片即可唤醒工作台并自动选中对应条目。"
          control={
            <Button
              size="sm"
              variant="secondary"
              onClick={async () => {
                const sample = recentInboxItems[0];
                await previewDesktopPopup(
                  sample
                    ? {
                        event_key: `test-popup-${Date.now()}`,
                        target_module: "inbox",
                        selected_id: sample.handoff_id,
                        sender: sample.sender_display_name || sample.sender,
                        tag: sample.has_change_bundle ? "含变更包" : "测试通知",
                        tone: "accent",
                        title: sample.title,
                        summary: sample.next_action || sample.text || "点击弹窗即可立即打开工作台并定位到此条记录。",
                        meta: sample.has_change_bundle ? "附带本地变更包 Diff" : "点击卡片测试定位跳转",
                        timestamp: "刚刚",
                        is_preview: true,
                      }
                    : undefined,
                );
                notify("已在屏幕右下角弹出测试通知卡片，点击卡片可测试定位跳转", "info");
              }}
            >
              <BellRing className="w-3.5 h-3.5" /> 发送测试弹窗
            </Button>
          }
        />
        <SettingRow
          label="桌面快捷方式"
          description="无需打开 Unity，直接双击桌面图标进入工作台"
          control={
            <Button size="sm" variant="secondary" loading={shortcutBusy} onClick={() => void handleShortcut()}>
              <Monitor className="w-3.5 h-3.5" /> 创建桌面快捷方式
            </Button>
          }
        />
        <SettingRow
          label="本机数据目录"
          description={<span className="font-mono selectable">{bootstrap?.ctx_home || services?.sidecar.home || "—"}</span>}
          control={
            <Button
              size="xs"
              variant="outline"
              disabled={!bootstrap?.ctx_home && !services?.sidecar.home}
              onClick={() => void openLocalPath(bootstrap?.ctx_home || services?.sidecar.home || "")}
            >
              <FolderOpen className="w-3 h-3" /> 打开目录
            </Button>
          }
        />
      </SettingSection>
    </SettingPage>
  );
}

export const generalSettingsModule: WorkbenchModule = {
  id: "settings.general",
  section: "settings",
  title: "本机与身份",
  description: "个人资料、深浅主题、托盘行为与桌面快捷方式",
  icon: Settings,
  order: 55,
  layout: "settings",
  showInRail: true,
  component: GeneralSettingsView,
};
