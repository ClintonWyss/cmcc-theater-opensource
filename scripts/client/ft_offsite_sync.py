#!/usr/bin/env python3
"""ft_offsite_sync — CMCC Cloud Theater 不可再生资产异机加密同步与端到端恢复演练（age 公钥加密版）

服务端（NAS）零外部凭据与零解密私钥，解密私钥仅存于控制端环境变量或私钥文件（FT_AGE_KEY_FILE / FT_AGE_KEY_CMD）：
  1. 代码：git fetch 服务端仓库 → 推送至配置的私有 Git 仓库（FT_GITHUB_OWNER / FT_GITHUB_CODE_REPO）
  2. 备份：scp 服务端 `_backup/export/ft-backup-*.{age,enc}` → 校验 sha256 →
     本地保留 14 个日期及 8 个周恢复点；已验证密文与校验器快进追加到远端加密备份仓
  3. 端到端恢复演练：每 7 天（或 `--verify-restore`）在控制端解密最新备份到临时目录，
     验证 `casx/data/app.db`、`openlist/data/data.db`、`ft-webdav/data/data.db` 的 SQLite `integrity_check` 与核心表行数
  4. 回写服务端 `_fill/backup_offsite_ack.json`（经 stdin JSON 传输），服务端巡检据此判新鲜度
"""
from __future__ import annotations

import fcntl
import datetime
import types
import ast
import hashlib
import json
import os
import re
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
HD = Path(os.environ.get("FT_CLIENT_HOME") or (HOME / ".cmcc-theater")).expanduser()
CFG_FILE = Path(os.environ.get("FT_CLIENT_CONFIG") or (HD / "config" / "client-ops.json")).expanduser()


def _load_mac_cfg() -> dict:
    try:
        return json.loads(CFG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_CFG = _load_mac_cfg()
MIR = HD / "mirrors"
GH_OWNER = os.environ.get("FT_GITHUB_OWNER", "").strip()
CODE_REPO = os.environ.get("FT_GITHUB_CODE_REPO", "cmcc-theater-code").strip()
BK_REPO = os.environ.get("FT_GITHUB_BACKUP_REPO", "cmcc-theater-backup").strip()
CODE = MIR / CODE_REPO
BK = MIR / BK_REPO
LOCAL_DAILY = BK / "daily"
STATE = HD / "state" / "ft-offsite-sync.json"
LOG = HD / "logs" / "ft-offsite-sync.log"
LOCK_FILE = HD / "locks" / "ft-offsite-sync.lock"
KEY = str(Path(os.environ.get("FT_NAS_SSH_KEY") or _CFG.get("nas_ssh_key") or (HOME / ".ssh" / "id_ed25519")).expanduser())
NAS = str(os.environ.get("FT_NAS_SSH_TARGET") or _CFG.get("nas_user_host") or "")
PORT = str(os.environ.get("FT_NAS_SSH_PORT") or _CFG.get("nas_ssh_port") or "22")
CASX = str(os.environ.get("FT_BASE_DIR") or _CFG.get("casx_dir") or "/opt/cmcc-theater")
KEEP_LOCAL_DAYS = 14
KEEP_LOCAL_WEEKS = 8
# Optional historical validator bindings (empty by default in clean deployments).
HISTORICAL_VALIDATORS: dict[str, tuple[str, str]] = {}
REQUIRED_HISTORICAL_VALIDATORS = frozenset()
_LAST_PUBLICATION = {}
RESTORE_DRILL_INTERVAL = 7 * 86400
EXPECTED_RESTORE_VALIDATOR_VERSION = '2026-12-06-assets-v8'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import ft_restore  # noqa: E402
if ft_restore.VALIDATOR_VERSION != EXPECTED_RESTORE_VALIDATOR_VERSION:
    raise RuntimeError('restore validator installation mismatch: expected '
                       + EXPECTED_RESTORE_VALIDATOR_VERSION)
RESTORE_VALIDATOR_VERSION = ft_restore.VALIDATOR_VERSION
RESTORE_DB_CHECKS = ft_restore.DB_CHECKS
RESTORE_EXTRA_FILES = ft_restore.EXTRA_FILES
NOTIFY_TO = str(os.environ.get("FT_NOTIFY_TARGET") or _CFG.get("notify_to") or "")
NOTIFY_LEDGER = HD / "state" / "ft-feishu-delivery.json"
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import ft_webhook_notify as ft_notify  # noqa: E402
except Exception as _notify_import_err:
    ft_notify = None
    _NOTIFY_IMPORT_ERR = "%s: %s" % (type(_notify_import_err).__name__, _notify_import_err)
else:
    _NOTIFY_IMPORT_ERR = ""
SSH_OPTS = ["-i", KEY, "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes"]
ENV_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:%s" % (HOME / ".local/bin")


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    try:
        print(line, flush=True)
    except OSError:
        pass
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        # Do not print exception contents (which may contain sensitive paths).
        try:
            import sys
            print("ft sync: log unavailable", file=sys.stderr)
        except OSError:
            pass


def run(cmd, cwd=None, env=None, timeout=600, check=True, stdin_devnull=False):
    kw = {"stdin": subprocess.DEVNULL} if stdin_devnull else {}
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True, **kw)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate(timeout=5)
        raise
    p = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if check and p.returncode != 0:
        # Commands and remote diagnostics can contain secrets; report only type/rc.
        raise RuntimeError("command failed rc=%s" % p.returncode)
    return p


def _op_env() -> dict:
    """Build non-interactive subprocess environment with PATH and optional .env keys."""
    env = dict(os.environ, PATH=ENV_PATH)
    env_file = Path(os.environ.get("FT_ENV_FILE") or (HD / ".env")).expanduser()
    if env_file.is_file():
        try:
            for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = raw.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in ("GITHUB_TOKEN", "GH_TOKEN", "FT_AGE_KEY_FILE", "FT_AGE_KEY_CMD", "FT_ENC_PASSPHRASE_FILE") and v and not env.get(k):
                    env[k] = v
        except OSError:
            pass
    return env


def gh_token() -> str:
    env = _op_env()
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        if env.get(k):
            return env[k].strip()
    try:
        p = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=30, env=env, stdin=subprocess.DEVNULL)
        tok = (p.stdout or "").strip()
        if p.returncode == 0 and tok:
            return tok
    except Exception:
        pass
    raise RuntimeError("无法获取 GitHub 令牌（请配置 GITHUB_TOKEN 或登录 gh CLI）")


def git_env(token: str) -> dict:
    askpass = HD / "state" / "ft-github-askpass.sh"
    askpass.parent.mkdir(parents=True, exist_ok=True)
    if not askpass.exists():
        askpass.write_text('#!/bin/sh\ncase "$1" in *Username*) echo x-access-token;; *) echo "$FT_GH_TOKEN";; esac\n')
        askpass.chmod(0o700)
    return dict(os.environ, PATH=ENV_PATH, GIT_ASKPASS=str(askpass), GIT_TERMINAL_PROMPT="0", FT_GH_TOKEN=token,
                GIT_SSH_COMMAND="ssh " + " ".join(SSH_OPTS),
                GIT_AUTHOR_NAME="cmcc-theater-sync", GIT_AUTHOR_EMAIL="noreply@example.com",
                GIT_COMMITTER_NAME="cmcc-theater-sync", GIT_COMMITTER_EMAIL="noreply@example.com")


def gh_url(repo: str) -> str:
    return "https://github.com/%s/%s.git" % (GH_OWNER, repo)


def _list_local_archives() -> list[Path]:
    files = list(LOCAL_DAILY.glob("ft-backup-*.age")) + list(LOCAL_DAILY.glob("ft-backup-*.enc"))
    return sorted(files, key=lambda p: p.name)


def _validation_path(archive: Path) -> Path:
    return Path(str(archive) + '.validated.json')


def _record_validator(record: dict):
    """Return the trusted matching validator and its recoverable source.

    Historical receipts retain their original version and timestamp. This
    checks a prior verification record; it does not claim a new decryption.
    """
    version = str(record.get('validator_version') or '')
    if version == RESTORE_VALIDATOR_VERSION:
        raw = Path(ft_restore.__file__).read_bytes()
        return ft_restore, raw, {'version': version, 'source_commit': None,
                                'source_sha256': hashlib.sha256(raw).hexdigest()}
    if version not in HISTORICAL_VALIDATORS:
        raise ValueError('unsupported historical restore validator')
    commit, expected = HISTORICAL_VALIDATORS[version]
    source = Path(__file__).resolve().parent / 'restore-validators' / (version + '.py')
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('historical restore validator source hash mismatch')
    module = types.ModuleType('_historical_' + version.replace('-', '_'))
    exec(compile(raw, str(source), 'exec'), module.__dict__)
    if module.VALIDATOR_VERSION != version:
        raise ValueError('historical restore validator version mismatch')
    return module, raw, {'version': version, 'source_commit': commit,
                        'source_sha256': expected}


def _archive_evidence(archive: Path):
    record_raw = _validation_path(archive).read_bytes()
    record = json.loads(record_raw)
    if not isinstance(record, dict):
        raise ValueError('restore receipt must be a JSON object')
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    want = Path(str(archive) + '.sha256').read_text().split()[0]
    validator, source, provenance = _record_validator(record)
    if not validator.valid_record(record) or record.get('archive_sha256') != sha or sha != want:
        raise ValueError('archive/receipt hash or original restore contract mismatch')
    return record_raw, source, dict(provenance, archive_sha256=sha,
                                   receipt_sha256=hashlib.sha256(record_raw).hexdigest())


def validated_local_archives() -> list[Path]:
    """Keep prior verified contracts; a new candidate still uses the current gate."""
    good = []
    for archive in _list_local_archives():
        try:
            _archive_evidence(archive)
            good.append(archive)
        except (OSError, ValueError, IndexError, TypeError, RuntimeError):
            pass
    return good


def _archive_date(archive: Path):
    match = re.match(r'^ft-backup-(\d{8})(?:-|\.)', archive.name)
    if match:
        try:
            return datetime.datetime.strptime(match.group(1), '%Y%m%d').date()
        except ValueError:
            pass
    return None


def _retained_dates(files: list[Path], protected=()) -> set[Path]:
    """14 distinct Beijing dates plus 8 older ISO weeks; one package per slot."""
    days = {}
    for archive in sorted(files):
        day = _archive_date(archive)
        if day is None:
            continue  # Unknown and malformed dates are never deleted.
        days[day] = archive
    daily_dates = sorted(days)[-KEEP_LOCAL_DAYS:]
    keep = {days[d] for d in daily_dates}
    daily_weeks = {day.isocalendar()[:2] for day in daily_dates}
    weeks = {}
    for day in sorted(days):
        week = day.isocalendar()[:2]
        if day < daily_dates[0] and week not in daily_weeks:
            weeks[week] = days[day]
    keep.update(weeks[w] for w in sorted(weeks)[-KEEP_LOCAL_WEEKS:])
    protected_names = set(protected)
    keep.update(p for p in files if p.name in protected_names)
    return keep


def prune_local_archives(protected=()) -> None:
    """Only after push/readback/ACK: prune remotely proven local copies by date.

    Unvalidated/unknown versions and old receipts with unavailable validators
    are retained for manual review. A network failure never calls this path.
    """
    files = validated_local_archives()
    keep = _retained_dates(files, protected)
    for archive in files:
        if archive in keep or _archive_date(archive) is None:
            continue
        proof = _LAST_PUBLICATION.get(archive.name)
        if not proof:
            continue
        try:
            _, _, current = _archive_evidence(archive)
        except (OSError, ValueError, IndexError, TypeError, RuntimeError):
            continue
        if any(current[k] != proof.get(k) for k in ('archive_sha256', 'receipt_sha256')):
            continue
        archive.unlink()
        Path(str(archive) + '.sha256').unlink(missing_ok=True)
        _validation_path(archive).unlink(missing_ok=True)


def save_archive_validation(archive: Path, record: dict) -> None:
    if (not valid_restore_record(record)
            or record.get('archive_sha256') != hashlib.sha256(archive.read_bytes()).hexdigest()):
        raise RuntimeError('恢复校验记录未绑定当前候选归档')
    target = _validation_path(archive)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.chmod(0o600)
    os.replace(tmp, target)


def fetch_code(env: dict) -> str:
    nas_url = "ssh://%s:%s%s" % (NAS, PORT, CASX)
    if not (CODE / ".git").exists():
        MIR.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--no-checkout", nas_url, str(CODE)], env=env)
    run(["git", "fetch", "--prune", "origin"], cwd=CODE, env=env)
    head = run(["git", "rev-parse", "origin/main"], cwd=CODE, env=env).stdout.strip()
    run(["git", "update-ref", "refs/heads/main", head], cwd=CODE, env=env)
    return head


def push_code(env: dict) -> None:
    run(["git", "-c", "credential.helper=", "push", gh_url(CODE_REPO), "refs/remotes/origin/main:refs/heads/main"],
        cwd=CODE, env=env, timeout=300)


def fetch_backup() -> tuple[Path, str]:
    LOCAL_DAILY.mkdir(parents=True, exist_ok=True, mode=0o700)
    BK.chmod(0o700)
    LOCAL_DAILY.chmod(0o700)
    for manifest in LOCAL_DAILY.glob('*.sha256'):
        if not manifest.is_symlink():
            manifest.chmod(0o600)
    p = run(["ssh", *SSH_OPTS, "-p", PORT, NAS,
             "ls -1t %s/_backup/export/ft-backup-*.age %s/_backup/export/ft-backup-*.enc 2>/dev/null | head -1" % (CASX, CASX)])
    remote = p.stdout.strip()
    if not remote:
        raise RuntimeError("NAS 上没有加密备份文件")
    name = os.path.basename(remote)
    if not re.fullmatch(r'ft-backup-\d{8}-\d{6}\.tar\.xz\.(age|enc)', name):
        raise RuntimeError("invalid backup candidate name")
    dst = LOCAL_DAILY / name
    if not dst.exists():
        tmp = dst.with_suffix(".part")
        run(["scp", "-q", *SSH_OPTS, "-P", PORT, "%s:%s" % (NAS, remote), str(tmp)], timeout=600)
        run(["scp", "-q", *SSH_OPTS, "-P", PORT, "%s:%s.sha256" % (NAS, remote), str(dst) + ".sha256"], timeout=60)
        want = (dst.parent / (name + ".sha256")).read_text().split()[0]
        got = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if want != got:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("sha256 不一致：%s" % name)
        tmp.replace(dst)
        dst.chmod(0o600)
    (LOCAL_DAILY / (name + ".sha256")).chmod(0o600)
    sha = (LOCAL_DAILY / (name + ".sha256")).read_text().split()[0]
    return dst, sha


README = """# cmcc-theater-backup（仅密文）

CMCC Cloud Theater 不可再生资产加密备份：CASX `app.db`（去日志）、`dl302.db`、CASX 身份文件、
OpenList `data.db`、`ft-webdav` 只读配置、PanSou 补丁源码、反代配置（可选）、
宿主 `crontab`、运维脚本、策略与占位清单、STRM 名录。**不含任何媒体文件。**

- 算法：`tar | xz -6 | age -r <pubkey>`（X25519 + ChaCha20-Poly1305 AEAD，服务端零解密私钥）
- 解密密钥由控制端离线保存（通过 `FT_AGE_KEY_FILE` 或 `FT_AGE_KEY_CMD` 提供）

## 恢复与演练
```bash
scripts/dr_restore.sh --verify daily/ft-backup-XXXX.tar.xz.age --key-file ./age-key.txt
scripts/dr_restore.sh --extract daily/ft-backup-XXXX.tar.xz.age --key-file ./age-key.txt --dest ./restored
```
"""

SECRET_SCAN_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AGE-SECRET-KEY-1[0-9A-Z]{40,}|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----)"
)


MAC_OPS_SCRIPTS = (
    "ft_health_guard.py",
    "ft_offsite_sync.py",
    "ft_webhook_notify.py",
    "ft-vod.sh",
    "player_auto_scrape.sh",
)
MAC_OPS_PLISTS = (
    "com.example.cmcc-theater.health-guard.plist",
    "com.example.cmcc-theater.outbox-fast.plist",
    "com.example.cmcc-theater.offsite-sync.plist",
)
MAC_OPS_CONFIGS = (
    "client-ops.json",
)


def required_mac_ops() -> list[str]:
    return ([f"scripts/{s}" for s in MAC_OPS_SCRIPTS]
            + [f"LaunchAgents/{p}" for p in MAC_OPS_PLISTS]
            + [f"config/{c}" for c in MAC_OPS_CONFIGS]
            + (["vps/ft_deadman_watch.py"] if str(os.environ.get("FT_DMS_SSH_HOST") or _CFG.get("dms_ssh_host") or "") else []))


def validate_mac_ops(root: Path) -> dict:
    """唯一必备清单门禁；发布与手工校验使用同一实现。"""
    manifest = {}
    for rel in required_mac_ops():
        p = root / rel
        if not p.is_file() or p.stat().st_size == 0:
            raise RuntimeError(f"mac-ops 缺失或空必备文件: {rel}")
        raw = p.read_bytes()
        if p.suffix == ".py":
            ast.parse(raw, filename=rel)
        elif p.suffix == ".sh":
            subprocess.run(["/bin/bash", "-n", str(p)], check=True,
                           capture_output=True, timeout=10)
        elif p.suffix == ".plist":
            plistlib.loads(raw)
        elif p.suffix == ".json":
            json.loads(raw)
        manifest[rel] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    recovery = historical_validator_assets(root / 'scripts')
    required = {'scripts/restore-validators/' + version + '.py'
                for version in REQUIRED_HISTORICAL_VALIDATORS}
    if not required.issubset(recovery):
        raise RuntimeError('mac-ops 缺失必备历史校验器: ' + ', '.join(sorted(required - set(recovery))))
    scan_mac_ops_secrets(root)
    return manifest


def historical_validator_assets(scripts: Path) -> dict:
    """Pin collected resources; validate_mac_ops requires rollout predecessors."""
    assets = {}
    for version, (_, expected) in HISTORICAL_VALIDATORS.items():
        source = scripts / 'restore-validators' / (version + '.py')
        if not source.exists() and not source.is_symlink():
            continue
        if source.is_symlink() or not source.is_file():
            raise RuntimeError('invalid historical validator resource: ' + version)
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise RuntimeError('historical validator resource checksum mismatch: ' + version)
        ast.parse(raw, filename=str(source))
        assets['scripts/restore-validators/' + source.name] = {'bytes': len(raw), 'sha256': expected}
    return assets


def public_mac_config(data: dict) -> dict:
    """Export only reviewed routing fields; unknown keys never enter plaintext Git."""
    rules = {
        'nas_ssh_key': r'(?:/Users/[A-Za-z0-9_.-]+/|~/)\.ssh/[A-Za-z0-9_.-]+',
        'nas_user_host': r'[A-Za-z0-9_.-]+@[A-Za-z0-9_.:-]+',
        'nas_ssh_port': r'[0-9]{1,5}',
        'casx_dir': r'/[A-Za-z0-9_./-]+',
        'notify_to': r'(?:feishu:)?oc_[A-Za-z0-9]+',
        'dms_ssh_host': r'[A-Za-z0-9_.-]+',
        'dms_heartbeat_path': r'/[A-Za-z0-9_./-]+',
    }
    if not isinstance(data, dict):
        raise RuntimeError('public config schema invalid')
    exported = {}
    for key, pattern in rules.items():
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise RuntimeError('public config field type invalid')
        if not re.fullmatch(pattern, str(value)) or '..' in str(value).split('/'):
            raise RuntimeError('public config field value invalid')
        if key == 'nas_ssh_port' and not 0 < int(value) <= 65535:
            raise RuntimeError('public config port invalid')
        exported[key] = value
    return exported


def snapshot_mac_ops(dst_dir: Path, fallback_dir: Path | None = None) -> int:
    """将无密钥的 Mac 侧家庭影院守护脚本、公共路由配置与 LaunchAgent plist 纳入异机灾备。"""
    scripts_out = dst_dir / "scripts"
    plists_out = dst_dir / "LaunchAgents"
    cfg_out = dst_dir / "config"
    scripts_out.mkdir(parents=True, exist_ok=True)
    plists_out.mkdir(parents=True, exist_ok=True)
    cfg_out.mkdir(parents=True, exist_ok=True)
    count = 0
    for name in MAC_OPS_SCRIPTS:
        src = HD / "scripts" / name
        if src.is_file():
            shutil.copy2(src, scripts_out / name)
            count += 1
    recovery_assets = historical_validator_assets(HD / 'scripts')
    for rel in recovery_assets:
        target = dst_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HD / rel, target)
    la_dir = HOME / "Library" / "LaunchAgents"
    for name in MAC_OPS_PLISTS:
        src = la_dir / name
        if src.is_file():
            plist = plistlib.loads(src.read_bytes())
            allowed_env = {'PATH', 'HOME', 'LANG', 'LC_ALL', 'PYTHONUTF8', 'PYTHONUNBUFFERED'}
            env = plist.get('EnvironmentVariables', {})
            if not isinstance(env, dict) or set(env) - allowed_env:
                raise RuntimeError('LaunchAgent contains unreviewed environment fields')
            (plists_out / name).write_bytes(plistlib.dumps(plist))
            count += 1
    for name in MAC_OPS_CONFIGS:
        src = HD / "config" / name
        if src.is_file():
            public = public_mac_config(json.loads(src.read_text(encoding='utf-8')))
            (cfg_out / name).write_text(json.dumps(public, ensure_ascii=False, indent=2), encoding='utf-8')
            count += 1
    # Optional sync of external Dead Man's Switch script (source only, never credentials)
    dms_host = str(os.environ.get("FT_DMS_SSH_HOST") or _CFG.get("dms_ssh_host") or "")
    if dms_host:
        vps_fetched = False
        vps_collected_at = 0
        last_err = ""
        for attempt in range(2):
            try:
                p_vps = subprocess.run(
                    ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", dms_host,
                     "cat /usr/local/bin/ft-deadman-watch.py"],
                    capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL,
                )
                if p_vps.returncode == 0 and "ft-deadman-watch" in (p_vps.stdout or ""):
                    vps_out = dst_dir / "vps"
                    vps_out.mkdir(parents=True, exist_ok=True)
                    (vps_out / "ft-deadman-watch.py").write_text(p_vps.stdout, encoding="utf-8")
                    count += 1
                    vps_fetched = True
                    vps_collected_at = time.time()
                    break
                last_err = f"rc={p_vps.returncode} err={(p_vps.stderr or '')[:120]}"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
            if attempt == 0:
                time.sleep(5)
        if not vps_fetched:
            log("snapshot vps deadman warn after 2 attempts: %s" % last_err)
            prev_vps = (fallback_dir / "vps" / "ft-deadman-watch.py") if fallback_dir else None
            if prev_vps and prev_vps.is_file():
                vps_out = dst_dir / "vps"
                vps_out.mkdir(parents=True, exist_ok=True)
                shutil.copy2(prev_vps, vps_out / "ft-deadman-watch.py")
                count += 1
                log("snapshot vps deadman fallback: 沿用上次已同步副本")
                try:
                    old_manifest = json.loads((fallback_dir / "mac-ops-manifest.json").read_text())
                    vps_collected_at = float(old_manifest.get("vps_collected_at") or 0)
                except (OSError, ValueError, TypeError):
                    vps_collected_at = prev_vps.stat().st_mtime
        # 缺少首次 VPS 副本或任一本机资产都会在覆盖旧镜像前失败。
    assets = validate_mac_ops(dst_dir)
    (dst_dir / "mac-ops-manifest.json").write_text(json.dumps({
        "schema": 1, "collected_at": time.time(), "assets": assets,
        "historical_validators": recovery_assets,
        "vps_collected_at": vps_collected_at if dms_host else None,
        "vps_reused": bool(dms_host and not vps_fetched),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return count


def scan_mac_ops_secrets(mac_ops_dir: Path) -> None:
    """Structural secret rejection plus known-format scanning; never echo values."""
    sensitive = re.compile(r'(?:secret|password|passwd|token|cookie|authorization|private.?key|api.?key)', re.I)
    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if sensitive.search(str(key)) and child not in (None, '', False):
                    raise RuntimeError('mac-ops sensitive field rejected')
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)
        elif isinstance(value, str):
            if re.search(r'https?://[^/\s:@]+:[^/\s@]+@', value):
                raise RuntimeError('mac-ops URL credentials rejected')
            if re.match(r'(?i)^(?:Bearer|Basic)\s+[^\s]+$', value):
                raise RuntimeError('mac-ops authorization literal rejected')
    for p in sorted(mac_ops_dir.rglob('*')):
        if p.is_symlink():
            raise RuntimeError('mac-ops linked asset rejected')
        if not p.is_file():
            continue
        txt = p.read_text(encoding='utf-8', errors='replace')
        if SECRET_SCAN_RE.search(txt):
            raise RuntimeError('mac-ops secret format rejected')
        if p.suffix == '.json':
            data = json.loads(txt)
            if p.name == 'client-ops.json' and data != public_mac_config(data):
                raise RuntimeError('mac-ops unreviewed public config fields')
            inspect(data)
        elif p.suffix == '.plist':
            data = plistlib.loads(p.read_bytes())
            env = data.get('EnvironmentVariables', {})
            if not isinstance(env, dict) or set(env) - {'PATH', 'HOME', 'LANG', 'LC_ALL', 'PYTHONUTF8', 'PYTHONUNBUFFERED'}:
                raise RuntimeError('mac-ops unreviewed LaunchAgent environment')
            inspect(data)
            args = data.get('ProgramArguments', [])
            for i, arg in enumerate(args):
                if sensitive.search(str(arg)) and str(arg).startswith('-') and i + 1 < len(args):
                    raise RuntimeError('mac-ops sensitive command argument rejected')
        elif p.suffix == '.py':
            tree = ast.parse(txt)
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    for key, val in zip(node.keys, node.values):
                        if isinstance(key, ast.Constant) and isinstance(val, ast.Constant):
                            inspect({key.value: val.value})
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    value = node.value
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value:
                        for target in targets:
                            if isinstance(target, ast.Name) and sensitive.search(target.id):
                                raise RuntimeError('mac-ops hardcoded secret assignment rejected')
        elif p.suffix == '.sh':
            for line in txt.splitlines():
                match = re.match(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)', line)
                if match and sensitive.search(match[1]):
                    val = match[2].strip().strip('"').strip("'")
                    if val and '$' not in val:
                        raise RuntimeError('mac-ops hardcoded shell secret rejected')


RECOVERY_README = """# Historical recovery inputs

Each immutable binding under bindings/ ties encrypted archive SHA256, original
verification receipt SHA256 and matching validator source SHA256 together.
A preserved historical receipt is evidence of its original check, not a new
restore run, and does not satisfy a later version's current-candidate gate.

Use the binding for the selected archive. Verify its archive/receipt/validator
SHA256 before use. Decrypt the .age with `age -d -i KEY ARCHIVE > bundle.tar.xz`
(or the historical .enc with openssl aes-256-cbc/pbkdf2/200000). Create a private
0700 recovery directory; never extract over a live service. Run the binding's
trusted validator as `python3 recovery/validators/VERSION-SHA.py DEST --extract bundle.tar.xz`.
This checks the original asset contract and SQLite inputs, not
DNS/TLS/cloud reauthorization or real playback. Keep the encrypted source and
receipt, and remove only this run's temporary plaintext after verification.
"""


def _write_immutable(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise RuntimeError('backup path is a symbolic link: ' + path.name)
    if path.exists():
        if not path.is_file() or path.read_bytes() != data:
            raise RuntimeError('immutable backup name collision: ' + path.name)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _write_recovery_binding(path: Path, binding: dict) -> dict:
    """Retain an exact original binding when its current validator becomes old.

    A current validator originally has no source commit. Once pinned as a
    historical validator, only that provenance field is enriched. The binding
    key still identifies the same ciphertext/receipt, so preserve its original
    bytes instead of overwriting them or treating the trusted pin as a conflict.
    Every other byte must match the original canonical binding exactly.
    """
    def encode(value):
        return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    pin = HISTORICAL_VALIDATORS.get(binding.get('version'))
    if (pin and (binding.get('source_commit'), binding.get('source_sha256')) == pin
            and not path.is_symlink() and path.is_file()):
        original = dict(binding, source_commit=None)
        if path.read_bytes() == encode(original):
            return original
    if not path.is_symlink() and path.is_file():
        original = json.loads(path.read_text(encoding='utf-8'))
        identity = {k: v for k, v in binding.items()
                    if k not in ('source_commit', 'source_sha256', 'validator_path')}
        original_identity = {k: v for k, v in original.items()
                             if k not in ('source_commit', 'source_sha256', 'validator_path')}
        digest = original.get('source_sha256', '')
        if original_identity == identity and re.fullmatch(r'[0-9a-f]{64}', str(digest)):
            relative = 'recovery/validators/%s-%s.py' % (binding['version'], digest)
            # path = WORK/recovery/bindings/ARCHIVE/RECEIPT.json
            source = path.parents[3] / relative
            if (original.get('validator_path') == relative and source.is_file()
                    and not source.is_symlink()
                    and hashlib.sha256(source.read_bytes()).hexdigest() == digest):
                # Same asset contract can acquire extraction safety improvements.
                # Preserve the original immutable receipt/source pairing exactly.
                return original
    _write_immutable(path, encode(binding))
    return binding


def _publication_readback(work: Path, env: dict, published: str, paths: list[str]) -> None:
    # Fetch the actual remote tip, rather than trusting a local mirror or push rc.
    run(['git', 'fetch', 'origin', 'refs/heads/main:refs/remotes/origin/main'], cwd=work, env=env)
    run(['git', 'merge-base', '--is-ancestor', published, 'refs/remotes/origin/main'], cwd=work, env=env)
    for relative in paths:
        expected = run(['git', 'hash-object', '--', relative], cwd=work, env=env).stdout.strip()
        actual = run(['git', 'rev-parse', 'refs/remotes/origin/main:' + relative], cwd=work, env=env).stdout.strip()
        if not expected or expected != actual:
            raise RuntimeError('remote backup object readback mismatch: ' + relative)


def push_backups(env: dict) -> int:
    global _LAST_PUBLICATION
    _LAST_PUBLICATION = {}
    work = Path(tempfile.mkdtemp(prefix="ftbk-push-"))
    try:
        files = validated_local_archives()
        if not files:
            raise RuntimeError("没有已验证本地备份，拒绝覆盖远端好版本")
        local_mac = BK / "mac-ops"
        stage_mac = BK / f"mac-ops.tmp.{os.getpid()}"
        if stage_mac.exists():
            shutil.rmtree(stage_mac, ignore_errors=True)
        try:
            mac_n = snapshot_mac_ops(stage_mac, fallback_dir=local_mac if local_mac.is_dir() else None)
            validate_mac_ops(stage_mac)
            old_mac = BK / f"mac-ops.old.{os.getpid()}"
            if old_mac.exists():
                shutil.rmtree(old_mac)
            if local_mac.exists():
                local_mac.rename(old_mac)
            try:
                stage_mac.rename(local_mac)
            except Exception:
                if old_mac.exists() and not local_mac.exists():
                    old_mac.rename(local_mac)
                raise
            else:
                shutil.rmtree(old_mac, ignore_errors=True)
        finally:
            if stage_mac.exists():
                shutil.rmtree(stage_mac, ignore_errors=True)
        # Build on the actual remote main, preserving remote-only old packages.
        # Any fetch/push failure propagates before local retention or NAS ACK.
        run(['git', 'init', '-q', '-b', 'main'], cwd=work, env=env)
        run(['git', 'remote', 'add', 'origin', gh_url(BK_REPO)], cwd=work, env=env)
        run(['git', 'fetch', 'origin', 'refs/heads/main:refs/remotes/origin/main'], cwd=work, env=env)
        run(['git', 'checkout', '-B', 'main', 'refs/remotes/origin/main'], cwd=work, env=env)
        for path in work.rglob('*'):
            if '.git' not in path.relative_to(work).parts and path.is_symlink():
                raise RuntimeError('remote backup contains a symbolic link: ' + path.name)
        paths, evidence = [], {}
        # Keep known recovery code available even when its old ciphertext now
        # exists only on the remote. Missing optional resources do not weaken
        # the current-candidate gate; corrupt available resources fail closed.
        for version in HISTORICAL_VALIDATORS:
            try:
                _, source, provenance = _record_validator({'validator_version': version})
            except FileNotFoundError:
                continue
            relative = 'recovery/validators/%s-%s.py' % (version, provenance['source_sha256'])
            _write_immutable(work / relative, source)
            paths.append(relative)
        for archive in files:
            receipt, source, binding = _archive_evidence(archive)
            version = binding['version']
            source_rel = 'recovery/validators/%s-%s.py' % (version, binding['source_sha256'])
            receipt_rel = 'recovery/records/%s/%s.validated.json' % (binding['archive_sha256'], binding['receipt_sha256'])
            binding_rel = 'recovery/bindings/%s/%s.json' % (binding['archive_sha256'], binding['receipt_sha256'])
            archive_rel = 'daily/' + archive.name
            binding.update(schema=1, archive_path=archive_rel, receipt_path=receipt_rel,
                           validator_path=source_rel, evidence='preserved_original_verification')
            objects = {archive_rel: archive.read_bytes(), source_rel: source, receipt_rel: receipt}
            # Canonical sidecars are convenient; distinct later receipts are
            # stored immutably under recovery/records, never overwrite originals.
            for suffix, data in (('.validated.json', receipt), ('.sha256', (binding['archive_sha256'] + '  ' + archive.name + '\n').encode())):
                sidecar = work / (archive_rel + suffix)
                if not sidecar.exists() and not sidecar.is_symlink():
                    objects[archive_rel + suffix] = data
            for relative, data in objects.items():
                _write_immutable(work / relative, data)
                paths.append(relative)
            binding = _write_recovery_binding(work / binding_rel, binding)
            paths.append(binding_rel)
            if binding['validator_path'] not in paths:
                paths.append(binding['validator_path'])
            evidence[archive.name] = binding
        shutil.copytree(local_mac, work / 'mac-ops', dirs_exist_ok=True)
        validate_mac_ops(work / 'mac-ops')
        (work / 'recovery/README.md').write_text(RECOVERY_README, encoding='utf-8')
        (work / 'README.md').write_text(README, encoding='utf-8')
        run(['git', 'add', '-A'], cwd=work, env=env)
        changed = run(['git', 'diff', '--cached', '--quiet'], cwd=work, env=env, check=False)
        if changed.returncode not in (0, 1):
            raise RuntimeError('cannot determine staged backup changes')
        if changed.returncode == 1:
            run(['git', 'commit', '-qm', 'backup %s (%d verified archives, %d mac-ops files)' %
                 (time.strftime('%F %T'), len(files), mac_n)], cwd=work, env=env)
        published = run(['git', 'rev-parse', 'HEAD'], cwd=work, env=env).stdout.strip()
        # No force, including force-with-lease: concurrent fast-forward wins cause
        # this publication to fail conservatively with all local archives intact.
        run(['git', '-c', 'credential.helper=', 'push', 'origin', 'HEAD:refs/heads/main'],
            cwd=work, env=env, timeout=900)
        _publication_readback(work, env, published, paths)
        _LAST_PUBLICATION = evidence
        return mac_n
    finally:
        shutil.rmtree(work, ignore_errors=True)


def backup_generation_time(record: dict, now: float | None = None) -> float:
    import math
    now = time.time() if now is None else now
    stamp = record.get("backup_created_at")
    if (type(stamp) not in (int, float) or not math.isfinite(stamp)
            or not 0 < stamp <= now or now - stamp > 36 * 3600):
        raise RuntimeError("backup generation missing, stale or in future; refuse success/ACK")
    return float(stamp)


def _read_decryption_secret(env: dict, is_age: bool) -> str:
    """Read decryption key from FT_AGE_KEY_FILE / FT_ENC_PASSPHRASE_FILE or optional FT_AGE_KEY_CMD."""
    file_var = "FT_AGE_KEY_FILE" if is_age else "FT_ENC_PASSPHRASE_FILE"
    key_path = env.get(file_var, "").strip()
    if key_path:
        p = Path(key_path).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    if is_age and env.get("FT_AGE_KEY_CMD", "").strip():
        import shlex
        cmd = shlex.split(env["FT_AGE_KEY_CMD"])
        return run(cmd, env=env, timeout=30, stdin_devnull=True).stdout.strip()
    raise RuntimeError(f"未配置解密密钥，请设置 {file_var} 或 FT_AGE_KEY_CMD")


def verify_restore_archive(archive: Path | None = None) -> dict:
    """真实端到端恢复演练：从离线私钥解密至临时目录，校验 SQLite integrity_check 与核心资产完整性。"""
    env = _op_env()
    if archive is None:
        files = _list_local_archives()
        if not files:
            raise RuntimeError("本地无备份文件可供恢复演练")
        archive = files[-1]

    work = Path(tempfile.mkdtemp(prefix="ftbk-drill-"))
    work.chmod(0o700)
    processes = []
    decrypted = open(work / "bundle.tar.xz", "wb")
    (work / "bundle.tar.xz").chmod(0o600)
    key_f = work / "key.pipe"
    secret_input = ""
    def decoder_limits():
        import resource
        resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 30, 1 << 30))
        resource.setrlimit(resource.RLIMIT_CPU, (300, 300))
    # FIFO has only an inode on disk; key bytes travel in kernel pipe memory.
    os.mkfifo(key_f, 0o600)
    key_f.chmod(0o600)
    try:
        if archive.name.endswith(".age"):
            sec = _read_decryption_secret(env, is_age=True)
            if not sec.startswith("AGE-SECRET-KEY-1"):
                raise RuntimeError("age 私钥格式无效")
            secret_input = sec
            sec = ""
            p_dec = subprocess.Popen(["age", "-d", "-i", str(key_f), str(archive)],
                                     stdout=decrypted, stderr=subprocess.PIPE, env=env, start_new_session=True,
                                     preexec_fn=decoder_limits)
            processes.append(p_dec)
        else:
            pw = _read_decryption_secret(env, is_age=False)
            secret_input = pw
            pw = ""
            p_dec = subprocess.Popen(
                ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                 "-pass", "file:%s" % key_f, "-in", str(archive)],
                stdout=decrypted, stderr=subprocess.PIPE, env=env, start_new_session=True,
                preexec_fn=decoder_limits,
            )
            processes.append(p_dec)
        # The child opens the FIFO for reading. Nonblocking writer acquisition
        # is bounded and also stops when decryption has already failed.
        import errno
        writer_deadline = time.monotonic() + 30
        while p_dec.poll() is None:
            try:
                fd = os.open(key_f, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno != errno.ENXIO or time.monotonic() >= writer_deadline:
                    raise RuntimeError('decoder key input unavailable') from None
                time.sleep(0.01)
                continue
            try:
                payload = (secret_input + "\n").encode('utf-8')
                if os.write(fd, payload) != len(payload):
                    raise RuntimeError('decoder key input incomplete')
            finally:
                os.close(fd)
            break
        secret_input = ""
        _, dec_err = p_dec.communicate(timeout=300)
        decrypted.close()
        key_f.unlink(missing_ok=True)
        if p_dec.returncode != 0:
            raise RuntimeError('解密失败 rc=%s' % p_dec.returncode)
        ext_dir = work / 'extracted'
        ft_restore.extract_archive(work / 'bundle.tar.xz', ext_dir)
        summary = ft_restore.validate_tree(ext_dir)
        manifest = json.loads((ext_dir / 'MANIFEST.json').read_text(encoding='utf-8'))
        try:
            created = datetime.datetime.strptime(manifest['created_at'], '%Y%m%d-%H%M%S')
            created = created.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
        except (KeyError, ValueError, TypeError):
            raise RuntimeError('invalid authenticated backup generation timestamp') from None
        summary['backup_created_at'] = created
        backup_generation_time(summary)
        summary.update(archive=archive.name,
                       archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                       verified_at=int(time.time()), service_start_verified=False)
        return summary
    finally:
        decrypted.close()
        secret_input = ""
        key_f.unlink(missing_ok=True)
        for proc in reversed(processes):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, ValueError):
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
                proc.wait(timeout=2)
        shutil.rmtree(work, ignore_errors=True)


def verify_local() -> int:
    """校验本地最新密文备份 sha256 与 mac-ops 完整性。"""
    files = _list_local_archives()
    if not files:
        print("verify-local FAIL: 本地无 ft-backup-*.{age,enc} 文件")
        return 1
    latest = files[-1]
    sha_file = Path(str(latest) + ".sha256")
    if not sha_file.is_file():
        print(f"verify-local FAIL: 缺少校验文件 {sha_file.name}")
        return 1
    want = sha_file.read_text(encoding="utf-8").split()[0]
    got = hashlib.sha256(latest.read_bytes()).hexdigest()
    if want != got:
        print(f"verify-local FAIL: sha256 不匹配 {latest.name}")
        return 1

    try:
        assets = validate_mac_ops(BK / "mac-ops")
    except (RuntimeError, ValueError, SyntaxError, OSError, subprocess.SubprocessError) as e:
        print(f"verify-local FAIL: {e}")
        return 1

    tot = len(assets)
    print(f"verify-local OK: latest={latest.name} ({latest.stat().st_size / 1e6:.2f}MB) sha256={got[:12]} mac-ops={tot}/{tot}")
    return 0


def valid_restore_record(record: dict | None) -> bool:
    return ft_restore.valid_record(record)


def write_ack(head: str, fname: str, sha: str, drill: dict | None = None) -> None:
    ack = {
        "pushed_at": time.time(),
        "backup_created_at": backup_generation_time(drill or {}),
        "target": "github:%s/{%s,%s}" % (GH_OWNER, CODE_REPO, BK_REPO),
        "code_head": head,
        "backup_file": fname,
        "sha256": sha,
    }
    if valid_restore_record(drill):
        ack["last_restore_drill_at"] = drill["verified_at"]
        ack["restore_verification"] = drill
    target = f"{CASX}/_fill/backup_offsite_ack.json"
    remote_cmd = f"cat > '{target}.tmp' && mv -f '{target}.tmp' '{target}'"
    subprocess.run(
        ["ssh", *SSH_OPTS, "-p", PORT, NAS, remote_cmd],
        input=json.dumps(ack, ensure_ascii=False) + "\n",
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )


def notify(text: str, attempts: int = 2) -> bool:
    """经 Mac 本地飞书直连模块投递（稳定 uuid + GET 读回核验），不再经慢 CLI。

    同一通知文本在时间窗内重试复用同一 uuid；失败或结果未知时绝不改 uuid 盲发，
    凭据缺失直接失败（不回退无幂等通道）。
    """
    log("NOTIFY(personal-feishu): " + text.replace("\n", " / ")[:300])
    if ft_notify is None:
        log("notify unavailable: helper import failed (%s)" % _NOTIFY_IMPORT_ERR[:120])
        return False
    import datetime as _card_dt
    # Freeze event time and payload once, before retries can cross a 900-second bucket.
    bucket = int(time.time() // 900)
    sha = hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:16]
    key = "direct:%s:%d" % (sha, bucket)
    try:
        occurred = _card_dt.datetime.fromtimestamp(bucket * 900, _card_dt.timezone.utc).isoformat()
        card = ft_notify.build_standard_card(
            color="orange",
            host="ControlNode",
            task="ft_offsite_sync",
            title="异地加密备份告警",
            summary=str(text or ""),
            needs_action=True,
            event_id=key[:40],
            occurred_at=occurred,
        )
    except Exception as exc:
        log("notify render failed: %s" % type(exc).__name__)
        return False
    for i in range(max(1, attempts)):
        try:
            res = ft_notify.send_interactive(card, text_fallback='', event_key=key, target=NOTIFY_TO,
                                             ledger_path=NOTIFY_LEDGER)
        except Exception as e:
            log("notify exc %s: %s" % (type(e).__name__, e))
            res = {"ok": False, "state": "failed", "error": "exception:%s" % type(e).__name__}
        if res.get("ok"):
            log("notify ok (attempt %d/%d, message_id=%s)" % (i + 1, attempts, res.get("message_id")))
            return True
        err = str(res.get("error") or "")
        log("notify failed state=%s err=%s" % (res.get("state"), err[:150]))
        if err.startswith(("missing_credentials", "ledger", "pending_dedup_window")):
            break
        if i + 1 < attempts:
            time.sleep(10)
    log("notify GIVE-UP (event_key=%s)" % key)
    return False


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    import os as fileos
    fd = fileos.open(tmp, fileos.O_WRONLY | fileos.O_CREAT | fileos.O_TRUNC | fileos.O_NOFOLLOW, 0o600)
    fileos.close(fd)
    fileos.chmod(tmp, 0o600)
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(STATE))


def main() -> int:
    if "--verify-local" in sys.argv:
        return verify_local()
    if "--verify-restore" in sys.argv:
        res = verify_restore_archive()
        print("verify-restore OK:", json.dumps(res, ensure_ascii=False))
        return 0
    lk = None
    try:
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        lk = open(LOCK_FILE, "a+")
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if lk is not None:
            lk.close()
        log("skip: another ft_offsite_sync instance is running")
        return 0
    except OSError as exc:
        if lk is not None:
            lk.close()
        log("sync stopped: lock unavailable errno=%s" % exc.errno)
        return 1
    try:
        return _run_sync()
    finally:
        if lk is not None:
            try:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
                lk.close()
            except OSError:
                pass


def _run_sync() -> int:
    global _LAST_PUBLICATION
    _LAST_PUBLICATION = {}
    st = {}
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        pass
    was_alerting = bool(st.get("alerting"))
    previous_good_archive = st.get('last_good_archive', '')
    try:
        # 第一阶段：先拉取到 Mac 本地镜像（即使 GitHub 暂不可达，Mac 仍有异机冷备）
        pull_env = git_env("")
        head = fetch_code(pull_env)
        f, sha = fetch_backup()
        log("Mac 异机镜像已同步: code=%s backup=%s (%.1fMB)" % (head[:10], f.name, f.stat().st_size / 1e6))
        st.update(last_mac_mirror_at=time.time(), code_head=head, backup_file=f.name)

        # A newly exported archive must satisfy the shared cold-start asset
        # contract before publication/ACK/pruning; preserve old good archives.
        existing_drill = st.get("restore_verification") or {}
        current_sha = hashlib.sha256(f.read_bytes()).hexdigest()
        if current_sha != sha:
            raise RuntimeError("候选密文与校验文件不一致，拒绝发布/ACK")
        if not (valid_restore_record(existing_drill)
                and existing_drill.get("archive_sha256") == current_sha
                and type(existing_drill.get("backup_created_at")) in (int, float)) :
            drill = verify_restore_archive(f)
            st.update(restore_verification=drill, last_restore_drill_at=drill["verified_at"],
                      last_drill_error="", age_drill_ok=f.name.endswith(".age"))
        created_at = backup_generation_time(st["restore_verification"])
        save_archive_validation(f, st["restore_verification"])
        st["last_validated_archive"] = f.name
        # 第二阶段：仅推送已验真的密文；最近好版本仍保留。
        env = git_env(gh_token())
        push_code(env)
        log("代码已推送 %s/%s @ %s" % (GH_OWNER, CODE_REPO, head[:10]))
        mac_n = push_backups(env)
        log("备份已推送 %s/%s 最新 %s (%.1fMB, mac-ops=%d)" % (GH_OWNER, BK_REPO, f.name, f.stat().st_size / 1e6, mac_n))
        write_ack(head, f.name, sha, drill=st.get("restore_verification"))
        now = time.time()
        st.update(last_ok_at=now, last_error="", last_good_archive=f.name,
                  backup_created_at=created_at, last_published_at=now)
        prune_local_archives(protected=(f.name, previous_good_archive))
        if was_alerting:
            if notify(
                "✅ 家庭影院异机备份（GitHub）已恢复正常（代码 %s / 备份 %s，%.1fMB，mac-ops=%d）"
                % (head[:10], f.name, f.stat().st_size / 1e6, mac_n)
            ):
                st["alerting"] = False
                st["last_notify_at"] = 0
                st["last_recovered_at"] = now
        else:
            st["alerting"] = False
            st["last_notify_at"] = 0

        # 第三阶段：周期性端到端真实恢复演练（每 7 天或首次切换 .age），独立捕获，不阻断主备份
        last_drill = float(st.get("last_restore_drill_at") or 0)
        if (not valid_restore_record(st.get("restore_verification"))
                or time.time() - last_drill >= RESTORE_DRILL_INTERVAL
                or (f.name.endswith(".age") and not st.get("age_drill_ok"))):
            try:
                drill = verify_restore_archive(f)
                st["last_restore_drill_at"] = drill["verified_at"]
                st["restore_verification"] = drill
                st["last_drill_error"] = ""
                if f.name.endswith(".age"):
                    st["age_drill_ok"] = True
                log("端到端恢复演练通过: %s dbs=%s extras=%s" % (
                    f.name, json.dumps(drill["dbs"], ensure_ascii=False), drill.get("extras", [])))
                write_ack(head, f.name, sha, drill=drill)
                if st.get("drill_alerting"):
                    if notify("✅ 家庭影院灾备恢复演练已恢复通过（%s）" % f.name):
                        st["drill_alerting"] = False
                        st["last_drill_notify_at"] = 0
            except Exception as de:
                log("⚠️ 端到端恢复演练失败（不影响当日备份推送）: %s: %s" % (type(de).__name__, de))
                st["last_drill_error"] = str(de)[:300]
                dnow = time.time()
                if (not st.get("drill_alerting")) or (dnow - float(st.get("last_drill_notify_at") or 0) > 86400):
                    if notify("⚠️ 家庭影院 7 天灾备恢复演练失败（每日备份已正常推送）：%s" % str(de)[:200]):
                        st["drill_alerting"] = True
                        st["last_drill_notify_at"] = dnow
        rc = 0
    except Exception as e:
        log("❌ %s: %s" % (type(e).__name__, e))
        st["last_error"] = str(e)[:300]
        now = time.time()
        if (not was_alerting) or (now - float(st.get("last_notify_at") or 0) > 86400):
            if notify("⚠️ 家庭影院异机备份（GitHub）失败：%s" % str(e)[:200]):
                st["alerting"] = True
                st["last_notify_at"] = now
        rc = 1
    try:
        save_state(st)
    except OSError as exc:
        # The old atomic state remains authoritative; report the persistence fault
        # through the existing network channel without requiring another file.
        log("sync state unavailable errno=%s" % exc.errno)
        notify("⚠️ 家庭影院备份状态保存失败（本地 I/O 故障），请核对磁盘与上次状态。")
        rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
