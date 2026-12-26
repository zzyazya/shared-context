import React, { useCallback, useEffect, useState } from "react";
import { Activity, RefreshCw, Server, ShieldOff, Trash2 } from "lucide-react";
import { Badge, Button, Card, Spinner } from "@/components/ui/primitives";
import { ConfirmDangerDialog } from "@/components/workbench/ConfirmDangerDialog";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api, runHostBrokerAction } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { formatNumber, shortTime } from "@/lib/utils";

interface EndpointItem {
  endpoint_id: string;
  user_id: string;
  display_name?: string;
  job_title?: string;
  status: string;
  online_status?: string;
  url?: string;
  last_seen_at?: string;
}

function HostBrokerView() {
  const { services, openTab, refreshAll, notify } = useWorkbench();
  const [endpoints, setEndpoints] = useState<EndpointItem[]>([]);
  const [diagnostics, setDiagnostics] = useState<Record<string, unknown> | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [cleanupPlan, setCleanupPlan] = useState<{ plan_digest: string; targets: string[] } | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<EndpointItem | null>(null);
  const [epFilter, setEpFilter] = useState<"active" | "online" | "all" | "revoked">("active");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [epRes, diagRes] = await Promise.allSettled([
        runHostBrokerAction("list-endpoints"),
        api.teamDiagnostics(),
      ]);
      if (epRes.status === "fulfilled" && Array.isArray((epRes.value as { endpoints?: unknown }).endpoints)) {
        setEndpoints((epRes.value as { endpoints: EndpointItem[] }).endpoints);
      }
      if (diagRes.status === "fulfilled") {
        setDiagnostics(diagRes.value as Record<string, unknown>);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleRevoke = async () => {
    if (!revokeTarget) return;
    setBusy("revoke");
    try {
      const res = await runHostBrokerAction("revoke-endpoint", {
        endpoint_id: revokeTarget.endpoint_id,
        reason: "admin_revoked_from_workbench",
      });
      if (res.status === "ok" || res.revoked === true) {
        notify(`已吊销设备凭据 ${revokeTarget.endpoint_id}`, "success");
        setRevokeTarget(null);
        await load();
      } else {
        notify(`吊销失败：${String(res.reason || "")}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const handleCleanupPreview = async () => {
    setBusy("cleanup_preview");
    try {
      const res = (await runHostBrokerAction("cleanup-preview")) as {
        status?: string;
        plan_digest?: string;
        targets?: string[];
      };
      if (res.status === "ok" && res.plan_digest) {
        setCleanupPlan({ plan_digest: res.plan_digest, targets: res.targets || [] });
      } else {
        notify("无法获取中央服清理预览", "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const handleCleanupApply = async () => {
    if (!cleanupPlan) return;
    setBusy("cleanup_apply");
    try {
      const res = await runHostBrokerAction("cleanup", {
        plan_digest: cleanupPlan.plan_digest,
        confirmed: true,
      });
      if (res.status === "ok") {
        setCleanupPlan(null);
        notify("中央服资源已清空，服务已停止，请前往「服务与状态」重新启动", "success");
        await refreshAll();
      } else {
        notify(`清理失败：${String(res.reason || "")}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const optFlags = (diagnostics?.optimization_flags as Record<string, unknown>) || {};
  const llmUsage = (diagnostics?.llm_usage as Record<string, number>) || {};

  return (
    <SettingPage
      title="中央服主机治理"
      description="仅当前已注册为中央服主机（broker-host.json）的机器可见。用于查看团队设备凭据、成本与健康诊断以及中央数据清理。"
      actions={
        <div className="flex items-center gap-2">
          <Button size="sm" variant="secondary" onClick={() => openTab("services")}>
            <Activity className="w-3.5 h-3.5" /> 启停与日志
          </Button>
          <Button size="sm" variant="ghost" onClick={() => void load()}>
            <RefreshCw className="w-3.5 h-3.5" /> 刷新
          </Button>
        </div>
      }
    >
      {/* Diagnostics Summary */}
      <Card className="p-5 space-y-4">
        <div className="flex items-center justify-between">
          <span className="text-[15px] font-semibold flex items-center gap-2">
            <Server className="w-4 h-4 text-[var(--accent)]" />
            中央服运行态与成本遥测
          </span>
          <Badge tone={services?.broker.running ? "success" : "warning"}>
            {services?.broker.running ? `在线 :${services.broker.port}` : "已停止"}
          </Badge>
        </div>
        {loading && !diagnostics ? (
          <Spinner label="加载主机诊断…" />
        ) : (
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3.5">
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">已接入设备</div>
              <div className="font-mono text-lg font-semibold mt-1">{endpoints.length}</div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">中央 LLM 调用</div>
              <div className="font-mono text-lg font-semibold mt-1">{formatNumber(llmUsage.calls)}</div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">中央 Token 消耗</div>
              <div className="font-mono text-lg font-semibold mt-1">{formatNumber(llmUsage.total_tokens)}</div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">检索重排模式</div>
              <div className="font-mono text-lg font-semibold mt-1">
                {String(optFlags.search_rerank_mode || "auto")}
              </div>
            </div>
          </div>
        )}
      </Card>

      {/* Connected Team Endpoints */}
      <SettingSection
        title={`团队成员设备凭据 (${endpoints.filter((e) => e.status === "active").length} 生效 / 共 ${endpoints.length})`}
        description="默认展示生效中设备；可切换查看历史已吊销凭据。"
        actions={
          <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 gap-0.5">
            {(
              [
                ["active", `生效中 (${endpoints.filter((e) => e.status === "active").length})`],
                ["online", `在线 (${endpoints.filter((e) => e.online_status === "online" && e.status === "active").length})`],
                ["revoked", `已吊销 (${endpoints.filter((e) => e.status !== "active").length})`],
                ["all", `全部 (${endpoints.length})`],
              ] as const
            ).map(([k, label]) => (
              <button
                key={k}
                type="button"
                onClick={() => setEpFilter(k)}
                className={`px-2.5 py-1 rounded-md text-xs cursor-pointer transition-colors ${
                  epFilter === k
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        }
      >
        {(() => {
          const visibleEndpoints = endpoints.filter((ep) => {
            if (epFilter === "active") return ep.status === "active";
            if (epFilter === "online") return ep.status === "active" && ep.online_status === "online";
            if (epFilter === "revoked") return ep.status !== "active";
            return true;
          });
          if (visibleEndpoints.length === 0) {
            return <div className="p-5 text-sm text-[var(--text-muted)]">当前筛选下暂无设备凭据</div>;
          }
          return visibleEndpoints.map((ep) => (
            <SettingRow
              key={ep.endpoint_id}
              label={
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono font-medium">{ep.user_id || "未知工号"}</span>
                  {ep.display_name && <span>{ep.display_name}</span>}
                  {ep.job_title && <Badge tone="neutral">{ep.job_title}</Badge>}
                  <Badge tone={ep.status === "active" ? "success" : "danger"}>{ep.status}</Badge>
                  {ep.online_status === "online" && <Badge tone="accent">在线</Badge>}
                </div>
              }
              description={
                <span className="font-mono text-xs selectable">
                  {ep.endpoint_id} · {ep.url || "未上报回环地址"} · 最后活跃 {shortTime(ep.last_seen_at) || "—"}
                </span>
              }
              control={
                ep.status === "active" ? (
                  <Button size="xs" variant="danger" onClick={() => setRevokeTarget(ep)}>
                    <ShieldOff className="w-3.5 h-3.5" /> 吊销
                  </Button>
                ) : (
                  <Badge tone="neutral">已吊销</Badge>
                )
              }
            />
          ));
        })()}
      </SettingSection>

      {/* Central Cleanup */}
      <SettingSection
        title="危险操作：清空中央服全部团队数据"
        description="会停止中央 Broker 与本机 Sidecar 并重置团队知识库、收件箱、冲突表与所有设备凭据。"
      >
        <SettingRow
          label="清空中央服全部持久化数据"
          description="操作不可逆，请确认全队知晓后再执行"
          control={
            <Button variant="danger" size="sm" loading={busy === "cleanup_preview"} onClick={() => void handleCleanupPreview()}>
              <Trash2 className="w-3.5 h-3.5" /> 预览并清理中央服
            </Button>
          }
        />
      </SettingSection>

      <ConfirmDangerDialog
        open={Boolean(revokeTarget)}
        title="确认吊销该设备凭据？"
        description={`吊销后，${revokeTarget?.display_name || revokeTarget?.user_id || ""} 的设备 (${revokeTarget?.endpoint_id}) 将立即失去中央服访问权限，需在对方本机清理缓存后重新登记。`}
        confirmLabel="确认吊销"
        busy={busy === "revoke"}
        onConfirm={() => void handleRevoke()}
        onCancel={() => setRevokeTarget(null)}
      />

      <ConfirmDangerDialog
        open={Boolean(cleanupPlan)}
        title="高危确认：清空中央服全部团队数据？"
        description="该操作会停止中央 Broker 并清空以下目录中的全部共享知识、收件箱与成员设备注册。"
        details={cleanupPlan?.targets}
        confirmLabel="确认清空中央服"
        busy={busy === "cleanup_apply"}
        onConfirm={() => void handleCleanupApply()}
        onCancel={() => setCleanupPlan(null)}
      />
    </SettingPage>
  );
}

export const hostBrokerModule: WorkbenchModule = {
  id: "host.broker",
  section: "host",
  title: "中央服主机",
  description: "仅中央服主机可见：设备凭据管理、成本诊断与中央清理",
  icon: Server,
  order: 90,
  layout: "settings",
  showInRail: true,
  availableWhenSidecarStopped: true,
  visibility: (caps) => caps.isBrokerHost,
  component: HostBrokerView,
};
