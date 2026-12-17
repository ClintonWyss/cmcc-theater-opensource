#!/usr/bin/env python3
from __future__ import annotations
"""ft_health_guard v3.1 — CMCC Cloud Theater 告警投递与巡检守护（控制端脚本）。

架构与隔离原则：
1. 服务端（NAS）不持有外部告警凭据，`scripts/ft_nas_alert.py` 仅在服务端本机计算巡检结果并写入：
   - `_fill/nas_alert_state.json`（最新 50 项巡检状态快照）
   - `_fill/personal_feishu_outbox.json`（按需触发的通知待发队列）
2. 本控制端守护通过 SSH 定时拉取上述状态文件并投递告警（或由 Phase-2 Web 管理台直接消费）：
   - 正常状态 100% 静默，不发送例行播报；
   - 仅在「新增/变化巡检告警」「巡检恢复」「SSH 失联 / 巡检停滞 >4.5h」时主动通知（夜间 00:00–07:30 仅放行 P0）；
   - 配置/代码/DB 的异机加密备份由 `scripts/client/ft_offsite_sync.py` 负责；
   - 对外只读 WebDAV 由独立容器 `ft-webdav` 仅挂载 `./strm` 提供。

人工本地闭环：`--local-reconcile` 只读匹配且30分钟内的服务端完整快照；
全部P0/P1与防抖项恢复后留本地审计、保留恢复通知pending。
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
HD = Path(os.environ.get("FT_CLIENT_HOME") or (HOME / ".cmcc-theater")).expanduser()
LOG = HD / "logs" / "ft-health-guard.log"
STATE = HD / "state" / "ft-health-guard.json"
CFG_FILE = Path(os.environ.get("FT_CLIENT_CONFIG") or (HD / "config" / "client-ops.json")).expanduser()
LOCK_FILE = Path("/tmp/ft-health-guard.lock")
OUTBOX_LOCK_FILE = Path("/tmp/ft-outbox-fast.lock")
OUTBOX_STATE = HD / "state" / "ft-outbox-delivery.json"
# 直连通知的幂等投递账本（0600，保留 uuid/pending/message_id）。
NOTIFY_LEDGER = HD / "state" / "ft-feishu-delivery.json"
CLOSURE_AUDIT = HD / "state" / "ft-health-closures.json"
LOCAL_RECONCILE_MAX_AGE = 1800
NAS_OUTBOX_LOCK_FILE = "/tmp/ft_outbox.lock"
NAS_OUTBOX_ACK_LOCK_BUDGET = 10.0
_RUN_DEADLINE = None
FULL_RUN_BUDGET = 1200
FAST_RUN_BUDGET = 180
CST = datetime.timezone(datetime.timedelta(hours=8))
SSH = "/usr/bin/ssh"

# 本地通知帮助模块与守护同目录。
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import ft_webhook_notify as ft_notify  # noqa: E402
except Exception as _notify_import_err:  # 模块缺失时 fail closed，不回退无幂等通道
    ft_notify = None
    _NOTIFY_IMPORT_ERR = "%s: %s" % (type(_notify_import_err).__name__, _notify_import_err)
else:
    _NOTIFY_IMPORT_ERR = ""
try:
    import feishu_plain_language as fpl  # noqa: E402
except Exception:  # pragma: no cover - helper is deployed beside this script
    fpl = None

# Full-health episodes are keyed by anomaly identity, never by a polling clock.

def bounded_run(cmd, timeout=30, **kwargs):
    """One command deadline, including descendants; honor the caller's run budget."""
    remaining = timeout
    if _RUN_DEADLINE is not None:
        remaining = min(float(timeout), _RUN_DEADLINE - time.monotonic())
    if remaining <= 0:
        raise subprocess.TimeoutExpired(cmd, timeout)
    input_data = kwargs.pop("input", None)
    capture = kwargs.pop("capture_output", False)
    check = kwargs.pop("check", False)
    if capture:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input_data is not None:
        kwargs["stdin"] = subprocess.PIPE
    proc = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:
        out, err = proc.communicate(input=input_data, timeout=remaining)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            # A daemonized descendant must not keep inherited pipes open forever.
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            proc.wait(timeout=2)
        raise
    result = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if check:
        result.check_returncode()
    return result


def budget_sleep(seconds: float) -> None:
    if _RUN_DEADLINE is not None:
        seconds = min(seconds, max(0, _RUN_DEADLINE - time.monotonic()))
    if seconds > 0:
        time.sleep(seconds)


def _fmt_cst(ts: float | None) -> str:
    t = time.time() if not ts else float(ts)
    return datetime.datetime.fromtimestamp(t, CST).strftime("%Y-%m-%d %H:%M:%S")


def _load_mac_cfg() -> dict:
    try:
        return json.loads(CFG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_CFG = _load_mac_cfg()
KEY = str(Path(os.environ.get("FT_NAS_SSH_KEY") or _CFG.get("nas_ssh_key") or (HOME / ".ssh" / "id_ed25519")).expanduser())
NAS = str(os.environ.get("FT_NAS_SSH_TARGET") or _CFG.get("nas_user_host") or "")
NAS_PORT = str(os.environ.get("FT_NAS_SSH_PORT") or _CFG.get("nas_ssh_port") or "22")
CASX_DIR = str(os.environ.get("FT_BASE_DIR") or _CFG.get("casx_dir") or "/opt/cmcc-theater")
REMOTE_HC = f"cd {CASX_DIR} && python3 scripts/ft_healthcheck.py"
NOTIFY_TO = str(os.environ.get("FT_NOTIFY_TARGET") or _CFG.get("notify_to") or "")
DMS_SSH_HOST = str(os.environ.get("FT_DMS_SSH_HOST") or _CFG.get("dms_ssh_host") or "")
DMS_HEARTBEAT_PATH = str(os.environ.get("FT_DMS_HEARTBEAT_PATH") or _CFG.get("dms_heartbeat_path") or "/var/lib/ft-dms/mac_heartbeat")
MAX_NAS_STATE_AGE = int(4.5 * 3600)
NAS_BOOT_GRACE_SECONDS = 180
PILOT_EXPIRY_WARN_SECONDS = 48 * 3600
PILOT_EXPIRY_REMIND_SECONDS = 12 * 3600
PERSISTENT_REMIND_SECONDS = 24 * 3600
QUIET_HOURS_START = (0, 0)   # 00:00
QUIET_HOURS_END = (7, 30)    # 07:30（仅延迟 P1，P0 始终穿透立即告警）


SCRAPER_LOCK_DIR = Path('/tmp/ft-player-scrape.lock.d')
SCRAPER_STALE_SECONDS = 36 * 3600
SCRAPER_LOCK_MAX_SECONDS = 50 * 60
SCRAPER_LAUNCH_LABEL = os.environ.get('FT_SCRAPER_LAUNCH_LABEL', 'com.example.cmcc-theater.player-scrape')
SCRAPER_LAUNCH_MISSING_GRACE = int(4.5 * 3600)
SCRAPER_EXIT_GRACE = 30 * 60
SCRAPER_PUBLICATION_GRACE = 6 * 3600


def scraper_launchd_snapshot() -> dict:
    """Read launchd without kickstart/bootstrap or changing a job's state."""
    try:
        result = bounded_run(['/bin/launchctl', 'print',
            'gui/%d/%s' % (os.getuid(), SCRAPER_LAUNCH_LABEL)],
            capture_output=True, text=True, timeout=5)
        if result.returncode:
            return {'available': False, 'error': 'job_unavailable'}
        text = result.stdout or ''
        state = re.search(r'^\s*state = (.+)$', text, re.M)
        code = re.search(r'^\s*last exit code = (-?\d+)\s*$', text, re.M)
        terminating = re.search(r'^\s*last terminating signal = (.+)$', text, re.M)
        runs = re.search(r'^\s*runs = (\d+)\s*$', text, re.M)
        return {'available': True, 'state': state.group(1).strip() if state else 'unknown',
                'last_exit_code': int(code.group(1)) if code else None,
                'last_terminating_signal': terminating.group(1).strip()[:80] if terminating else None,
                'runs': int(runs.group(1)) if runs else None}
    except (OSError, subprocess.SubprocessError):
        return {'available': False, 'error': 'launchctl_unreadable'}


def scraper_publication_snapshot() -> dict | None:
    """Read only publisher evidence; never infer a library item from file counts."""
    code = ("import json,pathlib\n"
        f"p=pathlib.Path({(CASX_DIR + '/_fill/strm_publish_state.json')!r})\n"
        "d=json.loads(p.read_text(encoding='utf-8'))\n"
        "print(json.dumps({k:d.get(k) for k in ('struct_signature','signature',"
        "'struct_changed_at','published_at','publish_status')}))\n")
    rc, out, _err = ssh_cmd('python3 -', timeout=12, stdin_text=code)
    if rc:
        return None  # NAS connectivity is evaluated by the existing NAS checks.
    try:
        data = json.loads(out)
        signature = str(data.get('struct_signature') or data.get('signature') or '')
        changed = float(data.get('struct_changed_at') or data.get('published_at') or 0)
        if not signature or changed <= 0:
            return None
        return {'signature': signature, 'changed_at': changed,
                'status': str(data.get('publish_status') or '')}
    except (ValueError, TypeError, AttributeError):
        return None


def scraper_is_frontmost() -> bool | None:
    """Observe foreground application; do not launch or query the media client."""
    try:
        front = bounded_run(['/usr/bin/lsappinfo', 'front'],
                            capture_output=True, text=True, timeout=3)
        if front.returncode or not (front.stdout or '').strip():
            return None
        name = bounded_run(['/usr/bin/lsappinfo', 'info', '-only', 'name', front.stdout.strip()],
                           capture_output=True, text=True, timeout=3)
        if name.returncode:
            return None
        return '网易爆米花' in (name.stdout or '')
    except (OSError, subprocess.SubprocessError):
        return None


def _scraper_independent_reasons(monitor: dict, now: float, last_ok: float) -> list:
    reasons = []
    launch = scraper_launchd_snapshot()
    monitor['launchd'] = launch
    if not launch.get('available'):
        since = float(monitor.setdefault('launchd_unavailable_since', now))
        if now - since >= SCRAPER_LAUNCH_MISSING_GRACE:
            reasons.append('launchd_unavailable')
    else:
        monitor.pop('launchd_unavailable_since', None)
        code = launch.get('last_exit_code')
        terminating = launch.get('last_terminating_signal')
        failed = ((code is not None and code != 0) or (code is None and terminating))
        failed = bool(failed and launch.get('state') != 'running')
        key = '%s:%s:%s' % (launch.get('runs'), code, terminating if code is None else '')
        failure = monitor.get('launchd_failure')
        if failed:
            if not isinstance(failure, dict) or failure.get('key') != key:
                failure = {'key': key, 'observed_at': now, 'last_ok_at': last_ok}
                monitor['launchd_failure'] = failure
            # A subsequent manual/scheduled success supersedes a stale exit.
            if (last_ok <= float(failure.get('last_ok_at') or 0)
                    and now - float(failure['observed_at']) >= SCRAPER_EXIT_GRACE):
                reasons.append('launchd_exit_nonzero')
        else:
            monitor.pop('launchd_failure', None)

    publication = scraper_publication_snapshot()
    monitor['publication_probe_ok'] = publication is not None
    monitor['publication_deferred_foreground'] = False
    if publication is None:
        if 'publication_unacknowledged' in monitor.get('reasons', []):
            reasons.append('publication_unacknowledged')
            monitor['publication_deferred_foreground'] = True
        return reasons
    monitor['publication'] = publication
    try:
        acknowledged = (HD/'state/player-scrape.manifest_sig').read_text().strip().split('|', 1)[0]
    except FileNotFoundError:
        acknowledged = ''
    except OSError:
        reasons.append('publication_ack_unreadable')
        return reasons
    if publication['changed_at'] > now + 300:
        monitor['publication_probe_ok'] = False
        return reasons
    if acknowledged == publication['signature']:
        monitor.pop('publication_pending_since', None)
        monitor['publication_last_ok_at'] = last_ok
        monitor['publication_acknowledged'] = True
        return reasons
    monitor['publication_acknowledged'] = False
    if last_ok > float(monitor.get('publication_last_ok_at') or 0):
        monitor.pop('publication_pending_since', None)
    monitor['publication_last_ok_at'] = last_ok
    # Keep the oldest unacknowledged change across rolling new publications.
    first = float(monitor.setdefault('publication_pending_since',
        max(publication['changed_at'], last_ok or float(monitor['first_seen_at']))))
    if now - first < SCRAPER_PUBLICATION_GRACE:
        return reasons
    foreground = scraper_is_frontmost()
    monitor['publication_deferred_foreground'] = foreground is not False
    if foreground is False or 'publication_unacknowledged' in monitor.get('reasons', []):
        reasons.append('publication_unacknowledged')
    return reasons


def check_scraper_health(st: dict, now: float) -> bool:
    """Independent read-only evidence, with no scrape/client/launchd mutation."""
    monitor = st.setdefault('scraper_monitor', {})
    monitor.setdefault('first_seen_at', now)
    reasons = []
    last_ok = 0.0
    last_ok_file = HD / 'state/player-scrape.last_ok_ts'
    try:
        last_ok = float(last_ok_file.read_text().strip())
        if not (0 < last_ok <= now + 300):
            reasons.append('invalid_success_timestamp')
        elif now - last_ok >= SCRAPER_STALE_SECONDS:
            reasons.append('success_stale')
    except FileNotFoundError:
        if now - float(monitor['first_seen_at']) >= SCRAPER_STALE_SECONDS:
            reasons.append('never_succeeded')
    except (ValueError, OSError):
        reasons.append('success_state_unreadable')
    try:
        age = now - SCRAPER_LOCK_DIR.stat().st_mtime
        if age >= SCRAPER_LOCK_MAX_SECONDS:
            # A stale lock with a live PID, missing PID or a dead PID can all
            # prevent future launchd runs; do not kill or remove it here.
            reasons.append('lock_overdue')
    except FileNotFoundError:
        pass
    except OSError:
        reasons.append('lock_state_unreadable')
    reasons.extend(_scraper_independent_reasons(monitor, now, last_ok))
    monitor.update(checked_at=now, last_ok_at=last_ok, reasons=reasons, healthy=not reasons)
    if reasons:
        sig = ','.join(reasons)
        last_sent = float(monitor.get('last_alert_at') or 0)
        due = (not monitor.get('alerting') or monitor.get('sig') != sig
               or now - last_sent >= PERSISTENT_REMIND_SECONDS)
        defer_publication = (reasons == ['publication_unacknowledged']
                             and monitor.get('publication_deferred_foreground'))
        if due and not in_quiet_hours() and not defer_publication:
            pending = monitor.get('pending')
            if not isinstance(pending, dict) or pending.get('sig') != sig:
                pending = {'sig': sig, 'key': 'scraper:health:%d' % int(now * 1000),
                    'text': '⚠️ 家庭影院 Mac 自动刮削异常（独立巡检）\n原因：%s；最近成功：%s。请检查刮削 LaunchAgent、锁与爆米花/WebDAV。' % (
                        sig, _fmt_cst(last_ok) if last_ok else '未记录')}
                monitor['pending'] = pending
                save_state(st)  # Persist exact body/key before any external send.
            if not notify(pending['text'], event_key=pending['key'], deadline=_RUN_DEADLINE):
                return False
            monitor.update(alerting=True, sig=sig, last_alert_at=now,
                           episode_key=pending['key'])
            monitor.pop('pending', None)
    else:
        # No confirmed alert needs no recovery notification. Drop an unsent
        # event only after recovery; sent-but-unconfirmed stays in the ledger.
        monitor.pop('pending', None)
        if monitor.get('alerting') and not in_quiet_hours():
            if not notify('✅ 家庭影院 Mac 自动刮削已恢复（独立巡检：成功时间、运行锁与已采集调度/发布信号正常）',
                          event_key=str(monitor.get('episode_key')) + ':recovered', deadline=_RUN_DEADLINE):
                return False
            monitor.update(alerting=False, sig='', last_recovered_at=now)
    return True


def scraper_metrics_payload(monitor: dict, now: float) -> dict:
    """A bounded whitelist, without notification text, paths or credentials."""
    publication = monitor.get('publication') or {}
    signature = str(publication.get('signature') or '')
    try:
        acknowledged = (HD/'state/player-scrape.manifest_sig').read_text().strip().split('|', 1)[0]
    except OSError:
        acknowledged = ''
    valid = bool(monitor.get('publication_probe_ok') and signature
                 and 0 < float(publication.get('changed_at') or 0) <= now + 300)
    ack = acknowledged == signature if valid and acknowledged else None
    pending = None
    if valid and ack is not None:
        pending = 0.0 if ack else max(0.0, now - float(
            monitor.get('publication_pending_since') or publication['changed_at']))
    local = datetime.datetime.fromtimestamp(now, CST)
    hhmm = local.hour * 100 + local.minute
    return {'schema': 1, 'source': 'mac-health-guard', 'observed_at': monitor.get('checked_at') or now,
            'last_ok_at': monitor.get('last_ok_at'),
            'ack_signature': acknowledged[:128], 'current_signature': signature[:128],
            'publication_changed_at': publication.get('changed_at'),
            'publication_probe_ok': valid, 'acknowledged': ack,
            'pending_lag_seconds': pending, 'healthy': bool(monitor.get('healthy')),
            'reasons': [str(x)[:80] for x in (monitor.get('reasons') or [])][:20],
            'policy_deferred': bool(monitor.get('publication_deferred_foreground') or 130 <= hhmm < 630)}


def publish_scraper_metrics(monitor: dict, now: float) -> bool:
    """Reuse the existing SSH route for project-local monitoring, without messages."""
    try:
        observed = float(monitor.get('checked_at') or 0)
        if not 0 <= now - observed <= 300 or observed <= 0:
            return False
        payload = scraper_metrics_payload(monitor, now)
    except (ValueError, TypeError, AttributeError):
        return False
    code = ("import json,os,pathlib,sys,time\n"
        f"r=pathlib.Path({CASX_DIR!r});sys.path.insert(0,str(r/'scripts'))\n"
        "from lib.ft_safety import mutation_lock\n"
        f"data=json.loads({json.dumps(payload, ensure_ascii=False)!r})\n"
        "assert abs(time.time()-float(data['observed_at']))<=300\n"
        "p=r/'_fill/mac_scrape_metrics.json'\n"
        "with mutation_lock(timeout=5):\n"
        " try: old=json.loads(p.read_text())\n"
        " except (OSError,ValueError): old={}\n"
        " assert float(old.get('observed_at') or 0)<=float(data['observed_at'])\n"
        " temp=p.with_name(p.name+'.tmp.'+str(os.getpid()))\n"
        " try:\n"
        "  fd=os.open(temp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)\n"
        "  os.fchmod(fd,0o600)\n"
        "  with os.fdopen(fd,'w') as f:\n"
        "   json.dump(data,f,ensure_ascii=False,sort_keys=True);f.write('\\n');f.flush();os.fsync(f.fileno())\n"
        "  os.replace(temp,p)\n"
        " finally:\n"
        "  if temp.exists(): temp.unlink()\n"
        "print('metrics_saved')\n")
    try:
        rc, out, _err = ssh_cmd('python3 -B -', timeout=12, stdin_text=code)
        return rc == 0 and out.strip() == 'metrics_saved'
    except (OSError, subprocess.SubprocessError):
        return False


def _check_inbound_gateway() -> tuple[bool, str]:
    """Optional read-only probe for local inbound gateway state file."""
    gw_file = HD / "gateway_state.json"
    if not gw_file.is_file():
        return True, ""
    try:
        gw = json.loads(gw_file.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"gateway_state_parse:{type(e).__name__}"
    if gw.get("gateway_state") != "running":
        return False, f"gateway_state={gw.get('gateway_state')}"
    pid = gw.get("pid")
    if isinstance(pid, int) and pid > 1:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, f"gateway_pid_dead:{pid}"
        except PermissionError:
            pass
    feishu = (gw.get("platforms") or {}).get("feishu") or {}
    f_state = str(feishu.get("state") or "")
    if f_state != "connected" or feishu.get("needs_attention") is True:
        return False, f"feishu_state={f_state or 'unknown'}"
    return True, ""


def check_feishu_channel_ready() -> tuple[bool, str]:
    """Outbound notification readiness check based on configured direct API credentials."""
    gw_ok, gw_err = _check_inbound_gateway()
    if ft_notify is None:
        return False, "notify_helper_missing"
    try:
        ft_notify.load_credentials()
    except Exception:
        return False, "missing_credentials"
    return True, ("" if gw_ok else "gateway:%s" % gw_err)


def ping_deadman_switch(nas_ok: bool = True, notify_ok: bool = True, last_err: str = "") -> None:
    """Update structured control-node heartbeat on optional external DMS host (with 2 retries)."""
    if not DMS_SSH_HOST or not DMS_HEARTBEAT_PATH:
        return
    payload = json.dumps(
        {
            "ts": int(time.time()),
            "mac_ok": True,
            "nas_ok": bool(nas_ok),
            "notify_ok": bool(notify_ok),
            "err": str(last_err or "")[:120],
        },
        ensure_ascii=False,
    ) + "\n"
    last_warn = ""
    remote_tmp = f"{DMS_HEARTBEAT_PATH}.tmp.{os.getpid()}"
    for attempt in range(2):
        try:
            p = bounded_run(
                [SSH, "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", DMS_SSH_HOST,
                 f"cat > {remote_tmp} && mv -f {remote_tmp} {DMS_HEARTBEAT_PATH}"],
                input=payload,
                capture_output=True, text=True, timeout=30,
            )
            if p.returncode == 0:
                if attempt > 0:
                    log("dms heartbeat ok on retry %d" % (attempt + 1))
                return
            last_warn = "rc=%s err=%s" % (p.returncode, (p.stderr or "")[:120])
        except Exception as e:
            last_warn = "%s: %s" % (type(e).__name__, e)
        if attempt == 0:
            budget_sleep(5)
    log("dms heartbeat warn after 2 attempts: %s" % last_warn)


def in_quiet_hours() -> bool:
    lt = time.localtime()
    cur = (lt.tm_hour, lt.tm_min)
    return QUIET_HOURS_START <= cur < QUIET_HOURS_END


def has_p0_warn(warns: list[str], escalated_meta: list[dict] | None = None) -> bool:
    for m in (escalated_meta or []):
        if isinstance(m, dict) and str(m.get("tier") or "").upper() == "P0":
            return True
    for w in warns:
        s = str(w or "").strip()
        if s.startswith("❌") or "[P0]" in s:
            return True
    return False


def log(msg: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%F %T"), msg))
    except OSError:
        try:
            import sys
            print("ft guard: log unavailable", file=sys.stderr)
        except OSError:
            pass


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    import os as fileos
    fd = fileos.open(tmp, fileos.O_WRONLY | fileos.O_CREAT | fileos.O_TRUNC | fileos.O_NOFOLLOW, 0o600)
    fileos.close(fd)
    fileos.chmod(tmp, 0o600)
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(STATE))


def fetch_reconciliation_evidence() -> dict:
    """Read matching NAS snapshots only; never collect, notify or acknowledge."""
    program = (
        "import json,pathlib\n"
        f"root=pathlib.Path({CASX_DIR!r})\n"
        "nas=json.loads((root/'_fill/nas_alert_state.json').read_text())\n"
        "health=json.loads(pathlib.Path('/tmp/ft_health.json').read_text())\n"
        "if not isinstance(nas,dict) or not isinstance(health,dict): raise ValueError('snapshot_schema')\n"
        "if not isinstance(nas.get('warns'),list) or not isinstance(nas.get('suppressed_debounced'),list): raise ValueError('alert_lists')\n"
        "if not isinstance(health.get('results'),list): raise ValueError('results_schema')\n"
        "if not all(isinstance(x,dict) for x in health['results']): raise ValueError('result_schema')\n"
        "n={k:nas.get(k) for k in ('complete','last_run_at','collected_at','total_checks','warns_count')}\n"
        "n['actual_warns_count']=len(nas['warns'])\n"
        "n['debounced_count']=len(nas['suppressed_debounced'])\n"
        "h={k:health.get(k) for k in ('complete','generated_at')}\n"
        "h['results']=[{k:x.get(k) for k in ('item','level','tier')} for x in health['results']]\n"
        "print(json.dumps({'nas':n,'health':h},ensure_ascii=False))\n"
    )
    rc, output, _error = ssh_cmd("python3 -", timeout=30, stdin_text=program)
    if rc:
        raise ValueError("snapshot_read_failed")
    value = json.loads(output)
    if not isinstance(value, dict):
        raise ValueError("snapshot_schema_invalid")
    return value


def _warning_item_name(line: str, known_names=()) -> str:
    """Resolve the full structured item name before parsing display text.

    Health labels can contain colons (and labels may share prefixes). Prefer the
    longest exact item name supplied by structured health rows; text parsing is
    only a compatibility fallback for old snapshots.
    """
    body = str(line or "").lstrip("⚠️❌ \t")
    candidates = sorted({str(x).strip() for x in (known_names or ()) if str(x).strip()},
                        key=len, reverse=True)
    for name in candidates:
        if body.startswith(name):
            tail = body[len(name):]
            if not tail or tail.startswith((":", " ", "\t")):
                return name
    # Older alert output has a two-space column separator; do not split on the
    # first colon because it may be part of the item label.
    head = body.split("  ", 1)[0].strip()
    if head != body.strip():
        return head
    before, sep, _after = body.rpartition(": ")
    if sep:
        return before.strip()
    return body.strip()


def _signature_item_names(signature: str) -> list[str]:
    """Parse v2 hex-name signatures and legacy item:bucket[:tier] forms.

    V2 encodes the complete UTF-8 item name as lowercase hex, so colons and
    separators in names cannot be confused with metadata. Legacy signatures
    remain parseable from the right for in-flight alert episodes.
    """
    names = []
    buckets = {"1-3", "4-20", "20+"}
    for part in signature.split("|"):
        fields = part.rsplit(":", 2)
        if len(fields) == 3 and fields[1] in buckets and fields[2] in {"P0", "P1", "P2"}:
            encoded_name = fields[0]
            if encoded_name.startswith("v2."):
                raw_hex = encoded_name[3:]
                if len(raw_hex) % 2 or not re.fullmatch(r"[0-9a-f]*", raw_hex):
                    raise ValueError("previous_alert_signature_invalid")
                try:
                    name = bytes.fromhex(raw_hex).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    raise ValueError("previous_alert_signature_invalid") from None
            else:
                name = encoded_name
        else:
            legacy = part.rsplit(":", 1)
            if len(legacy) != 2 or legacy[1] not in buckets:
                raise ValueError("previous_alert_signature_invalid")
            name = legacy[0]
        if not name.strip() or name in names:
            raise ValueError("previous_alert_signature_invalid")
        names.append(name)
    return names


def local_recovery_record(st: dict, evidence: dict, now: float) -> dict:
    """Fail closed unless a fresh full snapshot proves the old episode recovered.

    `alerting` describes an already delivered notification episode. A local
    recovery observation must not clear it or claim a recovery was delivered.
    """
    nas, health = evidence.get("nas"), evidence.get("health")
    if not isinstance(nas, dict) or not isinstance(health, dict):
        raise ValueError("snapshot_schema_invalid")
    if nas.get("complete") is not True or health.get("complete") is not True:
        raise ValueError("snapshot_incomplete")
    stamps = [nas.get("last_run_at"), nas.get("collected_at"), health.get("generated_at")]
    if any(isinstance(x, bool) or not isinstance(x, (int, float))
           or not 0 < x <= now + 300 or now - x > LOCAL_RECONCILE_MAX_AGE for x in stamps):
        raise ValueError("snapshot_not_fresh")
    if abs(stamps[1] - stamps[2]) > 1:
        raise ValueError("snapshot_generation_mismatch")
    if any(nas.get(key) != 0 or isinstance(nas.get(key), bool)
           for key in ("warns_count", "actual_warns_count", "debounced_count")):
        raise ValueError("unresolved_alerts")
    rows = health.get("results")
    total = nas.get("total_checks")
    if (not isinstance(rows, list) or not rows or isinstance(total, bool)
            or not isinstance(total, int) or total != len(rows)):
        raise ValueError("snapshot_check_count_invalid")
    by_name = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("item"), str)
                or not row["item"].strip() or row["item"] in by_name
                or row.get("level") not in ("ok", "warn", "err")
                or (row.get("tier") not in ("P0", "P1", "P2")
                    and not (row.get("level") == "ok" and row.get("tier") == "OK"))):
            raise ValueError("snapshot_results_invalid")
        if row["level"] != "ok" and not (row["level"] == "warn" and row["tier"] == "P2"):
            raise ValueError("unresolved_health_findings")
        by_name[row["item"]] = row
    prior_sig = str(st.get("sig") or "")
    prior_at = st.get("last_alert_at")
    if (st.get("alerting") is not True or prior_sig in ("", "ok") or isinstance(prior_at, bool)
            or not isinstance(prior_at, (int, float)) or not 0 < prior_at <= now + 300):
        raise ValueError("no_valid_alert_episode")
    if prior_sig != "run-failed":
        names = _signature_item_names(prior_sig)
        if any(not name or name not in by_name or by_name[name]["level"] != "ok" for name in names):
            raise ValueError("previous_alert_not_proved_recovered")
    episode = json.dumps([prior_sig, prior_at], ensure_ascii=False, separators=(",", ":"))
    key = "full-health:recovered:" + hashlib.sha256(episode.encode()).hexdigest()[:24]
    return {"schema": 1, "event_key": key, "status": "locally_recovered_notification_pending",
            "observed_at": now, "source_collected_at": stamps[1], "total_checks": total,
            "previous_sig": prior_sig, "previous_last_alert_at": prior_at,
            "evidence_sha256": hashlib.sha256(json.dumps(evidence, ensure_ascii=False,
                sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "notification_verified": False}


def _run_local_reconcile() -> int:
    """Record local closure proof without ANY external mutation or message."""
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
        if not isinstance(st, dict):
            raise ValueError("local_state_invalid")
        record = local_recovery_record(st, fetch_reconciliation_evidence(), time.time())
        key = record["event_key"]
        pending = st.get("recovery_notification_pending")
        if pending is not None and (not isinstance(pending, dict) or pending.get("event_key") != key):
            raise ValueError("different_recovery_notification_pending")
        if CLOSURE_AUDIT.exists():
            audit = json.loads(CLOSURE_AUDIT.read_text(encoding="utf-8"))
        else:
            audit = {"schema": 1, "events": {}}
        if (not isinstance(audit, dict) or audit.get("schema") != 1
                or not isinstance(audit.get("events"), dict)):
            raise ValueError("closure_audit_invalid")
        previous = audit["events"].get(key)
        if previous is not None:
            if (not isinstance(previous, dict) or previous.get("previous_sig") != record["previous_sig"]
                    or previous.get("previous_last_alert_at") != record["previous_last_alert_at"]
                    or previous.get("schema") != 1 or previous.get("event_key") != key
                    or previous.get("status") != "locally_recovered_notification_pending"
                    or previous.get("notification_verified") is not False
                    or isinstance(previous.get("total_checks"), bool)
                    or not isinstance(previous.get("total_checks"), int) or previous["total_checks"] <= 0
                    or not re.fullmatch(r"[a-f0-9]{64}", str(previous.get("evidence_sha256") or ""))
                    or any(isinstance(previous.get(k), bool) or not isinstance(previous.get(k), (int, float))
                           or not 0 < previous[k] <= time.time() + 300
                           for k in ("observed_at", "source_collected_at"))):
                raise ValueError("closure_audit_collision")
            record = previous
        else:
            audit["events"][key] = record
            CLOSURE_AUDIT.parent.mkdir(parents=True, exist_ok=True)
            tmp = CLOSURE_AUDIT.with_name(CLOSURE_AUDIT.name + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(audit, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.chmod(0o600)
            os.replace(str(tmp), str(CLOSURE_AUDIT))
        st["local_closure"] = dict(record)
        st["recovery_notification_pending"] = dict(record)
        # Keep alerting/sig/last_alert_at unchanged until normal delivery verifies.
        save_state(st)
        print(json.dumps({"status": record["status"], "notification_sent": False,
                          "alert_episode_retained": True, "total_checks": record["total_checks"]}))
        return 0
    except Exception as exc:
        # Never echo remote output or exception messages containing source data.
        print("local-reconcile refused: " + type(exc).__name__, file=sys.stderr)
        return 2


def _stable_digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _stable_detail(value):
    text = re.sub(r'\b(?:wait_seconds|elapsed_seconds|checked_at|collected_at|updated_at|age_seconds)\s*=\s*[\d.]+', '', str(value))
    text = re.sub(r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?|\d+(?:\.\d+)?\s*(?:小时|h|分钟|秒)前|连续\s*\d+\s*次', '', text)
    text = re.sub(r'\s*/?\s*已核实屏蔽\s*\d+', '', text)
    return ' '.join(text.split())


def _notify_event_key(text: str, now: float | None = None) -> str:
    # Compatibility only: separate outbox, pilot, scraper and health episodes use explicit keys.
    parts = {_stable_detail(x) for x in str(text).splitlines() if not x.strip().startswith(('采集时间：','采集时间:','collected_at='))}
    return 'direct:v3:' + _stable_digest(sorted(parts - {''}))


def _alarm_identity(warns, meta):
    # Hash the full set. Keep v2 sig alongside it for legacy recovery and reconciliation.
    rows = set()
    for line in warns:
        name = _warning_item_name(line, meta)
        m = meta.get(name) or {}
        tier = m.get('tier') or ('P0' if line.lstrip().startswith('❌') else 'P1')
        count = m.get('bucket') or _fallback_bucket(line)
        detail = str(m.get('identity_detail') or line).lstrip('⚠️❌ \t')
        if detail.startswith(name):
            detail = detail[len(name):].lstrip(':： \t')
        # Split multi-task rows before sorting; different tasks of equal severity are different incidents.
        tasks = re.findall(r'taskID=\d+[^;；\n]*',detail)
        if tasks:
            for t in tasks:
                rows.add((name,tier,count,_stable_detail(t)))
        else:
            detail = _stable_detail(detail)
            parts = sorted(set(x.strip() for x in re.split(r'[;；]',detail) if x.strip()))
            rows.add((name,tier,count,';'.join(parts)))
    return _stable_digest(sorted(rows))


def _health_delivery(st, slot, fingerprint, text, now, *, title=None, prior_key=None, color=None):
    # Freeze identity BEFORE I/O. A message_id is a send fence, not proof of verification.
    rec = st.get(slot) or {}
    if rec.get('set_hash') != fingerprint:
        previous = rec.get('event_key') or st.get(slot + '_previous') or ''
        key = prior_key or 'health:' + slot + ':' + _stable_digest([fingerprint,previous])
        rec = {'set_hash':fingerprint, 'event_key':key, 'status':'prepared'}
        st[slot] = rec
        save_state(st)
    if rec.get('status') == 'verified':
        return True
    key = rec['event_key']
    entry = ft_notify.receipt_local(key,ledger_path=NOTIFY_LEDGER) if ft_notify else {}
    if entry and entry.get('text'):
        text = entry['text']  # same UUID must always see the original bytes
    if entry and entry.get('message_id'):
        # Only GET reconciliation is allowed after acceptance. Never POST another card.
        if entry.get('status') != 'verified' and ft_notify:
            try:
                ft_notify.reconcile_receipt(key,target=NOTIFY_TO,ledger_path=NOTIFY_LEDGER,deadline=_RUN_DEADLINE)
                entry = ft_notify.receipt_local(key,ledger_path=NOTIFY_LEDGER)
            except Exception as e:
                log('health receipt pending: '+type(e).__name__)
        verified = bool(entry and entry.get('status') == 'verified' and entry.get('verified') and entry.get('message_id'))
    elif rec.get('status') == 'sent_unverified':
        # Ledger rotated or temporarily unreadable. Preserve the fence; don't manufacture success.
        return False
    else:
        opts = {'color': color, 'title': title} if (title or color) else {}
        verified = notify(text,event_key=key,attempts=1,**opts)
        if not verified and ft_notify:
            entry = ft_notify.receipt_local(key,ledger_path=NOTIFY_LEDGER)
    if verified:
        rec.update(status='verified',verified_at=now)
    elif entry and entry.get('message_id'):
        rec.update(status='sent_unverified')
    return bool(verified)


def _outbox_event_key(item_id: str) -> str:
    """NAS 队列项的稳定 id 才是事件键，不能只按可变正文。"""
    return "outbox:%s" % str(item_id)


# R2_STANDARD_CARD_GUARD
def _infer_card_meta(text: str, explicit_color: str | None = None, explicit_title: str | None = None,
                     context: dict | None = None) -> tuple[str, str, bool]:
    s = str(text or "")
    item = (context or {}).get("item") if isinstance(context, dict) else None
    is_relay = (isinstance(item, dict) and item.get("category") == "relay_night_summary") or "家庭影院夜间补源战报" in s
    if not explicit_color and is_relay:
        m_f = re.search(r"异常\s*(\d+)\s*部", s)
        f = int(m_f.group(1)) if m_f else 1
        daily_cap = ("daily_write_cap" in s or "写入上限" in s or "磁盘空间或写入上限" in s)
        if f == 0 and daily_cap and "⚠️" not in s and "失败" not in s:
            return "blue", explicit_title or "家庭影院夜间补源战报", False
        col = "orange" if (f > 0 or "⚠️" in s or "失败" in s) else "blue"
        title = explicit_title or ("家庭影院健康守护" if col == "orange" else "家庭影院补源战报")
        return col, title, col in ("red", "orange")
    if explicit_color:
        col = explicit_color
    elif "🚨" in s or "[P0]" in s or "紧急" in s or "批量丢失" in s:
        col = "red"
    elif "⚠️" in s or "异常" in s or "不可达" in s or "到期" in s or "未完成" in s:
        col = "orange"
    elif "周报" in s or "战报" in s or "汇总" in s:
        col = "blue"
    else:
        col = "green"
    needs_act = col in ("red", "orange")
    title = explicit_title or ("家庭影院健康守护" if col in ("red", "orange") else "家庭影院状态与业务通知")
    return col, title, needs_act


def notify(text: str, attempts: int = 2, deadline: float | None = None,
           event_key: str | None = None, *, color: str | None = None, title: str | None = None,
           context: dict | None = None) -> bool:
    """经 Mac 本地飞书直连模块投递 4 色标准卡片（兼容恢复旧 text 账本事件）。"""
    log("NOTIFY(personal-feishu): key=%s len=%d" % (event_key or "auto", len(str(text or ""))))
    if ft_notify is None:
        log("notify unavailable: helper import failed (%s)" % _NOTIFY_IMPORT_ERR[:120])
        return False
    key = event_key or _notify_event_key(text)
    existing = ft_notify.receipt_local(key, ledger_path=NOTIFY_LEDGER)
    col, card_title, needs_act = _infer_card_meta(text, explicit_color=color, explicit_title=title, context=context)
    if fpl is not None:
        plain_summary = fpl.render_health_guard_message(
            text, color=col, title=card_title, context=context, event_id=key)
    else:
        plain_summary = str(text or "")
    card_obj = None
    if not existing:
        try:
            import feishu_standard_card as _fsc
            card_obj = _fsc.build_standard_card(
                color=col, host="NAS", task="ft_health_guard / CMCC Theater",
                title=card_title, summary=plain_summary, needs_action=needs_act, event_id=key[:40],
            )
        except Exception:
            card_obj = None
    for i in range(max(1, attempts)):
        if deadline is not None and deadline - time.monotonic() <= 0:
            break
        try:
            if existing:
                res = ft_notify.resume_event(
                    key, expected_text=str(existing.get("text") if existing.get("text") is not None else plain_summary),
                    target=NOTIFY_TO, ledger_path=NOTIFY_LEDGER, deadline=deadline,
                )
            elif card_obj is not None and hasattr(ft_notify, "send_interactive"):
                res = ft_notify.send_interactive(
                    card_obj, text_fallback=plain_summary, event_key=key, target=NOTIFY_TO,
                    ledger_path=NOTIFY_LEDGER, deadline=deadline,
                )
            else:
                log('standard card rendering unavailable; no text fallback')
                return False
        except Exception as e:  # 任何意外都不得让守护误判为已发送
            log("notify exc %s: %s" % (type(e).__name__, e))
            res = {"ok": False, "state": "failed", "error": "exception:%s" % type(e).__name__}
        if (res.get("ok") is True and res.get("state") == "verified"
                and bool(res.get("message_id"))):
            log("notify ok (attempt %d/%d, message_id=%s)" % (i + 1, attempts, res.get("message_id")))
            return True
        state = str(res.get("state") or "")
        err = str(res.get("error") or "")
        log("notify failed state=%s err=%s" % (state, err[:150]))
        # 终态错误重试无意义；凭据/账本/去重窗问题必须 fail closed。
        if state == "failed" and err.startswith(("missing_credentials", "ledger")) or err.startswith("pending_dedup_window"):
            break
        if i + 1 < attempts:
            budget_sleep(10 if deadline is None else max(0, min(10, deadline - time.monotonic())))
    log("notify GIVE-UP (event_key=%s)" % key)
    return False


def ssh_cmd(remote_cmd: str, timeout: int = 90, stdin_text: str | None = None) -> tuple[int, str, str]:
    try:
        p = bounded_run(
            [SSH, "-i", KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15", "-p", NAS_PORT, NAS, remote_cmd],
            input=stdin_text,
            capture_output=True, text=True, timeout=timeout,
        )
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except Exception as e:
        return 255, "", f"EXC {type(e).__name__}: {e}"


def _outbox_reader_py() -> str:
    """生成远端队列读取程序。

    语义（与 ft_nas_alert.py 写入端一致）：文件缺失→空队列；已存在但坏 JSON /
    非 list / item 非法 / 读取失败→明确非零并保留原文件（绝不吞成空）。
    """
    return (
        "import json, pathlib, sys\n"
        f"ob_f = pathlib.Path({(CASX_DIR + '/_fill/personal_feishu_outbox.json')!r})\n"
        "def valid(x):\n"
        "    return (isinstance(x, dict) and isinstance(x.get('id'), str) and bool(x.get('id'))\n"
        "            and isinstance(x.get('text'), str) and bool(x.get('text').strip()))\n"
        "if not ob_f.exists():\n"
        "    ob = []\n"
        "else:\n"
        "    try:\n"
        "        ob = json.loads(ob_f.read_text(encoding='utf-8'))\n"
        "    except Exception as e:\n"
        "        print('outbox unreadable: ' + type(e).__name__ + ': ' + str(e), file=sys.stderr)\n"
        "        sys.exit(3)\n"
        "    if not isinstance(ob, list):\n"
        "        print('outbox schema error: not a list', file=sys.stderr)\n"
        "        sys.exit(4)\n"
        "    bad = [i for i, x in enumerate(ob) if not valid(x)]\n"
        "    if bad:\n"
        "        print('outbox schema error: invalid item index ' + ','.join(map(str, bad[:5])), file=sys.stderr)\n"
        "        sys.exit(5)\n"
        "print(json.dumps(ob, ensure_ascii=False))\n"
    )


def _state_reader_py() -> str:
    """状态快照独立读取：优先读取与 nas_alert_state.json 同批原子落盘的快照，消除 /tmp/ft_health.json 跨文件竞态。"""
    return (
        "import json, pathlib, sys\n"
        f"st_f = pathlib.Path({(CASX_DIR + '/_fill/nas_alert_state.json')!r})\n"
        f"snap_f = pathlib.Path({(CASX_DIR + '/_fill/ft_health_snapshot.json')!r})\n"
        "if not st_f.exists():\n"
        "    st = {}\n"
        "else:\n"
        "    try:\n"
        "        st = json.loads(st_f.read_text(encoding='utf-8'))\n"
        "    except Exception as e:\n"
        "        print('state unreadable: ' + type(e).__name__, file=sys.stderr)\n"
        "        sys.exit(6)\n"
        "    if not isinstance(st, dict):\n"
        "        print('state schema error: not an object', file=sys.stderr)\n"
        "        sys.exit(7)\n"
        "if st:\n"
        "    ev = None\n"
        "    col_ts = st.get('collected_at')\n"
        "    for cand in (snap_f, pathlib.Path('/tmp/ft_health.json')):\n"
        "        try:\n"
        "            if not cand.exists():\n"
        "                continue\n"
        "            parsed = json.loads(cand.read_text(encoding='utf-8'))\n"
        "            if not isinstance(parsed, dict):\n"
        "                continue\n"
        "            if ev is None:\n"
        "                ev = parsed\n"
        "            gen = parsed.get('generated_at')\n"
        "            if (isinstance(col_ts, (int, float)) and not isinstance(col_ts, bool)\n"
        "                    and isinstance(gen, (int, float)) and not isinstance(gen, bool)\n"
        "                    and abs(gen - col_ts) <= 1):\n"
        "                ev = parsed\n"
        "                break\n"
        "        except Exception:\n"
        "            continue\n"
        "    if ev is None:\n"
        "        print('health evidence unavailable', file=sys.stderr)\n"
        "        sys.exit(6)\n"
        "    st['_health_evidence'] = ev\n"
        "print(json.dumps(st, ensure_ascii=False))\n"
    )



def _fetch_nas_uptime_sec() -> float | None:
    """Read NAS host uptime seconds strictly read-only for post-reboot grace handling."""
    rc, out, _err = ssh_cmd("cut -d' ' -f1 /proc/uptime", timeout=10)
    if rc != 0:
        return None
    try:
        val = float((out.strip().split() or [""])[0])
        return val if val >= 0 else None
    except (ValueError, TypeError):
        return None


def _pilot_expiry_reader_py() -> str:
    """Read ONLY enabled/expires_at metadata from playback-pilot registry (zero tokens/hashes/IDs)."""
    return (
        "import json, pathlib, sys\n"
        f"reg = pathlib.Path({(CASX_DIR + '/playback-pilot/runtime/registry.json')!r})\n"
        "if not reg.exists():\n"
        "    print(json.dumps({'present': False, 'devices': []}))\n"
        "    sys.exit(0)\n"
        "try:\n"
        "    data = json.loads(reg.read_text(encoding='utf-8'))\n"
        "except Exception as e:\n"
        "    print('pilot registry unreadable: ' + type(e).__name__, file=sys.stderr)\n"
        "    sys.exit(3)\n"
        "raw = data.get('devices') if isinstance(data, dict) else []\n"
        "seq = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])\n"
        "out = []\n"
        "for d in seq:\n"
        "    if isinstance(d, dict):\n"
        "        out.append({'enabled': bool(d.get('enabled')), 'expires_at': d.get('expires_at')})\n"
        "print(json.dumps({'present': True, 'devices': out}))\n"
    )


def evaluate_pilot_devices(devices: list, now: float) -> dict:
    """Classify enabled playback-pilot device expiry status using sanitized metadata only."""
    enabled_total = 0
    expired_ts: list[float] = []
    soon_ts: list[float] = []
    for d in devices:
        if not isinstance(d, dict) or not d.get("enabled"):
            continue
        enabled_total += 1
        exp = d.get("expires_at")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            continue
        rem = float(exp) - now
        if rem <= 0:
            expired_ts.append(float(exp))
        elif rem <= PILOT_EXPIRY_WARN_SECONDS:
            soon_ts.append(float(exp))
    all_warn = sorted(expired_ts + soon_ts)
    earliest = all_warn[0] if all_warn else None
    return {
        "enabled_total": enabled_total,
        "expired_count": len(expired_ts),
        "expiring_48h_count": len(soon_ts),
        "earliest_expires_at": int(earliest) if earliest is not None else None,
        "earliest_expires_cst": _fmt_cst(earliest) if earliest is not None else None,
        "earliest_remaining_hours": round((earliest - now) / 3600.0, 1) if earliest is not None else None,
    }


def check_pilot_device_expiry(st: dict, now: float) -> bool:
    """Read-only 48h expiry warning for ft-playback-pilot enabled devices (zero credentials)."""
    rc, out, err = ssh_cmd("python3 -", timeout=20, stdin_text=_pilot_expiry_reader_py())
    if rc != 0:
        log("pilot-expiry check skipped rc=%s err=%s" % (rc, err.strip()[:100]))
        return True
    try:
        payload = json.loads(out.strip() or "{}")
    except Exception as e:
        log("pilot-expiry parse error: %s" % type(e).__name__)
        return True
    if not isinstance(payload, dict) or not payload.get("present"):
        return True
    summary = evaluate_pilot_devices(payload.get("devices") or [], now)
    mon = st.setdefault("pilot_expiry_monitor", {})
    mon.update(summary)
    mon["checked_at"] = now
    mon["checked_at_cst"] = _fmt_cst(now)
    expired_n = summary["expired_count"]
    soon_n = summary["expiring_48h_count"]
    if expired_n == 0 and soon_n == 0:
        if mon.get("alerting"):
            mon["alerting"] = False
            mon["notified_sig"] = "ok"
            log("pilot-expiry OK: enabled=%d (all >48h)" % summary["enabled_total"])
        return True
    sig = f"{expired_n}:{soon_n}:{summary['earliest_expires_at']}"
    log(
        "pilot-expiry WARN: expiring_48h=%d expired=%d enabled=%d earliest=%s CST (in %.1fh)"
        % (
            soon_n,
            expired_n,
            summary["enabled_total"],
            summary["earliest_expires_cst"],
            summary["earliest_remaining_hours"],
        )
    )
    last_at = float(mon.get("last_notified_at") or 0)
    due = (mon.get("notified_sig") != sig) or (now - last_at >= PILOT_EXPIRY_REMIND_SECONDS)
    if due and not in_quiet_hours():
        msg = (
            f"⚠️ ft-playback-pilot 设备凭据到期预警\n"
            f"采集时间：{_fmt_cst(now)} (CST)\n"
            f"- 48h 内即将到期：{soon_n} 台 / 已过期：{expired_n} 台（已启用共 {summary['enabled_total']} 台）\n"
            f"- 最早到期：{summary['earliest_expires_cst']} (CST)（剩余 {summary['earliest_remaining_hours']:.1f}h）\n"
            f"请确认是否需经 `scripts/ft_playback_pilot.py` 续签或撤销。"
        )
        if notify(msg, event_key="pilot_expiry:" + sig):
            mon["alerting"] = True
            mon["notified_sig"] = sig
            mon["last_notified_at"] = now
            return True
        return False
    return True

def fetch_nas_bundle() -> tuple[int, dict, list | None, str]:
    """拉取 NAS 健康快照 + 个人通知队列。

    返回 (rc, state, outbox, err)：
    - rc==0：状态与队列都可读（队列可能为空 list）；
    - rc!=0 且 outbox is None：队列损坏/读取失败，调用方必须保留、不 ACK、不投递；
      其中 rc in (3,4,5,6,7) 表示队列链路故障（NAS 可达但队列不可用），
      255 仍是 SSH 传输层失败。
    """
    rc_st, out_st, err_st = ssh_cmd("python3 -", timeout=30, stdin_text=_state_reader_py())
    state: dict = {}
    state_err = ""
    if rc_st == 0:
        try:
            parsed = json.loads(out_st.strip() or "{}")
            if isinstance(parsed, dict):
                state = parsed
            else:
                state_err = "state schema error: not an object"
        except Exception as e:
            state_err = "state JSON parse error: %s" % type(e).__name__
    else:
        state_err = "state read rc=%s: %s" % (rc_st, err_st.strip()[:160])

    rc_ob, out_ob, err_ob = ssh_cmd("python3 -", timeout=30, stdin_text=_outbox_reader_py())
    if rc_ob == 0:
        try:
            parsed_ob = json.loads(out_ob.strip() or "[]")
        except Exception as e:
            return 2, state, None, "outbox JSON parse error: %s" % type(e).__name__
        if not isinstance(parsed_ob, list):
            return 4, state, None, "outbox schema error: not a list"
        return 0, state, parsed_ob, state_err

    # 队列故障优先返回：调用方据此判通知链故障且不得 ACK。
    if rc_ob == 255:
        return 255, state, None, "outbox read rc=255: %s" % err_ob.strip()[:160]
    return rc_ob, state, None, "outbox read rc=%s: %s" % (rc_ob, err_ob.strip()[:160])


def ack_nas_outbox(ack_ids: list[str]) -> bool:
    if not ack_ids:
        return True
    # Match the NAS writer's lock and fail closed on corrupt queue contents.
    # Bound the remote lock itself: killing local SSH need not kill remote Python.
    py = f"""import fcntl, json, os, pathlib, sys, time
ack = set({ack_ids!r})
ob_f = pathlib.Path({(CASX_DIR + '/_fill/personal_feishu_outbox.json')!r})
lk = None
locked = False
tmp = None
try:
    lk = open({NAS_OUTBOX_LOCK_FILE!r}, 'a+')
    deadline = time.monotonic() + {NAS_OUTBOX_ACK_LOCK_BUDGET!r}
    while True:
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            break
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('outbox lock deadline exceeded')
            time.sleep(min(0.05, remaining))
    if ob_f.exists():
        items = json.loads(ob_f.read_text(encoding='utf-8'))
        if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
            raise ValueError('outbox must be a list of message objects')
        remain = [x for x in items if str(x.get('id')) not in ack]
        tmp = ob_f.with_name(ob_f.name + '.tmp.' + str(os.getpid()))
        tmp.write_text(json.dumps(remain, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.chmod(0o640)
        os.replace(str(tmp), str(ob_f))
except Exception as e:
    print('outbox ACK failed: ' + type(e).__name__ + ': ' + str(e), file=sys.stderr)
    sys.exit(2)
finally:
    if tmp is not None:
        tmp.unlink(missing_ok=True)
    if lk is not None:
        if locked:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        lk.close()
"""
    rc, _out, err = ssh_cmd("python3 -", timeout=20, stdin_text=py)
    if rc != 0:
        log("ack_nas_outbox failed rc=%s err=%s (ids=%d)" % (rc, err[:120], len(ack_ids)))
    return rc == 0


def sync_manifest_if_due(st: dict, now: float) -> None:
    if now - float(st.get("last_manifest_sync_at") or 0) <= 86400:
        return
    bdir = HD / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    sp = bounded_run(
        [
            "/usr/bin/scp", "-q", "-i", KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "ConnectTimeout=15", "-P", NAS_PORT,
            f"{NAS}:{CASX_DIR}/backups/manifest/library_manifest_latest.json.gz",
            str(bdir / "library_manifest_latest.json.gz"),
        ],
        capture_output=True, text=True, timeout=45,
    )
    if sp.returncode == 0:
        st["last_manifest_sync_at"] = now
        log(f"已同步 NAS 影视资产清单冷备至 {HD / 'backups' / 'library_manifest_latest.json.gz'}")


def _is_p2_only_warn(line: str) -> bool:
    """Mac 远端兜底巡检时同步应用 P2 降噪规则，避免 fallback 误推非紧急台账。"""
    text = str(line or "").strip()
    if text.startswith("❌"):
        return False
    body = text.lstrip("⚠️❌ \t")
    name = body.split(":")[0].split("  ")[0].strip()
    if (
        name == "正片内容可用性"
        and "其他已知异常0" in text
        and "本轮待核实0" in text
        and "轮检已过期" not in text
        and "最新轮检未完成" not in text
        and "不可用" not in text
    ):
        return True
    if name == "全网进度轮检" and "待核实" in text and "不可用" not in text:
        return True
    if (
        name == "重复/多版本审计"
        and "无同体积重复" in text
        and "未更新" not in text
        and "缺少" not in text
        and "异常" not in text
    ):
        return True
    if name == "LD源RSS监听" and ("CF 403" in text or "连续拉取失败" in text):
        return True
    if name == "LLM名实校验门控":
        return True
    if name == "追更重试闭环" and "已暂停观察" in text and "需人工处理=0" in text:
        return True
    if name in ("追更滞后监控", "外部源停滞巡检") and "P2周报" in text and "整季/合集计数差" in text:
        return True
    if name == "外部源停滞巡检" and ("需处理 0 部" in text or ("P2 观察" in text and "需处理" not in text) or ("P2观察" in text and "需处理 0" in text)):
        return True
    return False


def _fallback_bucket(line: str) -> str:
    import re
    cleaned = re.sub(
        r"\b(?:19|20)\d{2}\b|\d+(?:\.\d+)?%|\d+\s*(?:h|小时|分钟|天|ms|s|GB|MB|TiB|TB|p|K|fps)\b|\d{2}-\d{2}\s+\d{2}:\d{2}",
        " ",
        str(line or ""),
        flags=re.I,
    )
    nums = [int(x) for x in re.findall(r"\d+", cleaned) if int(x) > 0 and int(x) not in (139, 302, 403, 404, 1080, 2160)]
    if not nums:
        return "1-3"
    top = max(nums)
    if top <= 3:
        return "1-3"
    if top <= 20:
        return "4-20"
    return "20+"


def evaluate_and_notify(
    st: dict,
    warns: list[str],
    total_checks: int,
    now: float,
    source_label: str,
    escalated_meta: list[dict] | None = None,
    collected_at: float | None = None,
) -> bool:
    st["run_streak"] = 0
    notify_ok = True
    # Old NAS cards embed acknowledged Track 5 inventory even when an unrelated issue is present.
    clean = []
    for raw in warns:
        if _warning_item_name(raw, ['正片内容可用性']) == '正片内容可用性' and '已核实屏蔽' in raw:
            if (_is_p2_only_warn(raw) and '云盘限制展示0' in raw and '目录级豁免新增' not in raw):
                continue
            raw = re.sub(r'\s*/\s*已核实屏蔽\s*\d+', '', raw)
        clean.append(raw)
    warns = clean
    collected_str = _fmt_cst(collected_at or now)
    # 签名采用「项名:量级分桶 (1-3 / 4-20 / 20+)」：
    # 既避免同量级轻微计数波动 (250->253) 刷屏，又避免同项从 1 恶化到 500 被吞警。
    meta_by_name = {}
    for m in (escalated_meta or []):
        if isinstance(m, dict) and m.get("item"):
            meta_by_name[str(m["item"]).strip()] = m
    sig_parts = []
    signed_names = {}
    for w in warns:
        name = _warning_item_name(w, meta_by_name)
        m = meta_by_name.get(name)
        bucket = str(m.get("bucket")) if (isinstance(m, dict) and m.get("bucket")) else _fallback_bucket(w)
        tier = str(m.get("tier")) if isinstance(m, dict) else ("P0" if str(w).startswith("❌") else "P1")
        if bucket not in {"1-3", "4-20", "20+"} or tier not in {"P0", "P1", "P2"}:
            raise ValueError("alert_signature_metadata_invalid")
        previous = signed_names.get(name)
        current = (bucket, tier)
        if previous is not None:
            if previous != current:
                raise ValueError("alert_signature_duplicate_metadata_conflict")
            continue
        signed_names[name] = current
        encoded_name = "v2." + name.encode("utf-8").hex()
        sig_parts.append(f"{encoded_name}:{bucket}:{tier}")
    sig = "|".join(sorted(sig_parts)) if sig_parts else "ok"
    if warns:
        if st.pop("recovery_notification_pending", None) is not None:
            closure = st.get("local_closure")
            if isinstance(closure, dict):
                closure.update(status="reopened", reopened_at=now)
            # Delivery helper ledger is intentionally untouched: any previously
            # unknown send result remains available for independent reconciliation.
        fingerprint = _alarm_identity(warns,meta_by_name)
        if st.get('recovery_delivery'):
            st['recovery_delivery_previous'] = st.pop('recovery_delivery')['event_key']
            if st.get('health_delivery'):
                st['health_delivery_previous'] = st.pop('health_delivery')['event_key']
        if (st.get('health_delivery',{}).get('set_hash') != fingerprint or
                st.get('health_delivery',{}).get('status') != 'verified' or not st.get('alerting')):
            if in_quiet_hours() and not has_p0_warn(warns, escalated_meta):
                log("夜间静默窗(00:00-07:30)暂缓推送非P0告警，待晨间投递: sig=%s" % sig)
                return True
            body = "\n".join(warns[:8])
            extra = f"\n…另有 {len(warns) - 8} 项" if len(warns) > 8 else ""
            prefix = "⚠️ 家庭影院告警"
            # Keep the legacy signature inputs for episode identity, but render the
            # user-facing card in deterministic plain Chinese with tech details folded.
            warn_records = []
            for w in warns:
                nm = _warning_item_name(w, meta_by_name)
                m = meta_by_name.get(nm) or {}
                warn_records.append({"item": nm, "line": w, "tier": m.get("tier")})
            if fpl is not None:
                msg = fpl.render_health_alert(
                    warn_records, total_checks=total_checks, collected_at=collected_str,
                    source_label=source_label,
                )
            else:
                msg = (
                    f"{prefix}（{len(warns)}/{total_checks} 项 · 仅 P0/持久异常）\n"
                    f"采集时间：{collected_str} (CST)\n"
                    f"{body}{extra}\n\n"
                    f"（{source_label} · 详情见 NAS /tmp/ft_health.json）"
                )
            if _health_delivery(st, "health_delivery", fingerprint, msg, now,
                                title="家庭影院巡检提醒", color="orange"):
                st["alerting"] = True
                st["sig"] = sig
                st["last_alert_at"] = now
            else:
                notify_ok = False
    else:
        last = st.get('health_delivery',{})
        if st.get("alerting") or last.get('status') in ('verified','sent_unverified'):
            if in_quiet_hours():
                log("夜间静默窗(00:00-07:30)暂缓推送恢复通知，待晨间投递")
                return True
            pending = st.get("recovery_notification_pending")
            pending_matches = (isinstance(pending, dict)
                and pending.get("previous_sig") == st.get("sig")
                and pending.get("previous_last_alert_at") == st.get("last_alert_at")
                and isinstance(pending.get("event_key"), str))
            if pending_matches:
                source = float(collected_at or 0)
                if (not 0 < source <= now + 300 or now - source > LOCAL_RECONCILE_MAX_AGE
                        or source < float(pending.get("source_collected_at") or 0)):
                    log("本地恢复已留证，等待新的完整巡检后投递恢复通知")
                    return True
                recovery_time = _fmt_cst(pending["source_collected_at"])
                message = f"✅ 家庭影院全量巡检的已推送告警已解除（{pending['total_checks']} 项检查 · 采集时间：{recovery_time}）。快速 P0 播放探针按独立检测结果通知恢复。"
                recovery_key = pending["event_key"]
            else:
                message = f"✅ 家庭影院全量巡检的已推送告警已解除（{total_checks} 项检查 · 采集时间：{collected_str}）。快速 P0 播放探针按独立检测结果通知恢复。"
                recovery_key = None
            recovered = _stable_digest([last.get('event_key'),st.get('sig'),recovery_key])
            if _health_delivery(st,'recovery_delivery',recovered,message,now,prior_key=recovery_key,
                                title="家庭影院巡检已恢复", color="green"):
                if last:
                    st['health_delivery_previous'] = st.pop('health_delivery')['event_key']
                st['recovery_delivery_previous'] = st.pop('recovery_delivery')['event_key']
                st["alerting"] = False
                st["sig"] = "ok"
                st["last_recovered_at"] = now
                if pending_matches:
                    st.pop("recovery_notification_pending", None)
                    closure = st.get("local_closure")
                    if isinstance(closure, dict):
                        closure.update(status="recovery_notification_verified", notification_verified=True,
                                       recovery_notification_verified_at=now)
            else:
                notify_ok = False
        else:
            if last:
                st['health_delivery_previous'] = st.pop('health_delivery')['event_key']
            st["sig"] = "ok"
    return notify_ok


def _is_p0_outbox_item(item: dict, text: str) -> bool:
    if str(item.get("tier") or "").upper() == "P0":
        return True
    s = str(text or "").strip()
    return "[P0]" in s or s.startswith("❌") or s.startswith("🚨")


def _effective_notify_state(notify_ok: bool, nas_err: str = "") -> tuple[bool, str]:
    """合并本次投递结果与出站飞书通道就绪态，消除 NAS 异常分支的飞书盲区。"""
    ch_ok, ch_err = check_feishu_channel_ready()
    eff_ok = bool(notify_ok) and bool(ch_ok)
    parts = []
    if nas_err:
        parts.append(nas_err)
    if ch_err:
        parts.append(ch_err)
    if not notify_ok and not ch_err:
        parts.append("feishu_notify_failed")
    return eff_ok, "; ".join(parts)[:120]


def _save_delivery_state(st: dict) -> None:
    OUTBOX_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTBOX_STATE.with_name(OUTBOX_STATE.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, OUTBOX_STATE)


def _deliver_outbox_items(outbox: list) -> tuple[bool, int, int]:
    """Serialize delivery only; full health collection never blocks the fast task.

    Persist successful delivery before ACK. If ACK fails, the next round retries
    ACK without sending the same ID again. Delivery itself is idempotent through
    the helper's stable per-outbox-id uuid plus a GET readback: an unknown
    outcome retries the SAME uuid, and a known message_id is only ever read back,
    never re-POSTed. A local receipt alone is never treated as verified delivery.
    """
    identities = {}
    for item in outbox:
        if not isinstance(item, dict) or not str(item.get("id") or "").strip():
            return False, 0, len(outbox)
        iid, text = str(item["id"]), str(item.get("text") or "").strip()
        if iid in identities and identities[iid] != text:
            return False, 0, len(outbox)
        identities[iid] = text
    lk = open(OUTBOX_LOCK_FILE, "a+")
    try:
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, 0, len(outbox)
        try:
            delivery = json.loads(OUTBOX_STATE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            delivery = {"delivered": {}}
        except (OSError, ValueError):
            # Do not lose dedup history and immediately resend an unknown set.
            log("outbox delivery ledger unreadable; preserve queue for retry")
            return False, 0, len(outbox)
        if not isinstance(delivery, dict):
            return False, 0, len(outbox)
        delivered = delivery.setdefault("delivered", {})
        if (not isinstance(delivered, dict)
                or any(not isinstance(v, dict) for v in delivered.values())):
            return False, 0, len(outbox)
        acked, deferred, sent = [], 0, 0
        notify_ok = True
        quiet = in_quiet_hours()
        deadline = time.monotonic() + 120
        # Leave unsent items on NAS when the per-round delivery budget runs out.
        items = sorted((x for x in outbox if isinstance(x, dict)),
                       key=lambda x: not _is_p0_outbox_item(x, str(x.get("text") or "")))
        for item in items:
            txt = str(item.get("text") or "").strip()
            iid = str(item.get("id") or "")
            if not txt:
                # 无正文也应保留在 NAS 队列，交由人工核对，不静默 ACK。
                log("outbox item without text skipped (id=%s)" % (iid or "-"))
                notify_ok = False
                continue
            if iid and iid in delivered:
                prev = delivered[iid]
                if prev.get("text") != txt or prev.get("target") != NOTIFY_TO:
                    log("outbox identity conflict or legacy receipt; preserve queue")
                    notify_ok = False
                    continue
                # 只有 helper 账本 verified 才算送达；仅本地旧记账（CLI 时代，无 message_id）
                # 既不能重发（会重复），也不能未经验证 ACK，只能留在队列并显式告警。
                entry = ft_notify.receipt_local(_outbox_event_key(iid),
                                                ledger_path=NOTIFY_LEDGER) if ft_notify else {}
                if str(entry.get("status") or "") == "verified" and entry.get("verified") is True and entry.get("message_id"):
                    prev["last_seen_at"] = time.time()
                    acked.append(iid)
                    continue
                if entry and entry.get("message_id"):
                    rcpt = ft_notify.reconcile_receipt(_outbox_event_key(iid), target=NOTIFY_TO,
                                             ledger_path=NOTIFY_LEDGER, deadline=deadline, attempts=2)
                    if rcpt.get("ok"):
                        prev["last_seen_at"] = time.time()
                        acked.append(iid)
                        continue
                    log("outbox receipt readback failed id=%s err=%s" % (iid, str(rcpt.get("error") or "")[:100]))
                    notify_ok = False
                    continue
                log("outbox 旧记账无 message_id，无法核验也不重发: id=%s (保留在队列)" % iid)
                deferred += 1
                continue
            if (quiet and not _is_p0_outbox_item(item, txt)) or time.monotonic() >= deadline:
                deferred += 1
                continue
            if notify(txt, deadline=deadline, event_key=_outbox_event_key(iid) if iid else None,
                      context={"item": item}):
                sent += 1
                if iid:
                    delivered[iid] = {"sent_at": time.time(), "last_seen_at": time.time(),
                                      "acked": False, "verified": True, "text": txt, "target": NOTIFY_TO}
                    _save_delivery_state(delivery)
                    acked.append(iid)
            else:
                notify_ok = False
        if acked:
            ack_ok = ack_nas_outbox(acked)
            if not ack_ok:
                notify_ok = False
            for iid in acked:
                if iid in delivered:
                    delivered[iid]["acked"] = bool(ack_ok)
        # Keep unacknowledged IDs indefinitely. Keep acknowledged IDs for stale
        # snapshots/retries, pruning only those absent for more than 30 days.
        cutoff = time.time() - 30 * 86400
        delivery["delivered"] = {i: v for i, v in delivered.items()
                                 if not v.get("acked") or float(v.get("last_seen_at") or v.get("sent_at") or 0) >= cutoff}
        delivery["updated_at"] = time.time()
        _save_delivery_state(delivery)
        if deferred:
            log("outbox deferred=%d (quiet hours or delivery budget)" % deferred)
        return notify_ok, sent, deferred
    finally:
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        lk.close()


def _fetch_outbox_only() -> tuple[int, list, str]:
    rc, out, err = ssh_cmd("python3 -", timeout=20, stdin_text=_outbox_reader_py())
    if rc != 0:
        return rc, [], err.strip()[:200]
    try:
        data = json.loads(out.strip() or "[]")
    except Exception as e:
        return 2, [], "outbox JSON parse error: %s" % type(e).__name__
    if not isinstance(data, list):
        return 4, [], "outbox schema error: not a list"
    return 0, data, ""


def _run_outbox_only() -> int:
    """Fast delivery has a separate short lock, independent of full collection."""
    rc, outbox, err = _fetch_outbox_only()
    if rc != 0:
        log(f"outbox-fast fetch error rc={rc}: {err[:100]}")
        return 1
    if not outbox:
        return 0
    ok, sent, deferred = _deliver_outbox_items(outbox)
    log(f"outbox-fast delivered={sent} deferred={deferred} ok={ok}")
    return 0 if ok else 1


def main() -> int:
    global _RUN_DEADLINE
    local_reconcile = "--local-reconcile" in sys.argv
    if ((local_reconcile and "--outbox-only" in sys.argv)
            or ("--no-notify" in sys.argv and not local_reconcile)):
        print("Use --local-reconcile alone for local recovery proof without notifications.", file=sys.stderr)
        return 2
    _RUN_DEADLINE = time.monotonic() + (FAST_RUN_BUDGET if "--outbox-only" in sys.argv else FULL_RUN_BUDGET)
    if "--outbox-only" in sys.argv:
        return _run_outbox_only()
    lk = None
    try:
        lk = open(LOCK_FILE, "a+")
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if lk is not None:
            lk.close()
        log("skip: another ft-health-guard instance is running")
        return 0
    except OSError as exc:
        if lk is not None:
            lk.close()
        log("skip: ft-health-guard lock unavailable (%s)" % type(exc).__name__)
        return 1

    try:
        return _run_local_reconcile() if local_reconcile else _run_main()
    finally:
        if lk is not None:
            try:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
                lk.close()
            except OSError:
                pass


def _run_main() -> int:
    st = load_state()
    now = time.time()
    notify_ok = check_scraper_health(st, now)
    scraper_monitor = st.setdefault('scraper_monitor', {})
    scraper_monitor['metrics_bridge_ok'] = publish_scraper_metrics(scraper_monitor, time.time())
    save_state(st)

    # 1) 秒级拉取 NAS 本地巡检状态与个人通知发件箱
    rc_b, nas_st, outbox, err_b = fetch_nas_bundle()
    if rc_b == 255:
        budget_sleep(5)
        rc_b, nas_st, outbox, err_b = fetch_nas_bundle()
    # 队列链路故障（坏 JSON / 非 list / 非法 item / 读取失败）：保留原文件、
    # 不投递、不 ACK，并明确标记通知链故障；但不得因此跳过健康读取或跑兜底巡检。
    queue_failed = outbox is None
    if queue_failed:
        log("NAS 个人通知队列不可用 rc=%s: %s (保留原文件, 不投递不 ACK)" % (rc_b, err_b[:160]))
        notify_ok = False
    elif outbox:
        ob_ok, _sent_ob, _def_ob = _deliver_outbox_items(outbox)
        if not ob_ok:
            notify_ok = False

    def snapshot_valid(data):
        import math
        if not isinstance(data, dict) or data.get("complete") is not True:
            return False
        for key in ("last_run_at", "collected_at"):
            ts = data.get(key)
            if (isinstance(ts, bool) or not isinstance(ts, (int, float))
                    or not math.isfinite(ts) or not 0 < ts <= now
                    or not 0 <= now - ts < MAX_NAS_STATE_AGE):
                return False
        total, warns, count = data.get("total_checks"), data.get("warns"), data.get("warns_count")
        if (type(total) is not int or total <= 0 or not isinstance(warns, list)
                or any(not isinstance(x, str) or not x.strip() for x in warns)
                or type(count) is not int or not len(warns) <= count <= total
                or len(warns) != min(count, 12)):
            return False
        health = data.get("_health_evidence")
        if not isinstance(health, dict) or health.get("complete") is not True:
            return False
        generated = health.get("generated_at")
        rows = health.get("results")
        if (type(generated) not in (int, float) or not math.isfinite(generated)
                or abs(generated - data["collected_at"]) > 1
                or not isinstance(rows, list) or len(rows) != total):
            return False
        names = set()
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("item"), str)
                    or not row["item"].strip() or row["item"].strip() in names
                    or row.get("level") not in ("ok", "warn", "err")
                    or not (row.get("tier") in ("P0", "P1", "P2") or
                            row.get("level") == "ok" and row.get("tier") == "OK")):
                return False
            names.add(row["item"].strip())
        return data.get("rc") in (0, 1) and type(data.get("rc")) is int

    if rc_b != 255:
        if not check_pilot_device_expiry(st, now):
            notify_ok = False
        save_state(st)

    if snapshot_valid(nas_st):
        nas_age = now - nas_st["last_run_at"]
        if 0 <= nas_age < MAX_NAS_STATE_AGE:
            if nas_st.get("manifest_export_enabled") is True:
                try:
                    sync_manifest_if_due(st, now)
                except Exception as e:
                    log(f"manifest sync warn: {type(e).__name__}: {e}")
            if not nas_st.get("complete", True):
                streak = int(nas_st.get("run_streak") or 1)
                last_alert_at = float(st.get("last_alert_at") or 0)
                persistent_due = bool(st.get("alerting")) and (now - last_alert_at >= PERSISTENT_REMIND_SECONDS)
                if streak >= 2 and (not st.get("alerting") or st.get("sig") != "run-failed" or persistent_due):
                    tail = str(nas_st.get("tail") or "(空)")[:120]
                    prefix = "🔁 家庭影院巡检持续运行异常" if (persistent_due and st.get("sig") == "run-failed") else "⚠️ 家庭影院巡检运行异常"
                    if notify(f"{prefix}（NAS 连续 {streak} 次未完成）\n最近输出：{tail}"):
                        st["alerting"] = True
                        st["sig"] = "run-failed"
                        st["last_alert_at"] = now
                    else:
                        notify_ok = False
                st["last_run_at"] = now
                save_state(st)
                eff_notify_ok, dms_err = _effective_notify_state(notify_ok, f"nas_incomplete(streak={streak})")
                ping_deadman_switch(nas_ok=False, notify_ok=eff_notify_ok, last_err=dms_err)
                log(f"NAS 状态未完成 (age={nas_age/60:.1f}m, streak={streak}, notify_ok={eff_notify_ok})")
                return 0

            warns = [str(x) for x in (nas_st.get("warns") or []) if str(x).strip()]
            # Surface NAS-side L3 hard-breaker trips even when the raw health line
            # no longer names the breaker explicitly.
            for trip in (nas_st.get("l3_breaker_tripped") or []):
                if isinstance(trip, dict):
                    line = (f"⚠️ L3自动修复熔断 {trip.get('item') or '自动修复项'}："
                            f"24 小时内已自动修 {trip.get('attempts_24h') or 2} 次仍复发，"
                            f"已停止重复重启并转只读排查")
                    if line not in warns:
                        warns.append(line)
            total_checks = int(nas_st.get("total_checks") or 50)
            p2_cnt = len(nas_st.get("p2_digest_items") or [])
            deb_cnt = len(nas_st.get("suppressed_debounced") or [])
            healed = nas_st.get("auto_healed") or []
            if not evaluate_and_notify(
                st,
                warns,
                total_checks,
                now,
                "CMCC Theater 巡检守护",
                escalated_meta=[dict(m,identity_detail=next((r.get('detail') for r in nas_st['_health_evidence']['results']
                                   if r['item']==m.get('item')=='追更重试闭环'),None))
                                for m in (nas_st.get('escalated_meta') or []) if isinstance(m,dict)],
                collected_at=float(nas_st.get("collected_at") or nas_st.get("last_run_at") or now),
            ):
                notify_ok = False
            if st.get('snapshot_delivery'):
                st['snapshot_delivery_previous'] = st.pop('snapshot_delivery')['event_key']
            st["snapshot_monitor"] = {"failure_streak": 0, "kind": "ok", "last_ok_at": now}
            st.pop('last_snapshot_error',None)
            st["last_run_at"] = now
            save_state(st)
            eff_notify_ok, dms_err = _effective_notify_state(notify_ok)
            ping_deadman_switch(nas_ok=True, notify_ok=eff_notify_ok, last_err=dms_err)
            log(
                f"已同步 NAS 巡检结果 (age={nas_age/60:.1f}m, escalated={len(warns)}/{total_checks}, "
                f"p2={p2_cnt}, debounced={deb_cnt}, healed={len(healed)}, alerting={st.get('alerting')}, "
                f"notify_ok={eff_notify_ok}{f'[{dms_err}]' if not eff_notify_ok and dms_err else ''})"
            )
            return 0

    if rc_b != 255:
        nas_uptime = _fetch_nas_uptime_sec()
        if nas_uptime is not None and nas_uptime < NAS_BOOT_GRACE_SECONDS:
            st["last_run_at"] = now
            save_state(st)
            log(f"NAS boot grace window active (uptime={nas_uptime:.0f}s < {NAS_BOOT_GRACE_SECONDS}s), deferring snapshot rejection and fallback")
            return 0

    if nas_st and not snapshot_valid(nas_st):
        smon = st.setdefault("snapshot_monitor", {})
        kind = "incomplete" if nas_st.get("complete") is False else "invalid_or_stale_snapshot"
        streak = int(smon.get("failure_streak") or 0) + 1
        smon["failure_streak"] = streak
        smon["kind"] = kind
        smon["last_failure_at"] = now
        st["run_streak"] = streak
        st["last_snapshot_error"] = kind
        stale = any(type(nas_st.get(k)) in (float,int) and 0 < nas_st[k] <= now - MAX_NAS_STATE_AGE
                    for k in ('collected_at','last_run_at'))
        if stale or streak >= 2:
            if smon.get('episode') and smon.get('last_verified_alert_at') and not st.get('snapshot_delivery'):
                pass  # old, already-verified episode; don't restart reminders during migration
            else:
                reason = '已超出有效期，暂停转发旧快照' if stale else '数据不完整或校验失败'
                alert_txt = f'⚠️ 家庭影院 NAS 巡检快照异常：{reason}。请检查采集任务。'
                if _health_delivery(st,'snapshot_delivery','snapshot-unavailable',alert_txt,now,title='家庭影院快照采集异常'):
                    smon.setdefault('last_verified_alert_at',now)
                else:
                    notify_ok = False
                smon['episode'] = st['snapshot_delivery']['event_key']
        save_state(st)
        eff_notify_ok, dms_err = _effective_notify_state(notify_ok, f"{kind}(streak={streak})")
        ping_deadman_switch(nas_ok=False, notify_ok=eff_notify_ok, last_err=dms_err)
        log(f"NAS snapshot rejected: {kind} (streak={streak}, notify_ok={eff_notify_ok})")
        return 1

    # 1b) 若 SSH 传输层两次连不上 NAS，直接快速记账退出，避免徒劳发起 15 分钟远程兜底挂起
    if rc_b == 255:
        st["run_streak"] = int(st.get("run_streak") or 0) + 1
        log("NAS SSH 不可达 (rc=255, streak=%s): %s" % (st["run_streak"], err_b[:120]))
        last_alert_at = float(st.get("last_alert_at") or 0)
        persistent_due = bool(st.get("alerting")) and (now - last_alert_at >= PERSISTENT_REMIND_SECONDS)
        if st["run_streak"] >= 2 and (not st.get("alerting") or st.get("sig") != "run-failed" or persistent_due):
            prefix = "🔁 家庭影院 NAS 持续不可达" if (persistent_due and st.get("sig") == "run-failed") else "⚠️ 家庭影院 NAS SSH 不可达"
            if notify(f"{prefix}（连续 {st['run_streak']} 次）\n最近错误：{(err_b or 'ssh rc=255')[:120]}"):
                st["alerting"] = True
                st["sig"] = "run-failed"
                st["last_alert_at"] = now
            else:
                notify_ok = False
        st["last_run_at"] = now
        save_state(st)
        eff_notify_ok, dms_err = _effective_notify_state(notify_ok, f"ssh_unreachable(streak={st['run_streak']})")
        ping_deadman_switch(nas_ok=False, notify_ok=eff_notify_ok, last_err=dms_err)
        return 0

    # 2) NAS 本地巡检超时 (>4.5h) 或状态文件损坏 -> Mac 直接远程执行兜底巡检，优先读结构化 tier 消除双份 P2 漂移
    # 注意：ft_healthcheck.py 有告警时返回 rc=1，严禁使用 && 否则告警时永远读不到 /tmp/ft_health.json
    fb_json = f"/tmp/ft_health_mac_fallback_{os.getpid()}.json"
    rc, stdout, stderr = ssh_cmd(
        f"{REMOTE_HC} --json {fb_json}; _hc_rc=$?; echo '---FT_JSON_BEGIN---'; "
        f"cat {fb_json} 2>/dev/null || true; rm -f {fb_json} 2>/dev/null || true; exit $_hc_rc",
        timeout=900,
    )
    raw_out = stdout + stderr
    json_map: dict[str, dict] = {}
    fallback_collected_at = None
    fallback_valid = False
    fallback_total = 0
    out = raw_out
    if "---FT_JSON_BEGIN---" in stdout:
        out_part, j_part = stdout.split("---FT_JSON_BEGIN---", 1)
        out = out_part + stderr
        try:
            jdata = json.loads(j_part.strip())
            _gen_at = float(jdata.get("generated_at") or 0) if isinstance(jdata, dict) else 0.0
            import re, math
            rows = jdata.get("results") if isinstance(jdata, dict) else None
            count_match = re.search(r"=== 小结：(\d+)\s*项检查", out)
            valid_rows = (isinstance(rows, list) and bool(rows) and all(
                isinstance(rec, dict) and isinstance(rec.get("item"), str) and rec["item"].strip()
                and rec.get("level") in ("ok", "warn", "err")
                and (rec.get("tier") in ("P0", "P1", "P2") or
                     (rec.get("level") == "ok" and rec.get("tier") == "OK"))
                for rec in rows))
            if (rc in (0, 1) and isinstance(jdata, dict) and jdata.get("complete") is True
                    and type(jdata.get("generated_at")) in (int, float)
                    and math.isfinite(_gen_at) and 0 <= time.time() - _gen_at < 1800
                    and _gen_at >= now - 5 and valid_rows and count_match
                    and int(count_match.group(1)) == len(rows)
                    and len({rec["item"].strip() for rec in rows}) == len(rows)):
                fallback_collected_at = _gen_at
                fallback_total = len(rows)
                fallback_valid = True
                for rec in rows:
                    json_map[rec["item"].strip()] = rec
        except Exception:
            json_map = {}

    # Structured rows are authoritative; missing text must not hide a failure.
    raw = [("❌ " if rec["tier"] == "P0" else "⚠️ ") + name + ": " + str(rec.get("detail") or rec.get("message") or "异常")
           for name, rec in json_map.items() if rec.get("level") != "ok"]
    warns, seen, fallback_meta = [], set(), []
    p2_skipped = 0
    for ln in raw:
        body = ln.lstrip("⚠️❌ \t")
        name = body.split(":")[0].split("  ")[0].strip()
        if name in seen:
            continue
        seen.add(name)
        srec = json_map.get(name)
        if isinstance(srec, dict) and srec.get("tier") in ("P0", "P1", "P2"):
            if srec["tier"] == "P2":
                p2_skipped += 1
                continue
            fallback_meta.append({
                "item": name,
                "tier": srec["tier"],
                "bucket": srec.get("severity_bucket") or _fallback_bucket(ln),
                "line": ln,
            })
        elif _is_p2_only_warn(ln):
            p2_skipped += 1
            continue
        warns.append(ln)

    if not fallback_valid:
        st["run_streak"] = int(st.get("run_streak") or 0) + 1
        log("fallback healthcheck 未正常完成 rc=%s streak=%s" % (rc, st["run_streak"]))
        last_alert_at = float(st.get("last_alert_at") or 0)
        persistent_due = bool(st.get("alerting")) and (now - last_alert_at >= PERSISTENT_REMIND_SECONDS)
        if st["run_streak"] >= 2 and (not st.get("alerting") or st.get("sig") != "run-failed" or persistent_due):
            tail = out.strip().splitlines()[-1][:120] if out.strip() else (err_b[:120] or "(空)")
            prefix = "🔁 家庭影院巡检持续无法完成" if (persistent_due and st.get("sig") == "run-failed") else "⚠️ 家庭影院巡检无法完成"
            if notify(f"{prefix}（连续 {st['run_streak']} 次）\nNAS/SSH/CASX 可能异常。\n最近输出：{tail}"):
                st["alerting"] = True
                st["sig"] = "run-failed"
                st["last_alert_at"] = now
            else:
                notify_ok = False
        st["last_run_at"] = now
        save_state(st)
        eff_notify_ok, dms_err = _effective_notify_state(notify_ok, f"fallback_failed(rc={rc},streak={st['run_streak']})")
        ping_deadman_switch(nas_ok=False, notify_ok=eff_notify_ok, last_err=dms_err)
        return 0

    import re
    m_cnt = re.search(r"=== 小结：(\d+)\s*项检查", out)
    total_checks = fallback_total
    if not evaluate_and_notify(st, warns, total_checks, now, "Mac 远端直连兜底巡检", escalated_meta=fallback_meta or None,
                               collected_at=fallback_collected_at):
        notify_ok = False
    st["last_run_at"] = now
    save_state(st)
    eff_notify_ok, dms_err = _effective_notify_state(notify_ok)
    ping_deadman_switch(nas_ok=True, notify_ok=eff_notify_ok, last_err=dms_err)
    log("Mac 兜底巡检完成: rc=%s warns=%d/%d p2=%d alerting=%s notify_ok=%s" % (
        rc, len(warns), total_checks, p2_skipped, st.get("alerting"), eff_notify_ok))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
