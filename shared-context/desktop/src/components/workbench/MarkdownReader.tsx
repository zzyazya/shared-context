import React, { useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Code2, Copy, FileText, Hash, ListTree } from "lucide-react";
import { Button } from "@/components/ui/primitives";
import { copyText } from "@/lib/utils";

interface MarkdownReaderProps {
  content: string;
  className?: string;
  showToc?: boolean;
  showModeToggle?: boolean;
  compact?: boolean;
  onCopied?: () => void;
}

interface HeadingItem {
  id: string;
  level: number;
  text: string;
}

type Block =
  | { type: "heading"; id: string; level: number; text: string }
  | { type: "code"; lang: string; code: string }
  | { type: "table"; headers: string[]; rows: string[][] }
  | { type: "quote"; lines: string[] }
  | { type: "ul"; items: string[] }
  | { type: "ol"; items: string[] }
  | { type: "hr" }
  | { type: "paragraph"; lines: string[] };

function parseBlocks(raw: string): { blocks: Block[]; headings: HeadingItem[] } {
  const lines = raw.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  const headings: HeadingItem[] = [];
  let i = 0;
  let headingCounter = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Code fence
    const fenceMatch = trimmed.match(/^```([\w.+-]*)/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || "";
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ type: "code", lang, code: codeLines.join("\n") });
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push({ type: "hr" });
      i++;
      continue;
    }

    // Heading
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+?)\s*#*$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const text = headingMatch[2].trim();
      const id = `md-h-${headingCounter++}`;
      headings.push({ id, level, text });
      blocks.push({ type: "heading", id, level, text });
      i++;
      continue;
    }

    // Markdown table (header | sep | rows)
    if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
    ) {
      const splitRow = (row: string) =>
        row
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      const headers = splitRow(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
        rows.push(splitRow(lines[i]));
        i++;
      }
      blocks.push({ type: "table", headers, rows });
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const qLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ type: "quote", lines: qLines });
      continue;
    }

    // Unordered list
    if (/^[-*•]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*•]\s+/, ""));
        i++;
      }
      blocks.push({ type: "ul", items });
      continue;
    }

    // Ordered list
    if (/^\d+[.)]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+[.)]\s+/, ""));
        i++;
      }
      blocks.push({ type: "ol", items });
      continue;
    }

    // Paragraph (accumulate consecutive non-special lines)
    const pLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i].trim();
      if (
        !cur ||
        cur.startsWith("```") ||
        /^#{1,4}\s+/.test(cur) ||
        /^(-{3,}|\*{3,}|_{3,})$/.test(cur) ||
        cur.startsWith(">") ||
        /^[-*•]\s+/.test(cur) ||
        /^\d+[.)]\s+/.test(cur)
      ) {
        break;
      }
      pLines.push(lines[i]);
      i++;
    }
    blocks.push({ type: "paragraph", lines: pLines });
  }

  return { blocks, headings };
}

function renderInline(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)]+\)|https?:\/\/[^\s)<>]+)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={key++}
          className="px-1.5 py-0.5 mx-0.5 rounded bg-[var(--surface-subtle)] border border-[var(--border)]/80 font-mono text-[12px] text-[var(--accent)] break-all"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={key++} className="font-semibold text-[var(--text)]">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith("[")) {
      const m = token.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      if (m) {
        nodes.push(
          <a
            key={key++}
            href={m[2]}
            target="_blank"
            rel="noreferrer"
            className="text-[var(--accent)] hover:underline underline-offset-2"
          >
            {m[1]}
          </a>,
        );
      } else {
        nodes.push(token);
      }
    } else {
      nodes.push(
        <a
          key={key++}
          href={token}
          target="_blank"
          rel="noreferrer"
          className="text-[var(--accent)] hover:underline underline-offset-2 break-all"
        >
          {token}
        </a>,
      );
    }
    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

function CodeBlockCard({ lang, code, onCopied }: { lang: string; code: string; onCopied?: () => void }) {
  const lineCount = code.split("\n").length;
  const isLong = lineCount > 22;
  const [collapsed, setCollapsed] = useState(isLong);
  const [copied, setCopied] = useState(false);

  const preview = collapsed ? code.split("\n").slice(0, 14).join("\n") : code;

  return (
    <div className="my-3.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] overflow-hidden">
      <div className="flex items-center justify-between px-3.5 py-2 border-b border-[var(--border)] bg-[var(--surface-subtle)]/60">
        <div className="flex items-center gap-2 text-xs text-[var(--text-muted)] font-mono">
          <Code2 className="w-3.5 h-3.5 text-[var(--accent)]" />
          <span>{lang || "code"}</span>
          <span className="opacity-70">· {lineCount} 行</span>
        </div>
        <div className="flex items-center gap-1.5">
          {isLong && (
            <button
              type="button"
              onClick={() => setCollapsed((v) => !v)}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer"
            >
              {collapsed ? <ChevronRight className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
              {collapsed ? `展开全部 (${lineCount} 行)` : "收起"}
            </button>
          )}
          <button
            type="button"
            onClick={async () => {
              if (await copyText(code)) {
                setCopied(true);
                onCopied?.();
                window.setTimeout(() => setCopied(false), 1600);
              }
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs text-[var(--text-muted)] hover:text-[var(--text)] hover:bg-[var(--surface-hover)] cursor-pointer"
          >
            <Copy className="w-3 h-3" />
            {copied ? "已复制" : "复制"}
          </button>
        </div>
      </div>
      <pre className="p-4 font-mono text-[12.5px] leading-6 text-[var(--text-secondary)] overflow-x-auto selectable">
        {preview}
        {collapsed ? `\n… （已折叠剩余 ${lineCount - 14} 行，点击上方「展开全部」查看）` : ""}
      </pre>
    </div>
  );
}

export function MarkdownReader({
  content,
  className = "",
  showToc = true,
  showModeToggle = true,
  compact = false,
  onCopied,
}: MarkdownReaderProps) {
  const [rawMode, setRawMode] = useState(false);
  const [tocExpanded, setTocExpanded] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  const { blocks, headings } = useMemo(() => parseBlocks(content || ""), [content]);
  const topHeadings = useMemo(() => headings.filter((h) => h.level <= 3).slice(0, 16), [headings]);
  const visibleHeadings = tocExpanded ? topHeadings : topHeadings.slice(0, 5);
  const hiddenHeadingCount = Math.max(0, topHeadings.length - visibleHeadings.length);

  const jumpTo = (id: string) => {
    const el = rootRef.current?.querySelector(`[data-md-heading="${id}"]`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  if (!content.trim()) {
    return <div className="text-sm text-[var(--text-muted)]">（暂无正文内容）</div>;
  }

  return (
    <div ref={rootRef} className={`min-w-0 ${className}`}>
      {/* Compact Navigation Bar: Collapsible Jump TOC + Reading/Raw toggle */}
      {((showToc && topHeadings.length >= 2) || showModeToggle) && (
        <div className="flex flex-wrap items-center justify-between gap-2 pb-3 mb-4 border-b border-[var(--border)]">
          {showToc && topHeadings.length >= 2 && !rawMode ? (
            <div className="flex flex-wrap items-center gap-1.5 min-w-0 flex-1">
              <span className="inline-flex items-center gap-1 text-xs text-[var(--text-muted)] mr-1 shrink-0">
                <ListTree className="w-3.5 h-3.5" /> 目录
              </span>
              {visibleHeadings.map((h) => (
                <button
                  key={h.id}
                  type="button"
                  onClick={() => jumpTo(h.id)}
                  className="px-2.5 py-1 rounded-md text-xs bg-[var(--surface-subtle)] hover:bg-[var(--accent-soft)] hover:text-[var(--accent)] text-[var(--text-secondary)] transition-colors cursor-pointer max-w-[180px] truncate"
                  title={h.text}
                >
                  {h.text}
                </button>
              ))}
              {hiddenHeadingCount > 0 && (
                <button
                  type="button"
                  onClick={() => setTocExpanded(true)}
                  className="px-2 py-1 rounded-md text-xs text-[var(--accent)] hover:bg-[var(--accent-soft)] cursor-pointer transition-colors"
                >
                  +{hiddenHeadingCount} 节
                </button>
              )}
              {tocExpanded && topHeadings.length > 5 && (
                <button
                  type="button"
                  onClick={() => setTocExpanded(false)}
                  className="px-2 py-1 rounded-md text-xs text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer"
                >
                  收起目录
                </button>
              )}
            </div>
          ) : (
            <span className="text-xs text-[var(--text-muted)]">
              {rawMode ? "原始 Markdown 源码视图" : "排版阅读视图"}
            </span>
          )}

          {showModeToggle && (
            <div className="inline-flex rounded-lg border border-[var(--border)] overflow-hidden shrink-0">
              <button
                type="button"
                onClick={() => setRawMode(false)}
                className={`inline-flex items-center gap-1 px-2.5 py-1 text-xs cursor-pointer ${
                  !rawMode
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <FileText className="w-3 h-3" /> 排版
              </button>
              <button
                type="button"
                onClick={() => setRawMode(true)}
                className={`inline-flex items-center gap-1 px-2.5 py-1 text-xs cursor-pointer ${
                  rawMode
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                    : "text-[var(--text-muted)] hover:text-[var(--text)]"
                }`}
              >
                <Code2 className="w-3 h-3" /> 源码
              </button>
            </div>
          )}
        </div>
      )}

      {rawMode ? (
        <pre className="font-mono text-[13px] leading-6 whitespace-pre-wrap text-[var(--text-secondary)] selectable">
          {content}
        </pre>
      ) : (
        <div className={`${compact ? "space-y-2.5" : "space-y-3.5"} selectable`}>
          {blocks.map((block, idx) => {
            switch (block.type) {
              case "heading": {
                if (block.level === 1) {
                  return (
                    <h2
                      key={idx}
                      data-md-heading={block.id}
                      className="text-[19px] font-semibold text-[var(--text)] pt-3 pb-2 border-b border-[var(--border)] scroll-mt-4"
                    >
                      {renderInline(block.text)}
                    </h2>
                  );
                }
                if (block.level === 2) {
                  return (
                    <h3
                      key={idx}
                      data-md-heading={block.id}
                      className="text-[16px] font-semibold text-[var(--text)] pt-3 pb-1.5 border-b border-[var(--border)]/60 flex items-center gap-1.5 scroll-mt-4"
                    >
                      <Hash className="w-3.5 h-3.5 text-[var(--accent)] opacity-80 shrink-0" />
                      <span>{renderInline(block.text)}</span>
                    </h3>
                  );
                }
                return (
                  <h4
                    key={idx}
                    data-md-heading={block.id}
                    className="text-[14.5px] font-semibold text-[var(--text)] pt-2 scroll-mt-4"
                  >
                    {renderInline(block.text)}
                  </h4>
                );
              }
              case "code":
                return <CodeBlockCard key={idx} lang={block.lang} code={block.code} onCopied={onCopied} />;
              case "hr":
                return <hr key={idx} className="border-[var(--border)] my-4" />;
              case "quote":
                return (
                  <blockquote
                    key={idx}
                    className="pl-4 pr-3 py-2.5 rounded-r-lg border-l-[3px] border-[var(--accent)] bg-[var(--accent-soft)]/40 text-[13.5px] text-[var(--text-secondary)] leading-relaxed space-y-1"
                  >
                    {block.lines.map((l, li) => (
                      <p key={li}>{renderInline(l)}</p>
                    ))}
                  </blockquote>
                );
              case "ul":
                return (
                  <ul key={idx} className="space-y-1.5 pl-5 list-disc marker:text-[var(--accent)] text-[14px] text-[var(--text-secondary)] leading-relaxed break-words [overflow-wrap:anywhere]">
                    {block.items.map((item, ii) => (
                      <li key={ii}>{renderInline(item)}</li>
                    ))}
                  </ul>
                );
              case "ol":
                return (
                  <ol key={idx} className="space-y-1.5 pl-5 list-decimal marker:text-[var(--accent)] marker:font-mono text-[14px] text-[var(--text-secondary)] leading-relaxed break-words [overflow-wrap:anywhere]">
                    {block.items.map((item, ii) => (
                      <li key={ii}>{renderInline(item)}</li>
                    ))}
                  </ol>
                );
              case "table":
                return (
                  <div key={idx} className="overflow-x-auto rounded-xl border border-[var(--border)] my-3">
                    <table className="w-full table-fixed text-left border-collapse text-[13px]">
                      <thead>
                        <tr className="bg-[var(--surface-subtle)]/80 border-b border-[var(--border)]">
                          {block.headers.map((h, hi) => (
                            <th key={hi} className="px-3.5 py-2.5 font-semibold text-[var(--text)] align-top break-words">
                              {renderInline(h)}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border)]">
                        {block.rows.map((row, ri) => (
                          <tr key={ri} className="hover:bg-[var(--surface-hover)]/40">
                            {row.map((cell, ci) => (
                              <td key={ci} className="px-3.5 py-2.5 text-[var(--text-secondary)] align-top break-words leading-relaxed">
                                {renderInline(cell)}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                );
              case "paragraph":
                return (
                  <p key={idx} className="text-[14px] text-[var(--text-secondary)] leading-7 break-words [overflow-wrap:anywhere]">
                    {block.lines.map((l, li) => (
                      <React.Fragment key={li}>
                        {li > 0 && <br />}
                        {renderInline(l)}
                      </React.Fragment>
                    ))}
                  </p>
                );
            }
          })}
        </div>
      )}
    </div>
  );
}
