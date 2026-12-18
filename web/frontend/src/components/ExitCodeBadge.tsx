import React from "react";
import type { ExitCodeMeta } from "../types";

interface Props {
  meta?: ExitCodeMeta;
  rc?: number;
  showCode?: boolean;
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

function fallbackLabel(code: number): string {
  switch (code) {
    case 0:
      return "执行成功";
    case 1:
      return "运行出错";
    case 2:
      return "查出待处理项";
    case 75:
      return "系统正忙，稍后再试";
    case 78:
      return "当前为只读保护模式";
    case 124:
      return "运行超时已取消";
    default:
      return "运行出错";
  }
}

export const ExitCodeBadge: React.FC<Props> = ({ meta, rc, showCode = false }) => {
  const code = meta?.rc ?? rc ?? -1;
  const severity =
    meta?.severity ??
    (code === 0 ? "emerald" : code === 2 || code === 75 ? "amber" : code < 0 ? "zinc" : "crimson");
  const label = meta?.label ?? fallbackLabel(code);
  const s = STYLE_MAP[severity] || STYLE_MAP.zinc;

  return (
    <span
      data-rc={code}
      title={meta?.description ? `${meta.description}（状态码 ${code}）` : `状态码 ${code}`}
      className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 text-[11px] font-medium ${s.border} ${s.bg} ${s.text}`}
    >
      <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${s.dot}`} />
      <span>{label}</span>
      {showCode && code >= 0 && (
        <span className="font-mono text-[10px] opacity-65 tabular-nums">({code})</span>
      )}
    </span>
  );
};
