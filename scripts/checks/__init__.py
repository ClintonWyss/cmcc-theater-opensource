#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modular healthcheck subpackage (55 checks split by domain)."""
import json
import sqlite3
import subprocess


class CountedVerdict(str):
    """Display text carrying an independent, current issue count.

    A str subclass preserves existing collectors and JSON output unchanged.
    Resolved/acknowledged entries must be excluded by the producing check.
    """

    def __new__(cls, text, issue_count):
        if isinstance(issue_count, bool) or not isinstance(issue_count, int) or issue_count < 0:
            raise ValueError("issue_count must be a non-negative integer")
        obj = super().__new__(cls, text)
        obj.issue_count = issue_count
        return obj


class HealthContext:
    """Shared read-only context passed to modular healthcheck runners."""

    def __init__(
        self,
        *,
        proj,
        strm,
        db,
        ol,
        casx,
        snap,
        add,
        in_morning_pipe=False,
        queue_limit=1800,
        recovery_limit=3600,
    ):
        self.proj = proj
        self.strm = strm
        self.db = db
        self.ol = ol
        self.casx = casx
        self.snap = snap
        self.add = add
        self.in_morning_pipe = in_morning_pipe
        self.queue_limit = queue_limit
        self.recovery_limit = recovery_limit

    def load_json(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def sh(self, cmd, t=120):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
            return (p.stdout or "") + (p.stderr or "")
        except Exception as e:
            return "ERR " + str(e)[:100]

    def ro_conn(self):
        c = sqlite3.connect("file:%s?mode=ro" % self.db, uri=True, timeout=20)
        c.row_factory = sqlite3.Row
        return c
