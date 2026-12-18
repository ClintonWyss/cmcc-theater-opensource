import React, { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import type {
  ActionResult,
  AuthSession,
  ConfigData,
  HealthJobsData,
  MediaPipelineData,
  OverviewData,
} from "./types";
import { LoginView } from "./components/LoginView";
import { Sidebar, type NavTab } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { CircuitBreakerBanner } from "./components/CircuitBreakerBanner";
import { ActionToast } from "./components/ActionToast";
import { OverviewPage } from "./pages/OverviewPage";
import { MediaPipelinePage } from "./pages/MediaPipelinePage";
import { HealthJobsPage } from "./pages/HealthJobsPage";
import { ConfigGatewayPage } from "./pages/ConfigGatewayPage";

export const App: React.FC = () => {
  const [session, setSession] = useState<AuthSession | null>(null);
  const [activeTab, setActiveTab] = useState<NavTab>("overview");
  const [overview, setOverview] = useState<OverviewData | null>(null);
  const [media, setMedia] = useState<MediaPipelineData | null>(null);
  const [healthJobs, setHealthJobs] = useState<HealthJobsData | null>(null);
  const [configData, setConfigData] = useState<ConfigData | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [toast, setToast] = useState<ActionResult | null>(null);

  const loadAll = useCallback(async () => {
    setRefreshing(true);
    try {
      const [ov, md, hj, cfg] = await Promise.all([
        api.getOverview(),
        api.getMedia(),
        api.getHealthJobs(),
        api.getConfig(),
      ]);
      setOverview(ov);
      setMedia(md);
      setHealthJobs(hj);
      setConfigData(cfg);
    } catch (err) {
      const status = (err as Error & { status?: number }).status;
      if (status === 401) {
        const s = await api.getSession();
        setSession(s);
      }
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    api.getSession().then((s) => {
      setSession(s);
      if (s.authenticated) {
        void loadAll();
      }
    });
  }, [loadAll]);

  const handleLogin = async (username: string, password: string) => {
    await api.login(username, password);
    const s = await api.getSession();
    setSession(s);
    if (s.authenticated) {
      await loadAll();
    }
  };

  const handleLogout = async () => {
    await api.logout();
    const s = await api.getSession();
    setSession(s);
    setOverview(null);
    setMedia(null);
    setHealthJobs(null);
    setConfigData(null);
  };

  const handleRunHealthcheck = async () => {
    setBusyAction("healthcheck");
    try {
      const res = await api.runHealthcheck();
      setToast(res);
      await loadAll();
    } finally {
      setBusyAction(null);
    }
  };

  const handleVodAction = async (payload: {
    action: "search" | "delete" | "enqueue";
    title: string;
    media_type: "movie" | "tv" | "anime";
    priority: "normal" | "high";
  }) => {
    setBusyAction("vod");
    try {
      const res = await api.runVod(payload);
      setToast(res);
      await loadAll();
      return res;
    } finally {
      setBusyAction(null);
    }
  };

  const handleStrmPublish = async () => {
    setBusyAction("strm");
    try {
      const res = await api.runStrmPublish();
      setToast(res);
      await loadAll();
    } finally {
      setBusyAction(null);
    }
  };

  const handleRelayRun = async (dryRun: boolean) => {
    setBusyAction("relay");
    try {
      const res = await api.runRelay(dryRun);
      setToast(res);
      await loadAll();
    } finally {
      setBusyAction(null);
    }
  };

  const handlePilotToggle = async (enabled: boolean) => {
    setBusyAction("pilot");
    try {
      const res = await api.togglePilot(enabled);
      setToast(res);
      await loadAll();
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveConfig = async (updates: Record<string, string>) => {
    try {
      const res = await api.saveConfig(updates);
      setToast({
        action: "config:save",
        action_label: "保存系统设置",
        rc: 0,
        exit_meta: {
          rc: 0,
          key: "ok",
          label: "执行成功",
          en_label: "SUCCESS",
          severity: "emerald",
          description: "新的系统设置已安全保存。",
        },
        duration_sec: 0.05,
        stdout: `已保存 ${res.updated.length} 项设置${res.gateway_render_recommended ? "（检测到看片域名或端口有变动，请点击「生成并检查访问配置」）" : ""}`,
        stderr: "",
      });
      await loadAll();
      return res;
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存失败，请稍后再试";
      setToast({
        action: "config:save",
        action_label: "保存系统设置",
        rc: 78,
        exit_meta: {
          rc: 78,
          key: "blocked",
          label: "当前为只读保护模式",
          en_label: "SAFETY_BLOCKED",
          severity: "crimson",
          description: msg,
        },
        duration_sec: 0.02,
        stdout: "",
        stderr: msg,
      });
      throw err;
    }
  };

  const handleRenderNginx = async () => {
    setBusyAction("nginx");
    try {
      const res = await api.renderNginx();
      setToast(res);
      return res;
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggleDemoBreaker = async () => {
    await api.toggleDemoCircuitBreaker();
    await loadAll();
  };

  if (!session) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-carbon text-xs text-zinc-500">
        正在加载家庭影院控制中心...
      </div>
    );
  }

  if (!session.authenticated) {
    return <LoginView session={session} onLogin={handleLogin} />;
  }

  return (
    <div className="flex min-h-screen bg-carbon text-zinc-100">
      <Sidebar
        activeTab={activeTab}
        onSelect={setActiveTab}
        mvEndpoint={overview?.topology.mv_endpoint}
        davEndpoint={overview?.topology.dav_endpoint}
        writesEnabled={session.writes_enabled}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <TopBar
          session={session}
          overview={overview}
          refreshing={refreshing}
          onRefresh={() => void loadAll()}
          onLogout={() => void handleLogout()}
          onToggleDemoBreaker={
            session.mode === "demo" ? () => void handleToggleDemoBreaker() : undefined
          }
        />

        {overview?.strm_publish_paused && (
          <CircuitBreakerBanner
            paused={overview.strm_publish_paused}
            isDemo={session.mode === "demo"}
            onResetDemo={() => void handleToggleDemoBreaker()}
          />
        )}

        <main className="mx-auto w-full max-w-[1400px] flex-1 p-6">
          {activeTab === "overview" && overview && <OverviewPage data={overview} />}
          {activeTab === "media" && media && (
            <MediaPipelinePage
              data={media}
              writesEnabled={session.writes_enabled}
              busyAction={busyAction}
              onVodAction={handleVodAction}
              onStrmPublish={handleStrmPublish}
              onRelayRun={handleRelayRun}
              onPilotToggle={handlePilotToggle}
            />
          )}
          {activeTab === "health" && healthJobs && (
            <HealthJobsPage
              data={healthJobs}
              busyAction={busyAction}
              onRunHealthcheck={handleRunHealthcheck}
            />
          )}
          {activeTab === "config" && configData && (
            <ConfigGatewayPage
              data={configData}
              writesEnabled={session.writes_enabled}
              busyAction={busyAction}
              onSaveConfig={handleSaveConfig}
              onRenderNginx={handleRenderNginx}
            />
          )}
        </main>
      </div>

      <ActionToast result={toast} onDismiss={() => setToast(null)} />
    </div>
  );
};
