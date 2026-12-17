#!/usr/bin/env python3
"""Mac personal theater bridge. Legacy unbound writes fail closed before config/SSH."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

HELP = """Usage: ft-vod.sh search <title> | delete <title> | report [--days 1..366]
       ft-vod.sh offline [--dry-run] <title>
pick and delete --confirm are BLOCKED until authenticated request-bound NAS v2 is verified.
offline produces a local four-tier plan only; it never submits or downloads."""
ALIASES={"want":"search","点播":"search","选源":"pick","del":"delete","删片":"delete","战报":"report"}
CONFIRM={"--confirm","确认","confirm","确认删除"}

class UsageError(ValueError): pass

def parse(argv):
    if not argv: raise UsageError("missing_command")
    cmd=ALIASES.get(argv[0],argv[0]); args=argv[1:]
    if cmd=="pick" or (cmd=="delete" and any(a in CONFIRM for a in args)):
        return "blocked", None
    if cmd in ("--help","-h","help") and not args: return "help",None
    if cmd=="offline": return cmd,args
    if cmd in ("search","delete"):
        title=" ".join(args).strip()
        if not title or len(title)>512 or any(ord(c)<32 for c in title) or any(a.startswith("--") for a in args):
            raise UsageError("invalid_title_or_option")
        return cmd,{"action":cmd,"arg":title,"confirm":False}
    if cmd=="report":
        if not args: return cmd,[]
        if len(args)==2 and args[0]=="--days" and re.fullmatch(r"[0-9]{1,3}",args[1]) and 1<=int(args[1])<=366:
            return cmd,["--days",str(int(args[1]))]
        raise UsageError("invalid_report_days")
    raise UsageError("unknown_command")

def config():
    client_home = Path(os.environ.get("FT_CLIENT_HOME") or (Path.home() / ".cmcc-theater")).expanduser()
    path = Path(os.environ.get("FT_CLIENT_CONFIG") or (client_home / "config" / "client-ops.json")).expanduser()
    try: c = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError): raise UsageError("invalid_local_config")
    if not isinstance(c, dict): raise UsageError("invalid_local_config")
    host = str(os.environ.get("FT_NAS_SSH_TARGET") or c.get("nas_user_host") or "")
    port = str(os.environ.get("FT_NAS_SSH_PORT") or c.get("nas_ssh_port") or "22")
    remote = str(os.environ.get("FT_BASE_DIR") or c.get("casx_dir") or "/opt/cmcc-theater")
    key = str(Path(os.environ.get("FT_NAS_SSH_KEY") or c.get("nas_ssh_key") or (Path.home() / ".ssh/id_ed25519")).expanduser())
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", host) or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise UsageError("invalid_ssh_config: set FT_NAS_SSH_TARGET or configure client-ops.json")
    if not remote.startswith("/") or not key.startswith("/") or any(ord(ch) < 32 for ch in remote + key):
        raise UsageError("invalid_ssh_config")
    return host, port, remote, key

def transport(command, payload):
    p=subprocess.Popen(command,stdin=subprocess.PIPE,start_new_session=True)
    try:
        p.communicate(input=payload,timeout=180)
        return p.returncode
    except (subprocess.TimeoutExpired,KeyboardInterrupt):
        try:
            os.killpg(p.pid,signal.SIGTERM)
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid,signal.SIGKILL); p.wait(timeout=5)
        except ProcessLookupError: pass
        print("SSH deadline/cancellation: result unknown; query before retrying changes",file=sys.stderr)
        return 124

def main(argv=None, sender=None):
    try:
        cmd,data=parse(list(sys.argv[1:] if argv is None else argv))
        if cmd=="blocked":
            print("C01_BLOCKED: authenticated request/actor/session/expiry/target binding is not verified; no SSH or change submitted",file=sys.stderr)
            return 78
        if cmd=="help": print(HELP); return 0
        if cmd=="offline":
            import ft_offline_plan
            return ft_offline_plan.main(data)
        host,port,remote,key=config()
        if cmd=="report":
            tail="scripts/ft_weekly_report.py --stdout"+(" "+shlex.join(data) if data else "")
            payload=None
        else:
            tail="scripts/ft_feishu_vod.py --stdin-json"
            payload=(json.dumps(data,ensure_ascii=False)+"\n").encode()
        remote_cmd="cd -- "+shlex.quote(remote)+" && PYTHONUTF8=1 /usr/bin/python3 "+tail
        command=["/usr/bin/ssh","-i",key,"-o","BatchMode=yes","-o","IdentitiesOnly=yes","-o","ConnectTimeout=15","-o","ServerAliveInterval=15","-o","ServerAliveCountMax=3","-p",port,host,remote_cmd]
        return (sender or transport)(command,payload)
    except (UsageError,OSError) as exc:
        print("ft-vod: "+(str(exc) if isinstance(exc,UsageError) else type(exc).__name__),file=sys.stderr)
        return 2

if __name__=="__main__": raise SystemExit(main())
