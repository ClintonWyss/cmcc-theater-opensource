import React, { useEffect, useState } from "react";
import { Check, FileCode2, KeyRound, Lock, RefreshCw, Save, ShieldCheck } from "lucide-react";
import type { ActionResult, ConfigData } from "../types";

interface Props {
  data: ConfigData;
  writesEnabled: boolean;
  busyAction: string | null;
  onSaveConfig: (updates: Record<string, string>) => Promise<{ updated: string[]; gateway_render_recommended: boolean }>;
  onRenderNginx: () => Promise<ActionResult>;
}

export const ConfigGatewayPage: React.FC<Props> = ({
  data,
  writesEnabled,
  busyAction,
  onSaveConfig,
  onRenderNginx,
}) => {
  const [activeGroup, setActiveGroup] = useState(data.groups[0]?.id || "gateway");
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [dirtyKeys, setDirtyKeys] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);
  const [renderResult, setRenderResult] = useState<ActionResult | null>(null);
  const [needsRender, setNeedsRender] = useState(false);

  useEffect(() => {
    const initial: Record<string, string> = {};
    for (const grp of data.groups) {
      for (const it of grp.items) {
        initial[it.key] = it.value;
      }
    }
    setDraft(initial);
    setDirtyKeys(new Set());
  }, [data]);

  const handleChange = (key: string, value: string) => {
    setDraft((prev) => ({ ...prev, [key]: value }));
    setDirtyKeys((prev) => new Set(prev).add(key));
  };

  const handleSave = async () => {
    if (dirtyKeys.size === 0) return;
    setSaving(true);
    try {
      const payload: Record<string, string> = {};
      for (const k of dirtyKeys) {
        payload[k] = draft[k] ?? "";
      }
      const res = await onSaveConfig(payload);
      if (res.gateway_render_recommended) {
        setNeedsRender(true);
      }
      setDirtyKeys(new Set());
    } finally {
      setSaving(false);
    }
  };

  const handleRender = async () => {
    const res = await onRenderNginx();
    setRenderResult(res);
    if (res.rc === 0) {
      setNeedsRender(false);
    }
  };

  const currentGroup = data.groups.find((g) => g.id === activeGroup) || data.groups[0];

  return (
    <div className="space-y-5">
      {/* Top Gateway Render & Security Banner */}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-hairline bg-surface-1 p-5">
        <div>
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-emerald-400" strokeWidth={1.5} />
            <h2 className="text-sm font-semibold text-zinc-100">
              环境变量与免流网关配置台 (scripts/lib/ft_env.py)
            </h2>
          </div>
          <p className="mt-1 text-xs text-zinc-500">
            所有密钥字段默认以掩码展示，后端永不明文回传已保存口令与 Token；配置源{" "}
            <span className="font-mono text-zinc-400">{data.source}</span>
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          <button
            type="button"
            data-testid="save-config-btn"
            disabled={!writesEnabled || dirtyKeys.size === 0 || saving}
            onClick={handleSave}
            className="inline-flex items-center gap-1.5 rounded-md border border-zinc-600 bg-zinc-100 px-3.5 py-2 text-xs font-medium text-zinc-950 transition hover:bg-white disabled:opacity-40"
          >
            <Save className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>{saving ? "保存中..." : `保存变更 (${dirtyKeys.size})`}</span>
          </button>

          <button
            type="button"
            data-testid="render-nginx-btn"
            disabled={!writesEnabled || busyAction !== null}
            onClick={handleRender}
            className={`inline-flex items-center gap-1.5 rounded-md border px-3.5 py-2 text-xs font-medium transition disabled:opacity-45 ${
              needsRender
                ? "border-amber-500/45 bg-amber-500/15 text-amber-300 hover:bg-amber-500/25"
                : "border-emerald-500/35 bg-emerald-500/15 text-emerald-300 hover:bg-emerald-500/25"
            }`}
          >
            <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span>渲染 Nginx 网关并校验语法</span>
          </button>
        </div>
      </div>

      {/* Group Tabs + Config Form */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <div className="space-y-1.5 lg:col-span-3">
          {data.groups.map((grp) => {
            const active = grp.id === currentGroup?.id;
            const secretCnt = grp.items.filter((i) => i.is_secret).length;
            return (
              <button
                key={grp.id}
                type="button"
                data-testid={`config-tab-${grp.id}`}
                onClick={() => setActiveGroup(grp.id)}
                className={`flex w-full flex-col rounded-md border p-3 text-left transition ${
                  active
                    ? "border-zinc-600 bg-surface-2 text-zinc-100"
                    : "border-hairline bg-surface-1 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium">{grp.title}</span>
                  <span className="font-mono text-[10px] text-zinc-500 tabular-nums">
                    {grp.items.length}
                  </span>
                </div>
                <span className="mt-1 line-clamp-1 text-[11px] text-zinc-500">{grp.subtitle}</span>
                {secretCnt > 0 && (
                  <span className="mt-1.5 inline-flex items-center gap-1 font-mono text-[10px] text-zinc-500">
                    <Lock className="h-2.5 w-2.5" strokeWidth={1.5} />
                    <span>{secretCnt} 项掩码凭据</span>
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <div className="space-y-4 lg:col-span-9">
          {/* Nginx Rendered Directives Preview — elevated above form when rendered */}
          <div className="rounded-lg border border-hairline bg-surface-1 p-4">
            <div className="mb-2.5 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FileCode2 className="h-4 w-4 text-zinc-400" strokeWidth={1.5} />
                <h3 className="text-sm font-semibold text-zinc-100">
                  公网免流网关渲染与语法校验输出 (configs/nginx/render-nginx.sh)
                </h3>
              </div>
              {renderResult?.validation && (
                <span
                  data-testid="nginx-validation-status"
                  className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono text-[11px] ${
                    renderResult.validation.syntax_ok
                      ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
                      : "border-red-500/35 bg-red-500/10 text-red-300"
                  }`}
                >
                  <Check className="h-3 w-3" strokeWidth={1.75} />
                  <span>
                    {renderResult.validation.syntax_ok
                      ? `SYNTAX OK · ${renderResult.validation.rendered_bytes} B`
                      : "VALIDATION FAILED"}
                  </span>
                </span>
              )}
            </div>

            {renderResult?.validation ? (
              <pre
                data-testid="nginx-preview-output"
                className="max-h-44 overflow-auto rounded-md border border-hairline bg-carbon p-3 font-mono text-[11px] leading-relaxed text-zinc-300"
              >
                {renderResult.validation.directives_preview.join("\n")}
              </pre>
            ) : (
              <div className="rounded-md border border-hairline bg-carbon px-3.5 py-2.5 font-mono text-[11px] text-zinc-500">
                点击右上角「渲染 Nginx 网关并校验语法」，将自动依据当前域名、端口与只读 WebDAV 账号重新生成 mv-public-only.conf 并核验零未解析占位符。
              </div>
            )}
          </div>

          {currentGroup && (
            <div className="rounded-lg border border-hairline bg-surface-1 p-4">
              <div className="mb-3 border-b border-hairline pb-2.5">
                <h3 className="text-sm font-semibold text-zinc-100">{currentGroup.title}</h3>
                <p className="mt-0.5 text-xs text-zinc-500">{currentGroup.subtitle}</p>
              </div>

              <div className="space-y-2.5">
                {currentGroup.items.map((item) => {
                  const isDirty = dirtyKeys.has(item.key);
                  return (
                    <div
                      key={item.key}
                      className="grid grid-cols-1 items-center gap-2 rounded-md border border-hairline bg-carbon px-3 py-2.5 sm:grid-cols-12"
                    >
                      <div className="sm:col-span-5">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-xs font-medium text-zinc-200">
                            {item.key}
                          </span>
                          {item.is_secret && (
                            <span className="inline-flex items-center gap-1 rounded border border-zinc-700 bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
                              <KeyRound className="h-2.5 w-2.5" strokeWidth={1.5} />
                              <span>{item.configured ? item.hint : "未配置"}</span>
                            </span>
                          )}
                          {isDirty && (
                            <span className="h-1.5 w-1.5 rounded-full bg-amber-400" title="已修改未保存" />
                          )}
                        </div>
                        {item.description && (
                          <div className="mt-0.5 line-clamp-1 text-[11px] text-zinc-500">{item.description}</div>
                        )}
                      </div>

                      <div className="sm:col-span-7">
                        <input
                          type={item.is_secret ? "password" : "text"}
                          data-testid={`cfg-input-${item.key}`}
                          value={draft[item.key] ?? ""}
                          onChange={(e) => handleChange(item.key, e.target.value)}
                          placeholder={item.is_secret ? "输入新密钥以覆写（留空或保持掩码则不变）" : item.default || "未设置"}
                          disabled={!writesEnabled}
                          className="w-full rounded border border-hairline bg-surface-1 px-3 py-1.5 font-mono text-xs text-zinc-100 placeholder-zinc-600 outline-none transition focus:border-zinc-500 disabled:opacity-50"
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
