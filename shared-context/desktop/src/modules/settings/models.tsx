import React, { useEffect, useState } from "react";
import { CheckCircle2, KeyRound, RefreshCw, Save, Sparkles, Terminal, Trash2 } from "lucide-react";
import { Badge, Button, Card, Input, Select } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { CodexCliStatus, LlmSettingsData, LlmUsageSummary } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { formatNumber } from "@/lib/utils";

function ModelsSettingsView() {
  const { bootstrap, refreshBootstrap, notify } = useWorkbench();
  const [protocol, setProtocol] = useState(bootstrap?.llm_settings.api_protocol || "codex_cli");
  const [endpoint, setEndpoint] = useState(bootstrap?.llm_settings.endpoint || "");
  const [model, setModel] = useState(bootstrap?.llm_settings.model || "");
  const [cliModel, setCliModel] = useState(bootstrap?.llm_settings.cli_model || "");
  const [apiKey, setApiKey] = useState("");
  const [apiKeyPresent, setApiKeyPresent] = useState(Boolean(bootstrap?.llm_settings.api_key_present));
  const [cliStatus, setCliStatus] = useState<CodexCliStatus | null>(bootstrap?.codex_cli || null);
  const [usage, setUsage] = useState<LlmUsageSummary | null>(bootstrap?.local_llm_usage || null);
  const [modelsList, setModelsList] = useState<string[]>([]);
  const [modelFilter, setModelFilter] = useState("");
  const [busy, setBusy] = useState("");
  const [testResult, setTestResult] = useState("");

  const loadSettings = async () => {
    try {
      const res = (await api.getLlmSettings()) as {
        status?: string;
        settings?: LlmSettingsData;
        codex_cli?: CodexCliStatus;
        local_llm_usage?: LlmUsageSummary;
      };
      if (res.settings) {
        setProtocol(res.settings.api_protocol || "chat_completions");
        setEndpoint(res.settings.endpoint || "");
        setModel(res.settings.model || "");
        setCliModel(res.settings.cli_model || "");
        setApiKeyPresent(Boolean(res.settings.api_key_present));
      }
      if (res.codex_cli) setCliStatus(res.codex_cli);
      if (res.local_llm_usage) setUsage(res.local_llm_usage);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    void loadSettings();
  }, []);

  const isCli = protocol === "codex_cli";

  const save = async () => {
    setBusy("save");
    try {
      const settings: Record<string, unknown> = { api_protocol: protocol };
      if (isCli) {
        settings.cli_model = cliModel.trim();
      } else {
        if (endpoint.trim()) settings.endpoint = endpoint.trim();
        if (model.trim()) settings.model = model.trim();
        if (apiKey.trim()) settings.api_key = apiKey.trim();
      }
      const res = await api.manageLlmSettings({ action: "set", settings });
      if (res.status === "ok") {
        setApiKey("");
        notify("本机模型设置已保存到 member.env（仅存本机）", "success");
        await Promise.all([loadSettings(), refreshBootstrap()]);
      } else {
        notify(`保存失败：${String(res.reason || res.error || "请检查填写项")}`, "danger");
      }
    } finally {
      setBusy("");
    }
  };

  const fetchModels = async () => {
    setBusy("models");
    try {
      const settings: Record<string, unknown> = { api_protocol: protocol };
      if (!isCli) {
        if (endpoint.trim()) settings.endpoint = endpoint.trim();
        if (apiKey.trim()) settings.api_key = apiKey.trim();
      }
      const res = (await api.manageLlmSettings({ action: "models", settings })) as {
        status?: string;
        models?: string[];
        reason?: string;
      };
      if (res.status === "ok" && Array.isArray(res.models)) {
        setModelsList(res.models);
        notify(`已拉取 ${res.models.length} 个可用模型`, "success");
      } else {
        notify(`拉取模型列表失败：${res.reason || "请检查接口地址与 API Key"}`, "warning");
      }
    } finally {
      setBusy("");
    }
  };

  const testCli = async () => {
    setBusy("test_cli");
    setTestResult("");
    try {
      const res = (await api.manageLlmSettings({
        action: "test_cli",
        settings: { cli_model: cliModel.trim() },
      })) as { status?: string; reason?: string; model?: string; latency_ms?: number };
      if (res.status === "ok") {
        const msg = `推理测试通过！模型：${res.model || "默认"}，耗时 ${res.latency_ms ?? 0} ms`;
        setTestResult(msg);
        notify(msg, "success");
      } else {
        const msg = `测试未通过：${res.reason || "请检查 Codex CLI 登录状态"}`;
        setTestResult(msg);
        notify(msg, "warning");
      }
    } finally {
      setBusy("");
    }
  };

  const clearKey = async () => {
    setBusy("clear");
    try {
      const res = await api.manageLlmSettings({ action: "clear_key" });
      if (res.status === "ok") {
        setApiKey("");
        setApiKeyPresent(false);
        notify("已清除本机保存的 API Key", "success");
        await refreshBootstrap();
      }
    } finally {
      setBusy("");
    }
  };

  const filteredModels = modelsList
    .filter((m) => !modelFilter.trim() || m.toLowerCase().includes(modelFilter.trim().toLowerCase()))
    .slice(0, 60);

  return (
    <SettingPage
      title="本机模型设置"
      description="用于本机上下文抽取、设计汇总与个人蒸馏。个人 API Key 仅保存在本机 member.env，绝不上传中央服。"
      actions={
        <Button variant="primary" size="sm" loading={busy === "save"} onClick={() => void save()}>
          <Save className="w-3.5 h-3.5" /> 保存模型配置
        </Button>
      }
    >
      <SettingSection
        title="调用方式"
        badge={
          apiKeyPresent && !isCli ? (
            <Badge tone="success">已保存本机 API Key</Badge>
          ) : isCli && cliStatus?.status === "ok" ? (
            <Badge tone="success">Codex CLI 就绪</Badge>
          ) : undefined
        }
      >
        <SettingRow
          label="推理通道协议"
          description="推荐使用本机已登录的 Codex CLI，或配置任意 OpenAI 兼容 API"
          control={
            <Select value={protocol} onChange={(e) => setProtocol(e.target.value)} className="w-60">
              <option value="codex_cli">Codex CLI（免填 API Key）</option>
              <option value="chat_completions">OpenAI Chat Completions API</option>
              <option value="responses">OpenAI Responses API</option>
            </Select>
          }
        />

        {isCli ? (
          <>
            <SettingRow
              label="Codex CLI 检测状态"
              description={
                <span className="font-mono">
                  {cliStatus?.status === "ok"
                    ? `${cliStatus.executable || "codex"} · 默认模型 ${cliStatus.default_model || "auto"}`
                    : `未就绪 (${cliStatus?.reason || "unknown"})`}
                </span>
              }
              control={
                <div className="flex items-center gap-1.5">
                  <Button
                    size="xs"
                    variant="secondary"
                    loading={busy === "test_cli"}
                    onClick={() => void testCli()}
                  >
                    <Terminal className="w-3 h-3" /> 实测 CLI 推理
                  </Button>
                  <Button size="xs" variant="ghost" loading={busy === "models"} onClick={() => void fetchModels()}>
                    <RefreshCw className="w-3 h-3" /> 拉取模型
                  </Button>
                </div>
              }
            />
            <SettingRow
              label="指定 CLI 模型（可留空使用默认）"
              control={
                <Input
                  value={cliModel}
                  onChange={(e) => setCliModel(e.target.value)}
                  placeholder={cliStatus?.default_model || "留空使用 Codex 默认模型"}
                  className="w-72 font-mono"
                />
              }
            />
            {testResult && (
              <div className="px-4 py-2.5 bg-[var(--surface-subtle)] text-xs text-[var(--text-secondary)]">
                {testResult}
              </div>
            )}
          </>
        ) : (
          <>
            <SettingRow
              label="API Endpoint 地址"
              description="例如 https://api.openai.com/v1 或公司内部兼容网关"
              control={
                <Input
                  value={endpoint}
                  onChange={(e) => setEndpoint(e.target.value)}
                  placeholder="https://api.openai.com/v1"
                  className="w-80 font-mono"
                />
              }
            />
            <SettingRow
              label="个人 API Key"
              description={apiKeyPresent ? "已保存密钥（脱敏保护，留空则保持不变）" : "仅写入本机 member.env"}
              control={
                <div className="flex items-center gap-1.5">
                  <Input
                    type="password"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    placeholder={apiKeyPresent ? "••••••••（如需更换请输入新 Key）" : "sk-..."}
                    className="w-64 font-mono"
                  />
                  {apiKeyPresent && (
                    <Button size="xs" variant="danger" loading={busy === "clear"} onClick={() => void clearKey()}>
                      <Trash2 className="w-3 h-3" /> 清除
                    </Button>
                  )}
                </div>
              }
            />
            <SettingRow
              label="模型名称"
              control={
                <div className="flex items-center gap-1.5">
                  <Input
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    placeholder="如 gpt-4.1-mini"
                    className="w-64 font-mono"
                  />
                  <Button size="xs" variant="secondary" loading={busy === "models"} onClick={() => void fetchModels()}>
                    <RefreshCw className="w-3 h-3" /> 拉取列表
                  </Button>
                </div>
              }
            />
          </>
        )}

        {modelsList.length > 0 && (
          <div className="p-4 space-y-2.5 bg-[var(--bg)]/40">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium">可用模型目录 ({modelsList.length}) — 点击一键填入</span>
              <Input
                value={modelFilter}
                onChange={(e) => setModelFilter(e.target.value)}
                placeholder="过滤模型名…"
                className="w-48 h-7"
              />
            </div>
            <div className="flex flex-wrap gap-1.5 max-h-40 overflow-y-auto">
              {filteredModels.map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => (isCli ? setCliModel(m) : setModel(m))}
                  className="px-2 py-1 rounded border border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)] font-mono text-[11px] cursor-pointer"
                >
                  {m}
                </button>
              ))}
            </div>
          </div>
        )}
      </SettingSection>

      {/* Local 7-day LLM telemetry */}
      {usage && (
        <Card className="p-5 space-y-4">
          <div className="flex items-center justify-between">
            <span className="text-[15px] font-semibold flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-[var(--accent)]" /> 本机近 7 天模型用量统计
            </span>
            <span className="text-xs text-[var(--text-muted)] font-mono">
              自 {usage.since || "最近"}
            </span>
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3.5">
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">总调用次数</div>
              <div className="font-mono text-lg font-semibold mt-1">{formatNumber(usage.calls)}</div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">成功 / 失败</div>
              <div className="font-mono text-lg font-semibold mt-1">
                <span className="text-[var(--success)]">{formatNumber(usage.ok_calls)}</span> /{" "}
                <span className="text-[var(--danger)]">{formatNumber(usage.error_calls)}</span>
              </div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">总 Token 消耗</div>
              <div className="font-mono text-lg font-semibold mt-1">{formatNumber(usage.total_tokens)}</div>
            </div>
            <div className="rounded-lg bg-[var(--bg)] border border-[var(--border)] p-3.5">
              <div className="text-xs text-[var(--text-muted)]">缓存命中率</div>
              <div className="font-mono text-lg font-semibold mt-1">
                {Math.round((usage.cache_hit_ratio || 0) * 100)}%
              </div>
            </div>
          </div>
        </Card>
      )}
    </SettingPage>
  );
}

export const modelsSettingsModule: WorkbenchModule = {
  id: "settings.models",
  section: "settings",
  title: "模型设置",
  description: "配置个人 API Key 或 Codex CLI、测试连通性与查看 token 用量",
  icon: KeyRound,
  order: 62,
  layout: "settings",
  component: ModelsSettingsView,
};
