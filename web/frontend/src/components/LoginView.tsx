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
      setError(err instanceof Error ? err.message : "登录失败，请检查账号和密码");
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
                移动云盘家庭影院
              </h1>
              <p className="text-xs text-zinc-500">
                个人片库管理与运行状态中心
              </p>
            </div>
          </div>
          <span
            className={`rounded border px-2 py-0.5 text-[11px] font-medium ${
              session.mode === "demo"
                ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                : "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
            }`}
          >
            {session.mode === "demo" ? "演示模式" : "运行模式"}
          </span>
        </div>

        {session.mode === "live" && !session.password_configured && (
          <div className="mb-5 rounded-md border border-amber-500/35 bg-amber-500/10 p-3.5 text-xs text-amber-200">
            <div className="mb-1 flex items-center gap-1.5 font-medium text-amber-300">
              <Terminal className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>当前处于安全只读模式，只能查看不能修改</span>
            </div>
            <p className="leading-relaxed text-amber-200/85">
              您还未设置管理后台登录密码。如需在网页里操作，请先在{" "}
              <span className="font-mono">.env</span> 中填好登录密码{" "}
              <span className="font-mono">FT_WEB_ADMIN_PASSWORD</span>{" "}
              并按说明把挂载权限改成可读写后重启容器；如果想先体验界面，可开启演示模式（
              <span className="font-mono">FT_WEB_DEMO_MODE=true</span>）。
            </p>
          </div>
        )}

        {session.demo_hint && (
          <div className="mb-5 rounded-md border border-hairline bg-carbon p-3 text-xs text-zinc-400">
            <div className="mb-1.5 text-[11px] text-zinc-500">
              演示模式体验账号（无需接云盘，模拟数据预览）
            </div>
            <div className="flex items-center justify-between font-mono text-[11px] text-zinc-300">
              <span>账号：{session.demo_hint.username}</span>
              <span>密码：{session.demo_hint.password}</span>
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
              管理后台登录密码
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
            <span>{submitting ? "正在验证登录..." : "进入控制中心"}</span>
          </button>
        </form>

        <div className="mt-5 flex items-center justify-between border-t border-hairline pt-4 text-[11px] text-zinc-500">
          <span>仅读本地状态，不耗云盘额度</span>
          <span>自动防并发冲突保护</span>
        </div>
      </div>
    </div>
  );
};
