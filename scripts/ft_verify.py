#!/usr/bin/env python3
"""One-command deterministic verification CLI for cmcc-theater-opensource.

Stages:
  1. contract_lint  : SyntaxWarning + private-path + secret + zero-emoji gate
  2. shell_syntax   : bash -n on all tracked shell scripts
  3. unit_tests     : python -m unittest discover -s tests
  4. frontend_build : npm run build (tsc + vite build) in web/frontend
  5. demo_api_smoke : in-process FastAPI Demo API auth/masking/action smoke
  6. playwright_e2e : optional (--with-e2e) full headless Chromium E2E & zero-emoji DOM check

Exit codes follow docs/SYSTEM_CONTRACT.md: 0=ok, 1=failed.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _pick_python() -> str:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.is_file() else sys.executable


def _run_stage(name: str, fn) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        ok, detail = fn()
    except Exception as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    return {
        "stage": name,
        "ok": bool(ok),
        "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        "detail": str(detail),
    }


def stage_contract_lint(py: str) -> tuple[bool, str]:
    p = subprocess.run(
        [py, "-W", "error::SyntaxWarning", str(REPO_ROOT / "scripts" / "ft_contract_lint.py")],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    out = (p.stdout + p.stderr).strip()
    return p.returncode == 0, out.splitlines()[-1] if out else f"rc={p.returncode}"


def stage_shell_syntax() -> tuple[bool, str]:
    ls = subprocess.run(
        ["git", "ls-files", "*.sh", "scripts/git-hooks/pre-commit"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=15,
    )
    files = [ln.strip() for ln in ls.stdout.splitlines() if ln.strip() and (REPO_ROOT / ln.strip()).is_file()]
    for rel in files:
        p = subprocess.run(["bash", "-n", rel], cwd=REPO_ROOT, capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            return False, f"bash -n failed on {rel}: {p.stderr.strip()}"
    return True, f"bash -n passed for {len(files)} shell scripts"


def stage_unit_tests(py: str) -> tuple[bool, str]:
    p = subprocess.run(
        [py, "-B", "-m", "unittest", "discover", "-s", "tests"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    combined = (p.stdout + "\n" + p.stderr).strip().splitlines()
    summary = next((ln for ln in reversed(combined) if ln.startswith("Ran ")), combined[-1] if combined else f"rc={p.returncode}")
    if p.returncode != 0:
        tail = " | ".join(combined[-6:])
        return False, f"{summary} :: {tail}"
    return True, f"{summary} OK"


def stage_frontend_build() -> tuple[bool, str]:
    npm = shutil.which("npm")
    fe_dir = REPO_ROOT / "web" / "frontend"
    if not npm or not (fe_dir / "node_modules").is_dir():
        return False, "npm or web/frontend/node_modules missing (run npm ci or pass --skip-frontend)"
    p = subprocess.run([npm, "run", "build"], cwd=fe_dir, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        return False, ((p.stdout + "\n" + p.stderr).strip().splitlines()[-4:])
    dist_index = REPO_ROOT / "web" / "dist" / "index.html"
    dist_ok = dist_index.is_file()
    return dist_ok, "tsc + vite build OK (web/dist/index.html present)" if dist_ok else "web/dist/index.html missing"


def stage_demo_api_smoke(py: str) -> tuple[bool, str]:
    code = r"""
import os, sys
os.environ["FT_WEB_DEMO_MODE"] = "true"
from fastapi.testclient import TestClient
from web.backend.main import app
from web.backend.auth import DEMO_DEFAULT_PASSWORD

c = TestClient(app)
r_h = c.get("/api/health")
assert r_h.status_code == 200 and r_h.json().get("mode") == "demo", r_h.text
r_root = c.get("/")
assert r_root.status_code == 200 and 'id="root"' in r_root.text
assert c.get("/api/overview").status_code == 401
assert c.post("/api/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
r_ok = c.post("/api/auth/login", json={"username": "admin", "password": DEMO_DEFAULT_PASSWORD})
assert r_ok.status_code == 200, r_ok.text
for ep in ("/api/overview", "/api/media", "/api/health-jobs", "/api/config"):
    r = c.get(ep)
    assert r.status_code == 200, (ep, r.status_code)
cfg_txt = c.get("/api/config").text
assert "demo_configured_tmdb_key" not in cfg_txt, "Secret leaked in /api/config!"
r_hc = c.post("/api/actions/healthcheck")
assert r_hc.status_code == 200 and r_hc.json().get("rc") in (0, 2), r_hc.text
r_ng = c.post("/api/actions/render-nginx")
assert r_ng.status_code == 200 and r_ng.json().get("rc") == 0, r_ng.text
print("10/10 demo API smoke assertions OK (health, SPA, 401 gate, auth, 4 data routes, masking, healthcheck, nginx)")
"""
    p = subprocess.run([py, "-B", "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    out = (p.stdout + p.stderr).strip()
    return p.returncode == 0, out.splitlines()[-1] if out else f"rc={p.returncode}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def stage_playwright_e2e(py: str) -> tuple[bool, str]:
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, FT_WEB_DEMO_MODE="true", FT_E2E_URL=url)
    srv = subprocess.Popen(
        [py, "-m", "uvicorn", "web.backend.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=REPO_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(url + "/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.25)
        if not ready:
            return False, f"Demo server failed to bind {url}"
        with tempfile.TemporaryDirectory(prefix="ft-e2e-shots-") as td:
            e2e_env = dict(env, FT_E2E_SCREENSHOT_DIR=td)
            p = subprocess.run(
                [py, "-B", str(REPO_ROOT / "web" / "e2e" / "verify_and_capture.py")],
                cwd=REPO_ROOT, env=e2e_env, capture_output=True, text=True, timeout=120,
            )
            out = (p.stdout + "\n" + p.stderr).strip().splitlines()
            if p.returncode != 0:
                return False, " | ".join(out[-6:])
            shots = len(list(pathlib.Path(td).glob("*.png")))
            return True, f"Playwright E2E OK (0 console/page/5xx/emoji errors, {shots} temp PNGs verified)"
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary")
    ap.add_argument("--skip-frontend", action="store_true", help="Skip npm run build")
    ap.add_argument("--with-e2e", action="store_true", help="Run full headless Playwright E2E against ephemeral demo server")
    args = ap.parse_args(argv)

    py = _pick_python()
    stages = [
        ("contract_lint", lambda: stage_contract_lint(py)),
        ("shell_syntax", stage_shell_syntax),
        ("unit_tests", lambda: stage_unit_tests(py)),
    ]
    if not args.skip_frontend:
        stages.append(("frontend_build", stage_frontend_build))
    stages.append(("demo_api_smoke", lambda: stage_demo_api_smoke(py)))
    if args.with_e2e:
        stages.append(("playwright_e2e", lambda: stage_playwright_e2e(py)))

    t_all = time.monotonic()
    results = [_run_stage(name, fn) for name, fn in stages]
    all_ok = all(r["ok"] for r in results)
    report = {
        "ok": all_ok,
        "total_duration_ms": round((time.monotonic() - t_all) * 1000, 1),
        "passed": sum(1 for r in results if r["ok"]),
        "total": len(results),
        "stages": results,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for r in results:
            tag = "PASS" if r["ok"] else "FAIL"
            print(f"[{tag}] {r['stage']:<15} ({r['duration_ms']:>7.1f} ms)  {r['detail']}")
        print(f"Summary: {report['passed']}/{report['total']} stages passed in {report['total_duration_ms']:.1f} ms")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
