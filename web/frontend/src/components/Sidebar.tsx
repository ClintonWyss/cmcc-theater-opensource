import React from "react";
import { Activity, Film, Network, ShieldCheck, Sliders, type LucideIcon } from "lucide-react";

export type NavTab = "overview" | "media" | "health" | "config";

interface Props {
  activeTab: NavTab;
  onSelect: (tab: NavTab) => void;
  mvEndpoint?: string;
  davEndpoint?: string;
  writesEnabled: boolean;
}

const NAV_ITEMS: Array<{ id: NavTab; label: string; sub: string; icon: LucideIcon }> = [
  { id: "overview", label: "总览与链路拓扑", sub: "Overview & 302 Mesh", icon: Network },
  { id: "media", label: "影视任务与海报中心", sub: "Media & Relay Wall", icon: Film },
  { id: "health", label: "50 项巡检与作业台账", sub: "Health Matrix & Jobs", icon: ShieldCheck },
  { id: "config", label: "网关与环境配置台", sub: "Env & Nginx Gateway", icon: Sliders },
];

export const Sidebar: React.FC<Props> = ({
  activeTab,
  onSelect,
  mvEndpoint,
  davEndpoint,
  writesEnabled,
}) => {
  return (
    <aside className="flex w-60 shrink-0 flex-col border-r border-hairline bg-surface-1">
      <div className="flex h-14 items-center gap-2.5 border-b border-hairline px-4">
        <div className="flex h-7 w-7 items-center justify-center rounded border border-zinc-700 bg-surface-2 text-zinc-100">
          <svg viewBox="0 0 24 24" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="1.5">
            <rect x="3" y="4" width="18" height="16" rx="2" />
            <path d="M7 4v16M17 4v16M3 9h4M17 9h4M3 15h4M17 15h4" />
            <polygon points="10.5,9.5 14.5,12 10.5,14.5" fill="currentColor" stroke="none" />
          </svg>
        </div>
        <div className="min-w-0">
          <div className="truncate text-[13px] font-semibold tracking-tight text-zinc-100">
            CMCC Theater
          </div>
          <div className="font-mono text-[10px] tracking-wider text-zinc-500">
            CONTROL DECK v2.0
          </div>
        </div>
      </div>

      <nav className="flex-1 space-y-1 p-3" aria-label="主导航">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = activeTab === item.id;
          return (
            <button
              key={item.id}
              type="button"
              data-testid={`nav-${item.id}`}
              onClick={() => onSelect(item.id)}
              className={`group relative flex w-full items-center gap-3 rounded-md px-3 py-2.5 text-left transition ${
                active
                  ? "border border-zinc-700/80 bg-surface-2 text-zinc-50"
                  : "border border-transparent text-zinc-400 hover:bg-surface-2/60 hover:text-zinc-200"
              }`}
            >
              {active && (
                <span className="absolute left-0 top-2 bottom-2 w-0.5 rounded-r bg-emerald-500" />
              )}
              <Icon
                className={`h-4 w-4 shrink-0 ${active ? "text-emerald-400" : "text-zinc-500 group-hover:text-zinc-300"}`}
                strokeWidth={1.5}
              />
              <div className="min-w-0">
                <div className="truncate text-[13px] font-medium leading-tight">{item.label}</div>
                <div className="truncate font-mono text-[10px] text-zinc-500">{item.sub}</div>
              </div>
            </button>
          );
        })}
      </nav>

      <div className="space-y-3 border-t border-hairline p-4">
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-zinc-500">
            <Activity className="h-3 w-3" strokeWidth={1.5} />
            <span>公网收口端点</span>
          </div>
          <div className="space-y-1 rounded border border-hairline bg-carbon px-2.5 py-2 font-mono text-[11px] tabular-nums">
            <div className="flex items-center justify-between text-zinc-400">
              <span>302</span>
              <span className="truncate text-zinc-200">{mvEndpoint || "mv.example.com:8443"}</span>
            </div>
            <div className="flex items-center justify-between text-zinc-400">
              <span>DAV</span>
              <span className="truncate text-zinc-200">{davEndpoint || "dav.example.com:8443"}</span>
            </div>
          </div>
        </div>

        <div className="rounded border border-hairline bg-carbon px-2.5 py-2">
          <div className="mb-1.5 flex items-center justify-between font-mono text-[10px] uppercase tracking-wider text-zinc-500">
            <span>退出码契约</span>
            <span className={writesEnabled ? "text-emerald-400" : "text-amber-400"}>
              {writesEnabled ? "RW READY" : "RO LOCKED"}
            </span>
          </div>
          <div className="grid grid-cols-3 gap-1 font-mono text-[10px] tabular-nums">
            <span className="text-emerald-400">0 成功</span>
            <span className="text-amber-400">2 发现</span>
            <span className="text-amber-400">75 锁忙</span>
            <span className="text-red-400">1 失败</span>
            <span className="text-red-400">78 门禁</span>
            <span className="text-red-400">124 超时</span>
          </div>
        </div>
      </div>
    </aside>
  );
};
