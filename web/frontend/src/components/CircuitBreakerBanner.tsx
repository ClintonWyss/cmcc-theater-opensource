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
              <span className="rounded border border-red-500/40 bg-red-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wider text-red-300">
                CIRCUIT BREAKER ACTIVE
              </span>
              <span className="text-sm font-medium text-red-200">
                STRM 自动发布已熔断暂停 (_fill/strm_publish_paused.json)
              </span>
              <span className="font-mono text-xs text-red-300/75 tabular-nums">
                触发于 {formatDateTime(paused.triggered_at)}
              </span>
            </div>
            <p className="text-xs text-red-200/80">{paused.reason}</p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <div className="flex items-center gap-2 rounded border border-red-500/30 bg-carbon/80 px-2.5 py-1.5 font-mono text-[11px] text-zinc-200">
            <Terminal className="h-3.5 w-3.5 text-red-400" strokeWidth={1.5} />
            <span>{paused.recovery_cmd}</span>
          </div>
          {isDemo && onResetDemo && (
            <button
              type="button"
              onClick={onResetDemo}
              className="inline-flex items-center gap-1 rounded border border-red-500/35 bg-red-500/15 px-2.5 py-1.5 text-xs font-medium text-red-200 transition hover:bg-red-500/25"
            >
              <X className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>解除演示熔断</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
