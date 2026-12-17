import React from "react";
import { Activity, Database, LogOut, RefreshCw, ShieldAlert } from "lucide-react";
import type { AuthSession, OverviewData } from "../types";

interface Props {
  session: AuthSession;
  overview: OverviewData | null;
  refreshing: boolean;
  onRefresh: () => void;
  onLogout: () => void;
  onToggleDemoBreaker?: () => void;
}

export const TopBar: React.FC<Props> = ({
  session,
  overview,
  refreshing,
  onRefresh,
  onLogout,
  onToggleDemoBreaker,
}) => {
  const online = overview ? overview.system_online : true;
  const latency = overview?.p0_probe.latency_ms ?? 0;
  const p0Ok = overview?.p0_probe.ok ?? true;
  const budgetUsed = overview?.api139_budget.used ?? 0;
  const budgetLimit = overview?.api139_budget.limit ?? 15000;
  const budgetPct = overview?.api139_budget.percent ?? 0;

  const budgetColor =
    budgetPct >= 90 ? "text-red-400" : budgetPct >= 70 ? "text-amber-400" : "text-emerald-400";

  return (
    <header className="sticky top-0 z-30 flex h-14 items-center justify-between border-b border-hairline bg-carbon/90 px-6 backdrop-blur-md">
      <div className="flex items-center gap-4">
        <div className="flex items-center gap-2 rounded border border-hairline bg-surface-1 px-2.5 py-1">
          <span
            className={`h-2 w-2 rounded-full ${
              online ? "bg-emerald-500" : "bg-red-500"
            }`}
          />
          <span className="font-mono text-[11px] font-medium uppercase tracking-wider text-zinc-200">
            {online ? "SYSTEM ONLINE" : "DEGRADED"}
          </span>
        </div>

        <div className="hidden items-center gap-2 rounded border border-hairline bg-surface-1 px-2.5 py-1 md:flex">
          <Activity className="h-3.5 w-3.5 text-zinc-400" strokeWidth={1.5} />
          <span className="text-[11px] text-zinc-400">P0 302 Range 206</span>
          <span
            className={`font-mono text-[11px] font-medium tabular-nums ${
              p0Ok ? "text-emerald-400" : "text-red-400"
            }`}
          >
            {latency > 0 ? `${latency} ms` : "--"}
          </span>
        </div>

        <div className="hidden items-center gap-2.5 rounded border border-hairline bg-surface-1 px-2.5 py-1 lg:flex">
          <Database className="h-3.5 w-3.5 text-zinc-400" strokeWidth={1.5} />
          <span className="text-[11px] text-zinc-400">139 API 配额</span>
          <span className={`font-mono text-[11px] font-medium tabular-nums ${budgetColor}`}>
            {budgetUsed.toLocaleString()} / {budgetLimit.toLocaleString()} ({budgetPct.toFixed(1)}%)
          </span>
          <div className="h-1.5 w-14 overflow-hidden rounded-full bg-zinc-800">
            <div
              className={`h-full rounded-full ${
                budgetPct >= 90 ? "bg-red-500" : budgetPct >= 70 ? "bg-amber-500" : "bg-emerald-500"
              }`}
              style={{ width: `${Math.min(100, budgetPct)}%` }}
            />
          </div>
        </div>
      </div>

      <div className="flex items-center gap-2.5">
        {session.mode === "demo" && onToggleDemoBreaker && (
          <button
            type="button"
            data-testid="toggle-demo-breaker-btn"
            onClick={onToggleDemoBreaker}
            title="模拟 _fill/strm_publish_paused.json 熔断横幅"
            className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] font-medium transition ${
              overview?.strm_publish_paused
                ? "border-red-500/40 bg-red-500/15 text-red-300 hover:bg-red-500/25"
                : "border-hairline bg-surface-1 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
            }`}
          >
            <ShieldAlert className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span>{overview?.strm_publish_paused ? "熔断演练中" : "熔断演练"}</span>
          </button>
        )}

        <button
          type="button"
          onClick={onRefresh}
          disabled={refreshing}
          className="inline-flex items-center gap-1.5 rounded border border-hairline bg-surface-1 px-2.5 py-1 text-xs text-zinc-300 transition hover:border-zinc-700 hover:bg-surface-2 hover:text-white disabled:opacity-50"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${refreshing ? "animate-spin text-emerald-400" : "text-zinc-400"}`}
            strokeWidth={1.5}
          />
          <span>刷新</span>
        </button>

        <span
          data-testid="mode-badge"
          className={`rounded border px-2 py-1 font-mono text-[10px] font-semibold uppercase tracking-widest ${
            session.mode === "demo"
              ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
              : "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
          }`}
        >
          {session.mode.toUpperCase()}
        </span>

        <button
          type="button"
          onClick={onLogout}
          title={`退出登录 (${session.username || "admin"})`}
          className="inline-flex items-center gap-1.5 rounded border border-hairline bg-surface-1 px-2.5 py-1 text-xs text-zinc-400 transition hover:border-zinc-700 hover:text-zinc-100"
        >
          <LogOut className="h-3.5 w-3.5" strokeWidth={1.5} />
          <span className="hidden sm:inline">{session.username || "admin"}</span>
        </button>
      </div>
    </header>
  );
};
