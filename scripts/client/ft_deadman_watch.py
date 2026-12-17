#!/usr/bin/env python3
"""ft_deadman_watch.py — Out-of-band Dead Man's Switch on external VPS for CMCC Theater control-node guards.

Control node's ft_health_guard.py writes structured JSON heartbeat to FT_DMS_HEARTBEAT_PATH every 30m:
  {"ts": 1796100000, "mac_ok": true, "nas_ok": true, "notify_ok": true, "err": ""}
(Backwards-compatible with legacy plain Unix timestamp.)

Distinct Telegram alerts:
  1. mac_offline   : heartbeat older than 2.5h (quiet-hours 00:00-07:30 CST extended to 6h)
  2. feishu_broken : Control node alive, notify_ok=false persisted >= 2 consecutive checks (~30m+)
  3. nas_down      : Control node alive, nas_ok=false persisted > 2.5h (quiet-hours 6h)
"""
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

ENV_FILE = "/etc/ft-dms.env"
HB_FILE = "/var/lib/ft-dms/mac_heartbeat"
STATE_FILE = "/var/lib/ft-dms/state.json"
MAX_AGE_DAY = int(2.5 * 3600)
MAX_AGE_NIGHT = int(6.0 * 3600)
REMIND_INTERVAL = 12 * 3600


def load_env():
    env = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def cst_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))


def in_quiet_hours():
    t = cst_now()
    return (0, 0) <= (t.hour, t.minute) < (7, 30)


def send_tg(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
            return bool(body.get("ok"))
    except Exception as e:
        print(f"[{cst_now().strftime('%F %T')}] ft-deadman-watch: send_tg failed: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def parse_heartbeat():
    if not os.path.exists(HB_FILE):
        return {"ts": 0.0, "mac_ok": False, "nas_ok": True, "notify_ok": True, "err": ""}
    raw = ""
    try:
        with open(HB_FILE, encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        pass
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            return {
                "ts": float(d.get("ts") or os.path.getmtime(HB_FILE)),
                "mac_ok": bool(d.get("mac_ok", True)),
                "nas_ok": bool(d.get("nas_ok", True)),
                "notify_ok": bool(d.get("notify_ok", True)),
                "err": str(d.get("err") or "")[:120],
            }
        except Exception:
            pass
    try:
        ts = float(raw)
    except Exception:
        ts = os.path.getmtime(HB_FILE)
    return {"ts": ts, "mac_ok": True, "nas_ok": True, "notify_ok": True, "err": ""}


def main():
    dry = "--dry" in sys.argv
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print(f"[{cst_now().strftime('%F %T')}] ft-deadman-watch: missing telegram config", file=sys.stderr)
        return 1

    now = time.time()
    hb = parse_heartbeat()
    hb_ts = hb["ts"]
    age = max(0.0, now - hb_ts) if hb_ts > 0 else 999999.0
    st = load_state()
    limit = MAX_AGE_NIGHT if in_quiet_hours() else MAX_AGE_DAY

    # Track sustained sub-channel failures when Mac is online (dedup by hb["ts"] so 15m cron never double-counts 30m heartbeat)
    if age <= limit:
        hb_ts_i = int(hb_ts)
        is_new_hb = hb_ts_i > 0 and hb_ts_i != int(st.get("last_seen_hb_ts") or 0)
        if not hb["notify_ok"]:
            if is_new_hb or int(st.get("notify_fail_streak") or 0) == 0:
                st["notify_fail_streak"] = int(st.get("notify_fail_streak") or 0) + 1
        else:
            st["notify_fail_streak"] = 0
        if hb_ts_i > 0:
            st["last_seen_hb_ts"] = hb_ts_i
        if not hb["nas_ok"]:
            if not st.get("nas_fail_since"):
                st["nas_fail_since"] = now
        else:
            st["nas_fail_since"] = 0

    if dry:
        print(
            f"dry: age={age:.1f}s limit={limit}s nas_ok={hb['nas_ok']} notify_ok={hb['notify_ok']} "
            f"alerting={st.get('alerting')} feishu_alert={st.get('feishu_alerting')} nas_alert={st.get('nas_alerting')}"
        )
        return 0

    # 1) Mac offline check
    alerting = bool(st.get("alerting"))
    last_alert = float(st.get("last_alert_at") or 0)
    if age > limit:
        if (not alerting) or (now - last_alert >= REMIND_INTERVAL):
            hrs = age / 3600.0
            msg = (
                f"⚠️ 家庭影院 Mac 守护离线（Dead Man's Switch）\n"
                f"已超过 {hrs:.1f} 小时未收到控制端守护心跳。\n"
                f"告警投递、异机加密灾备与播放器自动刮削可能已暂停，请检查控制端节点状态。"
            )
            if send_tg(token, chat_id, msg):
                st["alerting"] = True
                st["last_alert_at"] = now
        save_state(st)
        return 0
    elif alerting:
        if send_tg(token, chat_id, "✅ 家庭影院 Mac 守护心跳已恢复正常（Dead Man's Switch）。"):
            st["alerting"] = False
            st["last_recovered_at"] = now

    # 2) Mac online but Feishu notify broken
    f_alerting = bool(st.get("feishu_alerting"))
    f_last = float(st.get("last_feishu_alert_at") or 0)
    if int(st.get("notify_fail_streak") or 0) >= 2:
        if (not f_alerting) or (now - f_last >= REMIND_INTERVAL):
            msg = (
                f"🚨 家庭影院 Mac 个人飞书投递通道异常（Dead Man's Switch）\n"
                f"控制端守护在线，但连续 {st['notify_fail_streak']} 轮告警投递失败（{hb['err'] or 'notify failed'}）。\n"
                f"请检查控制端告警通道与 Webhook/通知服务连接。"
            )
            if send_tg(token, chat_id, msg):
                st["feishu_alerting"] = True
                st["last_feishu_alert_at"] = now
    elif f_alerting and hb["notify_ok"]:
        if send_tg(token, chat_id, "✅ 家庭影院 Mac 个人飞书投递通道已恢复正常（Dead Man's Switch）。"):
            st["feishu_alerting"] = False

    # 3) Mac online but NAS persistently unreachable/incomplete
    n_alerting = bool(st.get("nas_alerting"))
    n_last = float(st.get("last_nas_alert_at") or 0)
    nas_fail_since = float(st.get("nas_fail_since") or 0)
    if nas_fail_since > 0 and (now - nas_fail_since) > limit:
        if (not n_alerting) or (now - n_last >= REMIND_INTERVAL):
            hrs = (now - nas_fail_since) / 3600.0
            msg = (
                f"⚠️ 家庭影院 NAS 节点持续失联/巡检中断（Dead Man's Switch）\n"
                f"控制端守护在线，但服务端已连续 {hrs:.1f} 小时异常（{hb['err'] or 'nas_ok=false'}）。"
            )
            if send_tg(token, chat_id, msg):
                st["nas_alerting"] = True
                st["last_nas_alert_at"] = now
    elif n_alerting and hb["nas_ok"]:
        if send_tg(token, chat_id, "✅ 家庭影院 NAS 巡检连接已恢复正常（Dead Man's Switch）。"):
            st["nas_alerting"] = False

    save_state(st)
    return 0


if __name__ == "__main__":
    sys.exit(main())
