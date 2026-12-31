import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Award,
  BookOpen,
  GitBranch,
  Info,
  Lightbulb,
  RefreshCw,
  Rocket,
  Sparkles,
  Users,
} from "lucide-react";
import { Badge, Button, Card, Spinner } from "@/components/ui/primitives";
import { api } from "@/core/api";
import type { WorkbenchModule } from "@/core/module-types";
import type { ValueCategorySlice, ValueDailyPoint, ValueSummaryResponse } from "@/core/types";
import { useWorkbench } from "@/core/workbench-context";

const CATEGORY_COLORS: Record<string, { hex: string; bg: string; icon: React.ComponentType<{ className?: string }> }> = {
  项目规则: { hex: "#38bdf8", bg: "bg-sky-500/15 text-sky-400", icon: BookOpen },
  同事工作流: { hex: "#10b981", bg: "bg-emerald-500/15 text-emerald-400", icon: Sparkles },
  设计演进: { hex: "#f59e0b", bg: "bg-amber-500/15 text-amber-400", icon: Lightbulb },
  冲突雷达: { hex: "#f43f5e", bg: "bg-rose-500/15 text-rose-400", icon: GitBranch },
  共享上下文: { hex: "#818cf8", bg: "bg-indigo-500/15 text-indigo-400", icon: Award },
};

function categoryStyle(cat: string) {
  return CATEGORY_COLORS[cat] || CATEGORY_COLORS["共享上下文"];
}

function buildFallbackDailySeries(days: number): ValueDailyPoint[] {
  const out: ValueDailyPoint[] = [];
  const now = new Date();
  for (let offset = days - 1; offset >= 0; offset -= 1) {
    const d = new Date(now.getTime() - offset * 86_400_000);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const yyyy = d.getFullYear();
    out.push({
      date: `${yyyy}-${mm}-${dd}`,
      label: `${mm}-${dd}`,
      context_recalls: 0,
      conflicts_checked: 0,
      conflicts_detected: 0,
      quick_launches: 0,
    });
  }
  return out;
}

/** Mini SVG area sparkline for KPI cards */
function MiniSparkline({
  values,
  color,
  gradId,
}: {
  values: number[];
  color: string;
  gradId: string;
}) {
  const w = 112;
  const h = 34;
  const pad = 3;
  const pts = values.length >= 2 ? values : [0, ...(values.length ? values : [0])];
  const maxVal = Math.max(1, ...pts);
  const stepX = (w - pad * 2) / Math.max(1, pts.length - 1);
  const coords = pts.map((v, idx) => {
    const x = pad + idx * stepX;
    const y = h - pad - ((v / maxVal) * (h - pad * 2));
    return [x, y] as const;
  });
  const linePath = coords.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${coords[coords.length - 1][0].toFixed(1)},${(h - pad).toFixed(1)} L${coords[0][0].toFixed(1)},${(h - pad).toFixed(1)} Z`;

  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-28 h-8.5 overflow-visible shrink-0">
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.32" />
          <stop offset="100%" stopColor={color} stopOpacity="0.0" />
        </linearGradient>
      </defs>
      <path d={areaPath} fill={`url(#${gradId})`} />
      <path d={linePath} fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
      {coords.length > 0 && (
        <circle
          cx={coords[coords.length - 1][0]}
          cy={coords[coords.length - 1][1]}
          r="2.6"
          fill={color}
        />
      )}
    </svg>
  );
}

/** Stacked rounded SVG bar chart with interactive hover tooltip */
function DailyActivityChart({ series }: { series: ValueDailyPoint[] }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const chartW = 640;
  const chartH = 210;
  const padL = 32;
  const padR = 12;
  const padT = 16;
  const padB = 26;
  const plotW = chartW - padL - padR;
  const plotH = chartH - padT - padB;

  const totals = series.map((p) => p.context_recalls + p.conflicts_checked + p.quick_launches);
  const maxY = Math.max(4, ...totals);
  const yTicks = [0, Math.round(maxY / 2), maxY];
  const n = Math.max(1, series.length);
  const slotW = plotW / n;
  const barW = Math.max(5, Math.min(28, slotW * 0.54));
  const labelStride = n > 14 ? 5 : n > 10 ? 2 : 1;

  const hovered = hoverIdx !== null ? series[hoverIdx] : null;

  return (
    <div className="relative">
      <svg viewBox={`0 0 ${chartW} ${chartH}`} className="w-full h-[218px] select-none">
        <defs>
          <linearGradient id="bar-recall" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#818cf8" />
            <stop offset="100%" stopColor="#6366f1" stopOpacity="0.85" />
          </linearGradient>
          <linearGradient id="bar-conflict" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#fbbf24" />
            <stop offset="100%" stopColor="#f59e0b" stopOpacity="0.85" />
          </linearGradient>
          <linearGradient id="bar-launch" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#38bdf8" />
            <stop offset="100%" stopColor="#0ea5e9" stopOpacity="0.85" />
          </linearGradient>
        </defs>

        {/* Grid lines & Y axis */}
        {yTicks.map((tick) => {
          const y = padT + plotH - (tick / maxY) * plotH;
          return (
            <g key={tick}>
              <line
                x1={padL}
                x2={chartW - padR}
                y1={y}
                y2={y}
                stroke="currentColor"
                strokeOpacity={tick === 0 ? "0.18" : "0.08"}
                strokeDasharray={tick === 0 ? undefined : "3 4"}
              />
              <text
                x={padL - 8}
                y={y + 3.5}
                textAnchor="end"
                className="fill-[var(--text-muted)] text-[10px] font-mono"
              >
                {tick}
              </text>
            </g>
          );
        })}

        {/* Bars */}
        {series.map((pt, idx) => {
          const cx = padL + idx * slotW + slotW / 2;
          const bx = cx - barW / 2;
          const hRecall = (pt.context_recalls / maxY) * plotH;
          const hConflict = (pt.conflicts_checked / maxY) * plotH;
          const hLaunch = (pt.quick_launches / maxY) * plotH;
          const totalH = hRecall + hConflict + hLaunch;
          const yRecall = padT + plotH - hRecall;
          const yConflict = yRecall - hConflict;
          const yLaunch = yConflict - hLaunch;
          const isHover = hoverIdx === idx;

          return (
            <g
              key={pt.date}
              onMouseEnter={() => setHoverIdx(idx)}
              onMouseLeave={() => setHoverIdx(null)}
              className="cursor-pointer"
            >
              {/* Hover highlight column */}
              <rect
                x={padL + idx * slotW + 1}
                y={padT}
                width={Math.max(2, slotW - 2)}
                height={plotH}
                rx="4"
                fill="currentColor"
                fillOpacity={isHover ? "0.07" : "0"}
              />

              {/* Subtle ghost slot when zero so empty dashboard still looks visual */}
              {totalH === 0 && (
                <rect
                  x={bx}
                  y={padT + plotH - 4}
                  width={barW}
                  height={4}
                  rx="2"
                  fill="currentColor"
                  fillOpacity={isHover ? "0.22" : "0.1"}
                />
              )}

              {hRecall > 0 && (
                <rect
                  x={bx}
                  y={yRecall}
                  width={barW}
                  height={Math.max(2, hRecall)}
                  rx={hConflict === 0 && hLaunch === 0 ? "3" : "1"}
                  fill="url(#bar-recall)"
                />
              )}
              {hConflict > 0 && (
                <rect
                  x={bx}
                  y={yConflict}
                  width={barW}
                  height={Math.max(2, hConflict)}
                  rx={hLaunch === 0 ? "3" : "1"}
                  fill="url(#bar-conflict)"
                />
              )}
              {hLaunch > 0 && (
                <rect
                  x={bx}
                  y={yLaunch}
                  width={barW}
                  height={Math.max(2, hLaunch)}
                  rx="3"
                  fill="url(#bar-launch)"
                />
              )}

              {/* X-axis tick label */}
              {(idx % labelStride === 0 || idx === n - 1) && (
                <text
                  x={cx}
                  y={chartH - 6}
                  textAnchor="middle"
                  className={`text-[10px] font-mono ${isHover ? "fill-[var(--text)] font-semibold" : "fill-[var(--text-muted)]"}`}
                >
                  {pt.label}
                </text>
              )}
            </g>
          );
        })}
      </svg>

      {/* Floating hover tooltip */}
      {hovered && (
        <div className="pointer-events-none absolute top-2 right-3 rounded-lg border border-[var(--border)] bg-[var(--surface)]/95 px-3 py-2 shadow-md text-xs space-y-1 backdrop-blur-xs">
          <div className="font-mono font-semibold text-[var(--text)]">{hovered.date}</div>
          <div className="flex items-center gap-3 font-mono">
            <span className="flex items-center gap-1 text-indigo-400">
              <span className="w-2 h-2 rounded-full bg-indigo-400" /> {hovered.context_recalls}
            </span>
            <span className="flex items-center gap-1 text-amber-400">
              <span className="w-2 h-2 rounded-full bg-amber-400" /> {hovered.conflicts_checked}
            </span>
            <span className="flex items-center gap-1 text-sky-400">
              <span className="w-2 h-2 rounded-full bg-sky-400" /> {hovered.quick_launches}
            </span>
          </div>
        </div>
      )}
    </div>
  );
}

/** Pure SVG Donut Chart for citation category breakdown */
function CategoryDonutChart({ slices }: { slices: ValueCategorySlice[] }) {
  const total = slices.reduce((acc, s) => acc + s.count, 0);
  const size = 148;
  const cx = size / 2;
  const cy = size / 2;
  const r = 52;
  const strokeW = 14;
  const circ = 2 * Math.PI * r;

  let offsetAcc = 0;
  const segments = slices.map((s) => {
    const frac = total > 0 ? s.count / total : 0;
    const dash = Math.max(0, frac * circ - (slices.length > 1 ? 3 : 0));
    const seg = {
      ...s,
      frac,
      dash,
      offset: -offsetAcc,
      color: categoryStyle(s.category).hex,
    };
    offsetAcc += frac * circ;
    return seg;
  });

  const displaySlices =
    slices.length > 0
      ? slices
      : [
          { category: "项目规则", count: 0 },
          { category: "同事工作流", count: 0 },
          { category: "设计演进", count: 0 },
          { category: "冲突雷达", count: 0 },
        ];

  return (
    <div className="flex flex-col sm:flex-row lg:flex-col xl:flex-row items-center gap-5">
      <div className="relative shrink-0">
        <svg viewBox={`0 0 ${size} ${size}`} className="w-[144px] h-[144px] -rotate-90">
          <circle
            cx={cx}
            cy={cy}
            r={r}
            fill="none"
            stroke="currentColor"
            strokeOpacity="0.1"
            strokeWidth={strokeW}
          />
          {total > 0 &&
            segments.map((seg) => (
              <circle
                key={seg.category}
                cx={cx}
                cy={cy}
                r={r}
                fill="none"
                stroke={seg.color}
                strokeWidth={strokeW}
                strokeDasharray={`${seg.dash} ${circ}`}
                strokeDashoffset={seg.offset}
                strokeLinecap="butt"
              />
            ))}
        </svg>
        <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
          <span className="text-2xl font-bold font-mono text-[var(--text)]">{total}</span>
          <span className="text-[11px] text-[var(--text-muted)]">近期命中</span>
        </div>
      </div>

      <div className="flex-1 w-full space-y-2.5 min-w-0">
        {displaySlices.map((s) => {
          const st = categoryStyle(s.category);
          const pct = total > 0 ? Math.round((s.count / total) * 100) : 0;
          return (
            <div key={s.category} className="space-y-1">
              <div className="flex items-center justify-between text-xs">
                <span className="flex items-center gap-1.5 text-[var(--text)] truncate">
                  <span className="w-2.5 h-2.5 rounded-sm shrink-0" style={{ backgroundColor: st.hex }} />
                  {s.category}
                </span>
                <span className="font-mono text-[var(--text-muted)] shrink-0">
                  {s.count} <span className="opacity-65">({pct}%)</span>
                </span>
              </div>
              <div className="h-1.5 rounded-full bg-[var(--surface-subtle)] overflow-hidden">
                <div
                  className="h-full rounded-full transition-all"
                  style={{ width: `${Math.max(s.count > 0 ? 6 : 0, pct)}%`, backgroundColor: st.hex }}
                />
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function InsightsView() {
  const { dataVersion, openTab } = useWorkbench();
  const [days, setDays] = useState<7 | 30>(7);
  const [summary, setSummary] = useState<ValueSummaryResponse | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async (windowDays: 7 | 30) => {
    setLoading(true);
    try {
      const res = await api.valueSummary(windowDays);
      if (res && res.status === "ok") {
        setSummary(res);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(days);
  }, [days, dataVersion, load]);

  const totals = summary?.local.totals || {};
  const impact = summary?.team_impact;
  const recentEvents = summary?.local.recent_events || [];
  const topResources = impact?.top_resources || [];

  const dailySeries = useMemo(() => {
    const raw = summary?.local.daily_series;
    if (Array.isArray(raw) && raw.length > 0) return raw;
    return buildFallbackDailySeries(days);
  }, [summary?.local.daily_series, days]);

  const categorySlices = useMemo(() => {
    const raw = summary?.local.category_breakdown;
    if (Array.isArray(raw) && raw.length > 0) return raw;
    const map = new Map<string, number>();
    for (const ev of recentEvents) {
      const k = ev.category || "共享上下文";
      map.set(k, (map.get(k) || 0) + 1);
    }
    return Array.from(map.entries())
      .map(([category, count]) => ({ category, count }))
      .sort((a, b) => b.count - a.count);
  }, [summary?.local.category_breakdown, recentEvents]);

  const maxReuse = Math.max(1, ...topResources.map((r) => r.reuse_count || 0));

  const kpis = [
    {
      label: "AI 召回",
      value: totals.context_recalls || 0,
      color: "#818cf8",
      gradId: "kpi-recall",
      series: dailySeries.map((d) => d.context_recalls),
      icon: Sparkles,
      badge: "",
    },
    {
      label: "冲突检查",
      value: totals.conflicts_checked || 0,
      color: "#f59e0b",
      gradId: "kpi-conflict",
      series: dailySeries.map((d) => d.conflicts_checked),
      icon: GitBranch,
      badge: (totals.conflicts_detected || 0) > 0 ? `拦 ${totals.conflicts_detected}` : "",
    },
    {
      label: "场景快启",
      value: totals.quick_launches || 0,
      color: "#38bdf8",
      gradId: "kpi-launch",
      series: dailySeries.map((d) => d.quick_launches),
      icon: Rocket,
      badge: "",
    },
    {
      label: "帮到同事",
      value: impact?.unique_teammates_helped || 0,
      color: "#10b981",
      gradId: "kpi-impact",
      series: dailySeries.map((d, idx) =>
        idx === dailySeries.length - 1 ? impact?.total_reuses || 0 : 0,
      ),
      icon: Users,
      badge: (impact?.total_reuses || 0) > 0 ? `${impact?.total_reuses} 次复用` : "",
    },
  ];

  return (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-6xl mx-auto space-y-5 pb-12">
        {/* Compact Visual Header */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--border)] pb-4">
          <div className="flex items-center gap-3">
            <div className="w-9 h-9 rounded-xl bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center text-emerald-400">
              <Award className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-[20px] font-semibold tracking-tight text-[var(--text)]">共享战报</h1>
                <span
                  title="仅统计脱敏汇总计数与跨成员真实复用（同人 10 分钟防抖、本人自读不计入，不暴露同事私密代码）"
                  className="text-[var(--text-muted)] hover:text-[var(--text)] cursor-help"
                >
                  <Info className="w-3.5 h-3.5" />
                </span>
              </div>
              <div className="text-xs font-mono text-[var(--text-muted)] mt-0.5">
                {days}D TELEMETRY · {impact?.reachable ? "中央同步在线" : "本机统计"}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--surface)] p-0.5 text-xs">
              {([7, 30] as const).map((d) => (
                <button
                  key={d}
                  type="button"
                  onClick={() => setDays(d)}
                  className={`px-3 py-1 rounded-md cursor-pointer font-mono transition-colors ${
                    days === d
                      ? "bg-[var(--accent)] text-white font-semibold"
                      : "text-[var(--text-muted)] hover:text-[var(--text)]"
                  }`}
                >
                  {d}D
                </button>
              ))}
            </div>
            <Button size="sm" variant="ghost" onClick={() => void load(days)}>
              <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
            </Button>
          </div>
        </div>

        {loading && !summary ? (
          <Spinner label="加载可视化战报…" />
        ) : (
          <>
            {/* Row 1: 4 Sparkline KPI Tiles */}
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
              {kpis.map((k) => {
                const Icon = k.icon;
                return (
                  <Card key={k.label} className="p-4 flex flex-col justify-between gap-3">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-medium text-[var(--text-muted)] flex items-center gap-1.5">
                        <Icon className="w-3.5 h-3.5" style={{ color: k.color }} />
                        {k.label}
                      </span>
                      {k.badge && <Badge tone="success">{k.badge}</Badge>}
                    </div>
                    <div className="flex items-end justify-between gap-2">
                      <span className="text-3xl font-bold font-mono tracking-tight text-[var(--text)]">
                        {k.value}
                      </span>
                      <MiniSparkline values={k.series} color={k.color} gradId={k.gradId} />
                    </div>
                  </Card>
                );
              })}
            </div>

            {/* Row 2: Main Bar Chart (8 cols) + Category Donut Chart (4 cols) */}
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
              <Card className="lg:col-span-8 p-5 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-[var(--text)]">
                    每日协作活跃趋势
                  </span>
                  <div className="flex items-center gap-3.5 text-[11.5px] text-[var(--text-muted)]">
                    <span className="flex items-center gap-1.5">
                      <span className="w-2.5 h-2.5 rounded-xs bg-indigo-400" /> AI 召回
                    </span>
                    <span className="flex items-center gap-1.5">
                      <span className="w-2.5 h-2.5 rounded-xs bg-amber-400" /> 冲突检查
                    </span>
                    <span className="flex items-center gap-1.5">
                      <span className="w-2.5 h-2.5 rounded-xs bg-sky-400" /> 场景快启
                    </span>
                  </div>
                </div>
                <DailyActivityChart series={dailySeries} />
              </Card>

              <Card className="lg:col-span-4 p-5 flex flex-col justify-between gap-4">
                <div className="flex items-center justify-between">
                  <span className="text-[14px] font-semibold text-[var(--text)]">引用来源构成</span>
                  <Badge tone="neutral">占比</Badge>
                </div>
                <CategoryDonutChart slices={categorySlices} />
              </Card>
            </div>

            {/* Row 3: Reuse Horizontal Bar Chart (6 cols) + Compact Icon Timeline (6 cols) */}
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
              {/* Team Reuse Impact Bars */}
              <Card className="lg:col-span-6 p-5 space-y-4">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-[var(--text)] flex items-center gap-2">
                    <Award className="w-4 h-4 text-emerald-400" /> 团队复用榜
                  </span>
                  <Button size="xs" variant="ghost" onClick={() => openTab("methods")}>
                    实战流程 →
                  </Button>
                </div>

                {topResources.length === 0 ? (
                  <div className="py-8 flex flex-col items-center justify-center gap-2.5 text-center">
                    <div className="w-10 h-10 rounded-full bg-emerald-500/10 border border-emerald-500/25 flex items-center justify-center text-emerald-400">
                      <Users className="w-5 h-5" />
                    </div>
                    <div className="text-xs text-[var(--text-muted)]">近 {days} 天暂无跨成员复用</div>
                  </div>
                ) : (
                  <div className="space-y-3.5">
                    {topResources.map((res, idx) => {
                      const pct = Math.max(10, Math.round((res.reuse_count / maxReuse) * 100));
                      const isDesign = res.resource_kind === "design";
                      const Icon = isDesign ? Lightbulb : Sparkles;
                      return (
                        <div key={res.resource_id} className="space-y-1.5">
                          <div className="flex items-center justify-between gap-2 text-xs">
                            <div className="flex items-center gap-2 min-w-0">
                              <span className="w-4 text-center font-mono text-[11px] text-[var(--text-muted)]">
                                {idx + 1}
                              </span>
                              <Icon
                                className={`w-3.5 h-3.5 shrink-0 ${
                                  isDesign ? "text-amber-400" : "text-emerald-400"
                                }`}
                              />
                              <span className="font-medium text-[var(--text)] truncate">{res.title}</span>
                            </div>
                            <div className="flex items-center gap-2 shrink-0 font-mono">
                              <Badge tone="neutral">{res.teammates_count} 人</Badge>
                              <span className="text-emerald-400 font-semibold w-10 text-right">
                                {res.reuse_count}×
                              </span>
                            </div>
                          </div>
                          <div className="h-2 rounded-full bg-[var(--surface-subtle)] overflow-hidden">
                            <div
                              className="h-full rounded-full transition-all"
                              style={{
                                width: `${pct}%`,
                                background: isDesign
                                  ? "linear-gradient(90deg, #f59e0b, #fbbf24)"
                                  : "linear-gradient(90deg, #059669, #34d399)",
                              }}
                            />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </Card>

              {/* Visual Icon Timeline */}
              <Card className="lg:col-span-6 p-5 space-y-4">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-[var(--text)] flex items-center gap-2">
                    <Sparkles className="w-4 h-4 text-indigo-400" /> 近期引用轨迹
                  </span>
                  <Button size="xs" variant="ghost" onClick={() => openTab("launcher")}>
                    场景快启 →
                  </Button>
                </div>

                {recentEvents.length === 0 ? (
                  <div className="py-8 flex flex-col items-center justify-center gap-2.5 text-center">
                    <div className="w-10 h-10 rounded-full bg-indigo-500/10 border border-indigo-500/25 flex items-center justify-center text-indigo-400">
                      <Sparkles className="w-5 h-5" />
                    </div>
                    <div className="text-xs text-[var(--text-muted)]">暂无 AI 自动引用轨迹</div>
                  </div>
                ) : (
                  <div className="relative pl-5 space-y-3 before:content-[''] before:absolute before:left-[9px] before:top-2 before:bottom-2 before:w-px before:bg-[var(--border)]">
                    {recentEvents.slice(0, 8).map((ev, idx) => {
                      const st = categoryStyle(ev.category);
                      const Icon = st.icon;
                      return (
                        <div key={`${ev.ts}-${idx}`} className="relative flex items-center justify-between gap-2.5">
                          <span
                            className={`absolute -left-5 w-[18px] h-[18px] rounded-full flex items-center justify-center ring-2 ring-[var(--surface)] ${st.bg}`}
                          >
                            <Icon className="w-2.5 h-2.5" />
                          </span>
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="text-[13px] font-medium text-[var(--text)] truncate">
                              {ev.title}
                            </span>
                            {ev.author && <Badge tone="neutral">{ev.author}</Badge>}
                          </div>
                          <span className="text-[11px] font-mono text-[var(--text-muted)] shrink-0">
                            {ev.ts.slice(5, 16).replace("T", " ")}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </Card>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

export const insightsModule: WorkbenchModule = {
  id: "insights",
  section: "knowledge",
  title: "共享战报",
  description: "可视化趋势图、引用占比环形图与团队复用排行榜",
  icon: Award,
  order: 48,
  layout: "full",
  showInRail: true,
  component: InsightsView,
  commands: [
    {
      id: "open-value-insights",
      title: "打开「共享战报」可视化面板",
      keywords: ["insights", "chart", "value", "report", "impact", "战报", "图表", "复用", "统计"],
      run: (ctx) => ctx.openTab("insights"),
    },
  ],
};
