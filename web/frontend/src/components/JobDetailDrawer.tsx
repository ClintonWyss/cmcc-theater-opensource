import React from "react";
import { Clock, Terminal, X } from "lucide-react";
import type { JobRunItem } from "../types";
import { formatDateTime } from "../api";
import { ExitCodeBadge } from "./ExitCodeBadge";

interface Props {
  job: JobRunItem | null;
  onClose: () => void;
}

export const JobDetailDrawer: React.FC<Props> = ({ job, onClose }) => {
  if (!job) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/25"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        data-testid="job-detail-drawer"
        className="flex h-full w-full max-w-md flex-col border-l border-zinc-700 bg-surface-1 shadow-2xl"
      >
        <div className="flex items-center justify-between border-b border-hairline px-5 py-4">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="font-mono text-xs text-zinc-500">RUN #{job.id}</span>
              <ExitCodeBadge meta={job.exit_meta} />
            </div>
            <h3 className="mt-1 truncate font-mono text-base font-semibold text-zinc-100">
              {job.name}
            </h3>
          </div>
          <button
            type="button"
            data-testid="close-job-drawer"
            onClick={onClose}
            className="rounded border border-hairline bg-surface-2 p-1.5 text-zinc-400 transition hover:text-zinc-100"
            aria-label="关闭作业详情抽屉"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          <div className="grid grid-cols-2 gap-3">
            <div className="rounded-md border border-hairline bg-carbon p-3">
              <div className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-zinc-500">
                <Clock className="h-3 w-3" strokeWidth={1.5} />
                <span>开始时间</span>
              </div>
              <div className="mt-1 font-mono text-xs text-zinc-200 tabular-nums">
                {formatDateTime(job.started_at)}
              </div>
            </div>
            <div className="rounded-md border border-hairline bg-carbon p-3">
              <div className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-zinc-500">
                <Clock className="h-3 w-3" strokeWidth={1.5} />
                <span>执行耗时</span>
              </div>
              <div className="mt-1 font-mono text-xs text-zinc-200 tabular-nums">
                {job.seconds.toFixed(2)} s
              </div>
            </div>
          </div>

          <div className="rounded-md border border-hairline bg-carbon p-3.5">
            <div className="font-mono text-[10px] uppercase tracking-wider text-zinc-500">
              退出码语义解析 ({job.exit_meta.en_label})
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-zinc-300">
              {job.exit_meta.description}
            </p>
          </div>

          <div>
            <div className="mb-2 flex items-center justify-between">
              <div className="flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wider text-zinc-400">
                <Terminal className="h-3.5 w-3.5" strokeWidth={1.5} />
                <span>脱敏错误与输出尾部 (err_tail)</span>
              </div>
              <span className="font-mono text-[10px] text-zinc-500">SANITIZED RO VIEW</span>
            </div>
            <pre className="min-h-[160px] whitespace-pre-wrap break-words rounded-md border border-hairline bg-carbon p-4 font-mono text-xs leading-relaxed text-zinc-300">
              {job.err_tail
                ? job.err_tail
                : `[NO STDERR] 作业 ${job.name} 在 ${job.seconds.toFixed(2)}s 内以退出码 ${job.rc} 完成，无 stderr 错误尾部记录。`}
            </pre>
          </div>
        </div>
      </div>
    </div>
  );
};
