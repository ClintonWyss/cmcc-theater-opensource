import React from "react";
import type { MediaItem } from "../types";

interface Props {
  item: MediaItem;
}

const PALETTES: Record<
  MediaItem["theme"],
  { bg1: string; bg2: string; accent: string; line: string; code: string }
> = {
  orbital: { bg1: "#0B1117", bg2: "#121D29", accent: "#10B981", line: "#263B4D", code: "ORB-01" },
  bathymetry: { bg1: "#081217", bg2: "#0F222C", accent: "#38BDF8", line: "#1E3A4C", code: "ABY-02" },
  solstice: { bg1: "#14100C", bg2: "#241910", accent: "#F59E0B", line: "#42301C", code: "SOL-03" },
  monolith: { bg1: "#101014", bg2: "#1C1C24", accent: "#A1A1AA", line: "#32323E", code: "MON-04" },
  topography: { bg1: "#0B1311", bg2: "#142420", accent: "#34D399", line: "#224038", code: "TOP-05" },
  waveform: { bg1: "#140D10", bg2: "#24141B", accent: "#F87171", line: "#452330", code: "WAV-06" },
  horizon: { bg1: "#0D1017", bg2: "#192030", accent: "#93C5FD", line: "#2A364F", code: "HOR-07" },
  meridian: { bg1: "#121017", bg2: "#1E1929", accent: "#C4B5FD", line: "#362C4A", code: "MER-08" },
};

export const PosterArt: React.FC<Props> = ({ item }) => {
  const p = PALETTES[item.theme] || PALETTES.orbital;
  const gradId = `pg-${item.id}`;

  return (
    <svg
      viewBox="0 0 240 360"
      className="h-full w-full select-none object-cover"
      role="img"
      aria-label={`${item.title} 海报`}
    >
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="0.6" y2="1">
          <stop offset="0%" stopColor={p.bg2} />
          <stop offset="100%" stopColor={p.bg1} />
        </linearGradient>
      </defs>

      <rect x="0" y="0" width="240" height="360" fill={`url(#${gradId})`} />

      {/* Subtle architectural frame */}
      <rect x="12" y="12" width="216" height="336" fill="none" stroke={p.line} strokeWidth="0.8" strokeOpacity="0.7" />
      <line x1="12" y1="242" x2="228" y2="242" stroke={p.line} strokeWidth="0.75" strokeOpacity="0.65" />

      {/* Theme-specific minimalist geometric artwork */}
      {item.theme === "orbital" && (
        <g stroke={p.line} fill="none">
          <circle cx="120" cy="134" r="76" strokeWidth="0.9" />
          <circle cx="120" cy="134" r="54" strokeWidth="0.9" strokeDasharray="3 4" />
          <ellipse cx="120" cy="134" rx="88" ry="26" stroke={p.accent} strokeOpacity="0.65" strokeWidth="1.2" transform="rotate(-18 120 134)" />
          <circle cx="120" cy="134" r="20" fill={p.bg1} stroke={p.accent} strokeWidth="1.2" />
          <circle cx="192" cy="112" r="3.5" fill={p.accent} stroke="none" />
        </g>
      )}

      {item.theme === "bathymetry" && (
        <g fill="none">
          {[0, 1, 2, 3, 4, 5, 6].map((k) => (
            <path
              key={k}
              d={`M 24 ${82 + k * 21} Q 76 ${66 + k * 19}, 120 ${86 + k * 20} T 216 ${80 + k * 21}`}
              stroke={k === 3 ? p.accent : p.line}
              strokeWidth={k === 3 ? "1.4" : "0.9"}
              strokeOpacity={k === 3 ? "0.85" : "0.75"}
            />
          ))}
          <circle cx="120" cy="145" r="24" stroke={p.accent} strokeWidth="0.9" strokeDasharray="2 3" />
        </g>
      )}

      {item.theme === "solstice" && (
        <g fill="none">
          <circle cx="120" cy="128" r="56" stroke={p.accent} strokeWidth="1.3" strokeOpacity="0.85" />
          <circle cx="120" cy="128" r="34" fill={p.accent} fillOpacity="0.12" stroke={p.accent} strokeWidth="0.8" />
          <line x1="24" y1="128" x2="216" y2="128" stroke={p.line} strokeWidth="1" />
          <line x1="120" y1="48" x2="120" y2="216" stroke={p.line} strokeWidth="1" />
          <path d="M 48 188 L 192 188" stroke={p.accent} strokeWidth="1.2" strokeOpacity="0.55" />
        </g>
      )}

      {item.theme === "monolith" && (
        <g>
          <rect x="86" y="56" width="68" height="162" fill="#09090B" stroke="#3F3F46" strokeWidth="1.2" />
          <rect x="96" y="68" width="48" height="138" fill="none" stroke="#27272A" strokeWidth="0.8" />
          <line x1="120" y1="56" x2="120" y2="218" stroke="#52525B" strokeWidth="0.8" strokeDasharray="4 4" />
          <line x1="32" y1="186" x2="208" y2="186" stroke={p.accent} strokeOpacity="0.4" strokeWidth="1" />
        </g>
      )}

      {item.theme === "topography" && (
        <g fill="none">
          {[18, 34, 52, 70, 86].map((r, i) => (
            <ellipse
              key={r}
              cx="120"
              cy="138"
              rx={r}
              ry={r * 0.62}
              stroke={i === 1 ? p.accent : p.line}
              strokeWidth={i === 1 ? "1.3" : "0.9"}
              transform={`rotate(${i * 7 - 12} 120 138)`}
            />
          ))}
          <circle cx="120" cy="138" r="3" fill={p.accent} />
        </g>
      )}

      {item.theme === "waveform" && (
        <g fill="none">
          {Array.from({ length: 21 }).map((_, i) => {
            const x = 32 + i * 8.8;
            const amp = Math.sin((i / 20) * Math.PI) * 58 + (i % 3 === 0 ? 16 : 6);
            return (
              <line
                key={i}
                x1={x}
                y1={134 - amp / 2}
                x2={x}
                y2={134 + amp / 2}
                stroke={i === 10 || i === 11 ? p.accent : p.line}
                strokeWidth={i === 10 || i === 11 ? "2.2" : "1.5"}
                strokeLinecap="round"
              />
            );
          })}
        </g>
      )}

      {item.theme === "horizon" && (
        <g fill="none">
          <line x1="120" y1="42" x2="120" y2="216" stroke={p.accent} strokeWidth="1.4" />
          <path d="M 32 198 Q 120 144, 208 198" stroke={p.line} strokeWidth="1.2" />
          <path d="M 52 170 Q 120 128, 188 170" stroke={p.line} strokeWidth="0.9" strokeDasharray="3 3" />
          <rect x="111" y="96" width="18" height="28" fill={p.bg1} stroke={p.accent} strokeWidth="1.1" />
        </g>
      )}

      {item.theme === "meridian" && (
        <g fill="none">
          <circle cx="120" cy="134" r="68" stroke={p.line} strokeWidth="1" />
          <ellipse cx="120" cy="134" rx="34" ry="68" stroke={p.line} strokeWidth="0.9" />
          <ellipse cx="120" cy="134" rx="68" ry="22" stroke={p.accent} strokeOpacity="0.7" strokeWidth="1.1" />
          <line x1="120" y1="54" x2="120" y2="214" stroke={p.line} strokeWidth="0.8" />
          <circle cx="164" cy="96" r="3" fill={p.accent} />
        </g>
      )}

      {/* Top technical stamp */}
      <text x="22" y="34" fill="#71717A" fontSize="8.5" fontFamily="JetBrains Mono, monospace">
        {p.code} // {item.year}
      </text>
      <text x="218" y="34" textAnchor="end" fill={p.accent} fontSize="8.5" fontFamily="JetBrains Mono, monospace">
        {item.category}
      </text>

      {/* Cinema Typography Footer (positioned cleanly above HTML progress footer) */}
      <text
        x="22"
        y="246"
        fill="#71717A"
        fontSize="8.5"
        letterSpacing="1.6"
        fontFamily="JetBrains Mono, monospace"
      >
        {item.subtitle}
      </text>
      <text
        x="22"
        y="269"
        fill="#FAFAFA"
        fontSize="15.5"
        fontWeight="600"
        fontFamily="Inter, PingFang SC, sans-serif"
      >
        {item.title.length > 11 ? `${item.title.slice(0, 11)}...` : item.title}
      </text>
      <text
        x="22"
        y="289"
        fill="#A1A1AA"
        fontSize="9"
        fontFamily="JetBrains Mono, monospace"
      >
        {item.resolution}  /  {item.size_gb.toFixed(1)} GB
      </text>
    </svg>
  );
};
