#!/bin/bash
# 爆米花自动刮削（launchd 每2小时，2026-12-01 类目去重 + 延迟落盘 + NFO/字幕节流 + 失败告警版）：
# 1. 原子锁目录防并发重入（支持 stale PID 回收）
# 2. 夜间 01:30-06:30 静默休眠（与 NAS watchdog 同步，传 --force 可强制执行）
# 3. 增量结构门禁：复合签名 = 发布结构签名 + NFO 签名 + 字幕签名 + 真实到货签名；
#    同名占位转正片时发布结构/字节不变，仅“真实到货签名”变化也必须触发本轮同步；
#    纯 NFO/字幕变更节流至每 6h 最多触发一次全量扫描，无变更且距上次成功 <24h 直接跳过
# 4. 类目去重定向刮削：爆米花 --scope path 会扫描所属顶级类目，因此按顶级类目去重（到货目录同样计入）；
#    仅 1 个类目变更且距上次全量 <24h 时跑 1 次定向刮削；>=2 个类目直接走 1 次 --scope all，
#    彻底避免同类目多剧变更时重复扫描 N 次反而比全量更慢
# 5. 状态仅在全部扫描完成后统一落盘（到货签名随之 ACK）；扫描未接受/超时/失败一律不写签名，
#    下一轮仍会重试；连续失败 >=3 次或超 36h 未成功时经个人飞书告警（24h 防抖 + 夜间静默）
BMH="${FT_PLAYER_CLI:-/Applications/Filmly.app/Contents/MacOS/bmh}"
CLIENT_HOME="${FT_CLIENT_HOME:-$HOME/.cmcc-theater}"
CFG_FILE="${FT_CLIENT_CONFIG:-$CLIENT_HOME/config/client-ops.json}"
LOG="$CLIENT_HOME/logs/player-scrape.log"
STATE="$CLIENT_HOME/state/player-scrape.streak"
SIG_FILE="$CLIENT_HOME/state/player-scrape.manifest_sig"
LAST_OK_FILE="$CLIENT_HOME/state/player-scrape.last_ok_ts"
LAST_FULL_FILE="$CLIENT_HOME/state/player-scrape.last_full_ts"
LAST_ALERT_FILE="$CLIENT_HOME/state/player-scrape.last_alert_ts"
LOCK_DIR="$CLIENT_HOME/locks/player-scrape.lock.d"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

SSH_HOST="${FT_SSH_HOST:-theater-nas}"
CASX_DIR="${FT_BASE_DIR:-/opt/cmcc-theater}"
NOTIFY_TO="${FT_NOTIFY_TARGET:-}"
if [ -f "$CFG_FILE" ]; then
  eval "$(/usr/bin/python3 - "$CFG_FILE" <<'PY' 2>/dev/null || true
import json, shlex, sys
try:
    c = json.load(open(sys.argv[1], encoding="utf-8"))
    if c.get("ssh_host"): print("SSH_HOST=" + shlex.quote(str(c["ssh_host"])))
    if c.get("casx_dir"): print("CASX_DIR=" + shlex.quote(str(c["casx_dir"])))
    if c.get("notify_to"): print("NOTIFY_TO=" + shlex.quote(str(c["notify_to"])))
except Exception:
    pass
PY
)"
fi

PUBLISH_STATE_REMOTE="$CASX_DIR/_fill/strm_publish_state.json"
MANIFEST_REMOTE="$CASX_DIR/strm/.dl302_strm_manifest_auto.json"
NFO_STATE_REMOTE="$CASX_DIR/_fill/nfo_sidecar_state.json"
SUB_STATE_REMOTE="$CASX_DIR/_fill/sub_fetcher_state.json"
ARRACK_FILE="$CLIENT_HOME/state/player-scrape.arrival_ack.json"
MAX_SKIP_SEC=86400
NFO_SUB_MIN_INTERVAL=21600
ALERT_STALE_SEC=129600
ALERT_COOLDOWN_SEC=86400
FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

mkdir -p "$(dirname "$LOG")" "$(dirname "$STATE")"
ts() { date "+%F %T"; }

# Bound each external command and the whole run; reserve time to record/alert failures.
export FT_BMH_RUN_DEADLINE=$(( $(date +%s) + 2400 ))
run_bounded() {
  /usr/bin/python3 -c '
import os, signal, subprocess, sys, time
budget = min(float(sys.argv[1]), float(os.environ["FT_BMH_RUN_DEADLINE"]) - time.time())
if budget <= 0:
    sys.exit(124)
p = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    rc = p.wait(timeout=budget)
except BaseException:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    p.wait(timeout=2)
    sys.exit(124)
sys.exit(rc)
' "$@"
}

in_quiet_hours() {
  local hhmm=$((10#$(date +%H%M)))
  [ "$hhmm" -ge 0 ] && [ "$hhmm" -lt 730 ]
}

notify_failure() {
  local msg="$1"
  in_quiet_hours && return 0
  local now_s last_a=0
  now_s=$(date +%s)
  [ -f "$LAST_ALERT_FILE" ] && last_a=$(cat "$LAST_ALERT_FILE" 2>/dev/null | tr -dc '0-9')
  last_a=${last_a:-0}
  if [ $(( now_s - last_a )) -lt "$ALERT_COOLDOWN_SEC" ]; then
    return 0
  fi
  # Stable body/event across retries, including delivery outcomes that are unknown.
  local pending="$LAST_ALERT_FILE.pending.json"
  if run_bounded 45 /usr/bin/python3 - "$SCRIPT_DIR" "$NOTIFY_TO" "$msg" "$pending" <<'PYNOTIFY' >> "$LOG" 2>&1
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ft_webhook_notify
pending = Path(sys.argv[4])
try:
    event = json.loads(pending.read_text())
except FileNotFoundError:
    event = {'key': 'scraper:self:%d' % time.time_ns(), 'text': sys.argv[3]}
    temp = pending.with_suffix('.tmp')
    temp.write_text(json.dumps(event, ensure_ascii=False))
    temp.chmod(0o600)
    os.replace(temp, pending)
client_home = Path(os.environ.get('FT_CLIENT_HOME') or (Path.home() / '.cmcc-theater')).expanduser()
res = ft_webhook_notify.send_text(event['text'], event_key=event['key'], target=sys.argv[2],
    ledger_path=client_home / 'state/ft-feishu-delivery.json',
    deadline=time.monotonic()+35)
# Only structural state is logged; never print credentials/API bodies.
print('scraper notify state=%s confirmed=%s' % (res.get('state'), bool(res.get('ok'))))
if res.get('ok'):
    pending.unlink(missing_ok=True)
sys.exit(0 if res.get('ok') else 1)
PYNOTIFY
  then
    echo "$now_s" > "$LAST_ALERT_FILE"
    echo "[$(ts)] NOTIFY(personal-feishu): confirmed" >> "$LOG"
  fi
}

# 原子锁目录防重入（含 stale PID 回收）
acquire_lock() {
  # Directory creation is only preparation. noclobber makes PID-file ownership
  # exclusive, including recovery of a directory left before PID publication.
  mkdir -p "$LOCK_DIR" 2>/dev/null || true
  if ( set -C; printf '%s\n' "$$" > "$LOCK_DIR/pid" ) 2>/dev/null; then
    return 0
  fi
  local old_pid
  old_pid=$(cat "$LOCK_DIR/pid" 2>/dev/null | tr -dc '0-9')
  if [ -n "$old_pid" ] && ! kill -0 "$old_pid" 2>/dev/null; then
    # Only one contender may reclaim a dead owner; never unlink a live lock.
    if mkdir "$LOCK_DIR/reclaim" 2>/dev/null; then
      local current_pid
      current_pid=$(cat "$LOCK_DIR/pid" 2>/dev/null | tr -dc '0-9')
      if [ "$current_pid" != "$old_pid" ] || kill -0 "$current_pid" 2>/dev/null; then
        rmdir "$LOCK_DIR/reclaim" 2>/dev/null || true
        return 1
      fi
      rm -f "$LOCK_DIR/pid"
      if ( set -C; printf '%s\n' "$$" > "$LOCK_DIR/pid" ) 2>/dev/null; then
        rmdir "$LOCK_DIR/reclaim" 2>/dev/null || true
        return 0
      fi
      rmdir "$LOCK_DIR/reclaim" 2>/dev/null || true
    fi
  fi
  return 1
}

if ! acquire_lock; then
  echo "[$(ts)] skip: another player_auto_scrape instance is running" >> "$LOG"
  exit 0
fi
trap 'rm -rf "$LOCK_DIR"' EXIT

fetch_remote_meta() {
  local since_ts="${1:-0}"
  run_bounded 25 ssh -o ConnectTimeout=5 -o BatchMode=yes "$SSH_HOST" python3 - "$since_ts" <<PY 2>/dev/null || true
import json, os, sys
since_ts = int(sys.argv[1] or 0) if len(sys.argv) > 1 else 0
def jload(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}
pub = jload("$PUBLISH_STATE_REMOTE")
nfo = jload("$NFO_STATE_REMOTE")
sub = jload("$SUB_STATE_REMOTE")
strm_root = "$CASX_DIR/strm"
pub_sig = str(pub.get("struct_signature") or pub.get("signature") or pub.get("published_at") or "")
arr_sig = str(pub.get("raw_arrival_signature") or "")
if not pub_sig and os.path.exists("$MANIFEST_REMOTE"):
    st = os.stat("$MANIFEST_REMOTE")
    pub_sig = f"{int(st.st_mtime)}:{st.st_size}"
nfo_ts = str(nfo.get("content_changed_at") or (nfo.get("stats") or {}).get("dirs_with_nfo") or "0")
sub_ts = str(sub.get("content_changed_at") or (sub.get("stats") or {}).get("total_local_subs") or "0")
cat_rep = {}
arr_rep = {}
arr_rows = []
for d, ev in sorted((pub.get("raw_arrival_revisions") or {}).items()):
    rel = str(d).strip("/")
    if not rel:
        continue
    try:
        rev = int((ev or {}).get("rev") or 0)
    except Exception:
        rev = 0
    exists = os.path.isdir(os.path.join(strm_root, rel))
    arr_rows.append((rel, rev, exists))
if not arr_rows:
    # 旧版发布器只有 raw_arrival_dirs、无 revision：rev=0 表示“无法确认”，本机按未确认处理
    for d in sorted(pub.get("raw_arrival_dirs") or {}):
        rel = str(d).strip("/")
        if not rel:
            continue
        arr_rows.append((rel, 0, os.path.isdir(os.path.join(strm_root, rel))))
for rel, rev, exists in arr_rows:
    arr_rep.setdefault(rel.split("/", 1)[0], rel)
for src_map in (pub.get("recent_changed_dirs") or {}, nfo.get("recent_changed_dirs") or {}):
    for d, dts in sorted(src_map.items()):
        try:
            if int(dts) > since_ts:
                rel = str(d).strip("/")
                if not rel:
                    continue
                top = rel.split("/", 1)[0]
                # 若刚删片导致原目录已不存在，退回现存顶级类目路径避免 --scope path 命中空路径
                if os.path.isdir(os.path.join(strm_root, rel)):
                    cat_rep.setdefault(top, rel)
                elif os.path.isdir(os.path.join(strm_root, top)):
                    cat_rep.setdefault(top, top)
        except Exception:
            pass
print(f"PUBSIG={pub_sig}")
print(f"NFOTS={nfo_ts}")
print(f"SUBTS={sub_ts}")
print(f"ARRSIG={arr_sig}")
print(f"SIG={pub_sig}|{nfo_ts}|{sub_ts}|{arr_sig}")
for rel, rev, exists in arr_rows:
    print("ARRREV=%s\t%d\t%d" % (rel, rev, 1 if exists else 0))
for top in sorted(arr_rep):
    print(f"ARRDIR={arr_rep[top]}")
for top in sorted(cat_rep):
    print(f"CATDIR={cat_rep[top]}")
PY
}

# 夜间休眠窗 01:30 - 06:30
if [ "$FORCE" -eq 0 ]; then
  hhmm=$((10#$(date +%H%M)))
  if [ "$hhmm" -ge 130 ] && [ "$hhmm" -lt 630 ]; then
    exit 0
  fi
fi

LAST_OK=0
[ -f "$LAST_OK_FILE" ] && LAST_OK=$(cat "$LAST_OK_FILE" 2>/dev/null | tr -dc '0-9')
LAST_OK=${LAST_OK:-0}
LAST_FULL=0
[ -f "$LAST_FULL_FILE" ] && LAST_FULL=$(cat "$LAST_FULL_FILE" 2>/dev/null | tr -dc '0-9')
LAST_FULL=${LAST_FULL:-0}
NOW_TS=$(date +%s)

# 超过 36h 未成功刮削则告警提醒
if [ "$LAST_OK" -gt 0 ] && [ $(( NOW_TS - LAST_OK )) -ge "$ALERT_STALE_SEC" ]; then
  stale_h=$(( (NOW_TS - LAST_OK) / 3600 ))
  notify_failure "⚠️ 网易爆米花自动刮削已超过 ${stale_h} 小时未完成成功同步，请检查 Mac 爆米花客户端与 WebDAV 连接。"
fi

# sig_split <sig> <index>：读取复合签名第 index 段（0=发布结构 1=NFO 2=字幕 3=真实到货）。
# 兼容旧 3 段签名：缺省段返回空串，不会把“无到货字段”误判成“到货变化”。
sig_split() {
  local sig="$1" idx="$2" i=0 seg=""
  local IFS='|'
  for seg in $sig; do
    if [ "$i" -eq "$idx" ]; then
      printf '%s' "$seg"
      return 0
    fi
    i=$((i + 1))
  done
  printf ''
}

# dedupe_cat_dirs <rel_dir...>：按顶级类目去重，每个类目只保留一个代表路径（先到先得）。
# 爆米花 --scope path 会扫描所属顶级类目，同类目多个剧变更重复扫描只会更慢。
dedupe_cat_dirs() {
  local seen=" " out=() d top
  for d in "$@"; do
    [ -n "$d" ] || continue
    top="${d%%/*}"
    case "$seen" in
      *" $top "*) continue ;;
    esac
    seen="$seen$top "
    out+=("$d")
  done
  printf '%s\n' "${out[@]+"${out[@]}"}"
}

# choose_scope <rel_dir...>：0 个目录 → none；1 个类目 → path:<rel>；>=2 个类目 → all
choose_scope() {
  local uniq=() line
  while IFS= read -r line; do
    [ -n "$line" ] && uniq+=("$line")
  done < <(dedupe_cat_dirs "$@")
  case "${#uniq[@]}" in
    0) printf 'none\n' ;;
    1) printf 'path:%s\n' "${uniq[0]}" ;;
    *) printf 'all\n' ;;
  esac
}

REMOTE_SIG=""
REMOTE_PUBSIG=""
REMOTE_NFOTS=""
REMOTE_SUBTS=""
REMOTE_ARRSIG=""
PREV_SIG=""
[ -f "$SIG_FILE" ] && PREV_SIG=$(cat "$SIG_FILE" 2>/dev/null || true)
CAT_DIRS=()
ARR_DIRS=()
ARR_PENDING=()
ARR_UNRESOLVED=()
SNAP_FILE="$CLIENT_HOME/state/player-scrape.arr_snapshot.tsv"

# collect_arrival_snapshot：扫描前快照 + 未确认到货计算。
# 无论是否 --force 都必须调用（force 只绕节流，不绕快照）；取不到快照时仍可继续扫描，
# 但收尾不得按“最新远端状态”认领任何到货 revision。
collect_arrival_snapshot() {
mkdir -p "$(dirname "$SNAP_FILE")" 2>/dev/null || true
: > "$SNAP_FILE" 2>/dev/null || true
while IFS= read -r line; do
  case "$line" in
    PUBSIG=*) REMOTE_PUBSIG="${line#PUBSIG=}" ;;
    NFOTS=*) REMOTE_NFOTS="${line#NFOTS=}" ;;
    SUBTS=*) REMOTE_SUBTS="${line#SUBTS=}" ;;
    ARRSIG=*) REMOTE_ARRSIG="${line#ARRSIG=}" ;;
    SIG=*) REMOTE_SIG="${line#SIG=}" ;;
    CATDIR=*) CAT_DIRS+=("${line#CATDIR=}") ;;
    ARRDIR=*) ARR_DIRS+=("${line#ARRDIR=}") ;;
    ARRREV=*) printf '%s\n' "${line#ARRREV=}" >> "$SNAP_FILE" ;;
  esac
done < <(fetch_remote_meta "$LAST_OK")

while IFS=$'\t' read -r _rel _rev _exists _pending; do
  [ -n "$_rel" ] || continue
  if [ "$_exists" != "1" ]; then
    # 目录当前不可定位：禁止静默丢弃；记录为 unresolved，不得被 path 扫描 ACK
    [ "$_pending" = "1" ] && ARR_UNRESOLVED+=("$_rel")
    continue
  fi
  [ "$_pending" = "1" ] && ARR_PENDING+=("$_rel")
done < <(arrival_pending_rows)
}

# 计算“尚未被 ACK 的到货 revision”（相对本地 ack 账本），输出 rel<TAB>rev<TAB>exists<TAB>pending。
# 只有 pending 的目录才允许参与选路与绕节流；已 ACK 目录不得再触发扫描。
arrival_pending_rows() {
  /usr/bin/python3 - "$ARRACK_FILE" "$SNAP_FILE" <<'PYACK' 2>/dev/null || true
import json, sys
ack_path, snap_path = sys.argv[1], sys.argv[2]
try:
    ack = json.load(open(ack_path, encoding="utf-8"))
except Exception:
    ack = {}
dirs_ack = ack.get("dirs") if isinstance(ack, dict) else {}
if not isinstance(dirs_ack, dict):
    dirs_ack = {}
rows = []
for raw in open(snap_path, encoding="utf-8"):
    parts = raw.rstrip("\n").split("\t")
    if not parts or not parts[0].strip("/"):
        continue
    rel = parts[0].strip("/")
    try:
        rev = int(parts[1]) if len(parts) > 1 and parts[1] != "" else 0
    except ValueError:
        rev = 0
    exists = (len(parts) > 2 and parts[2] == "1")
    ent = dirs_ack.get(rel) or {}
    if not isinstance(ent, dict):
        ent = {}
    try:
        acked = int(ent.get("rev") or 0)
    except (TypeError, ValueError):
        acked = 0
    try:
        defer_until = int(ent.get("defer_until") or 0)
    except (TypeError, ValueError):
        defer_until = 0
    import time
    if defer_until and time.time() < defer_until and rev <= int(ent.get("defer_rev") or 0):
        pending = 0
    else:
        pending = 1 if rev > acked else 0
    rows.append("\t".join([rel, str(rev), "1" if exists else "0", str(pending)]))
print("\n".join(rows))
PYACK
}

# defer_unresolved_arrivals：目录当前不可定位，保持 pending 但延后重试，避免每轮空转触发扫描。
defer_unresolved_arrivals() {
  [ "${#ARR_UNRESOLVED[@]}" -eq 0 ] && return 0
  run_bounded 20 /usr/bin/python3 - "$ARRACK_FILE" "$SNAP_FILE" "${ARR_UNRESOLVED[@]}" <<'PYDEF' >/dev/null 2>&1 || true
import json, os, sys, time
ack_path, snap_path = sys.argv[1], sys.argv[2]
targets = [d.strip("/") for d in sys.argv[3:] if d.strip("/")]
if not targets:
    sys.exit(0)
try:
    ack = json.load(open(ack_path, encoding="utf-8"))
except Exception:
    ack = {}
if not isinstance(ack, dict):
    ack = {}
dirs = ack.get("dirs")
if not isinstance(dirs, dict):
    dirs = {}
snap = {}
for raw in open(snap_path, encoding="utf-8"):
    parts = raw.rstrip("\n").split("\t")
    if not parts or not parts[0].strip("/"):
        continue
    rel = parts[0].strip("/")
    try:
        rev = int(parts[1]) if len(parts) > 1 and parts[1] != "" else 0
    except ValueError:
        rev = 0
    snap[rel] = rev
now = int(time.time())
for rel in targets:
    ent = dirs.get(rel) if isinstance(dirs.get(rel), dict) else {}
    dirs[rel] = dict(ent, defer_rev=int(snap.get(rel) or 0), defer_until=now + 21600, deferred_at=now)
ack["dirs"] = dirs
ack["updated_at"] = now
tmp = ack_path + ".tmp.%d" % os.getpid()
os.makedirs(os.path.dirname(ack_path), exist_ok=True)
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(ack, f, ensure_ascii=False, sort_keys=True)
os.chmod(tmp, 0o600)
os.replace(tmp, ack_path)
PYDEF
}

collect_arrival_snapshot
# Unresolved retries are independent of scanning: defer only due snapshot rows before any exit.
defer_unresolved_arrivals

if [ "$FORCE" -eq 0 ]; then
  AGE=$(( NOW_TS - LAST_OK ))
  # SSH 瞬断导致拉取不到远端签名时，若距上次成功未满 24h 则跳过本轮，避免误触发全量重扫。
  # 注意：远端不可用不等于“无到货”，因此不写签名/不 ACK，下一轮仍会重试。
  if [ -z "$REMOTE_SIG" ] && [ "$LAST_OK" -gt 0 ] && [ "$AGE" -lt "$MAX_SKIP_SEC" ]; then
    echo "[$(ts)] skip: remote meta unavailable (SSH transient), age=${AGE}s" >> "$LOG"
    exit 0
  fi

  if [ -n "$REMOTE_SIG" ] && [ -n "$PREV_SIG" ] && [ "$LAST_OK" -gt 0 ]; then
    PREV_PUBSIG=$(sig_split "$PREV_SIG" 0)
    PREV_NFOTS=$(sig_split "$PREV_SIG" 1)
    PREV_SUBTS=$(sig_split "$PREV_SIG" 2)
    # 完全无变化且无未确认到货：低成本短路，不重扫
    if [ "$REMOTE_SIG" = "$PREV_SIG" ] && [ "$AGE" -lt "$MAX_SKIP_SEC" ] \
       && [ "${#ARR_PENDING[@]}" -eq 0 ]; then
      exit 0
    fi
    if [ "${#ARR_PENDING[@]}" -gt 0 ]; then
      # 未 ACK 的到货（per-dir revision 未被本地账本确认）→ 立即同步，不受 6h 节流限制。
      echo "[$(ts)] gate: unacked raw arrival revs=${#ARR_PENDING[@]} dirs=$(IFS=,; echo "${ARR_PENDING[*]:0:5}")" >> "$LOG"
    elif [ -n "$REMOTE_PUBSIG" ] && [ "$REMOTE_PUBSIG" = "$PREV_PUBSIG" ] \
         && [ "${#CAT_DIRS[@]}" -eq 0 ] && [ "$AGE" -lt "$NFO_SUB_MIN_INTERVAL" ]; then
      # 仅 NFO/字幕变化（或已全部 ACK 的到货残差）→ 节流至 6h 最多一次全量扫描。
      # 已 ACK 目录绝不参与选路、绝不绕过节流。
      exit 0
    fi
  fi
fi

# ack_arrival_dirs <rel...>：按**扫描前快照** revision 确认到货，其他目录状态原样保留。
ack_arrival_dirs() {
  [ "${1:-}" = "" ] && return 0
  run_bounded 20 /usr/bin/python3 - "$ARRACK_FILE" "$SNAP_FILE" "$@" <<'PYACK' >/dev/null 2>&1 || true
import json, os, sys, time
ack_path, snap_path = sys.argv[1], sys.argv[2]
targets = [d.strip("/") for d in sys.argv[3:] if d.strip("/")]
if not targets:
    sys.exit(0)
try:
    ack = json.load(open(ack_path, encoding="utf-8"))
except Exception:
    ack = {}
if not isinstance(ack, dict):
    ack = {}
dirs = ack.get("dirs")
if not isinstance(dirs, dict):
    dirs = {}
snap = {}
for raw in open(snap_path, encoding="utf-8"):
    parts = raw.rstrip("\n").split("\t")
    if not parts or not parts[0].strip("/"):
        continue
    rel = parts[0].strip("/")
    try:
        rev = int(parts[1]) if len(parts) > 1 and parts[1] != "" else 0
    except ValueError:
        rev = 0
    exists = (len(parts) > 2 and parts[2] == "1")
    snap[rel] = (rev, exists)
changed = False
for rel in targets:
    if rel not in snap:
        continue
    rev, exists = snap[rel]
    if not exists:
        continue  # 不可定位目录不得被 ACK
    ent = dirs.get(rel) if isinstance(dirs.get(rel), dict) else {}
    if int(ent.get("rev") or 0) >= rev and not ent.get("defer_until"):
        continue
    dirs[rel] = {"rev": rev, "acked_at": int(time.time())}
    changed = True
if not changed:
    sys.exit(0)
ack["dirs"] = dirs
ack["updated_at"] = int(time.time())
tmp = ack_path + ".tmp.%d" % os.getpid()
os.makedirs(os.path.dirname(ack_path), exist_ok=True)
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(ack, f, ensure_ascii=False, sort_keys=True)
os.chmod(tmp, 0o600)
os.replace(tmp, ack_path)
PYACK
}


record_success() {
  local is_full="${1:-0}"
  shift || true
  local covered=("$@")
  local now_s
  now_s=$(date +%s)
  echo "0" > "$STATE"
  rm -f "$LAST_ALERT_FILE.pending.json"
  echo "$now_s" > "$LAST_OK_FILE"
  [ "$is_full" -eq 1 ] && echo "$now_s" > "$LAST_FULL_FILE"
  # 只有扫描被采纳并完成后才走到这里 → 只有在成功路径才 ACK/写签名。
  # 失败、未接受、超时、自愈未成功都直接退出，签名与 ack 账本原样保留，下一轮仍会重试。
  # 禁止在此处再 fetch 最新远端状态：ACK 必须绑定扫描启动前的快照 revision，
  # 否则会把“扫描期间才出现”的到货一起认领。
  if [ -n "$REMOTE_SIG" ]; then
    if [ "$is_full" -eq 0 ] && [[ "$REMOTE_SIG" == *"|"* ]]; then
      # 定向 path 扫描只覆盖单个顶级类目：发布结构与本次到货已被覆盖，但其他类目的字幕段
      # 尚未扫描，沿用旧字幕段避免吞掉它们的变更信号。
      local prev_sub
      prev_sub=$(sig_split "$PREV_SIG" 2)
      [ -n "$prev_sub" ] || prev_sub=$(sig_split "$REMOTE_SIG" 2)
      printf '%s|%s|%s|%s\n' "$REMOTE_PUBSIG" "$REMOTE_NFOTS" "$prev_sub" "$REMOTE_ARRSIG" > "$SIG_FILE"
    else
      printf '%s\n' "$REMOTE_SIG" > "$SIG_FILE"
    fi
  fi
  ack_arrival_dirs "${covered[@]+"${covered[@]}"}"
}

json_is_true() {
  local payload="$1"
  local expr="$2"
  printf '%s' "$payload" | /usr/bin/python3 -c "import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    sys.exit(1)
sys.exit(0 if ($expr) else 1)" 2>/dev/null
}

bump_streak_and_alert() {
  local reason="$1"
  local streak=0
  [ -f "$STATE" ] && streak=$(cat "$STATE" 2>/dev/null | tr -dc '0-9')
  streak=$(( ${streak:-0} + 1 ))
  echo "$streak" > "$STATE"
  echo "[$(ts)] fail-streak=$streak reason=$reason" >> "$LOG"
  if [ "$streak" -ge 3 ]; then
    notify_failure "⚠️ 网易爆米花自动刮削连续失败 ${streak} 次（${reason}），请检查 Mac 爆米花客户端与 WebDAV。"
  fi
}

ensure_running() {
  local st
  st=$(run_bounded 20 "$BMH" check-install 2>/dev/null)
  if ! json_is_true "$st" 'd.get("is_running") is True'; then
    run_bounded 10 open -a "网易爆米花" -g 2>/dev/null
    sleep 25
    st=$(run_bounded 20 "$BMH" check-install 2>/dev/null)
    if ! json_is_true "$st" 'd.get("is_running") is True'; then
      echo "[$(ts)] client not running after launch attempt; skip" >> "$LOG"
      return 1
    fi
  fi
  return 0
}

get_webdav_pid() {
  run_bounded 20 "$BMH" list-providers 2>/dev/null | /usr/bin/python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    provs = d.get("providers") or []
    dav = next((p.get("provider_id", "") for p in provs
                if p.get("provider_id") and ("dav" in str(p.get("provider_type", "")).lower()
                                             or "dav" in str(p.get("name", "")).lower())), "")
    fallback = next((p.get("provider_id", "") for p in provs if p.get("provider_id")), "")
    print(dav or fallback)
except Exception:
    pass
' 2>/dev/null
}

is_healthy_done() {
  local s="$1"
  json_is_true "$s" 'd.get("is_active") is False and (d.get("match_progress") or {}).get("server_status") == "finished" and int((d.get("match_progress") or {}).get("total_file_count") or 0) > 0'
}

# scan_started_ts <scrape-status json>：尽力提取本次扫描的启动时间戳（无此字段返回 -1），
# 用于避免把“上一轮遗留的 finished 状态”当成本次扫描完成。
scan_started_ts() {
  printf '%s' "${1:-}" | /usr/bin/python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print(-1); sys.exit(0)
if not isinstance(d, dict):
    print(-1); sys.exit(0)
for k in ("started_at", "start_ts", "scan_started_at", "startedAt", "run_started_at"):
    v = d.get(k)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        print(int(v)); sys.exit(0)
mp = d.get("match_progress") or {}
if isinstance(mp, dict):
    for k in ("started_at", "start_ts", "startedAt"):
        v = mp.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            print(int(v)); sys.exit(0)
print(-1)
' 2>/dev/null
}

wait_scrape() {
  local max_iter="${1:-40}"
  local is_full="${2:-1}"
  local min_started="${3:-0}"
  local s=""
  local zero_idle=0
  local seen_active=0
  for i in $(seq 1 "$max_iter"); do
    if [ "$(date +%s)" -ge "$(( FT_BMH_RUN_DEADLINE - 60 ))" ]; then
      echo "[$(ts)] scrape run budget exhausted; preserve failure accounting" >> "$LOG"
      return 1
    fi
    # Poll immediately after accepted=true: small scans can finish before 20s.
    # Current bmh has no started_at, so observe this run's active -> finished edge.
    [ "$i" -eq 1 ] || sleep 20
    if ! s=$(run_bounded 20 "$BMH" scrape-status 2>/dev/null); then
      echo "[$(ts)] scrape-status command failed; no completion evidence" >> "$LOG"
      return 1
    fi
    if json_is_true "$s" 'd.get("is_active") is True'; then
      if [ "$seen_active" -eq 0 ]; then
        echo "[$(ts)] scrape-generation observed active after accepted start=$min_started" >> "$LOG"
      fi
      seen_active=1
      zero_idle=0
    fi
    if is_healthy_done "$s"; then
      local st_ts
      st_ts=$(scan_started_ts "$s")
      # Prefer explicit generation when supplied. Missing timestamp is compatible
      # only after an active observation following an accepted, idle-baseline start.
      if [ "$min_started" -le 0 ] || { [ "$st_ts" -ge 0 ] && { [ "$st_ts" -lt "$min_started" ] || [ "$st_ts" -gt "$(date +%s)" ]; }; } \
         || { [ "$st_ts" -lt 0 ] && [ "$seen_active" -ne 1 ]; }; then
        echo "[$(ts)] scrape-status unverified (started_at=$st_ts min=$min_started observed_active=$seen_active); keep waiting" >> "$LOG"
        continue
      fi
      echo "[$(ts)] scrape-done(full=$is_full observed_active=$seen_active): $s" >> "$LOG"
      return 0
    fi
    if json_is_true "$s" 'd.get("is_active") is False'; then
      zero_idle=$((zero_idle + 1))
      if [ "$zero_idle" -ge 2 ]; then
        echo "[$(ts)] scrape-stuck-idle (scanning/0-count): $s" >> "$LOG"
        return 2
      fi
    fi
  done
  if is_healthy_done "$s"; then
    # A healthy but uncorrelated snapshot is UNKNOWN, not a broken client.
    # Do not restart a working player merely because this CLI lacks a run ID.
    echo "[$(ts)] scrape-completion-unverified: no generation evidence; no ACK/no restart" >> "$LOG"
    return 3
  fi
  echo "[$(ts)] scrape-still-active-after-timeout: $s" >> "$LOG"
  return 1
}

if ! ensure_running; then
  bump_streak_and_alert "client_not_running"
  exit 0
fi

# Never adopt another running scan as this invocation's completion evidence.
pre_scan_status=$(run_bounded 20 "$BMH" scrape-status 2>/dev/null)
pre_scan_rc=$?
if [ "$pre_scan_rc" -ne 0 ] || ! json_is_true "$pre_scan_status" 'd.get("is_active") is False'; then
  echo "[$(ts)] skip: scan already active or baseline unknown; no ACK" >> "$LOG"
  exit 0
fi

# 类目去重定向刮削：仅当 1 个顶级类目有结构变更且距上次全量 <24h 时跑 1 次 --scope path；
# 跨类目变更直接走 1 次 --scope all，避免多类目重复扫描总耗时反超全量。
# 选路只使用**未 ACK** 的到货目录：已确认的 arrival revision 不再触发扫描、不绕节流。
FULL_AGE=$(( NOW_TS - LAST_FULL ))
SCOPE=$(choose_scope "${CAT_DIRS[@]+"${CAT_DIRS[@]}"}" "${ARR_PENDING[@]+"${ARR_PENDING[@]}"}")
COVERED=()
case "$SCOPE" in
  path:*)
    if [ "$FORCE" -eq 0 ] && [ "$FULL_AGE" -lt "$MAX_SKIP_SEC" ]; then
      rel_dir="${SCOPE#path:}"
      top="${rel_dir%%/*}"
      # 一次 path 扫描会覆盖该顶级类目下全部未确认到货目录，ACK 只认领这些。
      for d in "${ARR_PENDING[@]+"${ARR_PENDING[@]}"}"; do
        [ "${d%%/*}" = "$top" ] && COVERED+=("$d")
      done
      pid=$(get_webdav_pid)
      if [ -n "$pid" ]; then
        scan_start=$(date +%s)
        r_p=$(run_bounded 20 "$BMH" scrape-start --scope path --provider-id "$pid" --path "/$rel_dir" 2>/dev/null)
        r_p_rc=$?
        echo "[$(ts)] scrape-start(cat-dedup path=/$rel_dir): $r_p" >> "$LOG"
        if [ "${r_p_rc}" -eq 0 ] && json_is_true "$r_p" 'd.get("accepted") is True' && wait_scrape 15 0 "$scan_start"; then
          record_success 0 "${COVERED[@]+"${COVERED[@]}"}"
          exit 0
        fi
        echo "[$(ts)] targeted path scrape fallback to --scope all" >> "$LOG"
        COVERED=()
      fi
    fi
    ;;
  all)
    # 跨类目（含到货跨类目）一次全扫，不按类目重复扫描
    echo "[$(ts)] gate: multi-category change -> single --scope all" >> "$LOG"
    ;;
esac

# 全扫覆盖所有可定位的未确认到货目录；不可定位目录保持 pending（延后重试），不得被 ACK。
FULL_COVERED=()
for d in "${ARR_PENDING[@]+"${ARR_PENDING[@]}"}"; do
  unresolved=0
  for u in "${ARR_UNRESOLVED[@]+"${ARR_UNRESOLVED[@]}"}"; do
    if [ "$u" = "$d" ]; then unresolved=1; break; fi
  done
  [ "$unresolved" -eq 1 ] && continue
  FULL_COVERED+=("$d")
done

scan_start=$(date +%s)
r=$(run_bounded 20 "$BMH" scrape-start --scope all 2>/dev/null)
r_rc=$?
echo "[$(ts)] scrape-start(all): $r" >> "$LOG"

if [ "$r_rc" -ne 0 ] || ! json_is_true "$r" 'd.get("accepted") is True'; then
  echo "[$(ts)] scrape-NOT-accepted: $r" >> "$LOG"
  bump_streak_and_alert "scrape_not_accepted"
  exit 0
fi

rc=0
wait_scrape 40 1 "$scan_start" || rc=$?
if [ "$rc" -eq 0 ]; then
  record_success 1 "${FULL_COVERED[@]+"${FULL_COVERED[@]}"}"
  exit 0
fi

# 自愈分支：当检出 scanning/total_file_count=0 卡死或超时时，累加失败计数并触发定向重扫/静默重启/告警
streak=0
[ -f "$STATE" ] && streak=$(cat "$STATE" 2>/dev/null | tr -dc '0-9')
streak=$(( ${streak:-0} + 1 ))
echo "$streak" > "$STATE"

if [ "$rc" -eq 2 ] || { [ "$rc" -eq 1 ] && [ "$streak" -ge 2 ]; }; then
  pid=$(get_webdav_pid)
  if [ "$rc" -eq 2 ] && [ -n "$pid" ] && [ "$streak" -lt 2 ]; then
    heal_start=$(date +%s)
    r2=$(run_bounded 20 "$BMH" scrape-start --scope provider --provider-id "$pid" 2>/dev/null)
    r2_rc=$?
    echo "[$(ts)] self-heal provider-rescan ($pid): $r2" >> "$LOG"
    # 自愈重扫同样必须被接受（accepted is True）且本次扫描真正完成，否则不得 ACK
    if [ "${r2_rc}" -eq 0 ] && json_is_true "$r2" 'd.get("accepted") is True' && wait_scrape 20 1 "$heal_start"; then
          record_success 1 "${FULL_COVERED[@]+"${FULL_COVERED[@]}"}"
      exit 0
    fi
    echo "[$(ts)] self-heal provider-rescan not accepted/finished; no ACK" >> "$LOG"
  elif [ "$streak" -ge 2 ]; then
    front_app=$(run_bounded 5 lsappinfo info -only name "$(run_bounded 5 lsappinfo front 2>/dev/null)" 2>/dev/null || true)
    if echo "$front_app" | grep -q "网易爆米花"; then
      echo "[$(ts)] self-heal skip-restart: client is frontmost (user actively watching, rc=$rc streak=$streak)" >> "$LOG"
    elif [ "$(date +%s)" -ge "$(( FT_BMH_RUN_DEADLINE - 100 ))" ]; then
      echo "[$(ts)] self-heal skip-restart: run budget exhausted" >> "$LOG"
    else
      echo "[$(ts)] self-heal silent-restart (rc=$rc streak=$streak)" >> "$LOG"
      run_bounded 5 pkill -x "网易爆米花" 2>/dev/null
      sleep 4
      run_bounded 10 open -a "网易爆米花" -g 2>/dev/null
      sleep 25
      heal_start=$(date +%s)
      r3=$(run_bounded 20 "$BMH" scrape-start --scope all 2>/dev/null)
      r3_rc=$?
      echo "[$(ts)] self-heal post-restart scrape-start: $r3" >> "$LOG"
      if [ "${r3_rc}" -eq 0 ] && json_is_true "$r3" 'd.get("accepted") is True' && wait_scrape 25 1 "$heal_start"; then
              record_success 1 "${FULL_COVERED[@]+"${FULL_COVERED[@]}"}"
        exit 0
      fi
      echo "[$(ts)] self-heal post-restart not accepted/finished; no ACK" >> "$LOG"
    fi
  fi
fi

if [ "$streak" -ge 3 ]; then
  notify_failure "⚠️ 网易爆米花自动刮削连续失败 ${streak} 次（最近 rc=${rc}），自愈未恢复，请检查 Mac 爆米花客户端与 WebDAV。"
fi