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
  const seconds = Number.isFinite(job.seconds) ? job.seconds : 0;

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
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs text-zinc-500">记录 #{job.id}</span>
              <ExitCodeBadge meta={job.exit_meta} />
            </div>
            <h3 className="mt-1.5 truncate text-base font-semibold text-zinc-100">
              {job.display_name || job.name}
            </h3>
          </div>
          <button
            type="button"
            data-testid="close-job-drawer"
            onClick={onClose}
            className="rounded border border-hairline bg-surface-2 p-1.5 text-zinc-400 transition hover:text-zinc-100"
            aria-label="关闭运行详情"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          <div className="grid grid-cols-2 gap-3">
            <div className="rounded-md border border-hairline bg-carbon p-3">
              <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
                <Clock className="h-3 w-3" strokeWidth={1.5} />
                <span>开始时间</span>
              </div>
              <div className="mt-1 font-mono text-xs text-zinc-200 tabular-nums">
                {formatDateTime(job.started_at)}
              </div>
            </div>
            <div className="rounded-md border border-hairline bg-carbon p-3">
              <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
                <Clock className="h-3 w-3" strokeWidth={1.5} />
                <span>本次耗时</span>
              </div>
              <div className="mt-1 font-mono text-xs text-zinc-200 tabular-nums">
                {seconds.toFixed(2)} 秒
              </div>
            </div>
          </div>

          <div className="rounded-md border border-hairline bg-carbon p-3.5">
            <div className="text-[11px] font-medium text-zinc-400">
              运行结果说明
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-zinc-200">
              {job.exit_meta?.description || "暂无运行结果说明。"}
            </p>
          </div>

          <div>
            <div className="mb-2 flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-xs font-medium text-zinc-300">
                <Terminal className="h-3.5 w-3.5 text-zinc-400" strokeWidth={1.5} />
                <span>错误摘要与运行记录</span>
              </div>
              <span className="text-[11px] text-zinc-500">已自动隐藏敏感信息</span>
            </div>
            <pre className="min-h-[140px] whitespace-pre-wrap break-words rounded-md border border-hairline bg-carbon p-4 font-mono text-xs leading-relaxed text-zinc-300">
              {job.err_tail
                ? job.err_tail
                : `任务「${job.display_name || job.name}」已在 ${seconds.toFixed(2)} 秒内顺利结束，没有异常报错内容。`}
            </pre>
          </div>

          <details className="rounded-md border border-hairline bg-carbon/60 px-3.5 py-2.5 text-xs">
            <summary className="cursor-pointer font-medium text-zinc-400 transition hover:text-zinc-200">
              查看技术详情
            </summary>
            <div className="mt-2.5 space-y-1.5 border-t border-hairline pt-2.5 font-mono text-[11px] text-zinc-400">
              <div className="flex justify-between">
                <span>底层任务标识</span>
                <span className="text-zinc-200">{job.name}</span>
              </div>
              <div className="flex justify-between">
                <span>技术退出码</span>
                <span className="text-zinc-200">rc={job.rc} ({job.exit_meta?.en_label || "UNKNOWN"})</span>
              </div>
              <div className="flex justify-between">
                <span>日志来源</span>
                <span className="text-zinc-200">_fill/jobs.db (只读)</span>
              </div>
            </div>
          </details>
        </div>
      </div>
    </div>
  );
};
