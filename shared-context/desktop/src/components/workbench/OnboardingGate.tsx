import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Download,
  FolderGit2,
  Monitor,
  Server,
  ShieldCheck,
  Sparkles,
  UserCheck,
} from "lucide-react";
import { Badge, Button, Card, Input, StatusDot } from "@/components/ui/primitives";
import { api, createDesktopShortcut, isTauriRuntime } from "@/core/api";
import { useWorkbench } from "@/core/workbench-context";

const ROLE_PRESETS = ["程序-Unity客户端", "程序-Lua/逻辑", "程序-服务端", "策划", "美术", "QA"];
const RESERVED_USER_IDS = new Set([
  "all", "everyone", "team", "public", "private", "admin", "system", "root",
  "guest", "null", "none", "anonymous", "default", "broadcast", "unknown",
  "user", "member", "owner", "self", "local",
]);

function formatOnboardingError(rawReason?: string, aiMessage?: string): string {
  if (aiMessage && aiMessage.trim()) return aiMessage.trim();
  const code = String(rawReason || "").trim();
  if (!code) return "登记未完成，请检查账号格式与本机服务状态";
  if (code.includes("user_id") || code.includes("format")) {
    return "账号格式不正确，请输入至少 4 位字母或数字（例如 gz0001、alice、dev1024）";
  }
  if (code.includes("endpoint_revoked")) {
    return "本机设备凭据已被中央服撤销，请先在「服务与状态」或设置中清理本地缓存后重试。";
  }
  if (code.includes("central") || code.includes("unreachable") || code.includes("timeout")) {
    return "无法连接团队中央服，请确认内网连通且中央服在线后重试。";
  }
  return `登记失败：${code}`;
}

export function OnboardingGate() {
  const {
    bootstrap,
    unityProjectHint,
    refreshAll,
    notify,
    openTab,
    updateInfo,
    updating,
    runHotUpdate,
  } = useWorkbench();

  const [userId, setUserId] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [jobTitle, setJobTitle] = useState("");
  const [workspacePath, setWorkspacePath] = useState("");
  const [enableInitialWorkspace, setEnableInitialWorkspace] = useState(true);
  const [makeShortcut, setMakeShortcut] = useState(() => isTauriRuntime());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [sharedConflict, setSharedConflict] = useState<{
    message: string;
    devices: Array<Record<string, unknown>>;
  } | null>(null);

  const detectedAgents = useMemo(() => bootstrap?.agents || [], [bootstrap?.agents]);
  const [selectedAgents, setSelectedAgents] = useState<Record<string, boolean>>({});
  const agentsSyncedRef = useRef(false);
  const workspacePrefilledRef = useRef(false);

  // Sync detected agents whenever bootstrap finishes loading so installed Agents are pre-selected
  useEffect(() => {
    if (agentsSyncedRef.current || detectedAgents.length === 0) return;
    agentsSyncedRef.current = true;
    const initial: Record<string, boolean> = {};
    for (const a of detectedAgents) {
      initial[a.id] = Boolean(a.detected || a.mcp_installed);
    }
    setSelectedAgents(initial);
  }, [detectedAgents]);

  // Auto-fill initial project directory when launched from Unity Tools/mcp服务
  useEffect(() => {
    if (workspacePrefilledRef.current || !unityProjectHint) return;
    workspacePrefilledRef.current = true;
    setWorkspacePath((prev) => prev || unityProjectHint);
  }, [unityProjectHint]);

  const toggleAgent = (id: string) => {
    setSelectedAgents((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const cleanUid = userId.trim().toLowerCase();
  const uidValid = /^[a-z0-9]{4,32}$/.test(cleanUid) && !RESERVED_USER_IDS.has(cleanUid);
  const centralReachable = Boolean(bootstrap?.central.reachable);
  const centralConfigured = Boolean(bootstrap?.central.configured);

  const submit = async (confirmShared = false) => {
    if (!uidValid) {
      setError("请输入规范账号 ID（至少 4 位字母或数字，最长 32 位，如 gz0001、alice、dev1024，且不能使用系统保留词）");
      return;
    }
    if (!displayName.trim()) {
      setError("请填写你的姓名或常用昵称，方便同事在收件箱与冲突雷达中识别");
      return;
    }
    if (!jobTitle.trim()) {
      setError("请选择或填写你的岗位（例如 程序-Unity客户端 / 策划 / 美术）");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      const agents = Object.entries(selectedAgents)
        .filter(([, on]) => on)
        .map(([id]) => id);
      const effectiveWorkspace = enableInitialWorkspace ? workspacePath.trim() : "";
      const res = await api.onboarding({
        user_id: cleanUid,
        display_name: displayName.trim(),
        job_title: jobTitle.trim(),
        agents,
        workspace_path: effectiveWorkspace,
        confirm_shared_user_id: confirmShared,
      });
      if (res.status === "needs_user_confirmation") {
        setSharedConflict({
          message: res.ai_message || "该工号已绑定在其他活跃设备上，请确认是否同属本人。",
          devices: res.existing_devices || [],
        });
        return;
      }
      if (res.status !== "ok") {
        setError(formatOnboardingError(res.reason, res.ai_message));
        return;
      }

      if (makeShortcut && isTauriRuntime()) {
        try {
          await createDesktopShortcut();
        } catch {
          // best-effort shortcut creation
        }
      }

      setSharedConflict(null);
      notify(
        makeShortcut && isTauriRuntime()
          ? `注册成功（${displayName.trim()} · ${cleanUid}），已创建桌面快捷方式！`
          : `注册成功（${displayName.trim()} · ${cleanUid}），欢迎进入工作台！`,
        "success",
      );
      await refreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="h-full w-full overflow-y-auto flex items-center justify-center p-6 sm:p-8 bg-[var(--bg)]">
      <Card className="w-full max-w-2xl p-6 sm:p-7 space-y-5 shadow-2xl border-[var(--border-strong)]">
        {/* Header & Environment Status */}
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="inline-flex items-center gap-1.5 text-xs font-medium text-[var(--accent)]">
              <Sparkles className="w-4 h-4" /> 新成员首次注册 · 免密设备绑定
            </div>
            <h1 className="text-[22px] font-semibold text-[var(--text)]">欢迎使用 Shared Context 工作台</h1>
            <p className="text-[13px] text-[var(--text-muted)] leading-relaxed">
              完成一次性身份注册后，工作台与本机 AI Agent 将自动通过本机设备凭据直连团队中央服，无需密码。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Badge tone={centralReachable ? "success" : "warning"}>
              <StatusDot tone={centralReachable ? "success" : "warning"} />
              <Server className="w-3 h-3" />
              {centralReachable ? "中央服在线" : centralConfigured ? "中央服未连通" : "本机模式"}
            </Badge>
            <Button size="xs" variant="ghost" onClick={() => openTab("services")}>
              服务状态
            </Button>
          </div>
        </div>

        {/* Optional Update Nudge before registration */}
        {updateInfo?.update_available && !updating && (
          <div className="rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3.5 py-2.5 flex items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-2 min-w-0">
              <Download className="w-4 h-4 text-[var(--accent)] shrink-0" />
              <span className="text-[var(--text)] truncate">
                检测到中央服已有更新版本 (Build #{updateInfo.remote?.build_number})，建议先更新再完成注册
              </span>
            </div>
            <Button size="xs" variant="primary" onClick={() => void runHotUpdate()}>
              立即更新
            </Button>
          </div>
        )}

        {/* Step 1: Identity */}
        <div className="space-y-3 rounded-xl border border-[var(--border)] bg-[var(--surface-subtle)]/40 p-4">
          <div className="text-xs font-semibold text-[var(--text)] flex items-center gap-2">
            <span className="w-5 h-5 rounded-full bg-[var(--accent)] text-white text-[11px] flex items-center justify-center">
              1
            </span>
            填写你的团队身份（用于协作归属、收件箱投递与冲突雷达展示）
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1">
                账号 ID <span className="text-[var(--danger)]">*</span>
              </label>
              <Input
                value={userId}
                onChange={(e) => setUserId(e.target.value)}
                placeholder="如 gz0008 / alice / dev1024"
                className="font-mono"
                autoFocus
              />
              {userId.trim() && !uidValid && (
                <div className="text-[11px] text-[var(--warning)] mt-1">
                  {RESERVED_USER_IDS.has(cleanUid) ? "不能使用系统保留词" : "需为至少 4 位字母或数字（最长 32 位）"}
                </div>
              )}
            </div>
            <div>
              <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1">
                姓名 / 昵称 <span className="text-[var(--danger)]">*</span>
              </label>
              <Input
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="如 张三"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1">
                岗位 <span className="text-[var(--danger)]">*</span>
              </label>
              <Input
                value={jobTitle}
                onChange={(e) => setJobTitle(e.target.value)}
                placeholder="程序 / 策划 / 美术"
              />
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
            <span className="text-[11px] text-[var(--text-muted)] mr-1">快捷选择岗位：</span>
            {ROLE_PRESETS.map((role) => (
              <button
                key={role}
                type="button"
                onClick={() => setJobTitle(role)}
                className={`px-2 py-0.5 rounded-md text-[11px] border cursor-pointer transition-colors ${
                  jobTitle === role
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "border-[var(--border)] bg-[var(--surface)] text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {role}
              </button>
            ))}
          </div>
        </div>

        {/* Step 2: Agent MCP & Hook Setup */}
        <div className="space-y-2.5">
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-[var(--text)] inline-flex items-center gap-2">
              <span className="w-5 h-5 rounded-full bg-[var(--accent-soft)] text-[var(--accent)] text-[11px] flex items-center justify-center">
                2
              </span>
              <Cpu className="w-3.5 h-3.5 text-[var(--accent)]" /> 自动接入本机 AI Agent（MCP & Hook）
            </span>
            <span className="text-[11px] text-[var(--text-muted)]">后续可随时在「Agent 接入」调整</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {detectedAgents.map((agent) => {
              const checked = Boolean(selectedAgents[agent.id]);
              return (
                <button
                  key={agent.id}
                  type="button"
                  onClick={() => toggleAgent(agent.id)}
                  className={`flex items-center justify-between px-3 py-2 rounded-lg border text-left cursor-pointer transition-colors ${
                    checked
                      ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                      : "border-[var(--border)] bg-[var(--bg)] hover:bg-[var(--surface-subtle)]"
                  }`}
                >
                  <div className="min-w-0">
                    <div className="text-[13px] font-medium text-[var(--text)] flex items-center gap-2">
                      <span>{agent.name}</span>
                      {agent.detected && <Badge tone="success">已检测到</Badge>}
                    </div>
                    <div className="text-[11px] text-[var(--text-muted)] mt-0.5">
                      {agent.mcp_installed ? "MCP 已安装，将保持同步" : "注册时自动写入 MCP 与 Hook"}
                    </div>
                  </div>
                  <CheckCircle2
                    className={`w-4 h-4 shrink-0 ${
                      checked ? "text-[var(--accent)]" : "text-[var(--border-strong)]"
                    }`}
                  />
                </button>
              );
            })}
          </div>
        </div>

        {/* Step 3: Initial Workspace & Desktop Shortcut */}
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-xs font-semibold text-[var(--text)] cursor-pointer">
              <span className="w-5 h-5 rounded-full bg-[var(--accent-soft)] text-[var(--accent)] text-[11px] flex items-center justify-center">
                3
              </span>
              <FolderGit2 className="w-3.5 h-3.5 text-[var(--accent)]" />
              <span>启用初始项目目录（可选）</span>
            </label>
            {unityProjectHint && (
              <Badge tone="accent">已自动识别当前 Unity 工程</Badge>
            )}
          </div>
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={enableInitialWorkspace}
              onChange={(e) => setEnableInitialWorkspace(e.target.checked)}
              className="cursor-pointer"
              title="勾选后注册时自动启用下方目录"
            />
            <Input
              value={workspacePath}
              disabled={!enableInitialWorkspace}
              onChange={(e) => setWorkspacePath(e.target.value)}
              placeholder="例如 F:\project\qz_luaworkspace（可留空，稍后在工作区设置中添加）"
              className="font-mono flex-1"
            />
          </div>

          {isTauriRuntime() && (
            <label className="flex items-center gap-2 pt-1 text-xs text-[var(--text-secondary)] cursor-pointer select-none">
              <input
                type="checkbox"
                checked={makeShortcut}
                onChange={(e) => setMakeShortcut(e.target.checked)}
                className="cursor-pointer"
              />
              <Monitor className="w-3.5 h-3.5 text-[var(--text-muted)]" />
              <span>同时在桌面创建「Shared Context 工作台」快捷方式（下次无需打开 Unity 即可直接启动）</span>
            </label>
          )}
        </div>

        {/* Multi-device confirmation for returning users */}
        {sharedConflict && (
          <div className="rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3.5 space-y-2">
            <div className="flex items-center gap-2 text-xs font-semibold text-[var(--warning)]">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              该工号已绑定其他活跃设备
            </div>
            <p className="text-xs text-[var(--text-secondary)] leading-relaxed">{sharedConflict.message}</p>
            {sharedConflict.devices.length > 0 && (
              <div className="space-y-1 font-mono text-[11px] text-[var(--text-muted)]">
                {sharedConflict.devices.map((d, idx) => (
                  <div key={idx}>
                    · {String(d.endpoint_id || "")} ({String(d.online_status || "")}) {String(d.display_name || "")}
                  </div>
                ))}
              </div>
            )}
            <div className="flex items-center gap-2 pt-1">
              <Button size="sm" variant="primary" loading={submitting} onClick={() => void submit(true)}>
                确认同属本人设备，继续绑定
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setSharedConflict(null)}>
                更换工号
              </Button>
            </div>
          </div>
        )}

        {error && (
          <div className="rounded-md bg-[var(--danger-soft)] border border-[var(--danger)]/30 px-3 py-2 text-xs text-[var(--danger)]">
            {error}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3 pt-2 border-t border-[var(--border)]">
          <span className="text-[11px] text-[var(--text-muted)] inline-flex items-center gap-1.5">
            <ShieldCheck className="w-3.5 h-3.5 text-[var(--success)]" />
            源码正文默认不上传，个人 API Key 仅存本机
          </span>
          <Button variant="primary" size="md" loading={submitting} onClick={() => void submit(false)}>
            <UserCheck className="w-4 h-4" />
            完成注册并进入工作台
          </Button>
        </div>
      </Card>
    </div>
  );
}
