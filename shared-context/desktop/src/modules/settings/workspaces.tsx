import React, { useCallback, useEffect, useState } from "react";
import { FolderGit2, FolderOpen, Plus, RefreshCw, Trash2 } from "lucide-react";
import { Badge, Button, Input } from "@/components/ui/primitives";
import { ConfirmDangerDialog } from "@/components/workbench/ConfirmDangerDialog";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api, openLocalPath } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { WorkspaceRecord } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

function WorkspacesSettingsView() {
  const { refreshAll, notify } = useWorkbench();
  const [workspaces, setWorkspaces] = useState<WorkspaceRecord[]>([]);
  const [scanRoots, setScanRoots] = useState<string[]>([]);
  const [newWsPath, setNewWsPath] = useState("");
  const [newRootPath, setNewRootPath] = useState("");
  const [busy, setBusy] = useState("");
  const [cleanupPlan, setCleanupPlan] = useState<{ plan_digest: string; targets: string[]; clears: string[] } | null>(null);

  const load = useCallback(async () => {
    try {
      const res = (await api.getWorkspaces()) as {
        workspaces?: WorkspaceRecord[];
        conflict_repos?: { scan_roots?: string[] };
      };
      setWorkspaces(res.workspaces || []);
      setScanRoots(res.conflict_repos?.scan_roots || []);
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const enableWorkspace = async () => {
    if (!newWsPath.trim()) return;
    setBusy("enable");
    try {
      const res = await api.manageWorkspaces({ action: "enable", workspace_path: newWsPath.trim() });
      if (res.status === "ready" || res.status === "ok" || res.status === "partial") {
        setNewWsPath("");
        notify("工作区已启用并开始同步", "success");
        await Promise.all([load(), refreshAll()]);
      } else {
        notify(String(res.ai_message || res.reason || "启用工作区失败"), "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const toggleWorkspace = async (ws: WorkspaceRecord) => {
    setBusy(ws.workspace_id);
    try {
      if (ws.enabled) {
        await api.manageWorkspaces({ action: "disable", workspace_id: ws.workspace_id });
        notify(`已停用工作区 ${ws.display_name}`, "info");
      } else {
        await api.manageWorkspaces({ action: "enable", workspace_path: ws.root_path });
        notify(`已重新启用工作区 ${ws.display_name}`, "success");
      }
      await Promise.all([load(), refreshAll()]);
    } finally {
      setBusy("");
    }
  };

  const previewCleanup = async () => {
    setBusy("cleanup_preview");
    try {
      const res = (await api.localCleanup({ action: "preview" })) as {
        status?: string;
        plan_digest?: string;
        targets?: string[];
        clears?: string[];
      };
      if (res.status === "ok" && res.plan_digest) {
        setCleanupPlan({
          plan_digest: res.plan_digest,
          targets: res.targets || [],
          clears: res.clears || [],
        });
      } else {
        notify("生成清理预览失败", "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const applyCleanup = async () => {
    if (!cleanupPlan) return;
    setBusy("cleanup_apply");
    try {
      const res = await api.localCleanup({
        action: "apply",
        plan_digest: cleanupPlan.plan_digest,
        confirmed: true,
      });
      if (res.status === "ok") {
        setCleanupPlan(null);
        notify("本机缓存已清理并重置（保留 API Key 与业务代码），Sidecar 已停止，请前往「服务与状态」重启", "success");
        await refreshAll();
      } else {
        notify(`清理未完成：${String(res.reason || "")}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  return (
    <SettingPage
      title="工作区与本地清理"
      description="管理接入 shared-context 的本地工程目录、冲突扫描关联仓以及本地缓存重置。"
      actions={
        <Button size="sm" variant="secondary" onClick={() => void load()}>
          <RefreshCw className="w-3.5 h-3.5" /> 刷新
        </Button>
      }
    >
      <SettingSection
        title="已登记工作区"
        description="启用后的目录会参与项目知识检索、设计同步与跨端改动冲突扫描。"
      >
        <div className="p-4 flex items-center gap-2 bg-[var(--bg)]/40">
          <Input
            value={newWsPath}
            onChange={(e) => setNewWsPath(e.target.value)}
            placeholder="输入本地项目目录路径，例如 F:\project\qz_luaworkspace"
            className="font-mono flex-1"
          />
          <Button variant="primary" size="sm" loading={busy === "enable"} onClick={() => void enableWorkspace()}>
            <Plus className="w-3.5 h-3.5" /> 启用目录
          </Button>
        </div>

        {workspaces.length === 0 ? (
          <div className="p-4 text-xs text-[var(--text-muted)]">尚未登记任何工作区</div>
        ) : (
          workspaces.map((ws) => (
            <SettingRow
              key={ws.workspace_id}
              label={
                <div className="flex items-center gap-2">
                  <span>{ws.display_name || ws.workspace_id}</span>
                  <Badge tone={ws.enabled ? "success" : "neutral"}>{ws.enabled ? "已启用" : "已停用"}</Badge>
                </div>
              }
              description={<span className="font-mono selectable">{ws.root_path}</span>}
              control={
                <div className="flex items-center gap-1.5">
                  <Button size="xs" variant="ghost" onClick={() => void openLocalPath(ws.root_path)}>
                    <FolderOpen className="w-3 h-3" /> 打开
                  </Button>
                  {ws.enabled && (
                    <Button
                      size="xs"
                      variant="secondary"
                      onClick={async () => {
                        await api.manageWorkspaces({ action: "sync_now", workspace_path: ws.root_path });
                        notify("已触发立即同步", "success");
                      }}
                    >
                      立即同步
                    </Button>
                  )}
                  <Button
                    size="xs"
                    variant={ws.enabled ? "danger" : "primary"}
                    loading={busy === ws.workspace_id}
                    onClick={() => void toggleWorkspace(ws)}
                  >
                    {ws.enabled ? "停用" : "启用"}
                  </Button>
                </div>
              }
            />
          ))
        )}
      </SettingSection>

      <SettingSection
        title="冲突扫描关联仓库（Conflict Scan Roots）"
        description="除了已启用的工作区外，额外纳入跨端改动冲突雷达扫描的关联仓库（如配表仓 qz_config）。"
      >
        <div className="p-4 flex items-center gap-2 bg-[var(--bg)]/40">
          <Input
            value={newRootPath}
            onChange={(e) => setNewRootPath(e.target.value)}
            placeholder="输入关联 Git 仓目录路径"
            className="font-mono flex-1"
          />
          <Button
            variant="secondary"
            size="sm"
            onClick={async () => {
              if (!newRootPath.trim()) return;
              await api.manageWorkspaces({ action: "add_conflict_root", root_path: newRootPath.trim() });
              setNewRootPath("");
              notify("已添加关联扫描仓库", "success");
              await load();
            }}
          >
            <Plus className="w-3.5 h-3.5" /> 添加
          </Button>
        </div>
        {scanRoots.map((root) => (
          <SettingRow
            key={root}
            label={<span className="font-mono selectable">{root}</span>}
            control={
              <Button
                size="xs"
                variant="ghost"
                onClick={async () => {
                  await api.manageWorkspaces({ action: "remove_conflict_root", root_path: root });
                  notify("已移除关联扫描仓库", "info");
                  await load();
                }}
              >
                <Trash2 className="w-3 h-3" /> 移除
              </Button>
            }
          />
        ))}
      </SettingSection>

      <SettingSection
        title="危险操作：清空本机缓存并重置接入"
        description="会停止本机 Sidecar 并清空本地索引、队列、身份与设备绑定；不会删除你的个人 API Key、策略配置或任何游戏工程业务文件。"
      >
        <SettingRow
          label="清空本机派生状态与重新绑定"
          description="适合设备凭据被中央服吊销或本地数据库异常时使用"
          control={
            <Button variant="danger" size="sm" loading={busy === "cleanup_preview"} onClick={() => void previewCleanup()}>
              <Trash2 className="w-3.5 h-3.5" /> 预览并清理本机缓存
            </Button>
          }
        />
      </SettingSection>

      <ConfirmDangerDialog
        open={Boolean(cleanupPlan)}
        title="确认清空本机缓存并重置身份？"
        description="执行后将自动停止本机 Sidecar 并删除以下路径中的派生数据与身份文件（保留 API Key 与业务工程文件）。"
        details={cleanupPlan?.targets}
        confirmLabel="确认清空本机状态"
        busy={busy === "cleanup_apply"}
        onConfirm={() => void applyCleanup()}
        onCancel={() => setCleanupPlan(null)}
      />
    </SettingPage>
  );
}

export const workspacesSettingsModule: WorkbenchModule = {
  id: "settings.workspaces",
  section: "settings",
  title: "工作区与清理",
  description: "管理项目目录接入、冲突扫描关联仓与本机缓存重置",
  icon: FolderGit2,
  order: 64,
  layout: "settings",
  component: WorkspacesSettingsView,
};
