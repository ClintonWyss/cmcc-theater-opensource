export interface ExitCodeMeta {
  rc: number;
  key: string;
  label: string;
  en_label: string;
  severity: "emerald" | "amber" | "crimson" | "zinc";
  description: string;
}

export interface AuthSession {
  authenticated: boolean;
  username: string | null;
  mode: "demo" | "live";
  password_configured: boolean;
  writes_enabled: boolean;
  demo_hint: { username: string; password: string } | null;
  exit_code_catalog: Record<string, Omit<ExitCodeMeta, "rc">>;
}

export interface StrmPausedInfo {
  paused: boolean;
  reason: string;
  triggered_at: number;
  recovery_cmd: string;
}

export interface TopologyNode {
  id: string;
  label: string;
  sub: string;
  status: "ok" | "warn" | "error" | "idle" | "unknown";
  metric: string;
}

export interface OverviewData {
  mode: "demo" | "live";
  generated_at: number;
  system_online: boolean;
  strm_publish_paused: StrmPausedInfo | null;
  p0_probe: {
    ok: boolean;
    latency_ms: number;
    checked_at: number;
    checks: Record<string, { ok: boolean; detail: string }>;
  };
  api139_budget: {
    used: number;
    limit: number;
    percent: number;
    by_caller: Record<string, number>;
    hourly_series: Array<{ hour: string; calls: number }>;
  };
  strm_publish: {
    status: string;
    total_strm: number;
    raw_count: number;
    placeholders: number;
    published_at: number;
    struct_signature: string;
  };
  content_audit: {
    coverage_pct: number;
    restricted_count: number;
    audited_total: number;
  };
  backup: {
    last_export_at: number;
    size_mb: number;
    cipher: string;
  };
  jobs_summary: {
    total: number;
    ok: number;
    finding: number;
    failed: number;
    busy: number;
    blocked?: number;
    timeout: number;
    success_rate: number;
  };
  jobs_hourly: Array<{
    hour: string;
    ok: number;
    finding: number;
    error: number;
    avg_sec: number;
  }>;
  outbox: Array<{
    id: string;
    tier: string;
    title: string;
    created_at: number;
    acked: boolean;
  }>;
  pilot_enabled: boolean;
  topology: {
    mv_endpoint: string;
    dav_endpoint: string;
    nodes: TopologyNode[];
  };
}

export interface MediaItem {
  id: string;
  title: string;
  subtitle: string;
  year: number;
  category: string;
  resolution: string;
  source: string;
  episodes_done: number;
  episodes_total: number;
  status: "airing" | "completed" | "relaying" | "stalled" | "archived";
  audit: string;
  size_gb: number;
  theme: "orbital" | "monolith" | "bathymetry" | "meridian" | "waveform" | "topography" | "horizon" | "solstice";
}

export interface RelayQueueItem {
  job_id: string;
  title: string;
  provider: string;
  status: string;
  priority: string;
  size_gb: number;
  progress_pct: number;
}

export interface MediaPipelineData {
  mode: "demo" | "live";
  media_items: MediaItem[];
  available_statuses?: MediaItem["status"][];
  relay_queue: RelayQueueItem[];
  pilot_enabled: boolean;
  strm_total: number;
  restricted_count: number;
}

export interface HealthCheckItem {
  id: string;
  index: number;
  category: "core" | "library" | "ops" | "platform";
  item: string;
  level: "ok" | "warn" | "err";
  tier: string;
  verdict: string;
  detail: string;
}

export interface JobRunItem {
  id: number;
  name: string;
  display_name?: string;
  started_at: number;
  ended_at: number;
  seconds: number;
  rc: number;
  status: string;
  exit_meta: ExitCodeMeta;
  err_tail: string;
}

export interface HealthJobsData {
  mode: "demo" | "live";
  updated_at: number;
  checks: HealthCheckItem[];
  counts: {
    total: number;
    ok: number;
    warn: number;
    err: number;
  };
  jobs: JobRunItem[];
  jobs_summary: OverviewData["jobs_summary"];
}

export interface ConfigItem {
  key: string;
  label?: string;
  value: string;
  is_secret: boolean;
  configured: boolean;
  hint: string;
  description: string;
  default: string;
}

export interface ConfigGroup {
  id: string;
  title: string;
  subtitle: string;
  items: ConfigItem[];
}

export interface ConfigData {
  source: string;
  demo_mode: boolean;
  groups: ConfigGroup[];
  gateway_keys: string[];
}

export interface ActionResult {
  action: string;
  action_label?: string;
  rc: number;
  exit_meta: ExitCodeMeta;
  duration_sec: number;
  stdout: string;
  stderr: string;
  pilot_enabled?: boolean;
  validation?: {
    syntax_ok: boolean;
    unresolved_tokens: boolean;
    rendered_bytes: number;
    directives_preview: string[];
  };
}
