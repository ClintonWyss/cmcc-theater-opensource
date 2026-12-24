import React from "react";
import { Archive, CheckCircle2, FileCode2, Gauge, Radio } from "lucide-react";
import type { OverviewData } from "../types";
import { formatRelativeAge } from "../api";
import { TopologyGraph } from "../components/TopologyGraph";
import { ApiBudgetChart, JobsTrendChart } from "../components/TelemetryCharts";

interface Props {
  data: OverviewData;
}

const PROBE_KEY_LABELS: Record<string, string> = {
  casx_health: "片库整理核心服务",
  ft_webdav: "播放器只读目录入口",
  ipv6_tls: "外网加密访问通道",
  playback_302: "云盘直连看片实测",
};

const TIER_LABEL: Record<string, string> = {
  P0: "紧急",
  P1: "注意",
  P2: "提醒",
};

export const OverviewPage: React.FC<Props> = ({ data }) => {
  const kpis = [
    {
      label: "影片库已同步数量",
      value: data.strm_publish.total_strm.toLocaleString(),
      sub: `含 ${data.strm_publish.placeholders} 集未播预告 · ${data.strm_publish_paused ? "影片库更新同步已暂停保护" : "影片库更新同步正常"}`,
      status: data.strm_publish_paused ? "error" : "ok",
      icon: FileCode2,
    },
    {
      label: "播放线路自动检测",
      value: data.p0_probe.latency_ms > 0 ? `${data.p0_probe.latency_ms} ms` : "--",
      sub:
        data.p0_probe.checked_at > 0
          ? `${formatRelativeAge(data.p0_probe.checked_at)}检测可正常看片 · 零占家庭上传`
          : "暂无检测记录 · 等待首次自动检测",
      status: data.p0_probe.ok ? "ok" : data.p0_probe.checked_at > 0 ? "error" : "warn",
      icon: Gauge,
    },
    {
      label: "30 天片库可播抽测",
      value: `${data.content_audit.coverage_pct.toFixed(1)}%`,
      sub:
        data.content_audit.audited_total > 0
          ? `已抽测 ${data.content_audit.audited_total.toLocaleString()} 部 · ${data.content_audit.restricted_count} 部待自动换源`
          : "尚无片库可播抽测记录",
      status:
        data.content_audit.audited_total === 0 || data.content_audit.restricted_count > 10 ? "warn" : "ok",
      icon: CheckCircle2,
    },
    {
      label: "配置与数据加密备份",
      value: `${data.backup.size_mb.toFixed(2)} MB`,
      sub:
        data.backup.last_export_at > 0
          ? `${data.backup.cipher} · ${formatRelativeAge(data.backup.last_export_at)}备份`
          : `${data.backup.cipher} · 暂无备份记录`,
      status: data.backup.last_export_at > 0 ? "ok" : "warn",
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
              <div className="mt-1 truncate text-[11px] text-zinc-500 tabular-nums">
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

      {/* Playback probe detail + Local reminders strip */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        <div className="rounded-lg border border-hairline bg-surface-1 p-4 xl:col-span-5">
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-zinc-100">播放线路自动检测（能否正常看片）</h3>
            <span className="text-[11px] text-zinc-500">每 5 分钟自动检查</span>
          </div>
          <div className="space-y-2">
            {Object.keys(data.p0_probe.checks).length === 0 ? (
              <div className="rounded border border-hairline bg-carbon px-3 py-4 text-center text-xs text-zinc-500">
                暂无线路检测明细，等待下一次自动检测。
              </div>
            ) : (
              Object.entries(data.p0_probe.checks).map(([key, chk]) => (
                <div
                  key={key}
                  className="flex items-center justify-between gap-3 rounded border border-hairline bg-carbon px-3 py-2"
                >
                  <div className="flex items-center gap-2">
                    <span
                      className={`h-1.5 w-1.5 shrink-0 rounded-full ${chk.ok ? "bg-emerald-500" : "bg-red-500"}`}
                    />
                    <span className="text-xs text-zinc-200">{PROBE_KEY_LABELS[key] || key}</span>
                  </div>
                  <span className="truncate text-[11px] text-zinc-400">{chk.detail}</span>
                </div>
              ))
            )}
          </div>
        </div>

        <div className="rounded-lg border border-hairline bg-surface-1 p-4 xl:col-span-7">
          <div className="mb-3 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Radio className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
              <h3 className="text-sm font-semibold text-zinc-100">近期系统提醒记录</h3>
            </div>
            <span className="text-[11px] text-zinc-500">
              仅存于本机，不泄露外部通知密码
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
                      className={`shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-medium ${
                        evt.tier === "P0"
                          ? "border-red-500/35 bg-red-500/10 text-red-400"
                          : evt.tier === "P1"
                            ? "border-amber-500/35 bg-amber-500/10 text-amber-400"
                            : "border-zinc-700 bg-zinc-800/80 text-zinc-400"
                      }`}
                    >
                      {TIER_LABEL[evt.tier] || evt.tier}
                    </span>
                    <span className="truncate text-zinc-300">{evt.title}</span>
                  </div>
                  <div className="flex shrink-0 items-center gap-2 text-[11px] text-zinc-500 tabular-nums">
                    <span>{formatRelativeAge(evt.created_at)}</span>
                    <span className={evt.acked ? "text-emerald-400" : "text-amber-400"}>
                      {evt.acked ? "已处理" : "待查看"}
                    </span>
                  </div>
                </div>
              ))
            ) : (
              <div className="rounded border border-hairline bg-carbon px-4 py-6 text-center text-xs text-zinc-500">
                近期没有异常提醒，系统平稳运行中
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
