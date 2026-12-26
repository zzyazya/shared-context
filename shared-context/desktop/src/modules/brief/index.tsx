import React, { useState } from "react";
import { Copy, ScrollText, Sparkles } from "lucide-react";
import { Badge, Button, Card, Input, Spinner } from "@/components/ui/primitives";
import { MarkdownReader } from "@/components/workbench/MarkdownReader";
import { SettingPage } from "@/components/workbench/SettingSection";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import { useWorkbench } from "@/core/workbench-context";
import { copyText } from "@/lib/utils";

const QUICK_TOPICS = [
  { label: "全项目概览", value: "" },
  { label: "Unity Editor / 工程工具", value: "Unity Editor" },
  { label: "UI 与交互", value: "UI" },
  { label: "场景与实体", value: "场景" },
  { label: "动画与音频", value: "动画 音频" },
  { label: "性能与排障", value: "性能" },
];

function BriefView() {
  const { activeProjectId, workspaceData, notify } = useWorkbench();
  const [topic, setTopic] = useState("");
  const [loading, setLoading] = useState(false);
  const [markdown, setMarkdown] = useState("");
  const [counts, setCounts] = useState<Record<string, number> | null>(null);

  const generate = async (overrideTopic?: string) => {
    const query = overrideTopic !== undefined ? overrideTopic : topic;
    if (overrideTopic !== undefined) setTopic(overrideTopic);
    setLoading(true);
    try {
      const res = await api.teamBrief(activeProjectId, query.trim());
      if (res.status === "ok" && res.brief_markdown) {
        setMarkdown(res.brief_markdown);
        setCounts(res.counts || null);
      } else {
        notify(res.error || "生成简报失败", "danger");
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <SettingPage
      title="模块接手简报"
      description={`基于当前项目（${workspaceData?.name || "未选择"}）已授权的核心规则、设计演进、阻塞项与同事方法，一键生成可直接贴给新人或 Agent 的结构化简报。`}
    >
      <Card className="p-5 space-y-4">
        <div className="flex flex-wrap items-center gap-2.5">
          <Input
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void generate();
            }}
            placeholder="输入模块或主题关键词（如：战斗、技能、配表、UI，留空生成全项目概览简报）"
            className="flex-1 min-w-[260px]"
          />
          <Button variant="primary" size="md" loading={loading} onClick={() => void generate()}>
            <Sparkles className="w-4 h-4" /> 生成简报
          </Button>
          {markdown && (
            <Button
              variant="secondary"
              size="md"
              onClick={async () => {
                if (await copyText(markdown)) notify("Markdown 简报已复制", "success");
              }}
            >
              <Copy className="w-4 h-4" /> 复制 Markdown
            </Button>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-[var(--text-muted)]">快捷主题：</span>
          {QUICK_TOPICS.map((preset) => (
            <button
              key={preset.label}
              type="button"
              disabled={loading}
              onClick={() => void generate(preset.value)}
              className="px-2.5 py-1 rounded-lg border border-[var(--border)] bg-[var(--bg)] hover:border-[var(--accent)] hover:text-[var(--accent)] text-xs text-[var(--text-secondary)] cursor-pointer transition-colors"
            >
              {preset.label}
            </button>
          ))}
        </div>
      </Card>

      {counts && (
        <div className="flex flex-wrap gap-2">
          <Badge tone="accent">规则 {counts.rules || 0}</Badge>
          <Badge tone="neutral">设计 {counts.designs || 0}</Badge>
          <Badge tone="danger">阻塞 {counts.blockers || 0}</Badge>
          <Badge tone="warning">待验证 {counts.verifications || 0}</Badge>
          <Badge tone="success">共享经验 {counts.methods || 0}</Badge>
        </div>
      )}

      {loading ? (
        <Card className="p-6">
          <Spinner label="正在整合项目规则、设计演进与阻塞工作项…" />
        </Card>
      ) : markdown ? (
        <Card className="p-6">
          <MarkdownReader content={markdown} onCopied={() => notify("代码已复制", "success")} />
        </Card>
      ) : null}
    </SettingPage>
  );
}

export const briefModule: WorkbenchModule = {
  id: "brief",
  section: "knowledge",
  title: "模块简报",
  description: "按模块主题一键生成《模块接手简报》Markdown",
  icon: ScrollText,
  order: 44,
  layout: "full",
  component: BriefView,
};
