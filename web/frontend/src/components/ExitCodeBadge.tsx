import React from "react";
import type { ExitCodeMeta } from "../types";

interface Props {
  meta?: ExitCodeMeta;
  rc?: number;
  compact?: boolean;
}

const STYLE_MAP: Record<string, { border: string; bg: string; text: string; dot: string }> = {
  emerald: {
    border: "border-emerald-500/30",
    bg: "bg-emerald-500/10",
    text: "text-emerald-400",
    dot: "bg-emerald-400",
  },
  amber: {
    border: "border-amber-500/30",
    bg: "bg-amber-500/10",
    text: "text-amber-400",
    dot: "bg-amber-400",
  },
  crimson: {
    border: "border-red-500/35",
    bg: "bg-red-500/10",
    text: "text-red-400",
    dot: "bg-red-400",
  },
  zinc: {
    border: "border-zinc-700",
    bg: "bg-zinc-800/70",
    text: "text-zinc-400",
    dot: "bg-zinc-400",
  },
};

export const ExitCodeBadge: React.FC<Props> = ({ meta, rc, compact = false }) => {
  const code = meta?.rc ?? rc ?? -1;
  const severity =
    meta?.severity ??
    (code === 0 ? "emerald" : code === 2 || code === 75 ? "amber" : code < 0 ? "zinc" : "crimson");
  const label = meta?.label ?? (code === 0 ? "成功" : code === 2 ? "发现项" : code === 75 ? "锁忙" : code === 78 ? "门禁阻断" : code === 124 ? "超时" : "失败");
  const s = STYLE_MAP[severity] || STYLE_MAP.zinc;

  return (
    <span
      title={meta?.description || `Exit Code ${code}`}
      className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 font-mono text-[11px] font-medium tabular-nums ${s.border} ${s.bg} ${s.text}`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${s.dot}`} />
      <span>RC {code}</span>
      {!compact && <span className="font-sans text-[11px] opacity-90">{label}</span>}
    </span>
  );
};
