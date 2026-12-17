"""Bounded cleanup for child sessions, including descendants after leader exit."""
import os
import signal
import subprocess
import time


def group_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def terminate_process_groups(procs, grace=2.5):
    """All supplied processes must have been started with start_new_session=True.

    Popen.wait() reaps only the group leader. The remaining group still needs
    SIGKILL when a descendant ignores SIGTERM, even if that leader has exited.
    A common deadline keeps parallel-stage shutdown within the outer grace.
    """
    procs = list({p.pid: p for p in procs if p is not None}.values())
    for proc in procs:
        _signal_group(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace))
    while procs:
        for proc in procs:
            proc.poll()  # reap leaders while checking their whole groups
        remaining = [proc for proc in procs if group_exists(proc.pid)]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    for proc in procs:
        if group_exists(proc.pid):
            _signal_group(proc.pid, signal.SIGKILL)
    for proc in procs:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
