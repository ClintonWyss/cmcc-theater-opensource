import React from "react";
import type { OverviewData } from "../types";

interface ApiGaugeProps {
  budget: OverviewData["api139_budget"];
}

const CALLER_LABEL_MAP: Record<string, string> = {
  watchdog: "追更剧集检查",
  snapshot139: "云盘目录核对",
  multisrc: "失效片源换源",
  dl302_probe: "播放线路抽测",
  relay_upload: "影片上传校验",
};

export const ApiBudgetChart: React.FC<ApiGaugeProps> = ({ budget }) => {
  const usedPct = Math.min(100, Math.max(0, budget.percent));
  const remainPct = Math.max(0, 100 - usedPct);
  const remainCalls = Math.max(0, budget.limit - budget.used);
  const r = 42;
  const circ = 2 * Math.PI * r;
  const dash = circ * (remainPct / 100);
  const strokeColor = usedPct >= 90 ? "#EF4444" : usedPct >= 70 ? "#F59E0B" : "#10B981";

  const callers = Object.entries(budget.by_caller || {}).sort((a, b) => b[1] - a[1]);
  const maxHourly = Math.max(1, ...budget.hourly_series.map((h) => h.calls));

  return (
    <div className="rounded-lg border border-hairline bg-surface-1 p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-zinc-100">今日云盘剩余调用额度</h3>
          <p className="mt-0.5 text-xs text-zinc-500">
            只看本地统计、绝不额外耗额度（用超 70% 自动放慢刷新防限流）
          </p>
        </div>
        <span className="shrink-0 rounded border border-hairline bg-carbon px-2 py-0.5 font-mono text-[11px] text-zinc-300 tabular-nums">
          上限 {budget.limit.toLocaleString()} 次/天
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
              fontSize="16"
              fontWeight="600"
              fontFamily="JetBrains Mono, monospace"
            >
              {remainPct.toFixed(1)}%
            </text>
            <text
              x="55"
              y="68"
              textAnchor="middle"
              fill="#A1A1AA"
              fontSize="9"
              fontFamily="Inter, PingFang SC, sans-serif"
            >
              剩余 {remainCalls.toLocaleString()} 次
            </text>
          </svg>
        </div>

        {/* Caller breakdown & hourly sparkbar */}
        <div className="flex flex-col justify-between gap-2.5 sm:col-span-8">
          <div className="space-y-1.5">
            {callers.length > 0 ? (
              callers.slice(0, 5).map(([caller, count]) => {
                const share = budget.used > 0 ? (count / budget.used) * 100 : 0;
                const displayCaller = CALLER_LABEL_MAP[caller] || caller;
                return (
                  <div key={caller} className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] tabular-nums">
                      <span className="text-zinc-300">{displayCaller}</span>
                      <span className="font-mono text-zinc-400">
                        {count.toLocaleString()} 次 ({share.toFixed(0)}%)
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
              <div className="rounded border border-hairline bg-carbon px-3 py-4 text-center text-xs text-zinc-500">
                今日暂无调用消耗明细
              </div>
            )}
          </div>

          {budget.hourly_series.length > 0 && (
            <div>
              <div className="mb-1 flex items-center justify-between text-[10px] text-zinc-500">
                <span>近 24 小时每小时调用次数</span>
                <span className="font-mono tabular-nums">峰值 {maxHourly} 次/小时</span>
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
    <div className="rounded-lg border border-hairline bg-surface-1 p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-zinc-100">近 24 小时自动任务运行情况</h3>
          <p className="mt-0.5 text-xs text-zinc-500">
            汇总过去一天自动维护与追更结果，区分正常、待处理提醒与异常
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2.5 font-mono text-[11px] tabular-nums">
          <span className="text-emerald-400">{summary.success_rate.toFixed(1)}% 正常</span>
          <span className="text-zinc-500">共 {summary.total} 次</span>
        </div>
      </div>

      <div className="rounded-md border border-hairline bg-carbon p-3">
        <svg viewBox="0 0 560 140" className="h-32 w-full" role="img" aria-label="近 24 小时自动任务运行趋势图">
          {[32, 72, 112].map((y) => (
            <line key={y} x1="16" y1={y} x2="544" y2={y} stroke="#18181B" strokeWidth="1" />
          ))}

          {hourly.map((h, i) => {
            const slotW = 528 / Math.max(1, hourly.length);
            const x = 16 + i * slotW + 3;
            const w = Math.max(6, slotW - 6);
            const okH = (h.ok / maxBar) * 82;
            const findH = (h.finding / maxBar) * 82;
            const errH = (h.error / maxBar) * 82;
            const base = 114;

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
                    y="132"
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

      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 text-[11px] text-zinc-400 tabular-nums">
        <div className="flex items-center gap-4">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-emerald-500/70" />
            <span>执行成功 ({summary.ok})</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-amber-500/85" />
            <span>查出待处理项 ({summary.finding})</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm bg-red-500/90" />
            <span>出错或超时 ({summary.failed + summary.timeout})</span>
          </span>
        </div>
        <span className="font-mono text-zinc-500">白线：平均耗时（最长 {maxSec.toFixed(0)} 秒）</span>
      </div>
    </div>
  );
};
