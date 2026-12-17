#!/usr/bin/env python3
"""Trim bloated CASX log/out/jsonl files (>5MB) cleanly, keeping the most recent 2500 lines.

2026-12-02 加固：
- 改用文件尾部逆向分块读取，彻底杜绝异常日志暴涨时 f.readlines() 整文件读入引发 OOM；
- 容器 nginx 日志轮转升级为原生 mv + nginx -s reopen（消除 copytruncate 并发丢行窗口）并校验返回码；
- PanSou 容器内 copytruncate 增加返回码校验与错误输出。
"""
import glob
import os
import subprocess
import sys

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_BYTES = 5 * 1024 * 1024
KEEP_LINES = 2500


def read_tail_lines(path, keep_lines=KEEP_LINES, chunk_size=65536):
    """逆向分块读取文件末尾 keep_lines 行，内存占用严格有界。"""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        chunks = []
        newlines = 0
        while pos > 0 and newlines <= keep_lines:
            step = min(chunk_size, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step)
            chunks.append(buf)
            newlines += buf.count(b"\n")
    data = b"".join(reversed(chunks))
    lines = data.splitlines(keepends=True)
    return lines[-keep_lines:] if len(lines) > keep_lines else lines


def trim_file(path, copytruncate=False, max_bytes=None, keep_lines=None):
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    keep_lines = KEEP_LINES if keep_lines is None else keep_lines
    try:
        sz = os.path.getsize(path)
    except OSError:
        return 0
    if sz <= max_bytes:
        return 0
    tail = read_tail_lines(path, keep_lines=keep_lines)
    if copytruncate:
        with open(path, "r+b") as f:
            f.seek(0)
            f.writelines(tail)
            f.truncate()
        return max(0, sz - os.path.getsize(path))
    tmp = f"{path}.trim.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.writelines(tail)
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, path)
    return max(0, sz - os.path.getsize(path))


def trim_nginx_audit_log():
    """采用先 mv + nginx -s reopen，再截取 .prev 尾部的严格无损轮转，杜绝 reopen 前写旧 inode 丢行。"""
    try:
        p = subprocess.run(
            ["docker", "exec", "cloud-auto-save-x", "sh", "-c",
             "rotated=0; rot_list=\"\"; for f in /var/log/nginx/public-audit.log /var/log/nginx/access.log /var/log/nginx/error.log; do "
             "[ -f \"$f\" ] && [ $(wc -c < \"$f\") -gt 5242880 ] || continue; "
             "mv -f \"$f\" \"$f.rot\" && : > \"$f\" && rot_list=\"$rot_list $f\" && rotated=1; "
             "done; if [ \"$rotated\" = \"1\" ]; then nginx -s reopen && sleep 0.5 && "
             "for f in $rot_list; do tail -n 2500 \"$f.rot\" > \"$f.prev.tmp\" && mv -f \"$f.prev.tmp\" \"$f.prev\" && rm -f \"$f.rot\"; done; fi; "
             "echo rotated=$rotated"],
            capture_output=True, text=True, timeout=25,
        )
        if isinstance(p.returncode, int) and p.returncode != 0:
            print(f"ft_log_trim: nginx rotate rc={p.returncode} err={(p.stderr or p.stdout or '')[:160]}", file=sys.stderr)
            return False
        return True
    except Exception as e:
        print(f"ft_log_trim: nginx rotate exc={type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
        return False


def trim_pansou_logs():
    # pansou 容器以 root 写 0700 日志（O_APPEND），容器内安全 copytruncate 并校验返回码
    try:
        p = subprocess.run(
            ["docker", "exec", "pansou", "sh", "-c",
             "rotated=0; for f in /app/data/logs/backend/pansou.log /app/data/logs/nginx/access.log /app/data/logs/nginx/error.log; do "
             "[ -f \"$f\" ] && [ $(wc -c < \"$f\") -gt 5242880 ] || continue; "
             "tail -n 2500 \"$f\" > \"$f.tmp\" && cat \"$f.tmp\" > \"$f\" && rm -f \"$f.tmp\" && rotated=1; "
             "done; echo rotated=$rotated"],
            capture_output=True, text=True, timeout=25,
        )
        if isinstance(p.returncode, int) and p.returncode != 0:
            print(f"ft_log_trim: pansou rotate rc={p.returncode} err={(p.stderr or p.stdout or '')[:160]}", file=sys.stderr)
            return False
        return True
    except Exception as e:
        print(f"ft_log_trim: pansou rotate exc={type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
        return False


def main():
    candidates = (
        glob.glob(os.path.join(PROJ, "*.log"))
        + glob.glob(os.path.join(PROJ, "*.out"))
        + glob.glob(os.path.join(PROJ, "_fill", "*.log"))
        + [
            os.path.join(PROJ, "_fill", "autoheal_history.jsonl"),
        ]
    )
    saved = 0
    trimmed = []
    for p in sorted(set(candidates)):
        delta = trim_file(p, copytruncate=False)
        if delta > 0:
            saved += delta
            trimmed.append((os.path.relpath(p, PROJ), delta))
    # 容器持续打开的 stderr 日志（已核实 O_APPEND）必须 copytruncate，不能换 inode
    stderr_log = os.path.join(PROJ, "data", "dl302-stderr.log")
    if os.path.exists(stderr_log):
        try:
            delta = trim_file(stderr_log, copytruncate=True)
            if delta > 0:
                saved += delta
                trimmed.append((os.path.relpath(stderr_log, PROJ), delta))
        except OSError:
            pass
    ng_ok = trim_nginx_audit_log()
    ps_ok = trim_pansou_logs()
    jobs_pruned = 0
    try:
        import ft_job
        jobs_pruned = ft_job.prune_old_runs()
    except Exception:
        pass
    print(f"ft_log_trim: trimmed={len(trimmed)} saved={saved/1048576.0:.2f}MB nginx_ok={ng_ok} pansou_ok={ps_ok} jobs_pruned={jobs_pruned} items={trimmed}")
    return 0 if (ng_ok and ps_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
