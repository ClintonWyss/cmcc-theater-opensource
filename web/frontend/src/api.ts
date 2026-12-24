import type {
  ActionResult,
  AuthSession,
  ConfigData,
  HealthJobsData,
  MediaPipelineData,
  OverviewData,
} from "./types";

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
    ...init,
  });
  const text = await res.text();
  let data: unknown = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!res.ok) {
    let detail = `请求失败（HTTP ${res.status}）`;
    if (typeof data === "object" && data !== null && "detail" in data) {
      const raw = (data as { detail: unknown }).detail;
      if (typeof raw === "string" && raw.trim()) {
        detail = raw;
      } else if (Array.isArray(raw)) {
        detail = "提交的参数格式不正确，请检查后重试";
      }
    }
    const err = new Error(detail) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  return data as T;
}

export const api = {
  getSession: () => req<AuthSession>("/api/auth/session"),
  login: (username: string, password: string) =>
    req<{ authenticated: boolean; username: string; mode: "demo" | "live"; writes_enabled: boolean }>(
      "/api/auth/login",
      {
        method: "POST",
        body: JSON.stringify({ username, password }),
      }
    ),
  logout: () => req<{ authenticated: boolean }>("/api/auth/logout", { method: "POST" }),
  getOverview: () => req<OverviewData>("/api/overview"),
  getMedia: () => req<MediaPipelineData>("/api/media"),
  getHealthJobs: () => req<HealthJobsData>("/api/health-jobs"),
  getConfig: () => req<ConfigData>("/api/config"),
  saveConfig: (updates: Record<string, string>) =>
    req<{ updated: string[]; gateway_render_recommended: boolean; mode: string }>("/api/config", {
      method: "PUT",
      body: JSON.stringify({ updates }),
    }),
  runHealthcheck: () => req<ActionResult>("/api/actions/healthcheck", { method: "POST" }),
  runVod: (payload: {
    action: "search" | "delete" | "enqueue";
    title: string;
    media_type: "movie" | "tv" | "anime";
    priority: "normal" | "high";
    confirm?: boolean;
  }) =>
    req<ActionResult>("/api/actions/vod", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  runStrmPublish: () => req<ActionResult>("/api/actions/strm-publish", { method: "POST" }),
  runRelay: (dry_run: boolean) =>
    req<ActionResult>("/api/actions/relay", {
      method: "POST",
      body: JSON.stringify({ dry_run }),
    }),
  togglePilot: (enabled: boolean) =>
    req<ActionResult>("/api/actions/pilot", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  renderNginx: () => req<ActionResult>("/api/actions/render-nginx", { method: "POST" }),
  toggleDemoCircuitBreaker: (enabled?: boolean) =>
    req<{ strm_publish_paused: boolean }>("/api/demo/circuit-breaker", {
      method: "POST",
      body: JSON.stringify({ enabled: enabled ?? null }),
    }),
};

export function formatTimeShort(ts: number): string {
  if (!ts) return "--:--:--";
  const d = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatDateTime(ts: number): string {
  if (!ts) return "--";
  const d = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatRelativeAge(ts: number): string {
  if (!ts) return "暂无记录";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 60) return `${diff} 秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${(diff / 3600).toFixed(1)} 小时前`;
  return `${(diff / 86400).toFixed(1)} 天前`;
}
