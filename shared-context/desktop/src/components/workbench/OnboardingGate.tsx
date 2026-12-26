import React, { useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, Cpu, ShieldCheck, Sparkles, UserCheck } from "lucide-react";
import { Badge, Button, Card, Input } from "@/components/ui/primitives";
import { api } from "@/core/api";
import { useWorkbench } from "@/core/workbench-context";

export function OnboardingGate() {
  const { bootstrap, refreshAll, notify, openTab } = useWorkbench();
  const [userId, setUserId] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [jobTitle, setJobTitle] = useState("");
  const [workspacePath, setWorkspacePath] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [sharedConflict, setSharedConflict] = useState<{
    message: string;
    devices: Array<Record<string, unknown>>;
  } | null>(null);

  const detectedAgents = useMemo(() => bootstrap?.agents || [], [bootstrap?.agents]);
  const [selectedAgents, setSelectedAgents] = useState<Record<string, boolean>>(() => {
    const initial: Record<string, boolean> = {};
    for (const a of bootstrap?.agents || []) {
      initial[a.id] = a.detected || a.mcp_installed;
    }
    return initial;
  });

  const toggleAgent = (id: string) => {
    setSelectedAgents((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const submit = async (confirmShared = false) => {
    const cleanUid = userId.trim().toLowerCase();
    if (!/^gz\d{4,5}$/.test(cleanUid)) {
      setError("请输入规范工号（格式为 gz 加 4 或 5 位数字，例如 gz0012）");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      const agents = Object.entries(selectedAgents)
        .filter(([, on]) => on)
        .map(([id]) => id);
      const res = await api.onboarding({
        user_id: cleanUid,
        display_name: displayName.trim(),
        job_title: jobTitle.trim(),
        agents,
        workspace_path: workspacePath.trim(),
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
        setError(res.ai_message || res.reason || "登记未完成，请检查工号与本机服务状态");
        return;
      }
      setSharedConflict(null);
      notify("成员登记完成，欢迎进入 Shared Context 工作台！", "success");
      await refreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="h-full w-full overflow-y-auto flex items-center justify-center p-8 bg-[var(--bg)]">
      <Card className="w-full max-w-2xl p-7 space-y-6 shadow-2xl border-[var(--border-strong)]">
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="inline-flex items-center gap-1.5 text-xs font-medium text-[var(--accent)] mb-1.5">
              <Sparkles className="w-4 h-4" /> 首次启动引导 · 免密设备绑定
            </div>
            <h1 className="text-[22px] font-semibold text-[var(--text)]">欢迎使用 Shared Context 工作台</h1>
            <p className="text-[13.5px] text-[var(--text-muted)] mt-1.5 leading-relaxed">
              无需设置密码。登记工号与基本信息后，工作台将自动复用本机设备凭据直连团队中央服。
            </p>
          </div>
          <Button size="sm" variant="ghost" onClick={() => openTab("services")}>
            查看服务状态
          </Button>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
          <div>
            <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1.5">
              工号 <span className="text-[var(--danger)]">*</span>
            </label>
            <Input
              value={userId}
              onChange={(e) => setUserId(e.target.value)}
              placeholder="如 gz0008"
              className="font-mono"
            />
          </div>
          <div>
            <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1.5">
              姓名 / 昵称
            </label>
            <Input
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="方便同事在收件箱识别"
            />
          </div>
          <div>
            <label className="block text-xs font-medium text-[var(--text-secondary)] mb-1.5">
              岗位
            </label>
            <Input
              value={jobTitle}
              onChange={(e) => setJobTitle(e.target.value)}
              placeholder="程序 / 策划 / 美术"
            />
          </div>
        </div>

        <div className="space-y-2.5">
          <div className="flex items-center justify-between">
            <span className="text-[13.5px] font-medium text-[var(--text)] inline-flex items-center gap-1.5">
              <Cpu className="w-4 h-4 text-[var(--accent)]" /> 勾选需要接入 MCP & Hook 的本机 Agent
            </span>
            <span className="text-xs text-[var(--text-muted)]">后续可随时在「Agent 接入」调整</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            {detectedAgents.map((agent) => {
              const checked = Boolean(selectedAgents[agent.id]);
              return (
                <button
                  key={agent.id}
                  type="button"
                  onClick={() => toggleAgent(agent.id)}
                  className={`flex items-center justify-between px-3.5 py-2.5 rounded-lg border text-left cursor-pointer transition-colors ${
                    checked
                      ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                      : "border-[var(--border)] bg-[var(--bg)] hover:bg-[var(--surface-subtle)]"
                  }`}
                >
                  <div className="min-w-0">
                    <div className="text-[13.5px] font-medium text-[var(--text)] flex items-center gap-2">
                      <span>{agent.name}</span>
                      {agent.detected && <Badge tone="success">已检测到</Badge>}
                    </div>
                    <div className="text-xs text-[var(--text-muted)] mt-0.5">
                      {agent.mcp_installed ? "MCP 已安装" : "将写入 MCP 与 Hook"}
                    </div>
                  </div>
                  <CheckCircle2
                    className={`w-4.5 h-4.5 shrink-0 ${
                      checked ? "text-[var(--accent)]" : "text-[var(--border-strong)]"
                    }`}
                  />
                </button>
              );
            })}
          </div>
        </div>

        <div>
          <label className="block text-[11px] font-medium text-[var(--text-secondary)] mb-1">
            初始项目目录（可选）
          </label>
          <Input
            value={workspacePath}
            onChange={(e) => setWorkspacePath(e.target.value)}
            placeholder="例如 F:\project\qz_luaworkspace（可留空，稍后在工作区设置中添加）"
            className="font-mono"
          />
        </div>

        {sharedConflict && (
          <div className="rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-soft)] p-3 space-y-2">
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

        <div className="flex items-center justify-between pt-2 border-t border-[var(--border)]">
          <span className="text-[11px] text-[var(--text-muted)] inline-flex items-center gap-1">
            <ShieldCheck className="w-3.5 h-3.5 text-[var(--success)]" />
            个人 API Key 仅存本机，永不上传中央服
          </span>
          <Button variant="primary" size="md" loading={submitting} onClick={() => void submit(false)}>
            <UserCheck className="w-3.5 h-3.5" />
            完成登记并进入工作台
          </Button>
        </div>
      </Card>
    </div>
  );
}
