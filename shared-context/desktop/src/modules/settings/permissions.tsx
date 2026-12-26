import React, { useState } from "react";
import { ShieldCheck } from "lucide-react";
import { Badge, Button, Select, Switch } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { LocalPolicies } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

function PermissionsSettingsView() {
  const { bootstrap, refreshBootstrap, notify } = useWorkbench();
  const [busyField, setBusyField] = useState("");
  const policies = bootstrap?.policies;

  const updatePolicy = async (patch: Partial<LocalPolicies> & { preset?: string }, key: string) => {
    setBusyField(key);
    try {
      const res = await api.updatePolicies(patch as Record<string, unknown>);
      if (res.status === "ok" || res.status === "partial") {
        notify("本机权限策略已更新", "success");
        await refreshBootstrap();
      } else {
        notify(String(res.ai_message || res.reason || "更新失败"), "danger");
      }
    } finally {
      setBusyField("");
    }
  };

  if (!policies) {
    return (
      <SettingPage title="权限与协作" description="等待本机 Sidecar 就绪…">
        <div className="text-xs text-[var(--text-muted)]">暂无法读取本机策略</div>
      </SettingPage>
    );
  }

  return (
    <SettingPage
      title="权限与协作策略"
      description="所有选项仅控制你本机的个人共享与协作边界，不会修改团队角色或他人权限。"
      actions={
        <Button
          size="xs"
          variant="outline"
          loading={busyField === "preset"}
          onClick={() => void updatePolicy({ preset: "default" }, "preset")}
        >
          恢复默认策略
        </Button>
      }
    >
      <SettingSection
        title="跨端协作与 Agent CLI 执行"
        description="控制同事投递任务到你本机后，允许通过工作台启动 CLI 的权限行为。"
      >
        <SettingRow
          label="允许跨端协作启动本机 CLI 交互"
          description="开启后，收件箱与冲突预审支持直接拉起本机 Codex / CodeMaker / Claude Code 查验并回传结果。"
          control={
            <Switch
              checked={policies.remote_agent_interaction_enabled}
              disabled={busyField === "remote_agent_interaction_enabled"}
              onChange={(v) =>
                void updatePolicy({ remote_agent_interaction_enabled: v }, "remote_agent_interaction_enabled")
              }
            />
          }
        />
        <SettingRow
          label="CLI 协作执行权限模式"
          description="全权限模式将自动跳过沙箱和逐条命令确认弹窗，与日常无限制桌面端体验一致。"
          control={
            <Select
              value={policies.collaboration_cli_permission_mode || "full_access"}
              disabled={busyField === "collaboration_cli_permission_mode"}
              onChange={(e) =>
                void updatePolicy(
                  { collaboration_cli_permission_mode: e.target.value },
                  "collaboration_cli_permission_mode",
                )
              }
              className="w-52"
            >
              <option value="full_access">全权限免确认（推荐）</option>
              <option value="default">保守模式（按 CLI 默认确认）</option>
            </Select>
          }
        />
      </SettingSection>

      <SettingSection
        title="知识共享与蒸馏"
        description="控制本机项目文档、设计演进与个人经验卡如何同步到团队中央服。"
      >
        <SettingRow
          label="启用团队共享（share_enabled）"
          description="允许已启用工作区中的受治理上下文与团队成员共享"
          control={
            <Switch
              checked={policies.share_enabled}
              disabled={busyField === "share_enabled"}
              onChange={(v) => void updatePolicy({ share_enabled: v }, "share_enabled")}
            />
          }
        />
        <SettingRow
          label="允许上传与同步（upload_enabled）"
          description="将设计摘要、项目知识索引和变更包上传至团队中央服"
          control={
            <Switch
              checked={policies.upload_enabled}
              disabled={busyField === "upload_enabled"}
              onChange={(v) => void updatePolicy({ upload_enabled: v }, "upload_enabled")}
            />
          }
        />
        <SettingRow
          label="允许队友按需回源精读原文（owner_read_through_enabled）"
          description="关闭后同事仅能看到摘要，无法通过本机插件按需读取原始文档切片"
          control={
            <Switch
              checked={policies.owner_read_through_enabled}
              disabled={busyField === "owner_read_through_enabled"}
              onChange={(v) => void updatePolicy({ owner_read_through_enabled: v }, "owner_read_through_enabled")}
            />
          }
        />
        <SettingRow
          label={
            <span className="inline-flex items-center gap-1.5">
              个人经验自动蒸馏与共享（Route 3）
              <Badge tone={policies.distill_enabled ? "success" : "neutral"}>
                {policies.distill_enabled ? "已开启" : "已关闭"}
              </Badge>
            </span>
          }
          description="开启后从历史会话提炼个人经验卡并默认对团队可见；关闭后立即停止蒸馏并隐藏非本人访问。"
          control={
            <Switch
              checked={policies.distill_enabled}
              disabled={busyField === "distill_enabled"}
              onChange={(v) => void updatePolicy({ distill_enabled: v }, "distill_enabled")}
            />
          }
        />
        <SettingRow
          label="Agent Hook 实时观察（hook_observation_enabled）"
          description="记录 Agent 会话与修改文件事件以驱动上下文提醒与冲突雷达"
          control={
            <Switch
              checked={policies.hook_observation_enabled}
              disabled={busyField === "hook_observation_enabled"}
              onChange={(v) => void updatePolicy({ hook_observation_enabled: v }, "hook_observation_enabled")}
            />
          }
        />
      </SettingSection>

      <SettingSection
        title="隐私保护屏蔽规则（blocked_patterns）"
        description="命中以下路径或文件名的内容永远不会上传或被回源读取。"
      >
        <div className="p-5 flex flex-wrap gap-2">
          {policies.blocked_patterns.map((pat) => (
            <Badge key={pat} tone="neutral" className="font-mono">
              {pat}
            </Badge>
          ))}
        </div>
      </SettingSection>
    </SettingPage>
  );
}

export const permissionsSettingsModule: WorkbenchModule = {
  id: "settings.permissions",
  section: "settings",
  title: "权限与协作",
  description: "管理共享开关、个人蒸馏、跨端 CLI 与全权限模式",
  icon: ShieldCheck,
  order: 60,
  layout: "settings",
  component: PermissionsSettingsView,
};
