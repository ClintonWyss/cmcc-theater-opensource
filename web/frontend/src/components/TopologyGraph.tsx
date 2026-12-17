import React from "react";
import type { TopologyNode } from "../types";

interface Props {
  nodes: TopologyNode[];
  mvEndpoint: string;
  davEndpoint: string;
  latencyMs: number;
  pilotEnabled: boolean;
}

const DOT_FILL: Record<string, string> = {
  ok: "#10B981",
  warn: "#F59E0B",
  error: "#EF4444",
  idle: "#71717A",
};

const BORDER_STROKE: Record<string, string> = {
  ok: "#27272A",
  warn: "#78350F",
  error: "#7F1D1D",
  idle: "#27272A",
};

interface BoxSpec {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
  tag: string;
}

const LAYOUT: BoxSpec[] = [
  { id: "pansou", x: 24, y: 36, w: 220, h: 86, tag: "INGEST / SEARCH" },
  { id: "openlist", x: 24, y: 158, w: 220, h: 86, tag: "3-DRIVE RELAY" },
  { id: "casx", x: 312, y: 97, w: 230, h: 92, tag: "CORE ENGINE" },
  { id: "nginx", x: 610, y: 36, w: 246, h: 88, tag: "302 ZERO-RATING GW" },
  { id: "strm", x: 610, y: 158, w: 246, h: 86, tag: "READ-ONLY WEBDAV" },
  { id: "cdn139", x: 924, y: 36, w: 232, h: 88, tag: "DIRECT CDN BYPASS" },
  { id: "pilot", x: 924, y: 158, w: 232, h: 86, tag: "ISOLATED SIDECAR" },
];

export const TopologyGraph: React.FC<Props> = ({
  nodes,
  mvEndpoint,
  davEndpoint,
  latencyMs,
  pilotEnabled,
}) => {
  const byId = new Map(nodes.map((n) => [n.id, n]));

  return (
    <div className="rounded-lg border border-hairline bg-surface-1 p-5">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold tracking-tight text-zinc-100">
            302 免流播放与双缓冲数据链路拓扑
          </h2>
          <p className="mt-0.5 text-xs text-zinc-500">
            WebDAV 索引仅暴露只读 .strm，视频流经 Nginx /dl/* 签发 HTTP 302 直连移动云盘官方 CDN，家庭上行零流量中转
          </p>
        </div>
        <div className="flex items-center gap-3 font-mono text-[11px] tabular-nums">
          <span className="inline-flex items-center gap-1.5 text-zinc-400">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
            <span>302 直连 ({latencyMs || "--"} ms)</span>
          </span>
          <span className="inline-flex items-center gap-1.5 text-zinc-400">
            <span className="h-1.5 w-1.5 rounded-full bg-zinc-400" />
            <span>控制 / 索引面</span>
          </span>
          <span className="rounded border border-hairline bg-carbon px-2 py-0.5 text-zinc-300">
            {mvEndpoint}
          </span>
        </div>
      </div>

      <div className="overflow-x-auto">
        <svg
          viewBox="0 0 1180 284"
          className="h-auto w-full min-w-[820px]"
          role="img"
          aria-label="移动云盘家庭影院免流系统链路拓扑图"
        >
          <defs>
            <pattern id="topo-grid" width="24" height="24" patternUnits="userSpaceOnUse">
              <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#18181B" strokeWidth="1" />
            </pattern>
            <marker id="arrow-emerald" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M 0 1 L 7 4 L 0 7 z" fill="#10B981" />
            </marker>
            <marker id="arrow-zinc" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M 0 1 L 7 4 L 0 7 z" fill="#52525B" />
            </marker>
          </defs>

          <rect x="0" y="0" width="1180" height="284" rx="6" fill="#09090B" />
          <rect x="0" y="0" width="1180" height="284" rx="6" fill="url(#topo-grid)" />

          {/* Column guide labels */}
          <text x="24" y="22" fill="#52525B" fontSize="10" fontFamily="JetBrains Mono, monospace">
            01 // RESOURCE & RELAY
          </text>
          <text x="312" y="22" fill="#52525B" fontSize="10" fontFamily="JetBrains Mono, monospace">
            02 // ORCHESTRATION
          </text>
          <text x="610" y="22" fill="#52525B" fontSize="10" fontFamily="JetBrains Mono, monospace">
            03 // HARDENED EDGE GATEWAY
          </text>
          <text x="924" y="22" fill="#52525B" fontSize="10" fontFamily="JetBrains Mono, monospace">
            04 // DIRECT PLAYBACK & PILOT
          </text>

          {/* Connections */}
          {/* PanSou -> CASX */}
          <path
            d="M 244 79 C 282 79, 276 128, 310 128"
            fill="none"
            stroke="#3F3F46"
            strokeWidth="1.5"
            className="topo-flow-line-slow"
            markerEnd="url(#arrow-zinc)"
          />
          {/* OpenList -> CASX */}
          <path
            d="M 244 201 C 282 201, 276 158, 310 158"
            fill="none"
            stroke="#10B981"
            strokeOpacity="0.65"
            strokeWidth="1.5"
            className="topo-flow-line"
            markerEnd="url(#arrow-emerald)"
          />
          {/* CASX -> Nginx 302 */}
          <path
            d="M 542 126 C 578 126, 574 80, 608 80"
            fill="none"
            stroke="#10B981"
            strokeWidth="1.75"
            className="topo-flow-line"
            markerEnd="url(#arrow-emerald)"
          />
          {/* CASX -> Dual-buffer STRM / ft-webdav */}
          <path
            d="M 542 162 C 578 162, 574 201, 608 201"
            fill="none"
            stroke="#52525B"
            strokeWidth="1.5"
            className="topo-flow-line-slow"
            markerEnd="url(#arrow-zinc)"
          />
          {/* Nginx 302 -> CMCC 139 Official CDN */}
          <path
            d="M 856 80 L 922 80"
            fill="none"
            stroke="#10B981"
            strokeWidth="2"
            className="topo-flow-line"
            markerEnd="url(#arrow-emerald)"
          />
          {/* Nginx /pilot/ -> Pilot Sidecar */}
          <path
            d="M 856 102 C 892 102, 888 201, 922 201"
            fill="none"
            stroke={pilotEnabled ? "#10B981" : "#3F3F46"}
            strokeOpacity={pilotEnabled ? "0.7" : "0.4"}
            strokeWidth="1.4"
            className={pilotEnabled ? "topo-flow-line-slow" : ""}
            markerEnd={pilotEnabled ? "url(#arrow-emerald)" : "url(#arrow-zinc)"}
          />

          {/* Edge protocol micro-labels */}
          <rect x="862" y="59" width="54" height="16" rx="3" fill="#09090B" stroke="#10B981" strokeOpacity="0.4" />
          <text x="889" y="70" textAnchor="middle" fill="#34D399" fontSize="9.5" fontFamily="JetBrains Mono, monospace">
            HTTP 302
          </text>

          <rect x="546" y="191" width="58" height="16" rx="3" fill="#09090B" stroke="#27272A" />
          <text x="575" y="202" textAnchor="middle" fill="#A1A1AA" fontSize="9" fontFamily="JetBrains Mono, monospace">
            strm:ro
          </text>

          {/* Render nodes */}
          {LAYOUT.map((box) => {
            const node = byId.get(box.id);
            const status = node?.status || "ok";
            const dotColor = DOT_FILL[status] || DOT_FILL.ok;
            const strokeColor = BORDER_STROKE[status] || "#27272A";
            return (
              <g key={box.id} transform={`translate(${box.x}, ${box.y})`}>
                <rect
                  x="0"
                  y="0"
                  width={box.w}
                  height={box.h}
                  rx="6"
                  fill="#111113"
                  stroke={strokeColor}
                  strokeWidth="1.2"
                />
                {/* Top micro header */}
                <text x="14" y="19" fill="#71717A" fontSize="9" fontFamily="JetBrains Mono, monospace">
                  {box.tag}
                </text>
                <circle cx={box.w - 16} cy="16" r="4" fill={dotColor} />

                {/* Node title */}
                <text x="14" y="42" fill="#F4F4F5" fontSize="13" fontWeight="600" fontFamily="Inter, PingFang SC, sans-serif">
                  {node?.label || box.id}
                </text>
                {/* Node subtitle */}
                <text x="14" y="59" fill="#71717A" fontSize="10.5" fontFamily="JetBrains Mono, monospace">
                  {node?.sub || (box.id === "strm" ? davEndpoint : "")}
                </text>
                {/* Metric pill */}
                <rect x="14" y={box.h - 22} width={box.w - 28} height="16" rx="3" fill="#18181B" />
                <text x="20" y={box.h - 11} fill="#D4D4D8" fontSize="10" fontFamily="JetBrains Mono, monospace">
                  {node?.metric || "--"}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
    </div>
  );
};
