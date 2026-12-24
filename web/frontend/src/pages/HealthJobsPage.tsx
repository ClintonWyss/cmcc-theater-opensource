import React, { useState } from "react";
import { ChevronRight, Play, ShieldCheck, Terminal } from "lucide-react";
import type { HealthCheckItem, HealthJobsData, JobRunItem } from "../types";
import { formatTimeShort } from "../api";
import { ExitCodeBadge } from "../components/ExitCodeBadge";
import { JobDetailDrawer } from "../components/JobDetailDrawer";

interface Props {
  data: HealthJobsData;
  busyAction: string | null;
  onRunHealthcheck: () => Promise<void>;
}

const DOMAIN_META: Array<{ id: HealthCheckItem["category"]; label: string; desc: string }> = [
  { id: "core", label: "基础服务", desc: "核心容器、片库目录、硬盘空间与加密备份" },
  { id: "library", label: "影片库", desc: "重复片排查、缺集检查、命名整理与字幕" },
  { id: "ops", label: "自动任务", desc: "定时任务、防误删保护、扫描拦截与日志" },
  { id: "platform", label: "运行环境", desc: "云盘登录态、额度、看片线路、网络与搜源" },
];

const TIER_TEXT: Record<string, string> = {
  OK: "正常",
  P2: "提醒",
  P1: "注意",
  P0: "故障",
};

export const HealthJobsPage: React.FC<Props> = ({ data, busyAction, onRunHealthcheck }) => {
  const [levelFilter, setLevelFilter] = useState<"all" | "ok" | "warn" | "err">("all");
  const [selectedJob, setSelectedJob] = useState<JobRunItem | null>(null);

  const visibleChecks = data.checks.filter((c) =>
    levelFilter === "all" ? true : c.level === levelFilter
  );

  return (
    <div className="space-y-4">
      {/* 53-Item Healthcheck Matrix */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-emerald-400" strokeWidth={1.5} />
              <h2 className="text-sm font-semibold text-zinc-100">
                系统 53 项体检
              </h2>
            </div>
            <p className="mt-0.5 text-xs text-zinc-500 tabular-nums">
              共 {data.counts.total} 项检查 · 正常 {data.counts.ok} 项 · 有提醒 {data.counts.warn} 项 · 故障 {data.counts.err} 项
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {(
              [
                ["all", `全部 (${data.counts.total})`],
                ["ok", `正常 (${data.counts.ok})`],
                ["warn", `有提醒 (${data.counts.warn})`],
                ["err", `故障 (${data.counts.err})`],
              ] as const
            ).map(([id, lbl]) => (
              <button
                key={id}
                type="button"
                data-testid={`health-filter-${id}`}
                onClick={() => setLevelFilter(id)}
                className={`rounded border px-2.5 py-1 text-xs tabular-nums transition ${
                  levelFilter === id
                    ? "border-zinc-600 bg-surface-2 text-zinc-100"
                    : "border-hairline bg-carbon text-zinc-400 hover:text-zinc-200"
                }`}
              >
                {lbl}
              </button>
            ))}

            <button
              type="button"
              data-testid="run-healthcheck-btn"
              disabled={busyAction !== null}
              onClick={() => void onRunHealthcheck()}
              className="inline-flex items-center gap-1.5 rounded border border-emerald-500/35 bg-emerald-500/15 px-3 py-1 text-xs font-medium text-emerald-300 transition hover:bg-emerald-500/25 disabled:opacity-45"
            >
              <Play className="h-3 w-3" strokeWidth={1.75} />
              <span>立即在线体检</span>
            </button>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
          {DOMAIN_META.map((dom) => {
            const items = visibleChecks.filter((c) => c.category === dom.id);
            const okCnt = items.filter((c) => c.level === "ok").length;
            return (
              <div
                key={dom.id}
                data-testid={`health-group-${dom.id}`}
                className="rounded-md border border-hairline bg-carbon p-3"
              >
                <div className="mb-2 flex items-center justify-between border-b border-hairline pb-1.5">
                  <div className="flex items-baseline gap-2">
                    <span className="text-xs font-semibold text-zinc-200">{dom.label}</span>
                    <span className="hidden text-[11px] text-zinc-500 xl:inline">{dom.desc}</span>
                  </div>
                  <span className="font-mono text-[11px] text-zinc-400 tabular-nums">
                    {okCnt}/{items.length} 正常
                  </span>
                </div>

                {items.length === 0 ? (
                  <div className="py-3 text-center text-xs text-zinc-600">
                    当前筛选条件下没有对应的体检项
                  </div>
                ) : (
                  <div className="grid max-h-[168px] grid-cols-1 gap-1 overflow-y-auto pr-1 sm:grid-cols-2">
                    {items.map((chk) => {
                      const dot =
                        chk.level === "err"
                          ? "bg-red-500"
                          : chk.level === "warn"
                            ? "bg-amber-500"
                            : "bg-emerald-500";
                      return (
                        <div
                          key={chk.id}
                          title={`${chk.verdict}${chk.detail ? ` | ${chk.detail}` : ""}`}
                          className={`flex items-center justify-between gap-2 rounded border px-2 py-1 transition ${
                            chk.level === "warn"
                              ? "border-amber-500/25 bg-amber-500/[0.06]"
                              : chk.level === "err"
                                ? "border-red-500/30 bg-red-500/[0.08]"
                                : "border-hairline/60 bg-surface-1/60 hover:border-zinc-700"
                          }`}
                        >
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${dot}`} />
                            <span className="font-mono text-[10px] text-zinc-600 tabular-nums">
                              {String(chk.index).padStart(2, "0")}
                            </span>
                            <span className="truncate text-[11px] text-zinc-200">{chk.item}</span>
                          </div>
                          <span
                            className={`shrink-0 text-[10px] ${
                              chk.tier === "OK"
                                ? "text-emerald-400/90"
                                : chk.tier === "P2"
                                  ? "text-amber-300"
                                  : "text-red-300"
                            }`}
                          >
                            {TIER_TEXT[chk.tier] || chk.tier}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* Historical execution ledger */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
            <h3 className="text-sm font-semibold text-zinc-100">历史运行记录</h3>
          </div>
          <span className="text-xs text-zinc-500">
            点击任意一行，可在右侧展开错误摘要与详细说明
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-hairline text-[11px] text-zinc-500">
                <th className="py-2.5 pr-4 font-normal">编号</th>
                <th className="py-2.5 pr-4 font-normal">任务名称</th>
                <th className="py-2.5 pr-4 font-normal">完成时间</th>
                <th className="py-2.5 pr-4 font-normal">耗时</th>
                <th className="py-2.5 pr-4 font-normal">运行结果</th>
                <th className="py-2.5 pr-4 font-normal">错误摘要 / 备注</th>
                <th className="py-2.5 text-right font-normal">详情</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline/70">
              {data.jobs.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-xs text-zinc-500">
                    当前暂无历史运行记录，完成一次在线体检或等待定时任务后会在这里展示。
                  </td>
                </tr>
              ) : (
                data.jobs.map((job) => (
                  <tr
                    key={job.id}
                    data-testid={`job-row-${job.id}`}
                    data-rc={job.rc}
                    onClick={() => setSelectedJob(job)}
                    className="cursor-pointer transition hover:bg-surface-2/60"
                  >
                    <td className="py-2.5 pr-4 font-mono text-zinc-500 tabular-nums">#{job.id}</td>
                    <td className="py-2.5 pr-4 font-medium text-zinc-200">
                      {job.display_name || job.name}
                    </td>
                    <td className="py-2.5 pr-4 font-mono text-zinc-400 tabular-nums">
                      {formatTimeShort(job.ended_at)}
                    </td>
                    <td className="py-2.5 pr-4 font-mono text-zinc-300 tabular-nums">
                      {job.seconds.toFixed(2)} 秒
                    </td>
                    <td className="py-2.5 pr-4">
                      <ExitCodeBadge meta={job.exit_meta} />
                    </td>
                    <td className="max-w-xs truncate py-2.5 pr-4 text-[11px] text-zinc-500">
                      {job.err_tail || "—"}
                    </td>
                    <td className="py-2.5 text-right text-zinc-500">
                      <ChevronRight className="ml-auto h-4 w-4" strokeWidth={1.5} />
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      <JobDetailDrawer job={selectedJob} onClose={() => setSelectedJob(null)} />
    </div>
  );
};
