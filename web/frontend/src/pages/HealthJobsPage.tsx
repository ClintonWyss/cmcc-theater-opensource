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
  { id: "core", label: "Core 基础设施与存储", desc: "容器、SQLite、STRM、磁盘与灾备" },
  { id: "library", label: "Library 片库与元数据", desc: "去重、断更、命名、占位与字幕" },
  { id: "ops", label: "Ops 运维与公网防线", desc: "台账、熔断、封禁、侧车与日志" },
  { id: "platform", label: "Platform 139 与播控链路", desc: "令牌、配额、WebDAV、IPv6 与 PanSou" },
];

export const HealthJobsPage: React.FC<Props> = ({ data, busyAction, onRunHealthcheck }) => {
  const [levelFilter, setLevelFilter] = useState<"all" | "ok" | "warn" | "err">("all");
  const [selectedJob, setSelectedJob] = useState<JobRunItem | null>(null);

  const visibleChecks = data.checks.filter((c) =>
    levelFilter === "all" ? true : c.level === levelFilter
  );

  return (
    <div className="space-y-4">
      {/* 50-Item Healthcheck Matrix */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-emerald-400" strokeWidth={1.5} />
              <h2 className="text-sm font-semibold text-zinc-100">
                50 项模块化健康巡检矩阵 (nas_alert_state.json)
              </h2>
            </div>
            <p className="mt-0.5 font-mono text-[11px] text-zinc-500 tabular-nums">
              TOTAL {data.counts.total} · OK {data.counts.ok} · WARN/P2 {data.counts.warn} · ERR {data.counts.err}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {(
              [
                ["all", `全部 (${data.counts.total})`],
                ["ok", `正常 (${data.counts.ok})`],
                ["warn", `关注/P2 (${data.counts.warn})`],
                ["err", `故障 (${data.counts.err})`],
              ] as const
            ).map(([id, lbl]) => (
              <button
                key={id}
                type="button"
                data-testid={`health-filter-${id}`}
                onClick={() => setLevelFilter(id)}
                className={`rounded border px-2.5 py-1 font-mono text-[11px] tabular-nums transition ${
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
              onClick={onRunHealthcheck}
              className="inline-flex items-center gap-1.5 rounded border border-emerald-500/35 bg-emerald-500/15 px-3 py-1 text-xs font-medium text-emerald-300 transition hover:bg-emerald-500/25 disabled:opacity-45"
            >
              <Play className="h-3 w-3" strokeWidth={1.75} />
              <span>执行 ft_healthcheck --json</span>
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
                    {okCnt}/{items.length} OK
                  </span>
                </div>

                {items.length === 0 ? (
                  <div className="py-3 text-center font-mono text-[11px] text-zinc-600">
                    当前筛选条件下无匹配巡检项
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
                            className={`shrink-0 font-mono text-[9.5px] ${
                              chk.tier === "OK"
                                ? "text-emerald-400/90"
                                : chk.tier === "P2"
                                  ? "text-amber-300"
                                  : "text-red-300"
                            }`}
                          >
                            {chk.tier}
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

      {/* jobs.db Execution Ledger */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
            <h3 className="text-sm font-semibold text-zinc-100">作业历史台账 (_fill/jobs.db)</h3>
          </div>
          <span className="font-mono text-[11px] text-zinc-500">
            点击任意作业行展开脱敏 err_tail 详情抽屉
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-hairline font-mono text-[10px] uppercase tracking-wider text-zinc-500">
                <th className="py-2.5 pr-4">RUN ID</th>
                <th className="py-2.5 pr-4">作业名称</th>
                <th className="py-2.5 pr-4">结束时间</th>
                <th className="py-2.5 pr-4">耗时</th>
                <th className="py-2.5 pr-4">退出码语义</th>
                <th className="py-2.5 pr-4">输出 / err_tail 摘要</th>
                <th className="py-2.5 text-right">详情</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline/70">
              {data.jobs.map((job) => (
                <tr
                  key={job.id}
                  data-testid={`job-row-${job.id}`}
                  onClick={() => setSelectedJob(job)}
                  className="cursor-pointer transition hover:bg-surface-2/60"
                >
                  <td className="py-2.5 pr-4 font-mono text-zinc-500 tabular-nums">#{job.id}</td>
                  <td className="py-2.5 pr-4 font-mono font-medium text-zinc-200">{job.name}</td>
                  <td className="py-2.5 pr-4 font-mono text-zinc-400 tabular-nums">
                    {formatTimeShort(job.ended_at)}
                  </td>
                  <td className="py-2.5 pr-4 font-mono text-zinc-300 tabular-nums">
                    {job.seconds.toFixed(2)}s
                  </td>
                  <td className="py-2.5 pr-4">
                    <ExitCodeBadge meta={job.exit_meta} />
                  </td>
                  <td className="max-w-xs truncate py-2.5 pr-4 font-mono text-[11px] text-zinc-500">
                    {job.err_tail || "—"}
                  </td>
                  <td className="py-2.5 text-right text-zinc-500">
                    <ChevronRight className="ml-auto h-4 w-4" strokeWidth={1.5} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <JobDetailDrawer job={selectedJob} onClose={() => setSelectedJob(null)} />
    </div>
  );
};
