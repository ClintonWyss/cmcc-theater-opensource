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
  const online = overview ? overview.system_online : null;
  const latency = overview?.p0_probe.latency_ms ?? 0;
  const p0Ok = overview ? overview.p0_probe.ok : null;
  const budgetUsed = overview?.api139_budget.used ?? 0;
  const budgetLimit = overview?.api139_budget.limit ?? 15000;
  const budgetRemain = Math.max(0, budgetLimit - budgetUsed);
  const budgetPct = overview?.api139_budget.percent ?? 0;

  const budgetColor =
    budgetPct >= 90 ? "text-red-400" : budgetPct >= 70 ? "text-amber-400" : "text-emerald-400";

  return (
    <header className="sticky top-0 z-30 flex h-14 items-center justify-between border-b border-hairline bg-carbon/90 px-6 backdrop-blur-md">
      <div className="flex items-center gap-3">
        <div className="flex items-center gap-2 rounded border border-hairline bg-surface-1 px-2.5 py-1">
          <span
            className={`h-2 w-2 rounded-full ${
              online === null ? "bg-zinc-500" : online ? "bg-emerald-500" : "bg-red-500"
            }`}
          />
          <span className="text-[11px] font-medium text-zinc-200">
            {online === null ? "状态加载中" : online ? "系统运行正常" : "检测到异常"}
          </span>
        </div>

        <div
          className="hidden items-center gap-2 rounded border border-hairline bg-surface-1 px-2.5 py-1 md:flex"
          title="每 5 分钟自动检测能否正常看片"
        >
          <Activity className="h-3.5 w-3.5 text-zinc-400" strokeWidth={1.5} />
          <span className="text-[11px] text-zinc-400">播放线路检测</span>
          <span
            className={`font-mono text-[11px] font-medium tabular-nums ${
              p0Ok === null ? "text-zinc-400" : p0Ok ? "text-emerald-400" : "text-red-400"
            }`}
          >
            {p0Ok === null
              ? "待检测"
              : p0Ok
                ? latency > 0
                  ? `正常 · ${latency} ms`
                  : "正常"
                : "异常"}
          </span>
        </div>

        <div
          className="hidden items-center gap-2 rounded border border-hairline bg-surface-1 px-2.5 py-1 lg:flex"
          title={`今日已用 ${budgetUsed.toLocaleString()} 次，上限 ${budgetLimit.toLocaleString()} 次`}
        >
          <Database className="h-3.5 w-3.5 text-zinc-400" strokeWidth={1.5} />
          <span className="text-[11px] text-zinc-400">今日云盘剩余调用额度</span>
          <span className={`font-mono text-[11px] font-medium tabular-nums ${budgetColor}`}>
            {budgetRemain.toLocaleString()} / {budgetLimit.toLocaleString()}
          </span>
          <div className="h-1.5 w-12 overflow-hidden rounded-full bg-zinc-800">
            <div
              className={`h-full rounded-full ${
                budgetPct >= 90 ? "bg-red-500" : budgetPct >= 70 ? "bg-amber-500" : "bg-emerald-500"
              }`}
              style={{ width: `${Math.min(100, Math.max(0, 100 - budgetPct))}%` }}
            />
          </div>
        </div>
      </div>

      <div className="flex items-center gap-2">
        {session.mode === "demo" && onToggleDemoBreaker && (
          <button
            type="button"
            data-testid="toggle-demo-breaker-btn"
            onClick={onToggleDemoBreaker}
            title="点此演示当影片异常减少时，自动暂停保护横幅的效果"
            className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] font-medium transition ${
              overview?.strm_publish_paused
                ? "border-red-500/40 bg-red-500/15 text-red-300 hover:bg-red-500/25"
                : "border-hairline bg-surface-1 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
            }`}
          >
            <ShieldAlert className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span>{overview?.strm_publish_paused ? "模拟保护生效中" : "模拟防误删暂停"}</span>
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
          <span>刷新状态</span>
        </button>

        <span
          data-testid="mode-badge"
          className={`rounded border px-2 py-1 text-[11px] font-medium ${
            session.mode === "demo"
              ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
              : "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
          }`}
        >
          {session.mode === "demo" ? "演示模式" : "运行模式"}
        </span>

        <button
          type="button"
          onClick={onLogout}
          title={`退出当前账号 (${session.username || "admin"})`}
          className="inline-flex items-center gap-1.5 rounded border border-hairline bg-surface-1 px-2.5 py-1 text-xs text-zinc-400 transition hover:border-zinc-700 hover:text-zinc-100"
        >
          <LogOut className="h-3.5 w-3.5" strokeWidth={1.5} />
          <span className="hidden sm:inline">{session.username || "admin"}</span>
        </button>
      </div>
    </header>
  );
};
