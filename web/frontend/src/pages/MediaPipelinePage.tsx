import React, { useMemo, useState } from "react";
import { ArrowUpRight, Play, Radio, Search, Terminal, UploadCloud } from "lucide-react";
import type { ActionResult, MediaItem, MediaPipelineData } from "../types";
import { PosterArt } from "../components/PosterArt";

interface Props {
  data: MediaPipelineData;
  busyAction: string | null;
  onVodSearch: (title: string) => Promise<ActionResult | void>;
  onRelayStatusCheck: () => Promise<void>;
}

const STATUS_LABELS: Record<string, string> = {
  all: "全部影片",
  airing: "正在追更",
  relaying: "上传同步中",
  stalled: "缺集待补",
  completed: "已完结可播",
  archived: "已归档",
};

const STATUS_BADGE: Record<MediaItem["status"], { label: string; cls: string }> = {
  airing: { label: "正在追更", cls: "border-emerald-500/35 bg-emerald-500/15 text-emerald-300" },
  completed: { label: "已验可播", cls: "border-zinc-600/60 bg-zinc-900/80 text-zinc-200" },
  relaying: { label: "上传同步中", cls: "border-amber-500/35 bg-amber-500/15 text-amber-300" },
  stalled: { label: "缺集待补", cls: "border-red-500/35 bg-red-500/15 text-red-300" },
  archived: { label: "已归档", cls: "border-zinc-700 bg-zinc-900/80 text-zinc-400" },
};

const QUEUE_STATUS_LABELS: Record<string, string> = {
  uploading: "正在上传",
  queued: "排队等待",
  verifying: "正在核对可播",
  done: "已完成",
  failed: "上传失败",
};

export const MediaPipelinePage: React.FC<Props> = ({
  data,
  busyAction,
  onVodSearch,
  onRelayStatusCheck,
}) => {
  const [filter, setFilter] = useState("all");
  const [vodTitle, setVodTitle] = useState("");

  const statusTabs = useMemo(() => {
    const available: readonly MediaItem["status"][] =
      data.available_statuses && data.available_statuses.length > 0
        ? data.available_statuses
        : data.mode === "demo"
          ? ["airing", "relaying", "stalled", "completed"]
          : [];
    const supported =
      data.mode === "live"
        ? available.filter((st) => data.media_items.some((m) => m.status === st))
        : available;
    return [
      { id: "all", label: STATUS_LABELS.all, count: data.media_items.length },
      ...supported.map((st) => ({
        id: st,
        label: STATUS_LABELS[st] || st,
        count: data.media_items.filter((m) => m.status === st).length,
      })),
    ];
  }, [data.available_statuses, data.media_items, data.mode]);

  const activeFilter = statusTabs.some((t) => t.id === filter) ? filter : "all";
  const filtered = data.media_items.filter((m) =>
    activeFilter === "all" ? true : m.status === activeFilter
  );

  const submitSearch = async () => {
    const title = vodTitle.trim();
    if (!title) return;
    try {
      await onVodSearch(title);
    } catch {
      // 搜索失败的提示已由上层统一展示，这里避免未处理的 Promise 拒绝
    }
  };

  return (
    <div className="space-y-4">
      {/* Top Safe Read-Only Search & Container/Host Ops Deck */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        <div className="rounded-lg border border-hairline bg-surface-1 p-4 xl:col-span-6">
          <div className="mb-3 flex items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-zinc-100">片源只读检索</h2>
              <p className="mt-0.5 text-xs text-zinc-500">
                查询本地找片搜索引擎（只读，不改动片库与云盘任务）
              </p>
            </div>
            <span className="shrink-0 rounded border border-hairline bg-carbon px-2 py-0.5 text-[10px] text-zinc-400">
              容器内实时可用
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap">
            <input
              type="text"
              data-testid="vod-title-input"
              value={vodTitle}
              onChange={(e) => setVodTitle(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  void submitSearch();
                }
              }}
              placeholder="输入想查询的片名，如：星海纪元 2026"
              className="min-w-[160px] flex-1 rounded-md border border-hairline bg-carbon px-2.5 py-2 text-xs text-zinc-100 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
            <button
              type="button"
              data-testid="vod-search-btn"
              disabled={!vodTitle.trim() || busyAction !== null}
              onClick={() => void submitSearch()}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-emerald-500/35 bg-emerald-500/15 px-3 py-2 text-xs font-medium text-emerald-300 transition hover:bg-emerald-500/25 disabled:opacity-45"
            >
              <Search className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>搜索片源</span>
            </button>
          </div>

          <div className="mt-3 rounded border border-hairline bg-carbon px-3 py-2 text-[11px] text-zinc-500">
            点播转存入库与删片回收需要宿主机片库数据库与云盘凭据，请在宿主机执行：
            <code className="ml-1 font-mono text-zinc-300">
              python3 scripts/ft_feishu_vod.py search "&lt;片名&gt;"
            </code>
          </div>
        </div>

        {/* Container-safe check + honest host CLI guidance */}
        <div className="rounded-lg border border-hairline bg-surface-1 p-4 xl:col-span-6">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-zinc-100">队列预检与宿主机运维边界</h2>
            <button
              type="button"
              data-testid="action-relay-status"
              disabled={busyAction !== null}
              onClick={() => void onRelayStatusCheck()}
              className="inline-flex items-center gap-1.5 rounded-md border border-hairline bg-surface-2 px-2.5 py-1.5 text-xs font-medium text-zinc-200 transition hover:border-zinc-600 hover:text-white disabled:opacity-45"
            >
              <UploadCloud className="h-3.5 w-3.5 text-amber-400" strokeWidth={1.5} />
              <span>同步队列状态预检</span>
            </button>
          </div>

          <div className="space-y-2 text-[11px]">
            <div
              data-testid="pilot-readonly-status"
              className="flex flex-wrap items-center justify-between gap-2 rounded border border-hairline bg-carbon px-3 py-2"
            >
              <div className="flex items-center gap-2 text-zinc-300">
                <Radio
                  className={`h-3.5 w-3.5 ${data.pilot_enabled ? "text-emerald-400" : "text-zinc-500"}`}
                  strokeWidth={1.5}
                />
                <span>独立测试播放通道（只读）</span>
                <span
                  className={`rounded border px-1.5 py-0.5 text-[10px] ${
                    data.pilot_enabled
                      ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
                      : "border-zinc-700 bg-zinc-900 text-zinc-400"
                  }`}
                >
                  {data.pilot_enabled ? "已开启" : "未部署"}
                </span>
              </div>
              <code className="font-mono text-[10px] text-zinc-500">
                docker compose -f docker/docker-compose.playback-pilot.yml up -d
              </code>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-hairline bg-carbon px-3 py-2">
              <div className="flex items-center gap-2 text-zinc-400">
                <Terminal className="h-3.5 w-3.5 text-zinc-500" strokeWidth={1.5} />
                <span>影片库更新同步 / 夜间上传执行（宿主机 Cron）</span>
              </div>
              <code className="font-mono text-[10px] text-zinc-500">
                ft_strm_publish.py · ft_relay_pipeline.py run-night-window --execute
              </code>
            </div>
          </div>
        </div>
      </div>

      {/* 2:3 Cinema Poster Card Wall */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">影片追更与海报墙</h2>
            <p className="mt-0.5 text-xs text-zinc-500">
              {data.mode === "demo"
                ? "演示数据展示各状态影片进度"
                : "实时读取 _fill/task_lifecycle.json 与 _fill/relay_ledger.json 状态"}
              {" · "}当前片库共 {data.strm_total.toLocaleString()} 部影片
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {statusTabs.map((f) => (
              <button
                key={f.id}
                type="button"
                data-testid={`media-filter-${f.id}`}
                onClick={() => setFilter(f.id)}
                className={`rounded border px-2.5 py-1 text-xs tabular-nums transition ${
                  activeFilter === f.id
                    ? "border-zinc-600 bg-surface-2 text-zinc-100"
                    : "border-hairline bg-carbon text-zinc-400 hover:text-zinc-200"
                }`}
              >
                {f.label} ({f.count})
              </button>
            ))}
          </div>
        </div>

        {filtered.length === 0 ? (
          <div
            data-testid="poster-wall-empty"
            className="rounded-md border border-hairline bg-carbon px-4 py-8 text-center text-xs text-zinc-500"
          >
            当前筛选条件下暂无影片记录（宿主机定时巡检写入 `_fill/task_lifecycle.json` 或 `_fill/relay_ledger.json` 后会自动展示）。
          </div>
        ) : (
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
                      className={`absolute right-2.5 top-2.5 rounded border px-2 py-0.5 text-[10px] font-medium backdrop-blur-md ${badge.cls}`}
                    >
                      {badge.label}
                    </div>

                    {/* Bottom glass progress strip */}
                    <div className="absolute inset-x-2.5 bottom-2.5 rounded border border-white/10 bg-black/70 px-2.5 py-2 backdrop-blur-md">
                      <div className="flex items-center justify-between text-[10px] tabular-nums">
                        <span className="truncate text-zinc-300">{item.source}</span>
                        <span className="shrink-0 font-mono text-zinc-200">
                          {item.episodes_total > 1
                            ? `${item.episodes_done}/${item.episodes_total} 集`
                            : "全片"}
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
        )}
      </div>

      {/* Multi-Cloud Relay Queue Table */}
      <div className="rounded-lg border border-hairline bg-surface-1 p-4">
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Play className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
            <h3 className="text-sm font-semibold text-zinc-100">影片上传与同步任务队列</h3>
          </div>
          <span className="text-[11px] text-zinc-500 tabular-nums">
            当前进行或排队 {data.relay_queue.length} 项 · 上传完成后自动核对可播
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-hairline text-[11px] text-zinc-500">
                <th className="py-2.5 pr-4 font-normal">任务编号</th>
                <th className="py-2.5 pr-4 font-normal">影片名称与集数</th>
                <th className="py-2.5 pr-4 font-normal">同步路线</th>
                <th className="py-2.5 pr-4 font-normal">优先级</th>
                <th className="py-2.5 pr-4 font-normal">文件大小</th>
                <th className="py-2.5 pr-4 font-normal">当前进度</th>
                <th className="py-2.5 text-right font-normal">状态</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline/70">
              {data.relay_queue.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-xs text-zinc-500">
                    当前暂无排队或进行中的中转同步任务
                  </td>
                </tr>
              ) : (
                data.relay_queue.map((q) => (
                  <tr key={q.job_id} className="hover:bg-surface-2/40">
                    <td className="py-2.5 pr-4 font-mono text-zinc-400">{q.job_id}</td>
                    <td className="py-2.5 pr-4 font-medium text-zinc-200">{q.title}</td>
                    <td className="py-2.5 pr-4 text-[11px] text-zinc-400">
                      <span className="inline-flex items-center gap-1">
                        <span>{q.provider}</span>
                        <ArrowUpRight className="h-3 w-3 text-zinc-600" strokeWidth={1.5} />
                      </span>
                    </td>
                    <td className="py-2.5 pr-4 text-[11px]">
                      <span
                        className={`rounded border px-1.5 py-0.5 ${
                          q.priority === "high"
                            ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                            : "border-zinc-700 bg-zinc-800/70 text-zinc-400"
                        }`}
                      >
                        {q.priority === "high" ? "优先" : "普通"}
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
                    <td className="py-2.5 text-right text-[11px] text-zinc-300">
                      {QUEUE_STATUS_LABELS[q.status] || q.status}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
