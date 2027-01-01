import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  Check,
  Edit3,
  FolderGit2,
  FolderOpen,
  GitMerge,
  Globe,
  Link2,
  Lock,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { Badge, Button, Input, Select } from "@/components/ui/primitives";
import { ConfirmDangerDialog } from "@/components/workbench/ConfirmDangerDialog";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api, openLocalPath } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type {
  ManagedProjectRecord,
  ManagedProjectsResponse,
  WorkspaceBindingInfo,
  WorkspaceRecord,
} from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

interface ProjectEditDraft {
  project_id: string;
  display_name: string;
  governance_state: "public" | "private";
  access_mode: "team" | "owner_only" | "restricted";
  allowed_user_ids_text: string;
  maintainer_user_ids_text: string;
}

function parseUserIdList(raw: string): string[] {
  return raw
    .split(/[\s,，;；]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function accessModeLabel(mode: string): { text: string; tone: "accent" | "warning" | "neutral" } {
  if (mode === "owner_only") return { text: "仅自己/维护者可见", tone: "warning" };
  if (mode === "restricted") return { text: "指定成员可见", tone: "neutral" };
  return { text: "全队可见", tone: "accent" };
}

function WorkspacesSettingsView() {
  const { refreshAll, notify } = useWorkbench();
  const [workspaces, setWorkspaces] = useState<WorkspaceRecord[]>([]);
  const [scanRoots, setScanRoots] = useState<string[]>([]);
  const [managed, setManaged] = useState<ManagedProjectsResponse | null>(null);
  const [managedError, setManagedError] = useState("");
  const [showArchived, setShowArchived] = useState(false);

  const [newWsPath, setNewWsPath] = useState("");
  const [newWsBindMode, setNewWsBindMode] = useState("auto");
  const [newRootPath, setNewRootPath] = useState("");
  const [busy, setBusy] = useState("");

  const [editing, setEditing] = useState<ProjectEditDraft | null>(null);
  const [mergeSourceId, setMergeSourceId] = useState("");
  const [mergeTargetId, setMergeTargetId] = useState("");
  const [confirmMerge, setConfirmMerge] = useState<{ source: ManagedProjectRecord; target: ManagedProjectRecord } | null>(null);
  const [pendingBind, setPendingBind] = useState<Record<string, string>>({});

  const [cleanupPlan, setCleanupPlan] = useState<{ plan_digest: string; targets: string[]; clears: string[] } | null>(null);

  const load = useCallback(async () => {
    try {
      const [wsRes, projRes] = await Promise.all([
        api.getWorkspaces() as Promise<{
          workspaces?: WorkspaceRecord[];
          conflict_repos?: { scan_roots?: string[] };
        }>,
        api.teamProjectsManage().catch((err) => ({
          status: "unavailable",
          error: err instanceof Error ? err.message : String(err),
          viewer: "",
          is_admin: false,
          admin_user_ids: [],
          projects: [],
          workspace_bindings: [],
        })),
      ]);
      setWorkspaces(wsRes.workspaces || []);
      setScanRoots(wsRes.conflict_repos?.scan_roots || []);
      if (projRes && projRes.status === "ok") {
        setManaged(projRes);
        setManagedError("");
      } else {
        setManaged(projRes);
        setManagedError(String(projRes?.error || "中央服项目管理接口暂不可用（如刚升级，请在「服务与状态」重启中央服 Broker）"));
      }
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const activeProjects = useMemo(
    () => (managed?.projects || []).filter((p) => p.status === "active"),
    [managed?.projects],
  );
  const archivedCount = useMemo(
    () => (managed?.projects || []).filter((p) => p.status !== "active").length,
    [managed?.projects],
  );
  const visibleProjects = useMemo(
    () =>
      (managed?.projects || []).filter((p) => (showArchived ? true : p.status === "active")),
    [managed?.projects, showArchived],
  );
  const bindingByWorkspaceId = useMemo(() => {
    const map = new Map<string, WorkspaceBindingInfo>();
    for (const item of managed?.workspace_bindings || []) {
      map.set(item.workspace_id, item);
    }
    return map;
  }, [managed?.workspace_bindings]);
  const localProjectIds = useMemo(() => {
    const set = new Set<string>();
    for (const item of managed?.workspace_bindings || []) {
      if (item.enabled && item.matched_project_id) set.add(item.matched_project_id);
    }
    return set;
  }, [managed?.workspace_bindings]);

  const startEditing = (proj: ManagedProjectRecord) => {
    setMergeSourceId("");
    setEditing({
      project_id: proj.project_id,
      display_name: proj.display_name || proj.project_id,
      governance_state: proj.governance_state === "public" ? "public" : "private",
      access_mode:
        proj.access_mode === "owner_only"
          ? "owner_only"
          : proj.access_mode === "restricted"
            ? "restricted"
            : "team",
      allowed_user_ids_text: (proj.allowed_user_ids || []).join(", "),
      maintainer_user_ids_text: (proj.maintainer_user_ids || []).join(", "),
    });
  };

  const saveEdit = async () => {
    if (!editing) return;
    const cleanName = editing.display_name.trim();
    if (!cleanName) {
      notify("项目名称不能为空", "warning");
      return;
    }
    setBusy(`save:${editing.project_id}`);
    try {
      const maintainers = parseUserIdList(editing.maintainer_user_ids_text);
      const allowedUsers = parseUserIdList(editing.allowed_user_ids_text);
      const body: Record<string, unknown> = {
        action: "update",
        project_id: editing.project_id,
        display_name: cleanName,
        governance_state: editing.governance_state,
        access_mode: editing.access_mode,
      };
      if (editing.access_mode === "restricted") {
        body.allowed_user_ids = allowedUsers;
      }
      if (maintainers.length > 0) {
        body.maintainer_user_ids = maintainers;
      }
      const res = await api.teamProjectsManageAction(body);
      if (res.status === "ok") {
        setEditing(null);
        if (res.management) setManaged(res.management);
        notify(`已保存项目「${cleanName}」的设置`, "success");
        await refreshAll(true);
      } else {
        notify(`保存失败：${String(res.reason || res.status)}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const toggleArchive = async (proj: ManagedProjectRecord) => {
    const nextStatus = proj.status === "active" ? "archived" : "active";
    setBusy(`archive:${proj.project_id}`);
    try {
      const res = await api.teamProjectsManageAction({
        action: "update",
        project_id: proj.project_id,
        status: nextStatus,
      });
      if (res.status === "ok") {
        if (res.management) setManaged(res.management);
        notify(
          nextStatus === "archived"
            ? `已归档项目「${proj.display_name}」（将从侧栏下拉列表隐藏，可随时恢复）`
            : `已恢复项目「${proj.display_name}」`,
          "success",
        );
        await refreshAll(true);
      } else {
        notify(`操作失败：${String(res.reason || res.status)}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const openMergePicker = (proj: ManagedProjectRecord) => {
    setEditing(null);
    if (mergeSourceId === proj.project_id) {
      setMergeSourceId("");
      setMergeTargetId("");
      return;
    }
    const candidates = activeProjects.filter(
      (other) =>
        other.project_id !== proj.project_id &&
        (managed?.is_admin || other.is_owner),
    );
    setMergeSourceId(proj.project_id);
    setMergeTargetId(candidates[0]?.project_id || "");
  };

  const executeMerge = async () => {
    if (!confirmMerge) return;
    setBusy(`merge:${confirmMerge.source.project_id}`);
    try {
      const res = await api.teamProjectsManageAction({
        action: "merge",
        source_project_id: confirmMerge.source.project_id,
        target_project_id: confirmMerge.target.project_id,
      });
      if (res.status === "ok") {
        const pb = Number(res.migrated?.playbooks || 0);
        const ds = Number(res.migrated?.designs || 0);
        const extra = pb || ds ? `（已自动迁移 ${pb} 条实战流程、${ds} 条设计演进）` : "";
        notify(
          `已将「${confirmMerge.source.display_name}」合并到「${confirmMerge.target.display_name}」${extra}`,
          "success",
        );
        setConfirmMerge(null);
        setMergeSourceId("");
        setMergeTargetId("");
        if (res.management) setManaged(res.management);
        await refreshAll(true);
      } else {
        notify(`合并失败：${String(res.reason || res.status)}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const enableWorkspace = async () => {
    if (!newWsPath.trim()) return;
    setBusy("enable");
    try {
      const payload: Record<string, unknown> = {
        action: "enable",
        workspace_path: newWsPath.trim(),
      };
      if (newWsBindMode === "owner_only") {
        payload.access_mode = "owner_only";
      } else if (newWsBindMode.startsWith("bind:")) {
        payload.target_project_id = newWsBindMode.slice("bind:".length);
      }
      const res = await api.manageWorkspaces(payload);
      if (res.status === "ready" || res.status === "ok" || res.status === "partial") {
        setNewWsPath("");
        notify("工作区已启用并完成项目关联", "success");
        await Promise.all([load(), refreshAll(true)]);
      } else {
        notify(String(res.ai_message || res.reason || "启用工作区失败"), "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const bindWorkspaceToProject = async (ws: WorkspaceRecord, targetProjectId: string) => {
    if (!targetProjectId) return;
    setBusy(`bind:${ws.workspace_id}`);
    try {
      const currentBinding = bindingByWorkspaceId.get(ws.workspace_id);
      const res = await api.teamProjectsManageAction({
        action: "bind_workspace",
        workspace_id: ws.workspace_id,
        workspace_path: ws.root_path,
        project_id: targetProjectId,
        detach_from_project_id:
          currentBinding?.matched_project_id && currentBinding.matched_project_id !== targetProjectId
            ? currentBinding.matched_project_id
            : "",
      });
      if (res.status === "ok") {
        if (res.management) setManaged(res.management);
        setPendingBind((prev) => {
          const next = { ...prev };
          delete next[ws.workspace_id];
          return next;
        });
        const targetProj = activeProjects.find((p) => p.project_id === targetProjectId);
        notify(`已将本机目录绑定到共享项目「${targetProj?.display_name || targetProjectId}」`, "success");
        await refreshAll(true);
      } else {
        notify(`绑定失败：${String(res.reason || res.status)}`, "danger");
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
      await Promise.all([load(), refreshAll(true)]);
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
      title="项目与工作区"
      description="统一管理团队共享项目（改名、公开/私有范围、合并重复项目、归档清理），以及本机工作区目录绑定与缓存维护。"
      actions={
        <Button size="sm" variant="secondary" onClick={() => void load()}>
          <RefreshCw className="w-3.5 h-3.5" /> 刷新
        </Button>
      }
    >
      {/* Section 1: Central Shared Project Governance */}
      <SettingSection
        title="团队共享项目管理"
        description={
          managed?.is_admin
            ? `当前为中央服主机管理员（${managed.viewer || "gz0001"}），可管理全部项目的名称、公开范围、归档与重复合并。`
            : "项目创建人/维护者可修改自己的项目；其他团队项目为只读，如需统一整理或合并请联系管理员（gz0001）。"
        }
      >
        <div className="px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 bg-[var(--bg)]/40 border-b border-[var(--border)]">
          <div className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
            {managed?.is_admin ? (
              <Badge tone="accent">
                <Shield className="w-3 h-3" /> 主机管理员 · 全部项目可管
              </Badge>
            ) : (
              <Badge tone="neutral">
                <Users className="w-3 h-3" /> 仅可编辑本人创建/维护的项目
              </Badge>
            )}
            <span>
              活跃 {activeProjects.length} 个
              {archivedCount > 0 ? ` · 已归档 ${archivedCount} 个` : ""}
            </span>
          </div>
          {archivedCount > 0 && (
            <Button size="xs" variant="ghost" onClick={() => setShowArchived((v) => !v)}>
              {showArchived ? "隐藏已归档" : `显示已归档 (${archivedCount})`}
            </Button>
          )}
        </div>

        {managedError ? (
          <div className="p-4 text-xs text-[var(--warning)]">{managedError}</div>
        ) : visibleProjects.length === 0 ? (
          <div className="p-4 text-xs text-[var(--text-muted)]">暂无可展示的共享项目</div>
        ) : (
          visibleProjects.map((proj) => {
            const isEditingThis = editing?.project_id === proj.project_id;
            const isMergingThis = mergeSourceId === proj.project_id;
            const accessInfo = accessModeLabel(proj.access_mode);
            const mergeCandidates = activeProjects.filter(
              (other) =>
                other.project_id !== proj.project_id &&
                (managed?.is_admin || other.is_owner),
            );
            const canMergeThis =
              proj.status === "active" &&
              proj.can_manage &&
              mergeCandidates.length > 0;

            return (
              <div key={proj.project_id} className="px-4 py-3.5 space-y-3">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[14px] font-semibold text-[var(--text)]">
                        {proj.display_name || proj.project_id}
                      </span>
                      <span className="text-xs font-mono text-[var(--text-muted)]">
                        ({proj.project_id})
                      </span>
                      {proj.status !== "active" ? (
                        <Badge tone="danger">已归档</Badge>
                      ) : proj.governance_state === "public" ? (
                        <Badge tone="success">
                          <Globe className="w-3 h-3" /> 公开项目
                        </Badge>
                      ) : (
                        <Badge tone="neutral">私有项目</Badge>
                      )}
                      {proj.status === "active" && (
                        <Badge tone={accessInfo.tone}>{accessInfo.text}</Badge>
                      )}
                      {localProjectIds.has(proj.project_id) && (
                        <Badge tone="success">本机已接入</Badge>
                      )}
                    </div>
                    <div className="text-xs text-[var(--text-muted)] flex flex-wrap items-center gap-x-3 gap-y-1">
                      <span>创建人：{proj.created_by || "未知"}</span>
                      <span>
                        维护者：
                        {proj.maintainer_user_ids?.length
                          ? proj.maintainer_user_ids.join(", ")
                          : proj.created_by || "-"}
                      </span>
                      <span className="font-mono">
                        工作区 ID：
                        {proj.workspace_ids?.length ? proj.workspace_ids.join(", ") : "无"}
                      </span>
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    {proj.can_manage ? (
                      <>
                        <Button
                          size="xs"
                          variant={isEditingThis ? "primary" : "secondary"}
                          onClick={() => (isEditingThis ? setEditing(null) : startEditing(proj))}
                        >
                          <Edit3 className="w-3 h-3" /> {isEditingThis ? "收起编辑" : "编辑"}
                        </Button>
                        {canMergeThis && (
                          <Button
                            size="xs"
                            variant={isMergingThis ? "primary" : "secondary"}
                            onClick={() => openMergePicker(proj)}
                          >
                            <GitMerge className="w-3 h-3" /> 合并
                          </Button>
                        )}
                        <Button
                          size="xs"
                          variant={proj.status === "active" ? "ghost" : "primary"}
                          loading={busy === `archive:${proj.project_id}`}
                          onClick={() => void toggleArchive(proj)}
                        >
                          {proj.status === "active" ? (
                            <>
                              <Archive className="w-3 h-3" /> 归档
                            </>
                          ) : (
                            <>
                              <ArchiveRestore className="w-3 h-3" /> 恢复
                            </>
                          )}
                        </Button>
                      </>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-xs text-[var(--text-muted)] px-2">
                        <Lock className="w-3 h-3" /> 只读（由 {proj.created_by || "创建人"} 管理）
                      </span>
                    )}
                  </div>
                </div>

                {/* Inline editor */}
                {isEditingThis && editing && (
                  <div className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg)]/70 p-3.5 space-y-3">
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <label className="text-xs font-medium text-[var(--text-secondary)]">
                          项目显示名称
                        </label>
                        <Input
                          value={editing.display_name}
                          onChange={(e) =>
                            setEditing({ ...editing, display_name: e.target.value })
                          }
                          placeholder="例如：qz_unity_chengxu"
                        />
                      </div>
                      <div className="space-y-1">
                        <label className="text-xs font-medium text-[var(--text-secondary)]">
                          维护者工号（逗号分隔）
                        </label>
                        <Input
                          value={editing.maintainer_user_ids_text}
                          onChange={(e) =>
                            setEditing({ ...editing, maintainer_user_ids_text: e.target.value })
                          }
                          placeholder="例如：gz0001, gz0003"
                          className="font-mono"
                        />
                      </div>
                      <div className="space-y-1">
                        <label className="text-xs font-medium text-[var(--text-secondary)]">
                          项目类型
                        </label>
                        <Select
                          className="w-full"
                          value={editing.governance_state}
                          onChange={(e) =>
                            setEditing({
                              ...editing,
                              governance_state: e.target.value === "public" ? "public" : "private",
                            })
                          }
                        >
                          <option value="public">公开项目（团队正式主项目）</option>
                          <option value="private">私有项目（普通共享/试验项目）</option>
                        </Select>
                      </div>
                      <div className="space-y-1">
                        <label className="text-xs font-medium text-[var(--text-secondary)]">
                          可见范围
                        </label>
                        <Select
                          className="w-full"
                          value={editing.access_mode}
                          onChange={(e) =>
                            setEditing({
                              ...editing,
                              access_mode: e.target.value as "team" | "owner_only" | "restricted",
                            })
                          }
                        >
                          <option value="team">全队可见（出现在所有同事的项目下拉框）</option>
                          <option value="owner_only">仅自己/维护者可见（避免污染同事列表）</option>
                          <option value="restricted">指定成员可见</option>
                        </Select>
                      </div>
                    </div>
                    {editing.access_mode === "restricted" && (
                      <div className="space-y-1">
                        <label className="text-xs font-medium text-[var(--text-secondary)]">
                          允许访问的成员工号（逗号分隔，维护者自动保留）
                        </label>
                        <Input
                          value={editing.allowed_user_ids_text}
                          onChange={(e) =>
                            setEditing({ ...editing, allowed_user_ids_text: e.target.value })
                          }
                          placeholder="例如：gz0002, gz0003"
                          className="font-mono"
                        />
                      </div>
                    )}
                    <div className="flex items-center justify-end gap-2 pt-1">
                      <Button size="xs" variant="ghost" onClick={() => setEditing(null)}>
                        <X className="w-3 h-3" /> 取消
                      </Button>
                      <Button
                        size="xs"
                        variant="primary"
                        loading={busy === `save:${editing.project_id}`}
                        onClick={() => void saveEdit()}
                      >
                        <Check className="w-3 h-3" /> 保存设置
                      </Button>
                    </div>
                  </div>
                )}

                {/* Inline merge picker */}
                {isMergingThis && (
                  <div className="rounded-lg border border-[var(--warning)]/40 bg-[var(--warning-soft)]/40 p-3 flex flex-wrap items-center justify-between gap-2.5">
                    <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--text)]">
                      <span>将「{proj.display_name}」的所有工作区映射、Git 指纹、流程与设计合并到：</span>
                      <Select
                        className="h-8 text-xs"
                        value={mergeTargetId}
                        onChange={(e) => setMergeTargetId(e.target.value)}
                      >
                        {mergeCandidates.map((cand) => (
                          <option key={cand.project_id} value={cand.project_id}>
                            {cand.display_name} ({cand.project_id})
                          </option>
                        ))}
                      </Select>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Button size="xs" variant="ghost" onClick={() => setMergeSourceId("")}>
                        取消
                      </Button>
                      <Button
                        size="xs"
                        variant="danger"
                        disabled={!mergeTargetId}
                        onClick={() => {
                          const target = activeProjects.find((p) => p.project_id === mergeTargetId);
                          if (target) setConfirmMerge({ source: proj, target });
                        }}
                      >
                        <GitMerge className="w-3 h-3" /> 下一步确认
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            );
          })
        )}
      </SettingSection>

      {/* Section 2: Local Workspaces + Central Project Binding */}
      <SettingSection
        title="本机工作区目录"
        description="接入本地目录时，可直接绑定到已有共享项目（避免同一仓库因本地文件夹名不同被拆成两个项目），或设为「仅自己可见新建」。"
      >
        <div className="p-4 flex flex-col md:flex-row items-stretch md:items-center gap-2 bg-[var(--bg)]/40">
          <Input
            value={newWsPath}
            onChange={(e) => setNewWsPath(e.target.value)}
            placeholder="输入本地项目目录路径，例如 F:\project\qz_luaworkspace"
            className="font-mono flex-1"
          />
          <Select
            value={newWsBindMode}
            onChange={(e) => setNewWsBindMode(e.target.value)}
            className="md:w-64 text-xs"
          >
            <option value="auto">自动匹配仓库 / 全队可见新建</option>
            <option value="owner_only">仅自己可见新建（个人试验目录）</option>
            {activeProjects.map((proj) => (
              <option key={proj.project_id} value={`bind:${proj.project_id}`}>
                绑定到已有项目：{proj.display_name} ({proj.project_id})
              </option>
            ))}
          </Select>
          <Button variant="primary" size="sm" loading={busy === "enable"} onClick={() => void enableWorkspace()}>
            <Plus className="w-3.5 h-3.5" /> 启用目录
          </Button>
        </div>

        {workspaces.length === 0 ? (
          <div className="p-4 text-xs text-[var(--text-muted)]">尚未登记任何工作区</div>
        ) : (
          workspaces.map((ws) => {
            const binding = bindingByWorkspaceId.get(ws.workspace_id);
            const currentProjId = binding?.matched_project_id || "";
            const selectedBind = pendingBind[ws.workspace_id] ?? currentProjId;
            const hasBindChange = Boolean(selectedBind && selectedBind !== currentProjId);

            return (
              <SettingRow
                key={ws.workspace_id}
                label={
                  <div className="flex flex-wrap items-center gap-2">
                    <span>{ws.display_name || ws.workspace_id}</span>
                    <Badge tone={ws.enabled ? "success" : "neutral"}>
                      {ws.enabled ? "已启用" : "已停用"}
                    </Badge>
                    {binding?.matched_project_id ? (
                      <Badge tone="accent">
                        <Link2 className="w-3 h-3" /> 归属：{binding.matched_project_name || binding.matched_project_id}
                      </Badge>
                    ) : (
                      <Badge tone="warning">未关联中央项目</Badge>
                    )}
                  </div>
                }
                description={
                  <div className="space-y-1.5">
                    <div className="font-mono selectable">{ws.root_path}</div>
                    {activeProjects.length > 0 && ws.enabled && (
                      <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                        <span className="text-[11.5px] text-[var(--text-muted)]">归属共享项目：</span>
                        <Select
                          className="h-7 text-xs py-0 px-2"
                          value={selectedBind}
                          onChange={(e) =>
                            setPendingBind((prev) => ({
                              ...prev,
                              [ws.workspace_id]: e.target.value,
                            }))
                          }
                        >
                          <option value="">-- 选择要绑定的中央项目 --</option>
                          {activeProjects.map((proj) => (
                            <option key={proj.project_id} value={proj.project_id}>
                              {proj.display_name} ({proj.project_id})
                            </option>
                          ))}
                        </Select>
                        {hasBindChange && (
                          <Button
                            size="xs"
                            variant="primary"
                            loading={busy === `bind:${ws.workspace_id}`}
                            onClick={() => void bindWorkspaceToProject(ws, selectedBind)}
                          >
                            保存改绑
                          </Button>
                        )}
                      </div>
                    )}
                  </div>
                }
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
            );
          })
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
        open={Boolean(confirmMerge)}
        title={`确认合并「${confirmMerge?.source.display_name || ""}」到「${confirmMerge?.target.display_name || ""}」？`}
        description="合并不会丢失任何知识数据，同事本机也无需重新配置目录，系统会自动完成以下迁移："
        details={
          confirmMerge
            ? [
                `将原项目的工作区 ID（${confirmMerge.source.workspace_ids.join(", ") || confirmMerge.source.project_id}）与 Git 仓库指纹全部并入「${confirmMerge.target.display_name}」`,
                "自动把原项目下的团队实战流程（Playbooks）与设计演进文档迁移至目标项目",
                `原项目「${confirmMerge.source.display_name}」将转为「已归档」状态并从项目下拉列表隐藏`,
              ]
            : []
        }
        confirmLabel="确认合并项目"
        busy={busy.startsWith("merge:")}
        onConfirm={() => void executeMerge()}
        onCancel={() => setConfirmMerge(null)}
      />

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
  title: "项目与工作区",
  description: "管理共享项目名称、可见范围、合并重复项目以及本机目录绑定",
  icon: FolderGit2,
  order: 64,
  layout: "settings",
  component: WorkspacesSettingsView,
};
