import React from "react";
import type { OverviewData } from "../types";

interface ApiGaugeProps {
  budget: OverviewData["api139_budget"];
}

export const ApiBudgetChart: React.FC<ApiGaugeProps> = ({ budget }) => {
  const pct = Math.min(100, Math.max(0, budget.percent));
  const r = 42;
  const circ = 2 * Math.PI * r;
  const dash = circ * (pct / 100);
  const strokeColor = pct >= 90 ? "#EF4444" : pct >= 70 ? "#F59E0B" : "#10B981";

  const callers = Object.entries(budget.by_caller || {}).sort((a, b) => b[1] - a[1]);
  const maxHourly = Math.max(1, ...budget.hourly_series.map((h) => h.calls));

  return (
    <div className="rounded-lg border border-hairline bg-surface-1 p-4">
      <div className="mb-3 flex items-center justify-between">
        <div>
          <h3 className="text-sm font-semibold text-zinc-100">139 API 日配额与调用分布</h3>
          <p className="mt-0.5 text-xs text-zinc-500">
            只读 _fill/api139_budget.json（70% 降频至 20m / 100% 降频至 45m）
          </p>
        </div>
        <span className="rounded border border-hairline bg-carbon px-2 py-0.5 font-mono text-[11px] text-zinc-400 tabular-nums">
          SOFT CAP {budget.limit.toLocaleString()}
        </span>
      </div>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-12">
        {/* Radial Gauge */}
        <div className="flex flex-col items-center justify-center rounded-md border border-hairline bg-carbon p-3 sm:col-span-4">
          <svg viewBox="0 0 110 110" className="h-24 w-24">
            <circle cx="55" cy="55" r={r} fill="none" stroke="#18181B" strokeWidth="8" />
            <circle
              cx="55"
              cy="55"
              r={r}
              fill="none"
              stroke={strokeColor}
              strokeWidth="8"
              strokeDasharray={`${dash} ${circ}`}
              strokeLinecap="round"
              transform="rotate(-90 55 55)"
            />
            <text
              x="55"
              y="52"
              textAnchor="middle"
              fill="#F4F4F5"
              fontSize="17"
              fontWeight="600"
              fontFamily="JetBrains Mono, monospace"
            >
              {pct.toFixed(1)}%
            </text>
            <text
              x="55"
              y="68"
              textAnchor="middle"
              fill="#71717A"
              fontSize="9.5"
              fontFamily="JetBrains Mono, monospace"
            >
              {budget.used.toLocaleString()} CALLS
            </text>
          </svg>
        </div>

        {/* Caller breakdown & hourly sparkbar */}
        <div className="flex flex-col justify-between gap-2.5 sm:col-span-8">
          <div className="space-y-1.5">
            {callers.length > 0 ? (
              callers.slice(0, 5).map(([caller, count]) => {
                const share = budget.used > 0 ? (count / budget.used) * 100 : 0;
                return (
                  <div key={caller} className="space-y-1">
                    <div className="flex items-center justify-between font-mono text-[11px] tabular-nums">
                      <span className="text-zinc-300">{caller}</span>
                      <span className="text-zinc-400">
                        {count.toLocaleString()} ({share.toFixed(0)}%)
                      </span>
                    </div>
                    <div className="h-1.5 w-full overflow-hidden rounded-full bg-zinc-900">
                      <div
                        className="h-full rounded-full bg-zinc-400"
                        style={{ width: `${Math.min(100, share)}%` }}
                      />
                    </div>
                  </div>
                );
              })
            ) : (
              <div className="rounded border border-hairline bg-carbon px-3 py-4 text-center font-mono text-xs text-zinc-500">
                暂无按调用方细分统计
              </div>
            )}
          </div>

          {budget.hourly_series.length > 0 && (
            <div>
              <div className="mb-1 flex items-center justify-between font-mono text-[10px] text-zinc-500">
                <span>24H HOURLY CALL VELOCITY</span>
                <span>PEAK {maxHourly}/h</span>
              </div>
              <svg viewBox="0 0 360 40" className="h-9 w-full">
                {budget.hourly_series.map((pt, idx) => {
                  const bw = 360 / budget.hourly_series.length;
                  const h = Math.max(3, Math.round((pt.calls / maxHourly) * 34));
                  return (
                    <rect
                      key={pt.hour}
                      x={idx * bw + 2}
                      y={38 - h}
                      width={Math.max(4, bw - 4)}
                      height={h}
                      rx="1.5"
                      fill={pt.calls >= maxHourly * 0.85 ? "#F59E0B" : "#3F3F46"}
                    />
                  );
                })}
              </svg>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

interface JobsTrendProps {
  hourly: OverviewData["jobs_hourly"];
  summary: OverviewData["jobs_summary"];
}

export const JobsTrendChart: React.FC<JobsTrendProps> = ({ hourly, summary }) => {
  const maxBar = Math.max(1, ...hourly.map((h) => h.ok + h.finding + h.error));
  const maxSec = Math.max(1, ...hourly.map((h) => h.avg_sec));

  const points = hourly
    .map((h, i) => {
      const x = hourly.length > 1 ? (i / (hourly.length - 1)) * 520 + 20 : 280;
      const y = 112 - (h.avg_sec / maxSec) * 76;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  return (
    <div className="rounded-lg border border-hairline bg-surface-1 p-5">
      <div className="mb-4 flex items-center justify-between">
        <div>
          <h3 className="text-sm font-semibold text-zinc-100">24h 作业成功率与耗时分布</h3>
          <p className="mt-0.5 text-xs text-zinc-500">
            只读 _fill/jobs.db 调度台账（区分 RC 0 成功 / RC 2 审计发现项 / RC 1,124 异常）
          </p>
        </div>
        <div className="flex items-center gap-3 font-mono text-[11px] tabular-nums">
          <span className="text-emerald-400">{summary.success_rate.toFixed(1)}% HEALTHY</span>
          <span className="text-zinc-500">{summary.total} RUNS</span>
        </div>
      </div>

      <div className="rounded-md border border-hairline bg-carbon p-3">
        <svg viewBox="0 0 560 144" className="h-36 w-full" role="img" aria-label="24小时作业成功率与耗时分布图">
          {[32, 72, 112].map((y) => (
            <line key={y} x1="16" y1={y} x2="544" y2={y} stroke="#18181B" strokeWidth="1" />
          ))}

          {hourly.map((h, i) => {
            const slotW = 528 / Math.max(1, hourly.length);
            const x = 16 + i * slotW + 3;
            const w = Math.max(6, slotW - 6);
            const okH = (h.ok / maxBar) * 84;
            const findH = (h.finding / maxBar) * 84;
            const errH = (h.error / maxBar) * 84;
            const base = 116;

            return (
              <g key={`${h.hour}-${i}`}>
                {okH > 0 && (
                  <rect x={x} y={base - okH} width={w} height={okH} rx="1.5" fill="#10B981" fillOpacity="0.6" />
                )}
                {findH > 0 && (
                  <rect
                    x={x}
                    y={base - okH - findH}
                    width={w}
                    height={findH}
                    rx="1.5"
                    fill="#F59E0B"
                    fillOpacity="0.85"
                  />
                )}
                {errH > 0 && (
                  <rect
                    x={x}
                    y={base - okH - findH - errH}
                    width={w}
                    height={errH}
                    rx="1.5"
                    fill="#EF4444"
                    fillOpacity="0.9"
                  />
                )}
                {i % 4 === 0 && (
                  <text
                    x={x + w / 2}
                    y="134"
                    textAnchor="middle"
                    fill="#52525B"
                    fontSize="9"
                    fontFamily="JetBrains Mono, monospace"
                  >
                    {h.hour}
                  </text>
                )}
              </g>
            );
          })}

          {hourly.length > 1 && (
            <polyline
              fill="none"
              stroke="#E4E4E7"
              strokeOpacity="0.7"
              strokeWidth="1.5"
              points={points}
            />
          )}
        </svg>
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] text-zinc-400 tabular-nums">
        <div className="flex items-center gap-4">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-emerald-500/70" />
            <span>成功 ({summary.ok})</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-amber-500/85" />
            <span>发现项 ({summary.finding})</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-red-500/90" />
            <span>故障/超时 ({summary.failed + summary.timeout})</span>
          </span>
        </div>
        <span className="text-zinc-500">白线：平均耗时（峰值 {maxSec.toFixed(0)}s）</span>
      </div>
    </div>
  );
};
