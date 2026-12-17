import React, { useState } from "react";
import { Lock, Shield, Terminal } from "lucide-react";
import type { AuthSession } from "../types";

interface Props {
  session: AuthSession;
  onLogin: (username: string, password: string) => Promise<void>;
}

export const LoginView: React.FC<Props> = ({ session, onLogin }) => {
  const [username, setUsername] = useState(session.demo_hint?.username || "admin");
  const [password, setPassword] = useState(session.demo_hint?.password || "");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setSubmitting(true);
    try {
      await onLogin(username, password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "认证失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-carbon px-4">
      <div className="w-full max-w-md rounded-lg border border-hairline bg-surface-1 p-7">
        <div className="mb-6 flex items-center justify-between border-b border-hairline pb-5">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-md border border-zinc-700 bg-surface-2 text-zinc-100">
              <Shield className="h-4.5 w-4.5 text-emerald-400" strokeWidth={1.5} />
            </div>
            <div>
              <h1 className="text-base font-semibold tracking-tight text-zinc-100">
                CMCC Cloud Theater
              </h1>
              <p className="font-mono text-[11px] text-zinc-500">
                ZERO-RATING 302 CONTROL CONSOLE
              </p>
            </div>
          </div>
          <span
            className={`rounded border px-2 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-widest ${
              session.mode === "demo"
                ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                : "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
            }`}
          >
            {session.mode.toUpperCase()}
          </span>
        </div>

        {session.mode === "live" && !session.password_configured && (
          <div className="mb-5 rounded-md border border-amber-500/35 bg-amber-500/10 p-3.5 text-xs text-amber-200">
            <div className="mb-1 flex items-center gap-1.5 font-medium text-amber-300">
              <Terminal className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>尚未配置管理员口令（安全写门禁已开启）</span>
            </div>
            <p className="leading-relaxed text-amber-200/85">
              请在 <span className="font-mono">.env</span> 中配置{" "}
              <span className="font-mono">FT_WEB_ADMIN_PASSWORD</span> 与{" "}
              <span className="font-mono">FT_WEB_SESSION_SECRET</span> 后重启容器；或设置{" "}
              <span className="font-mono">FT_WEB_DEMO_MODE=true</span> 进入高保真只读演示环境。
            </p>
          </div>
        )}

        {session.demo_hint && (
          <div className="mb-5 rounded-md border border-hairline bg-carbon p-3 font-mono text-[11px] text-zinc-400">
            <div className="mb-1 text-[10px] uppercase tracking-wider text-zinc-500">
              DEMO CREDENTIALS (HttpOnly Session Cookie)
            </div>
            <div className="flex items-center justify-between text-zinc-300">
              <span>USER: {session.demo_hint.username}</span>
              <span>PASS: {session.demo_hint.password}</span>
            </div>
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label htmlFor="login-user" className="mb-1.5 block text-xs font-medium text-zinc-400">
              管理员账号
            </label>
            <input
              id="login-user"
              data-testid="login-username"
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              required
              className="w-full rounded-md border border-hairline bg-carbon px-3 py-2 font-mono text-sm text-zinc-100 outline-none transition focus:border-zinc-500"
            />
          </div>

          <div>
            <label htmlFor="login-pass" className="mb-1.5 block text-xs font-medium text-zinc-400">
              访问口令
            </label>
            <input
              id="login-pass"
              data-testid="login-password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              required
              className="w-full rounded-md border border-hairline bg-carbon px-3 py-2 font-mono text-sm text-zinc-100 outline-none transition focus:border-zinc-500"
            />
          </div>

          {error && (
            <div
              data-testid="login-error"
              className="rounded border border-red-500/35 bg-red-500/10 px-3 py-2 text-xs text-red-300"
            >
              {error}
            </div>
          )}

          <button
            type="submit"
            data-testid="login-submit"
            disabled={submitting}
            className="flex w-full items-center justify-center gap-2 rounded-md border border-zinc-700 bg-zinc-100 px-4 py-2 text-sm font-medium text-zinc-950 transition hover:bg-white disabled:opacity-50"
          >
            <Lock className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>{submitting ? "正在建立安全会话..." : "进入控制中枢"}</span>
          </button>
        </form>

        <div className="mt-5 flex items-center justify-between border-t border-hairline pt-4 font-mono text-[10px] text-zinc-500">
          <span>Zero-139-Poll Telemetry</span>
          <span>writer.lock Serialized</span>
        </div>
      </div>
    </div>
  );
};
