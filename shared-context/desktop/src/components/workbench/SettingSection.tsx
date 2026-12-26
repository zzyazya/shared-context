import React from "react";
import { cn } from "@/lib/utils";

export function SettingPage({
  title,
  description,
  actions,
  children,
}: {
  title: string;
  description?: string;
  actions?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="h-full overflow-y-auto px-8 py-6">
      <div className="max-w-5xl mx-auto space-y-6 pb-12">
        <div className="flex items-start justify-between gap-4 border-b border-[var(--border)] pb-5">
          <div>
            <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text)] leading-snug">
              {title}
            </h1>
            {description && (
              <p className="mt-1.5 text-[13.5px] text-[var(--text-muted)] leading-relaxed max-w-3xl">
                {description}
              </p>
            )}
          </div>
          {actions && <div className="flex items-center gap-2 shrink-0 pt-0.5">{actions}</div>}
        </div>
        {children}
      </div>
    </div>
  );
}

export function SettingSection({
  title,
  description,
  badge,
  actions,
  children,
  className,
}: {
  title: string;
  description?: string;
  badge?: React.ReactNode;
  actions?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <section
      className={cn(
        "rounded-xl border border-[var(--border)] bg-[var(--surface)] overflow-hidden shadow-xs",
        className,
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 border-b border-[var(--border)] bg-[var(--surface-subtle)]/55">
        <div className="min-w-0">
          <div className="flex items-center gap-2.5">
            <h2 className="text-[15px] font-semibold text-[var(--text)]">{title}</h2>
            {badge}
          </div>
          {description && (
            <p className="text-[13px] text-[var(--text-muted)] mt-0.5 leading-relaxed">{description}</p>
          )}
        </div>
        {actions && <div className="flex items-center gap-2 shrink-0">{actions}</div>}
      </div>
      <div className="divide-y divide-[var(--border)]">{children}</div>
    </section>
  );
}

export function SettingRow({
  label,
  description,
  control,
  vertical = false,
}: {
  label: React.ReactNode;
  description?: React.ReactNode;
  control: React.ReactNode;
  vertical?: boolean;
}) {
  return (
    <div
      className={cn(
        "px-5 py-4 flex gap-5",
        vertical ? "flex-col" : "items-center justify-between",
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="text-[14px] font-medium text-[var(--text)] leading-snug">{label}</div>
        {description && (
          <div className="text-[13px] text-[var(--text-muted)] mt-1 leading-relaxed">
            {description}
          </div>
        )}
      </div>
      <div className={cn("shrink-0", vertical && "w-full")}>{control}</div>
    </div>
  );
}
