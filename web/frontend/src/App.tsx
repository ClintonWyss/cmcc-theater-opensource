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

function makeErrorToast(action: string, actionLabel: string, err: unknown, fallback: string): ActionResult {
  const msg = err instanceof Error && err.message ? err.message : fallback;
  return {
    action,
    action_label: actionLabel,
    rc: 1,
    exit_meta: {
      rc: 1,
      key: "failed",
      label: "运行出错",
      en_label: "ERROR",
      severity: "crimson",
      description: msg,
    },
    duration_sec: 0,
    stdout: "",
    stderr: msg,
  };
}

const TabPlaceholder: React.FC<{ loading: boolean }> = ({ loading }) => (
  <div className="rounded-lg border border-hairline bg-surface-1 px-4 py-8 text-center text-xs text-zinc-500">
    {loading ? "正在加载当前页面数据..." : "当前页面暂无数据，请点击右上角刷新状态重试。"}
  </div>
);

export const App: React.FC = () => {
  const [session, setSession] = useState<AuthSession | null>(null);
  const [bootError, setBootError] = useState("");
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
        try {
          const s = await api.getSession();
          setSession(s);
        } catch {
          setSession(null);
          setBootError("登录状态已失效，请刷新页面后重新登录。");
        }
      } else {
        setToast(makeErrorToast("load", "刷新状态", err, "读取状态失败，请稍后重试。"));
      }
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    api
      .getSession()
      .then((s) => {
        if (cancelled) return;
        setSession(s);
        setBootError("");
        if (s.authenticated) {
          void loadAll();
        }
      })
      .catch((err) => {
        if (cancelled) return;
        setBootError(err instanceof Error && err.message ? err.message : "读取登录状态失败，请刷新页面重试。");
      });
    return () => {
      cancelled = true;
    };
  }, [loadAll]);

  const handleLogin = async (username: string, password: string) => {
    await api.login(username, password);
    const s = await api.getSession();
    setSession(s);
    setBootError("");
    if (s.authenticated) {
      await loadAll();
    }
  };

  const handleLogout = async () => {
    try {
      await api.logout();
      const s = await api.getSession();
      setSession(s);
      setOverview(null);
      setMedia(null);
      setHealthJobs(null);
      setConfigData(null);
    } catch (err) {
      setToast(makeErrorToast("logout", "退出登录", err, "退出登录失败，请刷新页面重试。"));
    }
  };

  const handleRunHealthcheck = async () => {
    setBusyAction("healthcheck");
    try {
      const res = await api.runHealthcheck();
      setToast(res);
      await loadAll();
    } catch (err) {
      setToast(makeErrorToast("healthcheck", "系统 53 项体检与连通检测", err, "在线体检请求失败，请稍后重试。"));
    } finally {
      setBusyAction(null);
    }
  };

  const handleVodSearch = async (title: string) => {
    setBusyAction("vod");
    try {
      const res = await api.runVod({
        action: "search",
        title,
        media_type: "tv",
        priority: "normal",
      });
      setToast(res);
      return res;
    } catch (err) {
      setToast(makeErrorToast("vod:search", "搜索影片资源", err, "搜索请求失败，请稍后重试。"));
      return undefined;
    } finally {
      setBusyAction(null);
    }
  };

  const handleRelayStatusCheck = async () => {
    setBusyAction("relay");
    try {
      const res = await api.runRelay(true);
      setToast(res);
      await loadAll();
    } catch (err) {
      setToast(makeErrorToast("relay_pipeline", "同步队列状态与任务", err, "队列状态预检失败，请稍后重试。"));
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
      const status = (err as Error & { status?: number }).status;
      const blocked = status === 403;
      const msg = err instanceof Error && err.message ? err.message : "保存失败，请稍后再试。";
      setToast(
        blocked
          ? {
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
            }
          : makeErrorToast("config:save", "保存系统设置", err, "保存失败，请稍后再试。")
      );
      throw err;
    }
  };

  const handleRenderNginx = async () => {
    setBusyAction("nginx");
    try {
      const res = await api.renderNginx();
      setToast(res);
      return res;
    } catch (err) {
      setToast(makeErrorToast("render_nginx", "生成并检查访问配置", err, "生成访问配置失败，请稍后重试。"));
      throw err;
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggleDemoBreaker = async () => {
    try {
      await api.toggleDemoCircuitBreaker();
      await loadAll();
    } catch (err) {
      setToast(makeErrorToast("demo:circuit-breaker", "模拟防误删暂停", err, "切换模拟保护状态失败，请稍后重试。"));
    }
  };

  if (!session) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-carbon px-4 text-xs text-zinc-500">
        {bootError ? (
          <div className="space-y-3 text-center">
            <div className="text-red-300">{bootError}</div>
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="rounded border border-zinc-700 bg-surface-1 px-3 py-1.5 text-zinc-200 transition hover:border-zinc-500 hover:text-white"
            >
              重新加载页面
            </button>
          </div>
        ) : (
          "正在加载家庭影院控制中心..."
        )}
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
          {activeTab === "overview" &&
            (overview ? <OverviewPage data={overview} /> : <TabPlaceholder loading={refreshing} />)}
          {activeTab === "media" &&
            (media ? (
              <MediaPipelinePage
                data={media}
                busyAction={busyAction}
                onVodSearch={handleVodSearch}
                onRelayStatusCheck={handleRelayStatusCheck}
              />
            ) : (
              <TabPlaceholder loading={refreshing} />
            ))}
          {activeTab === "health" &&
            (healthJobs ? (
              <HealthJobsPage
                data={healthJobs}
                busyAction={busyAction}
                onRunHealthcheck={handleRunHealthcheck}
              />
            ) : (
              <TabPlaceholder loading={refreshing} />
            ))}
          {activeTab === "config" &&
            (configData ? (
              <ConfigGatewayPage
                data={configData}
                writesEnabled={session.writes_enabled}
                busyAction={busyAction}
                onSaveConfig={handleSaveConfig}
                onRenderNginx={handleRenderNginx}
              />
            ) : (
              <TabPlaceholder loading={refreshing} />
            ))}
        </main>
      </div>

      <ActionToast result={toast} onDismiss={() => setToast(null)} />
    </div>
  );
};
