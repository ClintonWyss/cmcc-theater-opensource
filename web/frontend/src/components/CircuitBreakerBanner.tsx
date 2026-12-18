import React from "react";
import { ShieldAlert, Terminal, X } from "lucide-react";
import type { StrmPausedInfo } from "../types";
import { formatDateTime } from "../api";

interface Props {
  paused: StrmPausedInfo;
  isDemo?: boolean;
  onResetDemo?: () => void;
}

export const CircuitBreakerBanner: React.FC<Props> = ({ paused, isDemo, onResetDemo }) => {
  return (
    <div
      data-testid="strm-circuit-breaker-banner"
      className="border-b border-red-500/40 bg-red-950/35 px-6 py-3"
    >
      <div className="mx-auto flex max-w-[1400px] flex-wrap items-center justify-between gap-4">
        <div className="flex items-start gap-3">
          <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded border border-red-500/40 bg-red-500/15 text-red-400">
            <ShieldAlert className="h-4 w-4" strokeWidth={1.5} />
          </div>
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2.5">
              <span className="rounded border border-red-500/40 bg-red-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-red-300">
                防误删保护已生效
              </span>
              <span className="text-sm font-medium text-red-200">
                影片库更新同步已自动暂停保护（防误删）
              </span>
              <span className="font-mono text-xs text-red-300/75 tabular-nums">
                触发时间 {formatDateTime(paused.triggered_at)}
              </span>
            </div>
            <p className="text-xs text-red-200/85">{paused.reason}</p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <details className="group">
            <summary className="cursor-pointer list-none rounded border border-red-500/30 bg-carbon/80 px-2.5 py-1.5 text-xs text-zinc-200 transition hover:border-red-400/50">
              查看解除暂停命令
            </summary>
            <div className="mt-1.5 flex items-center gap-2 rounded border border-red-500/30 bg-carbon px-2.5 py-1.5 font-mono text-[11px] text-zinc-200">
              <Terminal className="h-3.5 w-3.5 shrink-0 text-red-400" strokeWidth={1.5} />
              <span>{paused.recovery_cmd}</span>
            </div>
          </details>
          {isDemo && onResetDemo && (
            <button
              type="button"
              onClick={onResetDemo}
              className="inline-flex items-center gap-1 rounded border border-red-500/35 bg-red-500/15 px-2.5 py-1.5 text-xs font-medium text-red-200 transition hover:bg-red-500/25"
            >
              <X className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>解除模拟暂停</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
