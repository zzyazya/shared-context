import React, { useState } from "react";
import {
  CheckCircle2,
  Copy,
  Cpu,
  FolderOpen,
  RefreshCw,
  Terminal,
  Trash2,
  Wrench,
} from "lucide-react";
import { Badge, Button, Card, StatusDot } from "@/components/ui/primitives";
import { SettingPage } from "@/components/workbench/SettingSection";
import { api, openLocalPath } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { copyText } from "@/lib/utils";

const AGENT_BRAND: Record<string, { abbr: string; accent: string }> = {
  codex: { abbr: "CX", accent: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30" },
  codemaker: { abbr: "CM", accent: "bg-sky-500/15 text-sky-400 border-sky-500/30" },
  "claude-code": { abbr: "CC", accent: "bg-amber-500/15 text-amber-400 border-amber-500/30" },
  antigravity: { abbr: "AG", accent: "bg-indigo-500/15 text-indigo-400 border-indigo-500/30" },
  cursor: { abbr: "CU", accent: "bg-violet-500/15 text-violet-400 border-violet-500/30" },
};

function shortConfigName(fullPath: string): string {
  const parts = fullPath.replace(/\\/g, "/").split("/");
  return parts.slice(-2).join("/");
}

function AgentsSettingsView() {
  const { bootstrap, refreshBootstrap, notify } = useWorkbench();
  const [busyId, setBusyId] = useState("");
  const agents = bootstrap?.agents || [];

  const installedCount = agents.filter((a) => a.mcp_installed && a.hooks_installed).length;
  const detectedCount = agents.filter((a) => a.detected).length;

  const handleAction = async (target: string, action: "install" | "uninstall" | "repair") => {
    setBusyId(`${target}:${action}`);
    try {
      const res = await api.manageAgents({ target, action });
      if (res.status === "ok") {
        const label = action === "uninstall" ? "已卸载" : action === "repair" ? "已修复" : "已注册";
        notify(`${target} MCP & Hook ${label}，建议重启对应 Agent 客户端使配置生效`, "success");
      } else {
        notify(`部分操作未完全成功：${JSON.stringify(res.results || res.reason || "")}`.slice(0, 160), "warning");
      }
      await refreshBootstrap();
    } catch (err) {
      notify(`操作失败：${err instanceof Error ? err.message : String(err)}`, "danger");
    } finally {
      setBusyId("");
    }
  };

  return (
    <SettingPage
      title="Agent 接入管理"
      description="统一管理本机 AI 客户端的 shared-context MCP 与上下文 Hook 配置。写入时自动保留原配置备份，只更新 shared-context 条目。"
      actions={
        <Button size="sm" variant="secondary" onClick={() => void refreshBootstrap()}>
          <RefreshCw className="w-4 h-4" /> 重新扫描
        </Button>
      }
    >
      {/* Compact Overview Summary Strip */}
      <div className="grid grid-cols-3 gap-4">
        <Card className="px-5 py-4 flex items-center justify-between">
          <div>
            <div className="text-xs text-[var(--text-muted)]">已完整接入</div>
            <div className="text-2xl font-semibold font-mono text-[var(--text)] mt-1">
              {installedCount} <span className="text-sm font-normal text-[var(--text-muted)]">/ {agents.length}</span>
            </div>
          </div>
          <CheckCircle2 className="w-6 h-6 text-[var(--success)] opacity-80" />
        </Card>
        <Card className="px-5 py-4 flex items-center justify-between">
          <div>
            <div className="text-xs text-[var(--text-muted)]">本机检测到客户端</div>
            <div className="text-2xl font-semibold font-mono text-[var(--text)] mt-1">{detectedCount}</div>
          </div>
          <Cpu className="w-6 h-6 text-[var(--accent)] opacity-80" />
        </Card>
        <Card className="px-5 py-4 flex items-center justify-between">
          <div>
            <div className="text-xs text-[var(--text-muted)]">支持跨端一键启动 CLI</div>
            <div className="text-2xl font-semibold font-mono text-[var(--text)] mt-1">
              {agents.filter((a) => a.cli_available).length}
            </div>
          </div>
          <Terminal className="w-6 h-6 text-sky-400 opacity-80" />
        </Card>
      </div>

      {/* Individual Elevated Agent Cards */}
      <div className="space-y-3.5">
        {agents.map((agent) => {
          const installed = agent.mcp_installed && agent.hooks_installed;
          const partial = agent.mcp_installed || agent.hooks_installed;
          const brand = AGENT_BRAND[agent.id] || {
            abbr: agent.name.slice(0, 2).toUpperCase(),
            accent: "bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/30",
          };

          return (
            <Card
              key={agent.id}
              className="p-5 transition-colors hover:border-[var(--border-strong)]"
            >
              {/* Top Row: Brand + Name + Status + Actions */}
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="flex items-start gap-3.5 min-w-0 flex-1">
                  <div
                    className={`w-11 h-11 rounded-xl border flex items-center justify-center font-mono text-sm font-bold shrink-0 ${brand.accent}`}
                  >
                    {brand.abbr}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2.5">
                      <h3 className="text-[16px] font-semibold text-[var(--text)] leading-tight">
                        {agent.name}
                      </h3>
                      <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                        <StatusDot
                          tone={installed ? "success" : partial ? "warning" : agent.detected ? "neutral" : "neutral"}
                        />
                        {installed ? "已完整接入" : partial ? "部分接入" : agent.detected ? "已安装，未接入" : "本机未检测到"}
                      </span>
                      {agent.cli_available && (
                        <Badge tone="accent">
                          <Terminal className="w-3 h-3" /> CLI 可一键启动
                        </Badge>
                      )}
                    </div>
                    <p className="text-[13.5px] text-[var(--text-muted)] mt-1.5 leading-relaxed">
                      {agent.restart_hint}
                    </p>
                  </div>
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  <Button
                    size="sm"
                    variant={installed ? "secondary" : "primary"}
                    loading={busyId === `${agent.id}:install` || busyId === `${agent.id}:repair`}
                    disabled={Boolean(busyId)}
                    onClick={() => void handleAction(agent.id, installed ? "repair" : "install")}
                  >
                    {installed ? (
                      <>
                        <Wrench className="w-3.5 h-3.5" /> 修复 / 更新
                      </>
                    ) : (
                      <>
                        <CheckCircle2 className="w-3.5 h-3.5" /> 一键注册
                      </>
                    )}
                  </Button>
                  {partial && (
                    <Button
                      size="sm"
                      variant="danger"
                      loading={busyId === `${agent.id}:uninstall`}
                      disabled={Boolean(busyId)}
                      onClick={() => void handleAction(agent.id, "uninstall")}
                    >
                      <Trash2 className="w-3.5 h-3.5" /> 卸载
                    </Button>
                  )}
                </div>
              </div>

              {/* Bottom Metadata Strip: Clean Status Pills + Non-wrapping Path Chips */}
              <div className="mt-4 pt-3.5 border-t border-[var(--border)] flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={agent.mcp_installed ? "success" : "neutral"}>
                    MCP · {agent.mcp_installed ? "已注册" : "未注册"}
                  </Badge>
                  <Badge tone={agent.hooks_installed ? "success" : "neutral"}>
                    Hook · {agent.hooks_installed ? "已注册" : "未注册"}
                  </Badge>
                </div>

                {agent.config_paths.length > 0 && (
                  <div className="flex flex-wrap items-center gap-2 min-w-0">
                    {agent.config_paths.map((cfgPath) => (
                      <div
                        key={cfgPath}
                        title={cfgPath}
                        className="inline-flex items-center gap-1.5 max-w-[260px] px-2.5 py-1 rounded-md bg-[var(--bg)] border border-[var(--border)] text-xs font-mono text-[var(--text-muted)]"
                      >
                        <span className="truncate selectable">{shortConfigName(cfgPath)}</span>
                        <button
                          type="button"
                          title="复制完整路径"
                          onClick={async () => {
                            if (await copyText(cfgPath)) notify("配置路径已复制", "success");
                          }}
                          className="hover:text-[var(--text)] cursor-pointer shrink-0"
                        >
                          <Copy className="w-3 h-3" />
                        </button>
                        <button
                          type="button"
                          title="在资源管理器中定位"
                          onClick={() => void openLocalPath(cfgPath).catch(() => notify("配置文件尚未生成", "info"))}
                          className="hover:text-[var(--text)] cursor-pointer shrink-0"
                        >
                          <FolderOpen className="w-3 h-3" />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </Card>
          );
        })}
      </div>
    </SettingPage>
  );
}

export const agentsSettingsModule: WorkbenchModule = {
  id: "settings.agents",
  section: "settings",
  title: "Agent 接入",
  description: "查看并一键注册/修复/卸载各 Agent 的 MCP 与 Hook 配置",
  icon: Cpu,
  order: 58,
  layout: "settings",
  component: AgentsSettingsView,
};
