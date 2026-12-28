import React, { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, KeyRound, Play, RefreshCw, Save, Sparkles, Terminal, Trash2 } from "lucide-react";
import { Badge, Button, Card, Input, Select } from "@/components/ui/primitives";
import { SettingPage, SettingRow, SettingSection } from "@/components/workbench/SettingSection";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { CodemakerHubStatus, CodexCliStatus, LlmSettingsData, LlmUsageSummary } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";
import { formatNumber } from "@/lib/utils";

const HUB_DEFAULT_ENDPOINT = "http://127.0.0.1:15721/v1";
const HUB_DEFAULT_MODEL = "deepseek-flash";

interface TestResultState {
  ok: boolean;
  message: string;
}

function formatProbeError(res: { reason?: string; hint?: string; http_status?: number }): string {
  if (res.hint) return res.hint;
  const code = res.reason || "";
  if (code === "codemaker_hub_unreachable") {
    return "未连接到 CodeMaker Hub 本地代理，请先启动 CodeMaker Hub 并开启本地代理（默认端口 15721）";
  }
  if (code === "api_key_required") return "请先输入或保存本机 API Key";
  if (code === "model_required") return "请先填写模型名称或从模型列表选择";
  if (code === "http_auth_failed") return `鉴权失败 (HTTP ${res.http_status || 401})，请检查 API Key`;
  if (code === "http_model_or_path_not_found") return "接口路径或模型名不存在 (HTTP 404)";
  if (code === "http_rate_limited") return "请求被限流 (HTTP 429)，请稍后重试";
  if (code === "http_timeout") return "模型推理超时，请稍后重试或切换更快的模型";
  return code || "请检查模型配置与网络连通性";
}

function ModelsSettingsView() {
  const { bootstrap, refreshBootstrap, notify } = useWorkbench();
  const [protocol, setProtocol] = useState(bootstrap?.llm_settings.api_protocol || "codemaker_hub");
  const [endpoint, setEndpoint] = useState(
    bootstrap?.llm_settings.endpoint ||
      ((bootstrap?.llm_settings.api_protocol || "codemaker_hub") === "codemaker_hub" ? HUB_DEFAULT_ENDPOINT : ""),
  );
  const [model, setModel] = useState(
    bootstrap?.llm_settings.model ||
      ((bootstrap?.llm_settings.api_protocol || "codemaker_hub") === "codemaker_hub" ? HUB_DEFAULT_MODEL : ""),
  );
  const [cliModel, setCliModel] = useState(bootstrap?.llm_settings.cli_model || "");
  const [apiKey, setApiKey] = useState("");
  const [apiKeyPresent, setApiKeyPresent] = useState(Boolean(bootstrap?.llm_settings.api_key_present));
  const [savedSettings, setSavedSettings] = useState<LlmSettingsData | null>(bootstrap?.llm_settings || null);
  const [cliStatus, setCliStatus] = useState<CodexCliStatus | null>(bootstrap?.codex_cli || null);
  const [hubStatus, setHubStatus] = useState<CodemakerHubStatus | null>(bootstrap?.codemaker_hub || null);
  const [usage, setUsage] = useState<LlmUsageSummary | null>(bootstrap?.local_llm_usage || null);
  const [modelsList, setModelsList] = useState<string[]>([]);
  const [recommendedModels, setRecommendedModels] = useState<Set<string>>(new Set());
  const [agentOnlyModels, setAgentOnlyModels] = useState<Set<string>>(new Set());
  const [modelFilter, setModelFilter] = useState("");
  const [busy, setBusy] = useState("");
  const [testResult, setTestResult] = useState<TestResultState | null>(null);

  const loadSettings = async () => {
    try {
      const res = (await api.getLlmSettings()) as {
        status?: string;
        settings?: LlmSettingsData;
        codex_cli?: CodexCliStatus;
        codemaker_hub?: CodemakerHubStatus;
        local_llm_usage?: LlmUsageSummary;
      };
      if (res.settings) {
        const loadedProtocol = res.settings.api_protocol || "codemaker_hub";
        setSavedSettings(res.settings);
        setProtocol(loadedProtocol);
        setEndpoint(
          res.settings.endpoint || (loadedProtocol === "codemaker_hub" ? HUB_DEFAULT_ENDPOINT : ""),
        );
        setModel(
          res.settings.model || (loadedProtocol === "codemaker_hub" ? HUB_DEFAULT_MODEL : ""),
        );
        setCliModel(res.settings.cli_model || "");
        setApiKeyPresent(Boolean(res.settings.api_key_present));
      }
      if (res.codex_cli) setCliStatus(res.codex_cli);
      if (res.codemaker_hub) setHubStatus(res.codemaker_hub);
      if (res.local_llm_usage) setUsage(res.local_llm_usage);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    void loadSettings();
  }, []);

  const isHub = protocol === "codemaker_hub";
  const isCli = protocol === "codex_cli";

  const checkHub = async (targetEndpoint?: string) => {
    setBusy("check_hub");
    try {
      const ep = (targetEndpoint ?? endpoint).trim() || HUB_DEFAULT_ENDPOINT;
      const res = (await api.manageLlmSettings({
        action: "check_hub",
        settings: { endpoint: ep },
      })) as { status?: string; codemaker_hub?: CodemakerHubStatus };
      if (res.codemaker_hub) {
        setHubStatus(res.codemaker_hub);
      }
    } finally {
      setBusy("");
    }
  };

  const handleProtocolChange = (next: string) => {
    setProtocol(next);
    setModelsList([]);
    setRecommendedModels(new Set());
    setAgentOnlyModels(new Set());
    setModelFilter("");
    setTestResult(null);

    if (next === "codemaker_hub") {
      const nextEndpoint =
        savedSettings?.api_protocol === "codemaker_hub" && savedSettings.endpoint
          ? savedSettings.endpoint
          : HUB_DEFAULT_ENDPOINT;
      const nextModel =
        savedSettings?.api_protocol === "codemaker_hub" && savedSettings.model
          ? savedSettings.model
          : hubStatus?.default_model || HUB_DEFAULT_MODEL;
      setEndpoint(nextEndpoint);
      setModel(nextModel);
      void checkHub(nextEndpoint);
    } else if (next === "chat_completions" || next === "responses") {
      if (savedSettings && savedSettings.api_protocol === next) {
        setEndpoint(savedSettings.endpoint || "");
        setModel(savedSettings.model || "");
      } else if (endpoint.trim() === HUB_DEFAULT_ENDPOINT && next === "chat_completions") {
        setEndpoint("");
        if (model.trim() === HUB_DEFAULT_MODEL) setModel("");
      }
    }
  };

  const save = async () => {
    setBusy("save");
    try {
      const settings: Record<string, unknown> = { api_protocol: protocol };
      if (isCli) {
        settings.cli_model = cliModel.trim();
      } else if (isHub) {
        settings.endpoint = endpoint.trim() || HUB_DEFAULT_ENDPOINT;
        settings.model = model.trim() || HUB_DEFAULT_MODEL;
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
      if (isHub) {
        settings.endpoint = endpoint.trim() || HUB_DEFAULT_ENDPOINT;
      } else if (!isCli) {
        if (endpoint.trim()) settings.endpoint = endpoint.trim();
        if (apiKey.trim()) settings.api_key = apiKey.trim();
      }
      const res = (await api.manageLlmSettings({ action: "models", settings })) as {
        status?: string;
        models?: string[];
        recommended_models?: string[];
        agent_only_models?: string[];
        reason?: string;
      };
      if (res.status === "ok" && Array.isArray(res.models)) {
        setModelsList(res.models);
        setRecommendedModels(new Set(res.recommended_models || []));
        setAgentOnlyModels(new Set(res.agent_only_models || []));
        notify(`已拉取 ${res.models.length} 个可用模型`, "success");
      } else {
        const err =
          isHub && res.reason === "model_list_network_error"
            ? "未连接到 CodeMaker Hub 本地代理，请先开启本地代理"
            : res.reason || "请检查接口地址与 API Key";
        notify(`拉取模型列表失败：${err}`, "warning");
      }
    } finally {
      setBusy("");
    }
  };

  const testCli = async () => {
    setBusy("test_cli");
    setTestResult(null);
    try {
      const res = (await api.manageLlmSettings({
        action: "test_cli",
        settings: { cli_model: cliModel.trim() },
      })) as { status?: string; reason?: string; model?: string; latency_ms?: number };
      if (res.status === "ok") {
        const msg = `推理测试通过！模型：${res.model || "默认"}，耗时 ${res.latency_ms ?? 0} ms`;
        setTestResult({ ok: true, message: msg });
        notify(msg, "success");
      } else {
        const msg = `测试未通过：${res.reason || "请检查 Codex CLI 登录状态"}`;
        setTestResult({ ok: false, message: msg });
        notify(msg, "warning");
      }
    } finally {
      setBusy("");
    }
  };

  const testHttp = async () => {
    setBusy("test_api");
    setTestResult(null);
    try {
      const settings: Record<string, unknown> = {
        api_protocol: protocol,
        endpoint: endpoint.trim() || (isHub ? HUB_DEFAULT_ENDPOINT : ""),
        model: model.trim() || (isHub ? HUB_DEFAULT_MODEL : ""),
      };
      if (!isHub && apiKey.trim()) {
        settings.api_key = apiKey.trim();
      }
      const res = (await api.manageLlmSettings({
        action: "test_api",
        settings,
      })) as {
        status?: string;
        reason?: string;
        hint?: string;
        http_status?: number;
        model?: string;
        latency_ms?: number;
      };
      if (res.status === "ok") {
        const msg = `结构化推理测试通过！模型：${res.model || model}，耗时 ${res.latency_ms ?? 0} ms`;
        setTestResult({ ok: true, message: msg });
        notify(msg, "success");
      } else {
        const msg = `测试未通过：${formatProbeError(res)}`;
        setTestResult({ ok: false, message: msg });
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
    .slice(0, 80);

  const sectionBadge = isHub ? (
    hubStatus?.status === "ok" ? (
      <Badge tone="success">
        CodeMaker Hub 就绪 · {hubStatus.model_count ?? 0} 个模型
      </Badge>
    ) : (
      <Badge tone="warning">CodeMaker Hub 代理未连接</Badge>
    )
  ) : isCli ? (
    cliStatus?.status === "ok" ? (
      <Badge tone="success">Codex CLI 就绪</Badge>
    ) : undefined
  ) : apiKeyPresent ? (
    <Badge tone="success">已保存本机 API Key</Badge>
  ) : undefined;

  return (
    <SettingPage
      title="本机模型设置"
      description="用于本机上下文抽取、设计演进治理与实战流程提炼（不影响 Agent CLI 协作拉起）。个人 API Key 仅保存在本机 member.env，绝不上传中央服。"
      actions={
        <Button variant="primary" size="sm" loading={busy === "save"} onClick={() => void save()}>
          <Save className="w-3.5 h-3.5" /> 保存模型配置
        </Button>
      }
    >
      <SettingSection title="调用方式" badge={sectionBadge}>
        <SettingRow
          label="推理通道协议"
          description="默认推荐公司 CodeMaker Hub 本地代理（复用公司模型额度、免填 API Key）；也可切换 Codex CLI 或自定义 OpenAI 兼容 API"
          control={
            <Select
              value={protocol}
              onChange={(e) => handleProtocolChange(e.target.value)}
              className="w-72"
            >
              <option value="codemaker_hub">公司 CodeMaker Hub 代理（免 API Key · 推荐）</option>
              <option value="codex_cli">Codex CLI（免填 API Key）</option>
              <option value="chat_completions">OpenAI Chat Completions API</option>
              <option value="responses">OpenAI Responses API</option>
            </Select>
          }
        />

        {isHub ? (
          <>
            <SettingRow
              label="CodeMaker Hub 代理状态"
              description={
                <span className="font-mono">
                  {hubStatus?.status === "ok"
                    ? `已连接 ${hubStatus.endpoint || HUB_DEFAULT_ENDPOINT} · 可用 ${hubStatus.model_count ?? 0} 个公司模型 · 免填 API Key`
                    : `未检测到本地代理 (${hubStatus?.endpoint || HUB_DEFAULT_ENDPOINT}) · 请先启动 CodeMaker Hub 并开启本地代理`}
                </span>
              }
              control={
                <div className="flex items-center gap-1.5">
                  <Button
                    size="xs"
                    variant="secondary"
                    loading={busy === "test_api"}
                    onClick={() => void testHttp()}
                  >
                    <Play className="w-3 h-3" /> 实测推理
                  </Button>
                  <Button
                    size="xs"
                    variant="ghost"
                    loading={busy === "check_hub"}
                    onClick={() => void checkHub()}
                  >
                    <RefreshCw className="w-3 h-3" /> 刷新检测
                  </Button>
                </div>
              }
            />
            <SettingRow
              label="本地代理地址"
              description="CodeMaker Hub 内置本地代理默认地址，无需填写个人 API Key"
              control={
                <Input
                  value={endpoint}
                  onChange={(e) => setEndpoint(e.target.value)}
                  placeholder={HUB_DEFAULT_ENDPOINT}
                  className="w-80 font-mono"
                />
              }
            />
            <SettingRow
              label="模型名称"
              description="推荐 deepseek-flash / qwen3.8-flash / qwen4-aegis-max；标有「仅限 Agent」的模型无法被后台直调"
              control={
                <div className="flex items-center gap-1.5">
                  <Input
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    placeholder={HUB_DEFAULT_MODEL}
                    className="w-64 font-mono"
                  />
                  <Button
                    size="xs"
                    variant="secondary"
                    loading={busy === "models"}
                    onClick={() => void fetchModels()}
                  >
                    <RefreshCw className="w-3 h-3" /> 拉取列表
                  </Button>
                </div>
              }
            />
          </>
        ) : isCli ? (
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
          </>
        ) : (
          <>
            <SettingRow
              label="API Endpoint 地址"
              description="例如 https://api.openai.com/v1 或其他 OpenAI 兼容网关"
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
                    className="w-56 font-mono"
                  />
                  <Button size="xs" variant="secondary" loading={busy === "models"} onClick={() => void fetchModels()}>
                    <RefreshCw className="w-3 h-3" /> 拉取列表
                  </Button>
                  <Button size="xs" variant="ghost" loading={busy === "test_api"} onClick={() => void testHttp()}>
                    <Play className="w-3 h-3" /> 实测推理
                  </Button>
                </div>
              }
            />
          </>
        )}

        {testResult && (
          <div
            className={`px-4 py-2.5 text-xs flex items-center gap-2 ${
              testResult.ok
                ? "bg-[var(--success-soft)]/50 text-[var(--success)]"
                : "bg-[var(--warning-soft)]/60 text-[var(--warning)]"
            }`}
          >
            {testResult.ok ? (
              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
            ) : (
              <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            )}
            <span>{testResult.message}</span>
          </div>
        )}

        {modelsList.length > 0 && (
          <div className="p-4 space-y-2.5 bg-[var(--bg)]/40">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium">
                可用模型目录 ({modelsList.length}) — 点击一键填入
              </span>
              <Input
                value={modelFilter}
                onChange={(e) => setModelFilter(e.target.value)}
                placeholder="过滤模型名…"
                className="w-48 h-7"
              />
            </div>
            <div className="flex flex-wrap gap-1.5 max-h-48 overflow-y-auto">
              {filteredModels.map((m) => {
                const isSelected = (isCli ? cliModel : model) === m;
                const isRec = recommendedModels.has(m);
                const isAgentOnly = agentOnlyModels.has(m);
                return (
                  <button
                    key={m}
                    type="button"
                    onClick={() => {
                      if (isCli) {
                        setCliModel(m);
                      } else {
                        setModel(m);
                      }
                      if (isAgentOnly) {
                        notify(
                          "提示：该模型受限于上游网关通常仅允许在 Agent 中调用，建议改选带「推荐」标签的模型",
                          "warning",
                        );
                      }
                    }}
                    className={`px-2 py-1 rounded border font-mono text-[11px] cursor-pointer inline-flex items-center gap-1.5 transition-colors ${
                      isSelected
                        ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text)]"
                        : isAgentOnly
                          ? "border-[var(--border)] bg-[var(--surface)]/60 text-[var(--text-muted)] hover:border-[var(--warning)]"
                          : "border-[var(--border)] bg-[var(--surface)] hover:border-[var(--accent)]"
                    }`}
                  >
                    <span>{m}</span>
                    {isRec && (
                      <span className="px-1 py-0.2 rounded text-[10px] font-sans bg-[var(--success-soft)] text-[var(--success)]">
                        推荐
                      </span>
                    )}
                    {isAgentOnly && (
                      <span className="px-1 py-0.2 rounded text-[10px] font-sans bg-[var(--warning-soft)] text-[var(--warning)]">
                        仅限 Agent
                      </span>
                    )}
                  </button>
                );
              })}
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
  description: "配置公司 CodeMaker Hub 代理、Codex CLI 或自定义 API，测试推理与查看用量",
  icon: KeyRound,
  order: 62,
  layout: "settings",
  component: ModelsSettingsView,
};
