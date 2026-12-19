#!/usr/bin/env python3
"""ft_webhook_notify — 飞书通知直连模块（stdlib，无第三方依赖，无 CLI 依赖）。

目的：直接调用飞书开放接口发送消息，并提供「稳定 uuid 幂等 + 精确 message_id 读回核验」。

保证边界（不夸大）：
- uuid 由事件 key 稳定派生（同一通知跨进程重试同 uuid；不同 outbox id 即使正文相同也不同 uuid）。
- 官方语义：持有相同 uuid 的请求 1 小时内至多成功一条；不同内容必须更换 uuid。
- 本地原子账本（0600）记录 pending/sent/verified/failed 与 message_id：
  * pending（结果未知）在去重窗内用同 uuid 重发，超过去重窗 fail closed，不重置再发；
  * sent（有 message_id 但未读回）只允许 GET 读回，绝不再次 POST；
  * verified（已 GET 核验 chat_id/msg_type/正文）重复请求只读回 receipt。
- 凭据仅运行时从 FEISHU_APP_ID/FEISHU_APP_SECRET（环境变量或 .env）读取，
  绝不落盘、不打印、不拼接进命令行；缺失凭据直接失败。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as _uuid
from pathlib import Path

DEFAULT_CARD_BUDGET_BYTES = 28 * 1024
_VOLATILE_TS_RE = re.compile(
    r"\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}|\s*\(CST\))?"
)


def atomic_write_json(path: Path | str, data: object, mode: int = 0o600) -> None:
    """Atomically write JSON with restricted permissions using stdlib only."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".tmp.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), mode)
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(target))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def validate_card_budget(obj: object, max_bytes: int = DEFAULT_CARD_BUDGET_BYTES) -> int:
    """Validate that a Feishu card or message payload is JSON-serializable and within size budget."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError(f"card_budget_exceeded:{len(raw)}>{max_bytes}")
    return len(raw)


def _strip_volatile_fields(obj: object) -> object:
    if isinstance(obj, dict):
        return {
            k: _strip_volatile_fields(v)
            for k, v in obj.items()
            if k not in ("occurred_at", "timestamp", "generated_at", "sent_at")
        }
    if isinstance(obj, list):
        return [_strip_volatile_fields(v) for v in obj]
    if isinstance(obj, str):
        return _VOLATILE_TS_RE.sub("<TS>", obj)
    return obj


def card_business_fingerprint(card: dict) -> str:
    """Compute a stable SHA-256 fingerprint of a Card 2.0 payload ignoring volatile timestamps."""
    normalized = _strip_volatile_fields(card)
    raw = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_standard_card(
    *,
    color: str = "blue",
    host: str = "NAS",
    task: str = "CMCC Theater",
    title: str = "系统通知",
    summary: str = "",
    needs_action: bool = False,
    event_id: str = "",
    occurred_at: str = "",
) -> dict:
    """Build a pure-stdlib Feishu Card 2.0 payload with zero private external dependencies."""
    palette = {
        "red": ("red", "[紧急告警]"),
        "orange": ("orange", "[异常提醒]"),
        "blue": ("blue", "[定时汇报]"),
        "green": ("green", "[业务通知]"),
    }
    template, badge = palette.get(str(color or "blue").lower(), ("blue", "[系统通知]"))
    full_title = f"{badge} {str(title or '系统通知').strip()}"
    meta_lines = [
        f"**来源宿主**：{host}",
        f"**任务来源**：{task}",
        f"**是否需要处理**：{'需要关注' if needs_action else '仅作同步'}",
    ]
    if event_id:
        meta_lines.append(f"**事件标识**：`{event_id}`")
    if occurred_at:
        meta_lines.append(f"**记录时间**：{occurred_at}")
    body_md = "\n".join(meta_lines) + "\n\n---\n\n**核心摘要**\n" + str(summary or "(无摘要)").strip()
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "fill",
            "summary": {"content": full_title},
        },
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": full_title},
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": body_md,
                }
            ]
        },
    }

API_BASE = "https://open.feishu.cn/open-apis"
DEDUP_WINDOW = 3600           # 官方 uuid 去重窗（秒）
DIRECT_RETRY_HORIZON = 24 * 3600  # 与守护的每日持久提醒周期一致；不是服务端去重窗
DEFAULT_TIMEOUT = 15.0        # 单请求超时
LEDGER_LOCK_SUFFIX = ".lock"
_UUID_PREFIX = "ft"

# 导入时解析一次 HOME，避免运行期 Path.home() 漂移（测试可整体重定向到 fixture）。
HOME = Path.home()
CLIENT_HOME = Path(os.environ.get("FT_CLIENT_HOME") or (HOME / ".cmcc-theater")).expanduser()
ENV_FILE = Path(os.environ.get("FT_ENV_FILE") or (CLIENT_HOME / ".env")).expanduser()
LEDGER_DEFAULT = CLIENT_HOME / "state" / "ft-feishu-delivery.json"

_TOKEN_CACHE: dict[str, object] = {}


class CredentialError(RuntimeError):
    """凭据缺失或不可用；调用方必须 fail closed，不得回退无幂等通道。"""


class LedgerDeadlineError(TimeoutError):
    """账本锁预算耗尽；保留原账本，不允许越过预算发送。"""


# --------------------------------------------------------------------------- 凭据

def _env_file_candidates(env_file=None) -> list[Path]:
    out = [Path(env_file)] if env_file else []
    out.append(ENV_FILE)
    base = os.environ.get("FT_BASE_DIR")
    if base:
        out.append(Path(base) / ".env")
    out.append(Path(__file__).resolve().parents[2] / ".env")
    seen, uniq = set(), []
    for p in out:
        if str(p) not in seen:
            seen.add(str(p))
            uniq.append(p)
    return uniq


def _read_env_file(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    vals = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[len("export "):].strip()
        vals[k] = v.strip().strip('"').strip("'")
    return vals


def load_credentials(env=None, env_file=None) -> tuple[str, str]:
    """读取 app_id/app_secret。只接受 env 或本地 .env，绝不打印/落盘。"""
    env = os.environ if env is None else env
    app_id = str(env.get("FEISHU_APP_ID") or "")
    secret = str(env.get("FEISHU_APP_SECRET") or "")
    if not (app_id and secret):
        for cand in _env_file_candidates(env_file):
            vals = _read_env_file(cand)
            app_id = app_id or str(vals.get("FEISHU_APP_ID") or "")
            secret = secret or str(vals.get("FEISHU_APP_SECRET") or "")
            if app_id and secret:
                break
    if not (app_id and secret):
        raise CredentialError("missing_credentials")
    return app_id, secret


# --------------------------------------------------------------------------- HTTP

def _http_json(method: str, url: str, payload=None, headers=None, timeout=15.0) -> tuple[int, dict, str]:
    """单次 HTTP 调用。返回 (status, body, err)；传输层异常以 status=0 返回，err 标明类型。"""
    import time as walltime
    limit = 1024 * 1024
    end = walltime.monotonic() + max(0, float(timeout))
    def read_body(resp):
        if not hasattr(resp, "read1"):
            raw = resp.read(limit + 1)
        else:
            chunks, size = [], 0
            while True:
                rem = end - walltime.monotonic()
                if rem <= 0:
                    raise TimeoutError("http_deadline")
                try:
                    resp.fp.raw._sock.settimeout(rem)
                except AttributeError:
                    pass
                chunk = resp.read1(min(65536, limit + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise ValueError("http_response_too_large")
            raw = b"".join(chunks)
        if len(raw) > limit:
            raise ValueError("http_response_too_large")
        if walltime.monotonic() > end:
            raise TimeoutError("http_deadline")
        return raw.decode("utf-8", "replace")
    if timeout <= 0:
        return 0, {}, "deadline"
    data = None
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    hdrs.update(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            raw = read_body(resp)
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                return resp.status, {}, "bad_json"
            return resp.status, body if isinstance(body, dict) else {}, ""
    except urllib.error.HTTPError as e:
        try:
            raw = read_body(e)
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        if e.code == 429:
            from email.utils import parsedate_to_datetime
            try:
                value = e.headers.get("Retry-After", "0")
                try:
                    delay = float(value)
                except ValueError:
                    delay = parsedate_to_datetime(value).timestamp() - walltime.time()
                import math
                body["_retry_after"] = max(0.0, delay) if math.isfinite(delay) else 86400.0
            except (TypeError, ValueError, AttributeError, OverflowError):
                body["_retry_after"] = 60.0
        return int(e.code), body, "http_%s" % e.code
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError, ValueError) as e:
        return 0, {}, "%s" % type(e).__name__


def _remaining(deadline):
    if deadline is None:
        return None
    return deadline - time.monotonic()


def _timeout_for(timeout: float, deadline) -> float:
    rem = _remaining(deadline)
    if rem is None:
        return float(timeout)
    return min(float(timeout), max(0.0, rem))


# --------------------------------------------------------------------------- 账本

def default_ledger_path() -> Path:
    return LEDGER_DEFAULT


def _read_ledger(path: Path) -> dict:
    """读账本；不存在→空；损坏→抛 ValueError（调用方 fail closed）。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ValueError("ledger_read:%s" % type(e).__name__) from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ValueError("ledger_json") from e
    if not isinstance(data, dict):
        raise ValueError("ledger_schema")
    events = data.get("events")
    if events is None:
        data["events"] = {}
    elif not isinstance(events, dict) or any(not isinstance(v, dict) for v in events.values()):
        raise ValueError("ledger_schema")
    return data


def _write_ledger(path: Path, data: dict) -> None:
    atomic_write_json(path, data)


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + LEDGER_LOCK_SUFFIX)


class _LedgerGuard:
    """跨进程互斥；只用 flock，不用信号量文件残留。"""

    def __init__(self, path: Path, deadline=None):
        self.path = path
        self.fh = None
        local_limit = time.monotonic() + DEFAULT_TIMEOUT
        self.deadline = min(local_limit, deadline) if deadline is not None else local_limit

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(str(_lock_path(self.path)), "a+")
        import fcntl
        try:
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise LedgerDeadlineError("ledger_lock_deadline")
                try:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except BlockingIOError:
                    time.sleep(min(0.05, remaining))
        except BaseException:
            self.fh.close()
            self.fh = None
            raise

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None
        return False


def update_event(path: Path, key: str, fields: dict, *, deadline=None) -> dict:
    """原子合并一条事件记录并返回合并后的记录。"""
    with _LedgerGuard(path, deadline=deadline):
        data = _read_ledger(path)
        data.setdefault("events", {})
        cur = dict(data["events"].get(key) or {})
        old_status = cur.get("status")
        incoming = fields.get("status")
        rank = {"failed": 0, "prepared": 1, "pending": 1, "quarantined": 1, "sent": 2, "accepted_unverified": 2, "verified": 3}
        if cur.get("message_id"):
            if (fields.get("message_id") and fields["message_id"] != cur["message_id"]
                    or any(k in cur and k in fields and fields[k] != cur[k]
                           for k in ("text_sha", "target"))):
                raise ValueError("ledger_receipt_identity_conflict")
            current_readback = incoming in ("sent", "accepted_unverified", "verified") and "content_verified" in fields
            if incoming and not current_readback and rank.get(incoming, -1) < rank.get(old_status, 0):
                return cur
            fields = {k: v for k, v in fields.items() if k != "message_id" or v}
            if old_status == "verified" and not current_readback:
                fields = dict(fields, status="verified", verified=True)
        cur.update(fields)
        cur["updated_at"] = time.time()
        data["events"][key] = cur
        data.setdefault("schema", 1)
        _write_ledger(path, data)
        return cur


def read_event(path: Path, key: str) -> dict:
    try:
        data = _read_ledger(path)
    except ValueError:
        return {}
    return dict((data.get("events") or {}).get(key) or {})


# --------------------------------------------------------------------------- 幂等键

def event_uuid(event_key: str) -> str:
    """由稳定事件 key 派生 50 字符内的确定性 uuid。"""
    digest = hashlib.sha256(("ft-feishu-notify:" + str(event_key)).encode("utf-8")).hexdigest()
    return (_UUID_PREFIX + digest)[:40]


def chat_id_from_target(target: str) -> str:
    text = str(target or "").strip()
    if text.startswith("feishu:"):
        text = text[len("feishu:"):]
    return text


# --------------------------------------------------------------------------- 发送 / 读回

def _target_chat(target) -> str:
    chat_id = chat_id_from_target(target or os.environ.get("FT_FEISHU_CHAT_ID") or os.environ.get("FT_NOTIFY_TARGET") or "")
    if not chat_id:
        raise CredentialError("FT_FEISHU_CHAT_ID or FT_NOTIFY_TARGET is required")
    return chat_id


def _token(app_id: str, secret: str, timeout: float, deadline) -> tuple[str, str]:
    cached = _TOKEN_CACHE.get(app_id)
    if isinstance(cached, dict) and float(cached.get("exp") or 0) > time.time() + 60:
        return str(cached["token"]), ""
    to = _timeout_for(timeout, deadline)
    if to <= 0:
        return "", "deadline"
    status, body, err = _http_json(
        "POST", API_BASE + "/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": secret}, None, to,
    )
    if status == 0:
        return "", "token_transport:%s" % err
    code = body.get("code")
    if code != 0 or not body.get("tenant_access_token"):
        return "", "token_code=%s" % code
    token = str(body["tenant_access_token"])
    _TOKEN_CACHE[app_id] = {"token": token, "exp": time.time() + float(body.get("expire") or 0)}
    return token, ""


def _canonical_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def verify_message(message_id: str, text: str, chat_id: str, *, timeout=DEFAULT_TIMEOUT,
                   deadline=None, attempts: int = 2, token: str = '', app_id: str = '',
                   secret: str = '', text_sha: str = '', msg_type: str = 'text',
                   expected_content=None, allow_token_post: bool = True,
                   allow_placeholder: bool = False) -> tuple[bool, str]:
    """True,'accepted_unverified' means existence accepted, NOT content verified."""
    if not message_id:
        return False, 'missing_message_id'
    if not token:
        if not allow_token_post:
            return False, 'missing_readonly_token'
        try:
            app_id, secret = load_credentials() if not (app_id and secret) else (app_id, secret)
        except CredentialError:
            return False, 'missing_credentials'
        token, terr = _token(app_id, secret, timeout, deadline)
        if not token:
            return False, terr
    last = 'readback_failed'
    for attempt in range(max(1, attempts)):
        to = _timeout_for(timeout, deadline)
        if to <= 0:
            return False, 'deadline'
        url = API_BASE+'/im/v1/messages/'+urllib.parse.quote(str(message_id), safe='')
        if msg_type == 'interactive':
            url += '?'+urllib.parse.urlencode({'card_msg_content_type':'user_card_content'})
        status, body, err = _http_json('GET', url, None, {'Authorization':'Bearer '+token}, to)
        if status == 401 and allow_token_post:
            _TOKEN_CACHE.pop(app_id, None)
            token, terr = _token(app_id, secret, timeout, deadline)
            last = terr or 'unauthorized'
            if not token:
                return False, last
        elif err or not 200 <= status < 300:
            last = 'readback_http:%s' % status
        elif not isinstance(body, dict) or body.get('code') != 0:
            last = 'readback_code=%s' % (body.get('code') if isinstance(body, dict) else 'invalid')
        else:
            data = body.get('data')
            items = data.get('items') if isinstance(data, dict) else None
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                return False, 'readback_empty'
            item = items[0]
            if str(item.get('message_id') or '') != str(message_id):
                return False, 'readback_id_mismatch'
            if str(item.get('chat_id') or '') != chat_id:
                return False, 'readback_chat_mismatch'
            if item.get('msg_type') != msg_type:
                return False, 'readback_type_mismatch'
            if item.get('deleted') is True:
                return False, 'readback_deleted'
            sender = item.get('sender')
            if not isinstance(sender, dict):
                return False, 'readback_sender_mismatch'
            if msg_type == 'interactive':
                if sender.get('sender_type') != 'app' or (app_id and sender.get('id') != app_id):
                    return False, 'readback_sender_mismatch'
            elif sender.get('sender_type') not in ('app', '', None):
                return False, 'readback_sender_mismatch'
            message_body = item.get('body')
            if not isinstance(message_body, dict):
                return False, 'readback_invalid_body'
            content = message_body.get('content')
            try:
                parsed = json.loads(content) if isinstance(content, str) else content
            except (TypeError, ValueError):
                parsed = None
            if msg_type == 'text':
                if isinstance(parsed, dict) and parsed.get('text') == text:
                    return True, ''
                return False, 'readback_text_mismatch'
            if _matches_card(parsed, expected_content):
                return True, ''
            if allow_placeholder and _upgrade_placeholder(parsed, expected_content):
                return True, 'accepted_unverified'
            return False, 'readback_card_mismatch'
        if attempt+1 < attempts:
            delay = max(2.0, float(body.get('_retry_after') or 0)) if status == 429 else 2.0
            if deadline is not None and delay >= deadline-time.monotonic():
                return False, last
            time.sleep(delay)
    return False, last


def receipt(event_key: str, *, target=None, ledger_path=None, timeout=DEFAULT_TIMEOUT,
            deadline=None, attempts: int = 2, token: str = "") -> dict:
    """严格只读 GET 回执：仅使用显式传入或预缓存的内存 Token，缺失直接 fail closed，绝不发起 POST 或写账本。"""
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    entry = read_event(path, str(event_key))
    mid = str(entry.get("message_id") or "")
    if not mid:
        return {"ok": False, "error": "no_receipt", "entry": entry, "readonly": True}
    tok = str(token or os.environ.get("FEISHU_READONLY_TOKEN") or "").strip()
    if not tok:
        for _aid, _c in list(_TOKEN_CACHE.items()):
            if isinstance(_c, dict) and float(_c.get("exp") or 0) > time.time() + 60 and _c.get("token"):
                tok = str(_c["token"])
                break
    if not tok:
        return {"ok": False, "message_id": mid, "error": "missing_readonly_token", "entry": entry, "readonly": True}
    mtype = str(entry.get("msg_type") or "text")
    exp_content = entry.get("content") if mtype == "interactive" else None
    ok, err = verify_message(mid, str(entry.get("text") or ""), _target_chat(target or entry.get("target")),
                             timeout=timeout, deadline=deadline, attempts=attempts,
                             token=tok, app_id=str(entry.get("app_id") or os.environ.get("FEISHU_APP_ID", "")), msg_type=mtype, expected_content=exp_content, allow_token_post=False, allow_placeholder=_accepted_entry(entry))
    return {"ok": ok, "message_id": mid, "error": "" if ok else err, "entry": entry, "readonly": True, "state": "accepted_unverified" if ok and err else ("verified" if ok else "sent"), "content_verified": bool(ok and not err), "accepted": bool(ok)}


def reconcile_receipt(event_key: str, *, target=None, ledger_path=None, timeout=DEFAULT_TIMEOUT,
                      deadline=None, attempts: int = 2) -> dict:
    """显式对账写入路径（允许换取 Token 并写回账本状态，仅供运维自愈脚本调用）。"""
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    entry = read_event(path, str(event_key))
    mid = str(entry.get("message_id") or "")
    if not mid:
        return {"ok": False, "error": "no_receipt", "entry": entry}
    mtype = str(entry.get("msg_type") or "text")
    exp_content = entry.get("content") if mtype == "interactive" else None
    ok, err = verify_message(mid, str(entry.get("text") or ""), _target_chat(target or entry.get("target")),
                             timeout=timeout, deadline=deadline, attempts=attempts,
                             msg_type=mtype, expected_content=exp_content, allow_token_post=True, allow_placeholder=_accepted_entry(entry))
    if ok:
        updated = update_event(path, str(event_key), dict(_verification_fields(ok, err), message_id=mid), deadline=deadline)
        return {"ok": True, "message_id": mid, "error": "", "entry": updated, "state": "accepted_unverified" if err else "verified", "content_verified": not bool(err), "accepted": True}
    return {"ok": False, "message_id": mid, "error": err, "entry": entry}


def receipt_local(event_key: str, *, ledger_path=None) -> dict:
    """纯本地账本回执（不联网），用于重复事件是否可 ACK 的判断。"""
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    return read_event(path, str(event_key))


def _find_unsettled(path: Path, text_sha: str, chat_id: str, now: float, exclude_key: str = "") -> dict:
    """同正文、同目标且仍未定态(pending/sent)的既有事件。

    用于跨进程/跨时间窗重试沿用同一 uuid，避免换 key 后重新投递造成重复；
    是否已超出去重窗由 send_text 的 pending 分支判断（超窗即 fail closed）。
    """
    # outbox ID 是真正的事件身份，绝不能按正文与其他事件合并。
    # direct 的时间桶仅用于同一每日提醒内的重试；旧未知结果不能永久阻塞新提醒。
    if not exclude_key.startswith("direct:"):
        return {}
    try:
        events = (_read_ledger(path).get("events") or {})
    except ValueError:
        return {}
    best, best_ts = {}, -1.0
    for k, v in events.items():
        if k == exclude_key or not isinstance(v, dict):
            continue
        if not str(k).startswith("direct:"):
            continue
        if str(v.get("status") or "") not in ("pending", "sent"):
            continue
        if str(v.get("text_sha") or "") != text_sha or str(v.get("target") or "") != chat_id:
            continue
        ts = float(v.get("first_attempt_at") or v.get("updated_at") or 0)
        if not 0 <= now - ts < DIRECT_RETRY_HORIZON:
            continue
        if ts > best_ts:
            best, best_ts = dict(v, _key=k), ts
    return best


def send_text(text: str, *, event_key=None, target=None, ledger_path=None,
              timeout=DEFAULT_TIMEOUT, deadline=None) -> dict:
    """有界入口；即使账本锁忙也不突破预算或覆盖未知结果。"""
    if deadline is None:
        deadline = time.monotonic() + 4 * float(timeout) + 5
    if deadline <= time.monotonic():
        return {"ok": False, "error": "deadline", "state": "failed", "message_id": "", "uuid": ""}
    try:
        return _send_text(text, event_key=event_key, target=target, ledger_path=ledger_path,
                          timeout=timeout, deadline=deadline)
    except LedgerDeadlineError:
        return {"ok": False, "error": "ledger_lock_deadline", "state": "failed", "message_id": "", "uuid": ""}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": "ledger_or_notify:%s" % type(exc).__name__,
                "state": "failed", "message_id": "", "uuid": ""}


def _send_text(text: str, *, event_key=None, target=None, ledger_path=None,
               timeout=DEFAULT_TIMEOUT, deadline=None) -> dict:
    """发送一条文本；返回 {ok, message_id, error, state, uuid}。

    只在 GET 读回核验通过后返回 ok=True。
    """
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    def locked_send():
        body_text = str(text or "")
        if not body_text.strip():
            return {"ok": False, "error": "empty_text", "state": "failed", "message_id": "", "uuid": ""}
        chat_id = _target_chat(target)
        path = Path(ledger_path) if ledger_path else default_ledger_path()
        key = str(event_key) if event_key else "anon:" + _uuid.uuid4().hex
    
        def record(fields):
            return update_event(path, key, fields, deadline=deadline)
        try:
            app_id, secret = load_credentials()
        except CredentialError as e:
            return {"ok": False, "error": str(e), "state": "failed", "message_id": "", "uuid": ""}
        try:
            ledger = _read_ledger(path)
        except ValueError as e:
            return {"ok": False, "error": str(e), "state": "failed", "message_id": "", "uuid": ""}
        entry = dict(ledger.get("events", {}).get(key) or {})
        ev_uuid = str(entry.get("uuid") or event_uuid(key))
        now = time.time()
        text_sha = _sha(text)
        if entry and any(entry.get(k) and entry[k] != value
                         for k, value in (("text_sha", text_sha), ("target", chat_id))):
            return {"ok": False, "message_id": "", "error": "event_identity_conflict",
                    "state": str(entry.get("status") or "failed"), "uuid": ev_uuid}
        if float(entry.get("retry_not_before") or 0) > now:
            return {"ok": False, "message_id": "", "error": "rate_limited",
                    "state": str(entry.get("status") or "failed"), "uuid": ev_uuid,
                    "retry_after": float(entry["retry_not_before"]) - now}
    
        # 跨进程/跨时间窗重试：同正文同目标仍有未定态事件时沿用其 key 与 uuid，
        # 否则换了 key 就会换 uuid，服务端去重失效 → 重复投递。
        if not entry:
            prior = _find_unsettled(path, text_sha, chat_id, now, exclude_key=key)
            if prior:
                key = str(prior.pop("_key"))
                entry = prior
                ev_uuid = str(entry.get("uuid") or ev_uuid)
    
        if entry and entry.get("status") in ("verified", "sent") and entry.get("message_id"):
            # 已知 message_id：只读回，绝不再次 POST。
            ok, err = verify_message(str(entry["message_id"]), body_text, chat_id, timeout=timeout,
                                     deadline=deadline, app_id=app_id, secret=secret)
            if ok:
                record({"status": "verified", "verified": True,
                                         "message_id": str(entry["message_id"])})
                return {"ok": True, "message_id": str(entry["message_id"]), "error": "",
                        "state": "verified", "uuid": ev_uuid}
            record({"status": "sent", "verified": False,
                                     "message_id": str(entry["message_id"]), "last_error": err})
            return {"ok": False, "message_id": str(entry["message_id"]), "error": err,
                    "state": "sent", "uuid": ev_uuid}
    
        if entry and entry.get("status") == "pending":
            first = float(entry.get("first_attempt_at") or now)
            if now - first > DEDUP_WINDOW:
                return {"ok": False, "message_id": "", "error": "pending_dedup_window_expired",
                        "state": "pending", "uuid": ev_uuid}
        had_unknown = entry.get("status") == "pending"
        first_attempt_at = float(entry.get("first_attempt_at") or now) if had_unknown else now
        attempts = int(entry.get("attempts") or 0) + 1
        claimed = record({"uuid": ev_uuid, "status": "pending", "text_sha": text_sha,
                                 "text": body_text,
                                 "target": chat_id, "message_id": entry.get("message_id") or "",
                                 "first_attempt_at": first_attempt_at, "last_attempt_at": now,
                                 "retry_not_before": 0, "attempts": attempts})
        if claimed.get("message_id"):
            return {"ok": False, "message_id": claimed["message_id"], "error": "receipt_advanced",
                    "state": claimed["status"], "uuid": str(claimed.get("uuid") or ev_uuid)}
    
        token, terr = _token(app_id, secret, timeout, deadline)
        if not token:
            state = "pending" if had_unknown else "failed"
            record({"status": state, "last_error": terr})
            return {"ok": False, "message_id": "", "error": terr, "state": state, "uuid": ev_uuid}
    
        to = _timeout_for(timeout, deadline)
        if to <= 0:
            return {"ok": False, "message_id": "", "error": "deadline", "state": "pending", "uuid": ev_uuid}
    
        status, body, err = _http_json(
            "POST", API_BASE + "/im/v1/messages?receive_id_type=chat_id",
            {"receive_id": chat_id, "msg_type": "text",
             "content": json.dumps({"text": body_text}, ensure_ascii=False), "uuid": ev_uuid},
            {"Authorization": "Bearer " + token}, to,
        )
        if status == 0:
            record({"status": "pending", "last_error": "outcome_unknown:%s" % err})
            return {"ok": False, "message_id": "", "error": "outcome_unknown:%s" % err,
                    "state": "pending", "uuid": ev_uuid}
    
        if status == 429:
            retry_after = max(1.0, float(body.get("_retry_after") or min(300, 2 ** min(attempts, 8))))
            record({"status": "pending" if had_unknown else "failed",
                    "last_error": "http_429", "retry_not_before": time.time() + retry_after})
            return {"ok": False, "message_id": "", "error": "http_429", "uuid": ev_uuid,
                    "state": "pending" if had_unknown else "failed", "retry_after": retry_after}
        code = int(body.get("code") if body.get("code") is not None else -1)
        if code != 0:
            if code == 230049:  # 消息发送中
                record({"status": "pending", "last_error": "sending"})
                return {"ok": False, "message_id": "", "error": "sending(230049)", "state": "pending", "uuid": ev_uuid}
            # 新一次明确失败不能否定过去已提交但结果未知的请求。
            # 5xx、缺失 code 或坏 JSON 也不能证明本次消息没有被服务端接受。
            state = "pending" if had_unknown or status >= 500 or body.get("code") is None or err == "bad_json" else "failed"
            record({"status": state, "last_error": "code=%s" % code})
            return {"ok": False, "message_id": "", "error": "code=%s" % code, "state": state, "uuid": ev_uuid}
    
        data = body.get("data") or {}
        mid = str(data.get("message_id") or "")
        got_chat = str(data.get("chat_id") or "")
        if not mid:
            record({"status": "pending", "last_error": "missing_message_id"})
            return {"ok": False, "message_id": "", "error": "missing_message_id", "state": "pending", "uuid": ev_uuid}
        if got_chat and got_chat != chat_id:
            record({"status": "sent", "message_id": mid,
                                     "last_error": "target_mismatch:%s" % got_chat})
            return {"ok": False, "message_id": mid, "error": "target_mismatch", "state": "sent", "uuid": ev_uuid}
    
        record({"status": "sent", "verified": False, "message_id": mid})
        ok, verr = verify_message(mid, body_text, chat_id, timeout=timeout, deadline=deadline,
                                  app_id=app_id, secret=secret)
        if ok:
            record({"status": "verified", "verified": True, "message_id": mid,
                                     "last_error": ""})
            return {"ok": True, "message_id": mid, "error": "", "state": "verified", "uuid": ev_uuid}
        record({"status": "sent", "verified": False, "message_id": mid,
                                 "last_error": verr})
        return {"ok": False, "message_id": mid, "error": verr, "state": "sent", "uuid": ev_uuid}
    with _LedgerGuard(path.with_name(path.name + ".send"), deadline=deadline):
        return locked_send()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def send_interactive(card: dict, *, text_fallback: str = '', event_key=None, target=None,
                     ledger_path=None, timeout=DEFAULT_TIMEOUT, deadline=None) -> dict:
    """Durable PREPARED -> POST_STARTED -> ACCEPTED. Unknown outcomes never POST again.

    Retrying a PREPARED entry is safe; before POST the marker is fsync'd. A crash
    after that marker (even before HTTP) needs reconciliation, bounded at three
    attempts then explicit quarantine. Existing message_id ALWAYS means GET-only.
    """
    if deadline is None:
        deadline = time.monotonic()+4*float(timeout)+5
    def failure(error, entry=None, state='failed'):
        entry = entry or {}
        return {'ok':False, 'error':error, 'state':entry.get('status',state),
                'message_id':entry.get('message_id',''), 'uuid':entry.get('uuid',''),
                'content_verified':False, 'accepted':False}
    if deadline <= time.monotonic():
        return failure('deadline')
    if not isinstance(card, dict) or card.get('schema') != '2.0':
        return failure('invalid_card_schema')
    try:
        incoming = json.loads(_canonical_json(card))
        validate_card_budget(incoming)
    except (TypeError, ValueError):
        return failure('invalid_or_oversized_card')
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    def locked_send():
        chat_id = _target_chat(target)
        key = str(event_key) if event_key else 'anon-card:'+_uuid.uuid4().hex
        ledger = _read_ledger(path)  # Corrupt ledger MUST fail closed.
        entry = dict((ledger.get('events') or {}).get(key) or {})
        ev_uuid = str(entry.get('uuid') or event_uuid(key))
        frozen = incoming
        wire = _canonical_json(frozen)
        body_text = str(text_fallback or ((frozen.get('header') or {}).get('title') or {}).get('content') or 'interactive_card')
        identity = card_business_fingerprint(frozen)
        if entry:
            if entry.get('msg_type','text') != 'interactive':
                return failure('event_type_conflict',entry)
            if entry.get('target') != chat_id or (entry.get('text_sha') and entry['text_sha'] != _sha(body_text)):
                return failure('event_identity_conflict',entry)
            old = entry.get('content')
            same = entry.get('content_sha') == _sha(wire)
            if not same and (not isinstance(old,dict) or card_business_fingerprint(old) != identity):
                return failure('event_identity_conflict',entry)
            if isinstance(old,dict):
                frozen = old
                wire = _canonical_json(old)  # Reuse FIRST timestamp and canonical bytes.
        payload = {'receive_id':chat_id,'msg_type':'interactive','content':wire,'uuid':ev_uuid}
        try:
            validate_card_budget(payload)
        except (TypeError,ValueError):
            return failure('final_message_payload_too_large',entry)
        def record(fields):
            nonlocal entry
            entry = update_event(path,key,fields,deadline=deadline)
            return entry
        now = time.time()
        if not entry:
            record({'status':'prepared','phase':'PREPARED','uuid':ev_uuid,'target':chat_id,
                    'msg_type':'interactive','text':body_text,'text_sha':_sha(body_text),
                    'content':frozen,'content_sha':_sha(wire),'business_sha':identity,
                    'created_at':now,'attempts':0,'reconcile_attempts':0})
        if not entry.get('message_id') and entry.get('phase') != 'PREPARED':
            if entry.get('status') == 'quarantined':
                return failure('unknown_outcome_quarantined',entry)
            checks = int(entry.get('reconcile_attempts') or 0)+1
            record({'status':'quarantined' if checks >= 3 else 'pending',
                    'phase':'QUARANTINED' if checks >= 3 else 'POST_STARTED',
                    'reconcile_attempts':checks,'last_error':'unknown_outcome_no_message_id'})
            return failure('unknown_outcome_quarantined' if checks >= 3 else 'unknown_outcome_reconcile_only',entry)
        if float(entry.get('retry_not_before') or 0) > now and not entry.get('message_id'):
            return failure('rate_limited',entry)
        try:
            app_id, secret = load_credentials()
        except CredentialError:
            return failure('missing_credentials',entry)
        token, terr = _token(app_id,secret,timeout,deadline)
        if not token:
            return failure(terr or 'auth_failed',entry)
        def verify(mid):
            ok, marker = verify_message(mid,body_text,chat_id,timeout=timeout,deadline=deadline,
                    token=token,app_id=app_id,secret=secret,msg_type='interactive',expected_content=frozen,
                    allow_placeholder=_accepted_entry(entry))
            fields = _verification_fields(ok,marker)
            record(dict(fields,message_id=mid))
            return {'ok':ok,'message_id':mid,'error':'' if ok else marker,'state':fields['status'],
                    'uuid':ev_uuid,'content_verified':fields['content_verified'],'accepted':fields['accepted']}
        if entry.get('message_id'):
            return verify(str(entry['message_id']))
        to = _timeout_for(timeout,deadline)
        if to <= 0:
            return failure('deadline',entry)
        record({'status':'pending','phase':'POST_STARTED','attempts':int(entry.get('attempts') or 0)+1,
                'first_attempt_at':entry.get('first_attempt_at') or now,'last_error':'','app_id':app_id})
        status, body, err = _http_json('POST',API_BASE+'/im/v1/messages?receive_id_type=chat_id',
                                     payload,{'Authorization':'Bearer '+token},to)
        if err or not 200 <= status < 300:
            uncertain = status == 0 or status >= 500 or err == 'bad_json'
            fields = {'status':'pending' if uncertain else 'failed',
                      'phase':'POST_STARTED' if uncertain else 'PREPARED',
                      'last_error':'send_http:%s' % status}
            if status == 429:
                fields['retry_not_before'] = time.time()+max(1.0,float(body.get('_retry_after') or 60))
            record(fields)
            return failure(fields['last_error'],entry)
        code = body.get('code') if isinstance(body,dict) else None
        if code != 0:
            uncertain = code in (None,230049)
            record({'status':'pending' if uncertain else 'failed','phase':'POST_STARTED' if uncertain else 'PREPARED',
                    'last_error':'send_api_failure'})
            return failure('send_api_failure',entry)
        data = body.get('data') or {}
        mid = str(data.get('message_id') or '')
        if not mid:
            record({'last_error':'missing_message_id'})
            return failure('missing_message_id',entry)
        record({'status':'sent','phase':'ACCEPTED','send_code':0,'verified':False,
                'content_verified':False,'message_id':mid})
        if data.get('chat_id') and data['chat_id'] != chat_id:
            record({'last_error':'target_mismatch'})
            return failure('target_mismatch',entry)
        return verify(mid)
    try:
        with _LedgerGuard(path.with_name(path.name+'.send'),deadline=deadline):
            return locked_send()
    except LedgerDeadlineError:
        return failure('ledger_lock_deadline')
    except (OSError,ValueError,TypeError,AttributeError):
        # Never echo exception payloads, API bodies, credentials or card contents.
        return failure('ledger_or_notify_failure')


def resume_event(event_key: str, *, expected_text: str, target=None, ledger_path=None,
                 timeout=DEFAULT_TIMEOUT, deadline=None) -> dict:
    """Resume an existing ledger event in its ORIGINAL format (text or interactive)."""
    path = Path(ledger_path) if ledger_path else default_ledger_path()
    entry = read_event(path, str(event_key))
    if not entry:
        return {"ok": False, "error": "no_event", "state": "failed", "message_id": "", "uuid": ""}
    if entry.get("text") is not None and str(entry.get("text")) != str(expected_text):
        return {"ok": False, "error": "event_identity_conflict", "state": str(entry.get("status") or "failed"),
                "message_id": str(entry.get("message_id") or ""), "uuid": str(entry.get("uuid") or "")}
    mtype = str(entry.get("msg_type") or "text")
    if mtype == "interactive" and isinstance(entry.get("content"), dict):
        return send_interactive(entry["content"], text_fallback=expected_text, event_key=event_key,
                                target=target or entry.get("target"), ledger_path=path, timeout=timeout, deadline=deadline)
    return send_text(expected_text, event_key=event_key, target=target or entry.get("target"),
                     ledger_path=path, timeout=timeout, deadline=deadline)


def _standard_card_markdown(md):
    # Only the standard builder's one-block Markdown. Preserve fields, values,
    # cell positions, links, code text and ordinary intra-line whitespace.
    md = re.sub(r'(?m)^(?:---+|<hr\s*/?>)$', '<hr>', md)
    md = re.sub(r'(?<!\*)(\*{1,2})(`[^`\n]+`)\1(?!\*)', r'\2', md)
    # CardKit also converts a three-space nested list after a numbered item to two.
    # Keep code fences and other lines literal, including whitespace inside values.
    if '```' not in md and '~~~' not in md:
        md = re.sub(r'(?m)^ {2,4}(?=- )', '  ', md)
    md = re.sub(r' *\n+', '\n', md)
    md = re.sub(r'\n  (?=· )|\n(?=（)', '', md)
    # CardKit autolinks an indented bare URL continuation line and joins it to
    # the preceding line. Compare that normalized display form, not raw input.
    if '```' not in md and '~~~' not in md:
        md = re.sub(r'\n {2,4}(https?://\S+)(?=\n|$)',
                    lambda m: '[' + m.group(1) + '](' + m.group(1) + ')', md)
        # CardKit also autolinks inline bare URLs as [url](url); canonicalize
        # both the sent and readback forms when link text equals its target.
        md = re.sub(r'\[(https?://[^\]\s]+)\]\(([^)\s]+)\)',
                    lambda m: m.group(1) if m.group(1) == m.group(2) else m.group(0), md)
    lines = md.split('\n')
    for i, line in enumerate(lines):
        if not i or not re.fullmatch(r'\|(?: *:?-{3,}:? *\|)+ *', line):
            continue
        width = line.count('|') - 1
        if not lines[i-1].startswith('|') or lines[i-1].count('|') != width + 1:
            continue
        lines[i] = '|---' * width + '|'
        # CardKit fills empty trailing cells in a truncated table.
        if lines[-1] == '…(truncated)' and all(s.startswith('|') and s.endswith('|') for s in lines[i+1:-1]):
            for j in range(i+1, len(lines)-1):
                lines[j] += '  |' * max(0, width + 1 - lines[j].count('|'))
            lines[-1] = '| …(truncated) |' + '  |' * (width - 1)
    return '\n'.join(lines)


def _standard_card_semantic_key(md: str) -> str:
    """Canonical visible-token representation for standard four-color cards.

    Preserves every visible character, URL target, number, host/task/event_id
    while ignoring pure CardKit Markdown reflow (bold/code nesting, <hr> spacing,
    autolink [u](u) -> u, escaped punctuation, NBSP/newline wrapping).
    """
    text = _standard_card_markdown(md.replace('\r\n', '\n').replace('\u00a0', ' ').strip())
    # Collapse autolinks [url](url) and mailto autolinks to their visible target
    text = re.sub(r'\[(https?://[^\]\s]+)\]\(([^)\s]+)\)',
                  lambda m: m.group(1) if m.group(1) == m.group(2) else m.group(0), text)
    text = re.sub(r'\[([^\]]+)\]\(mailto:\1\)', r'\1', text)
    # Remove pure horizontal-rule divider tokens and Markdown wrapper tokens
    text = re.sub(r'(?m)^\s*(?:---+|<hr\s*/?>)\s*$', ' ', text)
    text = re.sub(r'\\([\\`*_{}\[\]()#+\-.!~|])', r'\1', text)
    text = re.sub(r'\*\*|\*|`|~~', '', text)
    # Collapse all whitespace sequences to single ASCII spaces
    return ' '.join(text.split())


def _matches_card(parsed, expected):
    if not isinstance(parsed, dict) or not isinstance(expected, dict):
        return False
    standard = False
    # Feishu GET adds one generated ID to our standard single-block cards.
    # Keep explicit IDs, extra fields and the visible content comparison intact.
    try:
        want = expected['body']['elements']
        got = parsed['body']['elements']
        cfg = expected['config']
        badge = {'red': '🔴 [紧急告警]', 'orange': '🟠 [异常提醒]',
                 'blue': '🔵 [定时汇报]', 'green': '🟢 [影院/业务通知]'}.get(expected['header']['template'])
        if (expected.get('schema') == '2.0'
                and badge and cfg.get('update_multi') is True and cfg.get('width_mode') == 'fill'
                and cfg['summary']['content'].startswith(badge + ' ')
                and expected['header']['title']['content'].startswith(badge + ' ')
                and want[0]['content'].startswith('**来源宿主**：')
                and '\n**核心摘要**\n' in want[0]['content']
                and isinstance(want, list) and isinstance(got, list) and len(want) == len(got) == 1
                and set(want[0]) == {'tag', 'content'} and want[0]['tag'] == 'markdown'
                and set(got[0]) == {'tag', 'content', 'element_id'}
                and isinstance(got[0]['element_id'], str)
                and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', got[0]['element_id'])):
            item = dict(got[0])
            del item['element_id']
            parsed = dict(parsed, body=dict(parsed['body'], elements=[item]))
            standard = True
    except (KeyError, TypeError, AttributeError, IndexError):
        pass
    try:
        def norm(elements):
            obj = json.loads(_canonical_json(elements))
            for element in obj:
                if element.get('tag') == 'markdown' and isinstance(element.get('content'), str):
                    md = element['content'].replace('\r\n', '\n').strip()
                    element['content'] = (_standard_card_markdown(md) if standard else
                                          re.sub(r'\n*(?:---+|<\s*hr\s*/?\s*>)\n*', '\n<hr>\n', md))
            return obj
        if (parsed.get('schema') != expected.get('schema')
                or parsed['header']['template'] != expected['header']['template']
                or parsed['header']['title']['content'] != expected['header']['title']['content']):
            return False
        if norm(parsed['body']['elements']) == norm(expected['body']['elements']):
            return True
        if standard:
            got_md = parsed['body']['elements'][0].get('content')
            want_md = expected['body']['elements'][0].get('content')
            if isinstance(got_md, str) and isinstance(want_md, str):
                # CardKit strips blockquote markers/reflows them in user_card_content
                # readback (e.g. "。\\n\\n> 技术备查" -> "。> 技术备查\\n...").
                # Treat pure blockquote marker differences as formatting, not content.
                return (' '.join(_standard_card_semantic_key(got_md).replace('>', ' ').split())
                        == ' '.join(_standard_card_semantic_key(want_md).replace('>', ' ').split()))
        return False
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def _upgrade_placeholder(parsed, expected):
    if not isinstance(parsed, dict):
        return False
    phrases = (
        '请升级至最新版本客户端，以查看内容',
        '请升级至最新版本客户端查看内容',
        '请升级飞书客户端至最新版本后查看内容',
        '请升级到最新版本客户端以查看内容',
        '请升级客户端到最新版本后查看内容',
        '请升级客户端以查看内容',
        '请升级至最新版本客户端以查看内容',
        'Please upgrade to the latest version of the client to view this content',
        'Please update your Feishu app to the latest version to view this message',
    )
    def norm(value):
        return re.sub(r'[\s，,。.!！]+', '', value).casefold()
    allowed = {norm(value) for value in phrases}
    def visible(obj):
        if isinstance(obj, list):
            return [s for element in obj for s in visible(element)]
        if isinstance(obj, dict):
            return [s for key, value in obj.items() if key in ('text','content','elements') for s in visible(value)]
        return [obj] if isinstance(obj, str) and obj.strip() else []
    body = parsed.get('body')
    if body is not None and not isinstance(body, dict):
        return False
    content = parsed.get('elements') or (body or {}).get('elements') or parsed.get('text') or parsed.get('content')
    values = visible(content)
    if not values and isinstance(parsed.get('title'), str):
        values = [parsed['title']]
    title = parsed.get('title')
    if isinstance(title, str) and norm(title) not in allowed:
        expected_title = ((expected or {}).get('header') or {}).get('title') or {}
        if title != expected_title.get('content'):
            return False
    return bool(values) and all(norm(value) in allowed for value in values)


def _accepted_entry(entry):
    # Legacy writer only stored sent/verified with message_id AFTER code==0.
    return bool(entry.get('message_id') and (entry.get('send_code') == 0 or
                ('send_code' not in entry and entry.get('status') in ('sent','verified','accepted_unverified')
                 and entry.get('msg_type') == 'interactive')))


def _verification_fields(ok, marker):
    accepted = bool(ok and marker == 'accepted_unverified')
    return {'status':'accepted_unverified' if accepted else ('verified' if ok else 'sent'),
            'verified':bool(ok and not accepted), 'content_verified':bool(ok and not accepted),
            'accepted':bool(ok), 'last_error':'' if ok else marker}
