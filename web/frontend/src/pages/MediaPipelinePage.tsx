import React, { useState } from "react";
import { ArrowUpRight, Layers, Play, Plus, Radio, Search, UploadCloud } from "lucide-react";
import type { ActionResult, MediaItem, MediaPipelineData } from "../types";
import { PosterArt } from "../components/PosterArt";

interface Props {
  data: MediaPipelineData;
  writesEnabled: boolean;
  busyAction: string | null;
  onVodAction: (payload: {
    action: "search" | "delete" | "enqueue";
    title: string;
    media_type: "movie" | "tv" | "anime";
    priority: "normal" | "high";
  }) => Promise<ActionResult | void>;
  onStrmPublish: () => Promise<void>;
  onRelayRun: (dryRun: boolean) => Promise<void>;
  onPilotToggle: (enabled: boolean) => Promise<void>;
}

const STATUS_FILTERS: Array<{ id: string; label: string }> = [
  { id: "all", label: "全部片库" },
  { id: "airing", label: "追更中" },
  { id: "relaying", label: "三盘中转" },
  { id: "stalled", label: "缺集/换源" },
  { id: "completed", label: "已完结验真" },
];

const STATUS_BADGE: Record<MediaItem["status"], { label: string; cls: string }> = {
  airing: { label: "AIRING", cls: "border-emerald-500/35 bg-emerald-500/15 text-emerald-300" },
  completed: { label: "VERIFIED", cls: "border-zinc-600/60 bg-zinc-900/80 text-zinc-200" },
  relaying: { label: "RELAYING", cls: "border-amber-500/35 bg-amber-500/15 text-amber-300" },
  stalled: { label: "GAP QUEUED", cls: "border-red-500/35 bg-red-500/15 text-red-300" },
  archived: { label: "ARCHIVED", cls: "border-zinc-700 bg-zinc-900/80 text-zinc-400" },
};

export const MediaPipelinePage: React.FC<Props> = ({
  data,
  writesEnabled,
  busyAction,
  onVodAction,
  onStrmPublish,
  onRelayRun,
  onPilotToggle,
}) => {
  const [filter, setFilter] = useState("all");
  const [vodTitle, setVodTitle] = useState("");
  const [vodType, setVodType] = useState<"movie" | "tv" | "anime">("tv");
  const [vodPriority, setVodPriority] = useState<"normal" | "high">("high");

  const filtered = data.media_items.filter((m) => (filter === "all" ? true : m.status === filter));

  const submitVod = async (action: "search" | "enqueue") => {
    if (!vodTitle.trim()) return;
    await onVodAction({
      action,
      title: vodTitle.trim(),
      media_type: vodType,
      priority: vodPriority,
    });
    if (action === "enqueue") {
      setVodTitle("");
    }
  };

  return (
    <div className="space-y-5">
      {/* Top Controlled Ops & VOD Enqueue Deck */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <div className="rounded-lg border border-hairline bg-surface-1 p-5 xl:col-span-7">
          <div className="mb-3 flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold text-zinc-100">点播搜源与三盘入队 (ft_feishu_vod --stdin-json)</h2>
              <p className="mt-0.5 text-xs text-zinc-500">
                所有参数以 JSON stdin + shell=False 传入，遵守 _fill/writer.lock 串行门禁
              </p>
            </div>
            <span className="font-mono text-[10px] text-zinc-500">STDIN-JSON CONTRACT</span>
          </div>

          <div className="flex flex-wrap items-center gap-2 xl:flex-nowrap">
            <input
              type="text"
              data-testid="vod-title-input"
              value={vodTitle}
              onChange={(e) => setVodTitle(e.target.value)}
              placeholder="输入片名，例如：星海漫游纪元 2026"
              className="min-w-[150px] flex-1 rounded-md border border-hairline bg-carbon px-2.5 py-2 text-xs text-zinc-100 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
            <select
              value={vodType}
              onChange={(e) => setVodType(e.target.value as "movie" | "tv" | "anime")}
              className="shrink-0 rounded-md border border-hairline bg-carbon px-2 py-2 font-mono text-xs text-zinc-200 outline-none"
            >
              <option value="tv">TV 剧集</option>
              <option value="movie">MOVIE 电影</option>
              <option value="anime">ANIME 动漫</option>
            </select>
            <select
              value={vodPriority}
              onChange={(e) => setVodPriority(e.target.value as "normal" | "high")}
              className="shrink-0 rounded-md border border-hairline bg-carbon px-2 py-2 font-mono text-xs text-zinc-200 outline-none"
            >
              <option value="high">HIGH 插队</option>
              <option value="normal">NORMAL 常规</option>
            </select>
            <button
              type="button"
              data-testid="vod-search-btn"
              disabled={!vodTitle.trim() || busyAction !== null}
              onClick={() => submitVod("search")}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-hairline bg-surface-2 px-2.5 py-2 text-xs font-medium text-zinc-200 transition hover:border-zinc-600 hover:text-white disabled:opacity-45"
            >
              <Search className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>搜源预演</span>
            </button>
            <button
              type="button"
              data-testid="vod-enqueue-btn"
              disabled={!vodTitle.trim() || !writesEnabled || busyAction !== null}
              onClick={() => submitVod("enqueue")}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-emerald-500/35 bg-emerald-500/15 px-2.5 py-2 text-xs font-medium text-emerald-300 transition hover:bg-emerald-500/25 disabled:opacity-45"
            >
              <Plus className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span>点播入队</span>
            </button>
          </div>
        </div>

        {/* Controlled pipeline action buttons */}
        <div className="rounded-lg border border-hairline bg-surface-1 p-5 xl:col-span-5">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-zinc-100">受控流水线操作</h2>
            <span className="font-mono text-[10px] text-zinc-500">WRITER.LOCK SERIALIZED</span>
          </div>
          <div className="grid grid-cols-3 gap-2.5">
            <button
              type="button"
              data-testid="action-strm-publish"
              disabled={!writesEnabled || busyAction !== null}
              onClick={onStrmPublish}
              className="flex flex-col items-start gap-1.5 rounded-md border border-hairline bg-carbon p-3 text-left transition hover:border-zinc-600 hover:bg-surface-2 disabled:opacity-45"
            >
              <Layers className="h-4 w-4 text-emerald-400" strokeWidth={1.5} />
              <div className="text-xs font-medium text-zinc-200">STRM 增量发布</div>
              <div className="font-mono text-[10px] text-zinc-500">ft_strm_publish</div>
            </button>

            <button
              type="button"
              data-testid="action-relay-run"
              disabled={!writesEnabled || busyAction !== null}
              onClick={() => onRelayRun(false)}
              className="flex flex-col items-start gap-1.5 rounded-md border border-hairline bg-carbon p-3 text-left transition hover:border-zinc-600 hover:bg-surface-2 disabled:opacity-45"
            >
              <UploadCloud className="h-4 w-4 text-amber-400" strokeWidth={1.5} />
              <div className="text-xs font-medium text-zinc-200">触发三盘中转</div>
              <div className="font-mono text-[10px] text-zinc-500">ft_relay_pipeline</div>
            </button>

            <button
              type="button"
              data-testid="action-pilot-toggle"
              disabled={!writesEnabled || busyAction !== null}
              onClick={() => onPilotToggle(!data.pilot_enabled)}
              className={`flex flex-col items-start gap-1.5 rounded-md border p-3 text-left transition disabled:opacity-45 ${
                data.pilot_enabled
                  ? "border-emerald-500/35 bg-emerald-500/10 hover:bg-emerald-500/15"
                  : "border-hairline bg-carbon hover:border-zinc-600"
              }`}
            >
              <Radio
                className={`h-4 w-4 ${data.pilot_enabled ? "text-emerald-400" : "text-zinc-500"}`}
                strokeWidth={1.5}
              />
              <div className="text-xs font-medium text-zinc-200">
                /pilot/ {data.pilot_enabled ? "运行中" : "已停用"}
              </div>
              <div className="font-mono text-[10px] text-zinc-500">ft_playback_pilot</div>
            </button>
          </div>
        </div>
      </div>

      {/* 2:3 Cinema Poster Card Wall */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">影视任务与海报中心 (2:3 编排视图)</h2>
            <p className="mt-0.5 text-xs text-zinc-500">
              聚合 task_lifecycle.json、relay_queue.json 与 content_audit.json · 共 {data.strm_total.toLocaleString()} 条 STRM
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {STATUS_FILTERS.map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setFilter(f.id)}
                className={`rounded border px-2.5 py-1 text-xs transition ${
                  filter === f.id
                    ? "border-zinc-600 bg-surface-2 text-zinc-100"
                    : "border-hairline bg-carbon text-zinc-400 hover:text-zinc-200"
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>

        <div
          data-testid="poster-wall"
          className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4"
        >
          {filtered.map((item) => {
            const pct =
              item.episodes_total > 0
                ? Math.min(100, Math.round((item.episodes_done / item.episodes_total) * 100))
                : 100;
            const badge = STATUS_BADGE[item.status] || STATUS_BADGE.completed;
            return (
              <div
                key={item.id}
                className="group overflow-hidden rounded-lg border border-hairline bg-carbon transition hover:border-zinc-600"
              >
                <div className="relative aspect-[2/3] w-full overflow-hidden">
                  <PosterArt item={item} />

                  {/* Top-left glass badge: resolution */}
                  <div className="absolute left-2.5 top-2.5 rounded border border-white/15 bg-black/60 px-2 py-0.5 font-mono text-[10px] font-medium text-zinc-100 backdrop-blur-md">
                    {item.resolution}
                  </div>

                  {/* Top-right glass badge: status */}
                  <div
                    className={`absolute right-2.5 top-2.5 rounded border px-2 py-0.5 font-mono text-[10px] font-medium backdrop-blur-md ${badge.cls}`}
                  >
                    {badge.label}
                  </div>

                  {/* Bottom glass progress strip */}
                  <div className="absolute inset-x-2.5 bottom-2.5 rounded border border-white/10 bg-black/70 px-2.5 py-2 backdrop-blur-md">
                    <div className="flex items-center justify-between font-mono text-[10px] tabular-nums">
                      <span className="text-zinc-300">{item.source}</span>
                      <span className="text-zinc-200">
                        {item.episodes_total > 1
                          ? `E${String(item.episodes_done).padStart(2, "0")}/${String(item.episodes_total).padStart(2, "0")}`
                          : "FEATURE"}
                      </span>
                    </div>
                    <div className="mt-1.5 h-1 w-full overflow-hidden rounded-full bg-zinc-800">
                      <div
                        className={`h-full rounded-full ${
                          item.status === "stalled"
                            ? "bg-red-500"
                            : item.status === "relaying"
                              ? "bg-amber-500"
                              : "bg-emerald-500"
                        }`}
                        style={{ width: `${pct}%` }}
                      />
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Multi-Cloud Relay Queue Table */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-5">
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Play className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
            <h3 className="text-sm font-semibold text-zinc-100">三盘补源与受控中转队列</h3>
          </div>
          <span className="font-mono text-[11px] text-zinc-500 tabular-nums">
            {data.relay_queue.length} ACTIVE ITEMS · 100 MiB CHUNK VERIFIED
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-hairline font-mono text-[10px] uppercase tracking-wider text-zinc-500">
                <th className="py-2.5 pr-4">JOB ID</th>
                <th className="py-2.5 pr-4">片名与集数范围</th>
                <th className="py-2.5 pr-4">路由路径</th>
                <th className="py-2.5 pr-4">优先级</th>
                <th className="py-2.5 pr-4">体积</th>
                <th className="py-2.5 pr-4">进度</th>
                <th className="py-2.5 text-right">状态</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline/70">
              {data.relay_queue.map((q) => (
                <tr key={q.job_id} className="hover:bg-surface-2/40">
                  <td className="py-2.5 pr-4 font-mono text-zinc-400">{q.job_id}</td>
                  <td className="py-2.5 pr-4 font-medium text-zinc-200">{q.title}</td>
                  <td className="py-2.5 pr-4 font-mono text-[11px] text-zinc-400">
                    <span className="inline-flex items-center gap-1">
                      <span>{q.provider}</span>
                      <ArrowUpRight className="h-3 w-3 text-zinc-600" strokeWidth={1.5} />
                    </span>
                  </td>
                  <td className="py-2.5 pr-4 font-mono text-[11px]">
                    <span
                      className={`rounded border px-1.5 py-0.5 uppercase ${
                        q.priority === "high"
                          ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                          : "border-zinc-700 bg-zinc-800/70 text-zinc-400"
                      }`}
                    >
                      {q.priority}
                    </span>
                  </td>
                  <td className="py-2.5 pr-4 font-mono text-zinc-300 tabular-nums">
                    {q.size_gb.toFixed(1)} GB
                  </td>
                  <td className="py-2.5 pr-4">
                    <div className="flex items-center gap-2">
                      <div className="h-1.5 w-20 overflow-hidden rounded-full bg-zinc-800">
                        <div
                          className="h-full rounded-full bg-emerald-500"
                          style={{ width: `${q.progress_pct}%` }}
                        />
                      </div>
                      <span className="font-mono text-[11px] text-zinc-400 tabular-nums">
                        {q.progress_pct}%
                      </span>
                    </div>
                  </td>
                  <td className="py-2.5 text-right font-mono text-[11px] uppercase text-zinc-300">
                    {q.status}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
