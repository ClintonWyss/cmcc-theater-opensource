import React from "react";
import { X } from "lucide-react";
import type { ActionResult } from "../types";
import { ExitCodeBadge } from "./ExitCodeBadge";

interface Props {
  result: ActionResult | null;
  onDismiss: () => void;
}

export const ActionToast: React.FC<Props> = ({ result, onDismiss }) => {
  if (!result) return null;

  return (
    <div
      data-testid="action-toast"
      data-rc={result.rc}
      className="fixed bottom-5 right-5 z-50 w-full max-w-md rounded-lg border border-zinc-700 bg-surface-1 p-4"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <ExitCodeBadge meta={result.exit_meta} />
            <span className="text-xs font-medium text-zinc-200">
              {result.action_label || result.action}
            </span>
            <span className="font-mono text-[11px] text-zinc-500 tabular-nums">
              耗时 {(Number.isFinite(result.duration_sec) ? result.duration_sec : 0).toFixed(2)} 秒
            </span>
          </div>
          {result.stdout && (
            <p className="text-xs leading-relaxed text-zinc-300">{result.stdout}</p>
          )}
          {result.stderr && (
            <p className="text-xs leading-relaxed text-red-300">{result.stderr}</p>
          )}
        </div>
        <button
          type="button"
          onClick={onDismiss}
          className="rounded p-1 text-zinc-500 transition hover:bg-surface-2 hover:text-zinc-200"
          aria-label="关闭通知"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.5} />
        </button>
      </div>
    </div>
  );
};
