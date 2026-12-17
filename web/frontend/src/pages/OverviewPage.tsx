import React from "react";
import { Archive, CheckCircle2, FileCode2, Gauge, Radio } from "lucide-react";
import type { OverviewData } from "../types";
import { formatRelativeAge } from "../api";
import { TopologyGraph } from "../components/TopologyGraph";
import { ApiBudgetChart, JobsTrendChart } from "../components/TelemetryCharts";

interface Props {
  data: OverviewData;
}

export const OverviewPage: React.FC<Props> = ({ data }) => {
  const kpis = [
    {
      label: "已发布双缓冲 STRM",
      value: data.strm_publish.total_strm.toLocaleString(),
      sub: `前瞻占位 ${data.strm_publish.placeholders} · 签名 ${data.strm_publish.struct_signature || "--"}`,
      status: data.strm_publish_paused ? "error" : "ok",
      icon: FileCode2,
    },
    {
      label: "P0 302 Range 206 探活",
      value: data.p0_probe.latency_ms > 0 ? `${data.p0_probe.latency_ms} ms` : "--",
      sub: `最近探活 ${formatRelativeAge(data.p0_probe.checked_at)} · 0 B/s 家庭上行`,
      status: data.p0_probe.ok ? "ok" : "error",
      icon: Gauge,
    },
    {
      label: "30d 内容轮检覆盖率",
      value: `${data.content_audit.coverage_pct.toFixed(1)}%`,
      sub: `已验真 ${data.content_audit.audited_total.toLocaleString()} · 受限指纹 ${data.content_audit.restricted_count}`,
      status: data.content_audit.restricted_count > 10 ? "warn" : "ok",
      icon: CheckCircle2,
    },
    {
      label: "零私钥 age 加密灾备",
      value: `${data.backup.size_mb.toFixed(2)} MB`,
      sub: `${data.backup.cipher} · ${formatRelativeAge(data.backup.last_export_at)}`,
      status: "ok",
      icon: Archive,
    },
  ];

  return (
    <div className="space-y-4">
      {/* KPI strip */}
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-4">
        {kpis.map((kpi) => {
          const Icon = kpi.icon;
          const dotColor =
            kpi.status === "error"
              ? "bg-red-500"
              : kpi.status === "warn"
                ? "bg-amber-500"
                : "bg-emerald-500";
          return (
            <div
              key={kpi.label}
              className="rounded-lg border border-hairline bg-surface-1 px-4 py-3 transition hover:border-zinc-700"
            >
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-zinc-400">{kpi.label}</span>
                <div className="flex items-center gap-2">
                  <span className={`h-1.5 w-1.5 rounded-full ${dotColor}`} />
                  <Icon className="h-4 w-4 text-zinc-500" strokeWidth={1.5} />
                </div>
              </div>
              <div className="mt-1.5 font-mono text-2xl font-semibold tracking-tight text-zinc-50 tabular-nums">
                {kpi.value}
              </div>
              <div className="mt-1 truncate font-mono text-[11px] text-zinc-500 tabular-nums">
                {kpi.sub}
              </div>
            </div>
          );
        })}
      </div>

      {/* Animated SVG Topology */}
      <TopologyGraph
        nodes={data.topology.nodes}
        mvEndpoint={data.topology.mv_endpoint}
        davEndpoint={data.topology.dav_endpoint}
        latencyMs={data.p0_probe.latency_ms}
        pilotEnabled={data.pilot_enabled}
      />

      {/* Telemetry charts row */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <ApiBudgetChart budget={data.api139_budget} />
        <JobsTrendChart hourly={data.jobs_hourly} summary={data.jobs_summary} />
      </div>

      {/* P0 probe detail + Local Outbox strip */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <div className="rounded-lg border border-hairline bg-surface-1 p-5 xl:col-span-5">
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-zinc-100">5 分钟 P0 核心探针明细</h3>
            <span className="font-mono text-[10px] text-zinc-500">_fill/p0_probe_state.json</span>
          </div>
          <div className="space-y-2">
            {Object.entries(data.p0_probe.checks).map(([key, chk]) => (
              <div
                key={key}
                className="flex items-center justify-between gap-3 rounded border border-hairline bg-carbon px-3 py-2"
              >
                <div className="flex items-center gap-2">
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${chk.ok ? "bg-emerald-500" : "bg-red-500"}`}
                  />
                  <span className="font-mono text-xs text-zinc-200">{key}</span>
                </div>
                <span className="truncate font-mono text-[11px] text-zinc-400">{chk.detail}</span>
              </div>
            ))}
          </div>
        </div>

        <div className="rounded-lg border border-hairline bg-surface-1 p-5 xl:col-span-7">
          <div className="mb-3 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Radio className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
              <h3 className="text-sm font-semibold text-zinc-100">本地告警发件箱 (零外部凭据隔离)</h3>
            </div>
            <span className="font-mono text-[10px] text-zinc-500">
              _fill/personal_feishu_outbox.json
            </span>
          </div>
          <div className="space-y-2">
            {data.outbox.length > 0 ? (
              data.outbox.map((evt) => (
                <div
                  key={evt.id}
                  className="flex items-center justify-between gap-3 rounded border border-hairline bg-carbon px-3 py-2 text-xs"
                >
                  <div className="flex min-w-0 items-center gap-2.5">
                    <span
                      className={`shrink-0 rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium ${
                        evt.tier === "P0"
                          ? "border-red-500/35 bg-red-500/10 text-red-400"
                          : evt.tier === "P1"
                            ? "border-amber-500/35 bg-amber-500/10 text-amber-400"
                            : "border-zinc-700 bg-zinc-800/80 text-zinc-400"
                      }`}
                    >
                      {evt.tier}
                    </span>
                    <span className="truncate text-zinc-300">{evt.title}</span>
                  </div>
                  <div className="flex shrink-0 items-center gap-2 font-mono text-[11px] text-zinc-500 tabular-nums">
                    <span>{formatRelativeAge(evt.created_at)}</span>
                    <span className={evt.acked ? "text-emerald-400" : "text-amber-400"}>
                      {evt.acked ? "ACKED" : "PENDING"}
                    </span>
                  </div>
                </div>
              ))
            ) : (
              <div className="rounded border border-hairline bg-carbon px-4 py-6 text-center font-mono text-xs text-zinc-500">
                发件箱为空，当前系统运行静默正常
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
