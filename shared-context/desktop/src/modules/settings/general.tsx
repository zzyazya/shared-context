import React, { useCallback, useEffect, useState } from "react";
import {
  ArrowRightLeft,
  BellRing,
  Edit3,
  FolderOpen,
  Monitor,
  Moon,
  Save,
  Settings,
  Shield,
  Sun,
  UserCog,
} from "lucide-react";
import { Badge, Button, Input, Select, Switch } from "@/components/ui/primitives";
import { ConfirmDangerDialog } from "@/components/workbench/ConfirmDangerDialog";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import {
  api,
  controlService,
  createDesktopShortcut,
  isTauriRuntime,
  openLocalPath,
  previewDesktopPopup,
  setCloseToTray,
  setLaunchOnLogin,
} from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { AccountRenameResponse, CentralUserEntry } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

const RESERVED_USER_IDS = new Set([
  "all", "everyone", "team", "public", "private", "admin", "system", "root",
  "guest", "null", "none", "anonymous", "default", "broadcast", "unknown",
  "user", "member", "owner", "self", "local",
]);

function validateAccountId(raw: string): string {
  const clean = raw.trim().toLowerCase();
  if (!clean) return "请输入账号 ID";
  if (!/^[a-z0-9]{4,32}$/.test(clean)) return "账号需为至少 4 位字母或数字（最长 32 位）";
  if (RESERVED_USER_IDS.has(clean)) return `不能使用系统保留词：${clean}`;
  return "";
}

function GeneralSettingsView() {
  const {
    bootstrap,
    services,
    recentInboxItems,
    theme,
    setTheme,
    refreshBootstrap,
    refreshServices,
    refreshAll,
    notify,
  } = useWorkbench();
  const [displayName, setDisplayName] = useState(bootstrap?.identity.display_name || "");
  const [jobTitle, setJobTitle] = useState(bootstrap?.identity.job_title || "");
  const [saving, setSaving] = useState(false);
  const [shortcutBusy, setShortcutBusy] = useState(false);

  // Account rename (in-place migration) & switch state
  const [accountPanel, setAccountPanel] = useState<"none" | "rename" | "switch">("none");
  const [newSelfId, setNewSelfId] = useState("");
  const [renamePreview, setRenamePreview] = useState<AccountRenameResponse | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);

  // Switch local account (no central data migration)
  const [switchPlan, setSwitchPlan] = useState<{
    plan_digest: string;
    will_clear: string[];
    will_preserve: string[];
  } | null>(null);
  const [switchBusy, setSwitchBusy] = useState(false);

  // Admin: rename colleague account
  const [isAdmin, setIsAdmin] = useState(false);
  const [centralUsers, setCentralUsers] = useState<CentralUserEntry[]>([]);
  const [adminTargetOldId, setAdminTargetOldId] = useState("");
  const [adminTargetNewId, setAdminTargetNewId] = useState("");

  useEffect(() => {
    setDisplayName(bootstrap?.identity.display_name || "");
    setJobTitle(bootstrap?.identity.job_title || "");
  }, [bootstrap?.identity.display_name, bootstrap?.identity.job_title]);

  const loadCentralUsers = useCallback(async () => {
    if (!bootstrap?.identity.exists) return;
    try {
      const res = await api.accountUsers();
      if (res.status === "ok") {
        setIsAdmin(Boolean(res.is_admin));
        setCentralUsers(res.users || []);
        const others = (res.users || []).filter((u) => u.user_id !== bootstrap.identity.user_id);
        setAdminTargetOldId((prev) => prev || others[0]?.user_id || "");
      }
    } catch {
      // central may be unavailable or older broker
    }
  }, [bootstrap?.identity.exists, bootstrap?.identity.user_id]);

  useEffect(() => {
    void loadCentralUsers();
  }, [loadCentralUsers]);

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

  const previewRename = async (oldUserId: string, nextUserId: string) => {
    const cleanNew = nextUserId.trim().toLowerCase();
    const err = validateAccountId(cleanNew);
    if (err) {
      notify(err, "warning");
      return;
    }
    if (cleanNew === oldUserId.trim().toLowerCase()) {
      notify("新账号 ID 与当前账号相同", "warning");
      return;
    }
    setRenameBusy(true);
    try {
      const res = await api.renameAccount({
        target_user_id: oldUserId,
        new_user_id: cleanNew,
        dry_run: true,
      });
      if (res.status === "ok") {
        setRenamePreview(res);
      } else {
        notify(String(res.ai_message || res.reason || "校验新账号失败"), "danger");
      }
    } catch (e) {
      notify(`校验失败：${e instanceof Error ? e.message : String(e)}`, "danger");
    } finally {
      setRenameBusy(false);
    }
  };

  const executeRename = async () => {
    if (!renamePreview?.old_user_id || !renamePreview?.new_user_id) return;
    setRenameBusy(true);
    try {
      const res = await api.renameAccount({
        target_user_id: renamePreview.old_user_id,
        new_user_id: renamePreview.new_user_id,
        dry_run: false,
      });
      if (res.status === "ok") {
        notify(
          String(
            res.ai_message ||
              `账号已成功从 ${renamePreview.old_user_id} 迁移至 ${renamePreview.new_user_id}`,
          ),
          "success",
        );
        setRenamePreview(null);
        setNewSelfId("");
        setAdminTargetNewId("");
        setAccountPanel("none");
        await Promise.all([refreshAll(true), loadCentralUsers()]);
      } else {
        notify(String(res.ai_message || res.reason || "迁移失败"), "danger");
      }
    } catch (e) {
      notify(`迁移失败：${e instanceof Error ? e.message : String(e)}`, "danger");
    } finally {
      setRenameBusy(false);
    }
  };

  const previewSwitchAccount = async () => {
    setSwitchBusy(true);
    try {
      const res = await api.switchAccount({ action: "preview" });
      if (res.plan_digest) {
        setSwitchPlan({
          plan_digest: String(res.plan_digest),
          will_clear: Array.isArray(res.will_clear) ? res.will_clear.map(String) : [],
          will_preserve: Array.isArray(res.will_preserve) ? res.will_preserve.map(String) : [],
        });
      } else {
        notify(String(res.ai_message || res.reason || "生成切换预览失败"), "danger");
      }
    } catch (e) {
      notify(`预览失败：${e instanceof Error ? e.message : String(e)}`, "danger");
    } finally {
      setSwitchBusy(false);
    }
  };

  const executeSwitchAccount = async () => {
    if (!switchPlan) return;
    setSwitchBusy(true);
    try {
      try {
        await api.switchAccount({
          action: "apply",
          plan_digest: switchPlan.plan_digest,
          confirmed: true,
        });
      } catch {
        // Sidecar intentionally stops itself during local identity cleanup.
      }
      setSwitchPlan(null);
      setAccountPanel("none");
      if (isTauriRuntime()) {
        notify("本机账号绑定已清空（已保留 API Key 与策略），正在重启 Sidecar 进入新账号登记…", "info");
        try {
          await controlService("sidecar", "start");
        } catch {
          // user can start manually from Services if needed
        }
        await refreshAll(true);
      } else {
        notify("本机账号绑定已清空，请重启 Sidecar 后重新绑定新账号", "success");
        await refreshAll(true);
      }
    } finally {
      setSwitchBusy(false);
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

  const selfIdError = newSelfId.trim() ? validateAccountId(newSelfId) : "";
  const adminNewIdError = adminTargetNewId.trim() ? validateAccountId(adminTargetNewId) : "";
  const colleagueUsers = centralUsers.filter((u) => u.user_id !== bootstrap?.identity.user_id);

  return (
    <SettingPage
      title="本机与身份"
      description="管理你的团队成员账号、历史数据无损改名迁移、外观主题、系统托盘行为以及桌面快捷方式。"
    >
      <SettingSection
        title="成员身份与设备绑定"
        description="账号支持任意至少 4 位字母或数字（最长 32 位）；修改账号 ID 时中央服与本机数据将自动无损迁移。"
        badge={
          bootstrap?.identity.exists ? (
            <Badge tone="success">已绑定 · {bootstrap.identity.user_id}</Badge>
          ) : (
            <Badge tone="warning">未绑定</Badge>
          )
        }
      >
        <SettingRow
          label="成员账号 ID & 设备 ID"
          description={
            <span className="font-mono selectable">
              {bootstrap?.identity.user_id || "—"} · {bootstrap?.identity.local_device_id || "—"}
            </span>
          }
          control={
            <div className="flex flex-wrap items-center gap-1.5">
              <Badge tone="neutral">{bootstrap?.identity.team_id || "default-team"}</Badge>
              {bootstrap?.identity.exists && (
                <>
                  <Button
                    size="xs"
                    variant={accountPanel === "rename" ? "primary" : "secondary"}
                    onClick={() => setAccountPanel((p) => (p === "rename" ? "none" : "rename"))}
                  >
                    <Edit3 className="w-3 h-3" /> 修改账号 ID
                  </Button>
                  <Button
                    size="xs"
                    variant={accountPanel === "switch" ? "primary" : "ghost"}
                    onClick={() => setAccountPanel((p) => (p === "switch" ? "none" : "switch"))}
                  >
                    <ArrowRightLeft className="w-3 h-3" /> 切换其他账号
                  </Button>
                </>
              )}
            </div>
          }
        />

        {accountPanel === "rename" && bootstrap?.identity.exists && (
          <div className="px-4 py-3.5 bg-[var(--bg)]/60 border-b border-[var(--border)] space-y-2.5">
            <div className="text-xs text-[var(--text-secondary)] leading-relaxed">
              <span className="font-medium text-[var(--text)]">原地改名（无损迁移全部历史数据）</span>
              ：将当前账号 <span className="font-mono text-[var(--accent)]">{bootstrap.identity.user_id}</span> 的项目归属、实战流程、设计演进、同步协作记录、管理员权限与设备凭据一次性迁移至新账号 ID，无需重建工作区。
            </div>
            <div className="flex flex-wrap items-start gap-2">
              <div className="flex-1 min-w-[220px]">
                <Input
                  value={newSelfId}
                  onChange={(e) => setNewSelfId(e.target.value)}
                  placeholder="输入新账号 ID（至少 4 位字母或数字，如 alice / dev1024）"
                  className="font-mono"
                />
                {selfIdError && (
                  <div className="text-[11px] text-[var(--warning)] mt-1">{selfIdError}</div>
                )}
              </div>
              <Button
                size="sm"
                variant="primary"
                loading={renameBusy}
                disabled={!newSelfId.trim() || Boolean(selfIdError)}
                onClick={() => void previewRename(bootstrap.identity.user_id, newSelfId)}
              >
                预览迁移影响
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setAccountPanel("none")}>
                取消
              </Button>
            </div>
          </div>
        )}

        {accountPanel === "switch" && bootstrap?.identity.exists && (
          <div className="px-4 py-3.5 bg-[var(--bg)]/60 border-b border-[var(--border)] flex flex-wrap items-center justify-between gap-3">
            <div className="text-xs text-[var(--text-secondary)] leading-relaxed max-w-2xl">
              <span className="font-medium text-[var(--text)]">本机切换其他账号（不迁移旧账号数据）</span>
              ：适用于本机填错账号或换登同事已有账号。将清空本机身份与设备绑定并自动重启 Sidecar 重新登记；你的个人 API Key、权限策略与业务仓库代码均完整保留。
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <Button size="xs" variant="danger" loading={switchBusy} onClick={() => void previewSwitchAccount()}>
                <ArrowRightLeft className="w-3 h-3" /> 预览并切换
              </Button>
              <Button size="xs" variant="ghost" onClick={() => setAccountPanel("none")}>
                取消
              </Button>
            </div>
          </div>
        )}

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

      {/* Admin-only: batch / colleague account rename & migration */}
      {isAdmin && bootstrap?.identity.exists && (
        <SettingSection
          title="管理员：修改同事账号 ID（无损迁移）"
          description="如需将团队成员统一调整为新的模块账号，可在此直接代为改名并迁移其全部中央服历史数据；对方电脑会在下次自动同步时无缝切换至新账号。"
          badge={
            <Badge tone="accent">
              <Shield className="w-3 h-3" /> 主机管理员
            </Badge>
          }
        >
          <div className="p-4 flex flex-col md:flex-row items-stretch md:items-start gap-2.5 bg-[var(--bg)]/40">
            <Select
              value={adminTargetOldId}
              onChange={(e) => setAdminTargetOldId(e.target.value)}
              className="md:w-64 font-mono text-xs"
            >
              {colleagueUsers.length === 0 ? (
                <option value="">暂无其他已登记成员</option>
              ) : (
                colleagueUsers.map((u) => (
                  <option key={u.user_id} value={u.user_id}>
                    {u.user_id}
                    {u.display_name ? ` · ${u.display_name}` : ""}
                    {u.job_title ? ` (${u.job_title})` : ""}
                  </option>
                ))
              )}
            </Select>
            <div className="flex-1">
              <Input
                value={adminTargetNewId}
                onChange={(e) => setAdminTargetNewId(e.target.value)}
                placeholder="输入新的目标账号 ID（至少 4 位字母或数字）"
                className="font-mono"
                disabled={colleagueUsers.length === 0}
              />
              {adminNewIdError && (
                <div className="text-[11px] text-[var(--warning)] mt-1">{adminNewIdError}</div>
              )}
            </div>
            <Button
              variant="secondary"
              size="sm"
              loading={renameBusy}
              disabled={!adminTargetOldId || !adminTargetNewId.trim() || Boolean(adminNewIdError)}
              onClick={() => void previewRename(adminTargetOldId, adminTargetNewId)}
            >
              <UserCog className="w-3.5 h-3.5" /> 预览迁移
            </Button>
          </div>
        </SettingSection>
      )}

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

      {/* Confirm in-place account rename & central migration */}
      <ConfirmDangerDialog
        open={Boolean(renamePreview)}
        title={`确认将账号「${renamePreview?.old_user_id || ""}」迁移为「${renamePreview?.new_user_id || ""}」？`}
        description={
          renamePreview?.ai_message ||
          "中央服与本机的所有历史资产与权限将自动迁移至新账号 ID，不会丢失任何数据。"
        }
        details={
          renamePreview?.preview
            ? [
                `关联共享项目：${renamePreview.preview.projects} 个${renamePreview.preview.project_ids?.length ? `（${renamePreview.preview.project_ids.join(", ")}）` : ""}`,
                `团队实战流程（Playbooks）：${renamePreview.preview.playbooks} 条 · 设计演进：${renamePreview.preview.designs} 篇`,
                `同步协作记录：发出 ${renamePreview.preview.handoffs_sent} 条 / 收到 ${renamePreview.preview.handoffs_received} 条`,
                `活跃绑定设备：${renamePreview.preview.active_endpoints} 台${renamePreview.preview.is_admin ? " · 主机管理员权限将自动同步至新账号" : ""}`,
              ]
            : []
        }
        confirmLabel="确认修改并迁移"
        busy={renameBusy}
        onConfirm={() => void executeRename()}
        onCancel={() => setRenamePreview(null)}
      />

      {/* Confirm switching local account (resets local binding only) */}
      <ConfirmDangerDialog
        open={Boolean(switchPlan)}
        title="确认清空本机账号绑定并切换其他账号？"
        description="仅清理本机身份与派生缓存，不会删除中央服数据、个人 API Key、权限策略或业务工程源码；完成后将自动重启 Sidecar 并打开注册引导。"
        details={switchPlan?.will_clear || []}
        confirmLabel="确认切换账号"
        busy={switchBusy}
        onConfirm={() => void executeSwitchAccount()}
        onCancel={() => setSwitchPlan(null)}
      />
    </SettingPage>
  );
}

export const generalSettingsModule: WorkbenchModule = {
  id: "settings.general",
  section: "settings",
  title: "本机与身份",
  description: "个人资料、账号改名迁移、深浅主题、托盘行为与桌面快捷方式",
  icon: Settings,
  order: 55,
  layout: "settings",
  showInRail: true,
  component: GeneralSettingsView,
};
