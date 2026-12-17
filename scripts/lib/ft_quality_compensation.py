"""Durable fail-closed exclusion compensation; never auto-PATCH a rollback.

Records are written and fsynced BEFORE each remote mutation. A nonterminal
record prevents later applies. Operators must reconcile remote deletion outcome
and concurrent task edits under separate authorization; this module never
restores a pattern with a racy GET-then-PATCH rollback.
"""
import json
import os
import time
import uuid
from pathlib import Path

TERMINAL = {"committed", "cancelled"}

def require_clean_journal(directory):
    directory = Path(directory)
    if not directory.exists():
        return
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text())
        except Exception as exc:
            raise RuntimeError("unreadable compensation journal; apply blocked") from exc
        if record.get("status") not in TERMINAL:
            raise RuntimeError("unresolved compensation journal; apply blocked")

class ExclusionTransaction:
    def __init__(self, plan, journal_dir):
        require_clean_journal(journal_dir)
        self.directory = Path(journal_dir)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Some NAS ACL layers may replace mkdir's requested mode with inherited 0750.
        self.directory.chmod(0o700)
        self.path = self.directory / (uuid.uuid4().hex + ".json")
        self.record = {"version": 1, "status": "prepared", "phase": "before_patch",
                       "plan": [dict(x) for x in plan], "attempted_task_ids": [],
                       "verified_task_ids": [], "automatic_rollback": False}
        self._save()

    def _save(self):
        self.record["updated_at"] = time.time()
        temporary = self.path.with_suffix(".tmp")
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.record, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            fd = None
            os.replace(str(temporary), str(self.path))
            dfd = os.open(str(self.directory), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def defer(self, reason):
        if self.record["status"] in TERMINAL:
            return
        self.record["status"] = "compensation_required"
        self.record["reason"] = str(reason)[:120]
        self.record["recovery_policy"] = "manual_reconcile_no_blind_restore_no_delete_retry"
        self._save()

    def apply(self, client, deadline=None):
        # REWORK1_R5_7C_RESUME: no verified server-side atomic precondition.
        # Fail closed before client I/O; do not overwrite concurrent task edits.
        raise RuntimeError("TASK_RULE_WRITES_DISABLED_UNTIL_ATOMIC_PRECONDITION_VERIFIED")
        def remaining():
            value = 20 if deadline is None else deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError("exclusion deadline reached")
            return min(20, value)
        try:
            for item in self.record["plan"]:
                endpoint = "/tasks/%s" % item["task_id"]
                status, task = client.request("GET", endpoint, timeout=remaining())
                if status != 200 or not isinstance(task, dict) or str(task.get("pattern") or "") != item["old"]:
                    raise ValueError("task changed before patch")
                self.record["status"] = "patch_intent"
                self.record["phase"] = "patch_outcome_may_be_unknown"
                self.record["attempted_task_ids"].append(item["task_id"])
                self._save()
                status, _ = client.request("PATCH", endpoint, {"pattern": item["new"]}, timeout=remaining())
                if status != 200:
                    raise ValueError("task patch not confirmed")
                status, task = client.request("GET", endpoint, timeout=remaining())
                if status != 200 or not isinstance(task, dict) or task.get("pattern") != item["new"]:
                    raise ValueError("task patch verification failed")
                self.record["verified_task_ids"].append(item["task_id"])
                self.record["phase"] = "patch_verified"
                self._save()
            self.record["status"] = "applied"
            self._save()
            return True
        except Exception as exc:
            self.defer(type(exc).__name__)
            raise

    def delete_intent(self):
        if self.record["status"] != "applied":
            raise RuntimeError("exclusions not fully applied")
        self.record["status"] = "delete_intent"
        self.record["phase"] = "deletion_outcome_may_be_unknown"
        self._save()

    def commit(self):
        if self.record["status"] != "delete_intent":
            raise RuntimeError("missing durable delete intent")
        self.record["status"] = "committed"
        self.record["phase"] = "remote_delete_confirmed"
        self._save()
