import React, { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Copy, FileCode2 } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import { copyText } from "@/lib/utils";

interface ParsedDiffFile {
  header: string;
  filePath: string;
  additions: number;
  deletions: number;
  lines: string[];
}

function splitUnifiedPatch(patchText: string): ParsedDiffFile[] {
  const lines = (patchText || "").split(/\r?\n/);
  const files: ParsedDiffFile[] = [];
  let current: ParsedDiffFile | null = null;

  const pushCurrent = () => {
    if (current) files.push(current);
  };

  for (const line of lines) {
    if (line.startsWith("diff --git ") || (!current && line.startsWith("--- "))) {
      pushCurrent();
      let filePath = line;
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      if (m) filePath = m[2];
      current = { header: line, filePath, additions: 0, deletions: 0, lines: [line] };
      continue;
    }
    if (!current) {
      current = { header: "patch", filePath: "变更补丁", additions: 0, deletions: 0, lines: [] };
    }
    if (line.startsWith("+++ b/")) {
      current.filePath = line.slice(6);
    } else if (line.startsWith("+") && !line.startsWith("+++")) {
      current.additions += 1;
    } else if (line.startsWith("-") && !line.startsWith("---")) {
      current.deletions += 1;
    }
    current.lines.push(line);
  }
  pushCurrent();
  return files;
}

export function DiffViewer({
  title,
  patchText,
  truncated,
}: {
  title?: string;
  patchText: string;
  truncated?: boolean;
}) {
  const files = useMemo(() => splitUnifiedPatch(patchText), [patchText]);
  const [collapsed, setCollapsed] = useState<Record<number, boolean>>({});
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    if (await copyText(patchText)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <div className="space-y-2.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <FileCode2 className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
          <span className="text-xs font-medium font-mono truncate">{title || "Unified Patch"}</span>
          <Badge tone="neutral">{files.length} 文件</Badge>
          {truncated && <Badge tone="warning">已截断预览</Badge>}
        </div>
        <Button size="xs" variant="ghost" onClick={handleCopy}>
          <Copy className="w-3 h-3" />
          {copied ? "已复制" : "复制 Patch"}
        </Button>
      </div>

      {files.map((file, idx) => {
        const isClosed = Boolean(collapsed[idx]);
        return (
          <div
            key={`${file.filePath}-${idx}`}
            className="rounded-md border border-[var(--border)] bg-[var(--surface)] overflow-hidden"
          >
            <button
              type="button"
              onClick={() => setCollapsed((p) => ({ ...p, [idx]: !p[idx] }))}
              className="w-full flex items-center justify-between gap-2 px-3 py-2 bg-[var(--surface-subtle)]/70 hover:bg-[var(--surface-hover)] text-left cursor-pointer"
            >
              <div className="flex items-center gap-1.5 min-w-0">
                {isClosed ? (
                  <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
                ) : (
                  <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
                )}
                <span className="text-xs font-mono text-[var(--text)] truncate selectable">
                  {file.filePath}
                </span>
              </div>
              <div className="flex items-center gap-1.5 shrink-0 font-mono text-[11px]">
                <span className="text-[var(--success)]">+{file.additions}</span>
                <span className="text-[var(--danger)]">-{file.deletions}</span>
              </div>
            </button>
            {!isClosed && (
              <div className="overflow-x-auto max-h-[460px] overflow-y-auto bg-[var(--bg)] font-mono text-[12.5px] leading-6 selectable">
                {file.lines.map((line, lIdx) => {
                  let cls = "text-[var(--text-secondary)]";
                  if (line.startsWith("+") && !line.startsWith("+++")) {
                    cls = "bg-[var(--diff-add-bg)] text-[var(--diff-add-text)]";
                  } else if (line.startsWith("-") && !line.startsWith("---")) {
                    cls = "bg-[var(--diff-del-bg)] text-[var(--diff-del-text)]";
                  } else if (line.startsWith("@@")) {
                    cls = "bg-[var(--diff-hunk-bg)] text-[var(--diff-hunk-text)] font-medium";
                  } else if (
                    line.startsWith("diff --git") ||
                    line.startsWith("index ") ||
                    line.startsWith("--- ") ||
                    line.startsWith("+++ ")
                  ) {
                    cls = "text-[var(--text-muted)]";
                  }
                  return (
                    <div key={lIdx} className={`flex px-2 whitespace-pre ${cls}`}>
                      <span className="w-8 shrink-0 text-right pr-2.5 text-[10px] opacity-40 select-none">
                        {lIdx + 1}
                      </span>
                      <span className="flex-1">{line || " "}</span>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
