#!/usr/bin/env python3
"""Static contracts for Docker multi-arch builds, Compose hardening & CI workflow."""
from __future__ import annotations

import pathlib
import re
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKER_DIR = REPO_ROOT / "docker"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
DOCKERIGNORE_PATH = REPO_ROOT / ".dockerignore"
COMPOSE_FILES = sorted(DOCKER_DIR.glob("docker-compose*.yml"))
DOCKERFILES = {
    "web": DOCKER_DIR / "web" / "Dockerfile",
    "worker": DOCKER_DIR / "worker" / "Dockerfile",
}


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _load_yaml(path: pathlib.Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise AssertionError(f"{path.relative_to(REPO_ROOT)} must be a YAML mapping")
    return doc


def _job_steps(doc: dict, job_name: str) -> list[dict]:
    jobs = doc.get("jobs") or {}
    if job_name not in jobs:
        raise AssertionError(f"missing CI job: {job_name}")
    steps = jobs[job_name].get("steps") or []
    if not isinstance(steps, list):
        raise AssertionError(f"CI job {job_name} steps must be a list")
    return steps


def _run_text(steps: list[dict]) -> str:
    return "\n".join(str(step.get("run", "")) for step in steps)


def _uses_list(steps: list[dict]) -> list[str]:
    return [str(step["uses"]) for step in steps if step.get("uses")]


def _dockerfile_instructions(path: pathlib.Path) -> list[str]:
    """Join line continuations and drop comments/blank lines from a Dockerfile."""
    instructions: list[str] = []
    pending = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.split(" #", 1)[0].rstrip() if " #" in line else line
        if pending:
            line = f"{pending} {line}"
            pending = ""
        if line.endswith("\\"):
            pending = line[:-1].rstrip()
            continue
        instructions.append(line)
    if pending:
        instructions.append(pending)
    return instructions


def _final_stage_instructions(path: pathlib.Path) -> list[str]:
    instructions = _dockerfile_instructions(path)
    from_indices = [i for i, ins in enumerate(instructions) if ins.upper().startswith("FROM ")]
    if not from_indices:
        raise AssertionError(f"no FROM instruction in {path.relative_to(REPO_ROOT)}")
    return instructions[from_indices[-1]:]


def _service_env_map(cfg: dict) -> dict[str, str]:
    env = cfg.get("environment")
    result: dict[str, str] = {}
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    for item in _as_list(env):
        if isinstance(item, str) and "=" in item:
            key, value = item.split("=", 1)
            result[key] = value
    return result


class TestCiWorkflowContracts(unittest.TestCase):
    def test_ci_workflow_is_valid_yaml_with_safe_permissions_and_triggers(self):
        text = WORKFLOW_PATH.read_text(encoding="utf-8")
        doc = _load_yaml(WORKFLOW_PATH)
        triggers = doc.get("on") if "on" in doc else doc.get(True)
        self.assertIsInstance(triggers, dict)
        for trigger in ("push", "pull_request", "workflow_dispatch"):
            self.assertIn(trigger, triggers, f"missing workflow trigger: {trigger}")
        self.assertEqual(doc.get("permissions", {}).get("contents"), "read")
        dumped_permissions = yaml.safe_dump(doc.get("permissions") or {})
        self.assertNotIn("write", dumped_permissions)
        self.assertIn("concurrency", doc)
        self.assertIn("jobs", doc)
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("write-all", text)

    def test_ci_preserves_unit_security_and_single_arch_smoke_checks(self):
        doc = _load_yaml(WORKFLOW_PATH)
        unit_steps = _job_steps(doc, "unit-and-security-checks")
        unit_uses = _uses_list(unit_steps)
        unit_run = _run_text(unit_steps)

        for action in ("actions/checkout@v4", "actions/setup-python@v5", "actions/setup-node@v4"):
            self.assertIn(action, unit_uses)
        self.assertIn("pytest pyyaml", unit_run)
        self.assertIn("python -m unittest discover -s tests", unit_run)
        self.assertIn("pytest -q tests", unit_run)
        self.assertIn("npm run build", unit_run)
        self.assertIn("ft_contract_lint.py", unit_run)
        self.assertIn("ft_import_smoke.py", unit_run)
        self.assertIn("Verify zero secret patterns in tracked files", yaml.safe_dump(doc))
        self.assertIn("skipped=[1-9]", unit_run)

        smoke_steps = _job_steps(doc, "docker-build-smoke")
        smoke_run = _run_text(smoke_steps)
        self.assertIn("docker build -f docker/worker/Dockerfile", smoke_run)
        self.assertIn("docker build -f docker/web/Dockerfile", smoke_run)
        self.assertIn("docker/docker-compose.yml config -q", smoke_run)
        self.assertIn("docker/docker-compose.playback-pilot.yml config -q", smoke_run)
        self.assertIn("docker/docker-compose.multidrive.yml config -q", smoke_run)
        self.assertIn("--env-file .env.example", smoke_run)
        self.assertIn("FT_WEB_DEMO_MODE=true", smoke_run)
        self.assertIn("/api/health", smoke_run)

    def test_ci_multiarch_job_uses_official_qemu_buildx_actions_without_push(self):
        doc = _load_yaml(WORKFLOW_PATH)
        steps = _job_steps(doc, "docker-multiarch-build")
        uses = _uses_list(steps)
        self.assertTrue(any(u.startswith("docker/setup-qemu-action@") for u in uses), uses)
        self.assertTrue(any(u.startswith("docker/setup-buildx-action@") for u in uses), uses)
        self.assertTrue(any(u.startswith("docker/build-push-action@") for u in uses), uses)
        self.assertFalse(any("docker/login-action" in u for u in uses), uses)

        qemu_steps = [s for s in steps if str(s.get("uses", "")).startswith("docker/setup-qemu-action@")]
        qemu_platforms = str((qemu_steps[0].get("with") or {}).get("platforms", ""))
        self.assertIn("arm64", qemu_platforms)

        build_steps = [s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@")]
        self.assertEqual(len(build_steps), 1)
        build_with = build_steps[0].get("with") or {}
        self.assertEqual(str(build_with.get("context")), ".")
        self.assertIs(build_with.get("push"), False)
        self.assertIsNot(build_with.get("load", False), True)
        platforms = {p.strip() for p in str(build_with.get("platforms", "")).split(",") if p.strip()}
        self.assertEqual(platforms, {"linux/amd64", "linux/arm64"})
        self.assertIn("matrix.dockerfile", str(build_with.get("file", "")))

        job = doc["jobs"]["docker-multiarch-build"]
        matrix = job.get("strategy", {}).get("matrix", {})
        entries = matrix.get("include") or []
        dockerfiles = {str(item.get("dockerfile")) for item in entries}
        images = {str(item.get("image")) for item in entries}
        self.assertEqual(
            dockerfiles,
            {"docker/web/Dockerfile", "docker/worker/Dockerfile"},
        )
        self.assertEqual(images, {"ft-web", "ft-worker"})

        job_dump = yaml.safe_dump(job)
        for forbidden in ("docker/login-action", "pull_request_target", "secrets."):
            self.assertNotIn(forbidden, job_dump)

    def test_ci_has_no_hardcoded_secret_patterns_or_event_injection(self):
        text = WORKFLOW_PATH.read_text(encoding="utf-8")
        secret_re = re.compile(
            "("
            + "|".join(
                [
                    "gh" + r"p_[A-Za-z0-9]{20,}",
                    "git" + r"hub_pat_[A-Za-z0-9_]{20,}",
                    "s" + r"k-[A-Za-z0-9]{20,}",
                    "AK" + r"IA[0-9A-Z]{16}",
                    "-----BEG" + r"IN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
                    r"open\.feishu\.cn" + r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+",
                    r"api\.telegram\.org" + r"/bot\d+:[A-Za-z0-9_-]+",
                    r"\boc_" + r"[0-9a-f]{24,}\b",
                ]
            )
            + ")"
        )
        hits = [
            f"ci.yml:{idx}"
            for idx, line in enumerate(text.splitlines(), 1)
            if secret_re.search(line)
        ]
        self.assertEqual(hits, [], f"potential hardcoded secret patterns in CI: {hits}")
        self.assertNotIn("${{ github.event.", text)
        self.assertNotIn("secrets.", text)

    def test_ci_auto_runs_all_test_files_including_docker_multiarch_suite(self):
        doc = _load_yaml(WORKFLOW_PATH)
        unit_run = _run_text(_job_steps(doc, "unit-and-security-checks"))
        self.assertIn("unittest discover -s tests", unit_run)
        self.assertIn("pytest -q tests", unit_run)

        test_files = sorted((REPO_ROOT / "tests").glob("test_*.py"))
        self.assertIn(REPO_ROOT / "tests" / "test_docker_multiarch_ci.py", test_files)
        self.assertTrue(test_files, "no tests/test_*.py files found")


class TestComposeContracts(unittest.TestCase):
    def test_compose_files_are_valid_yaml_with_services_builds_and_networks(self):
        self.assertGreaterEqual(len(COMPOSE_FILES), 3)
        for path in COMPOSE_FILES:
            doc = _load_yaml(path)
            services = doc.get("services")
            self.assertIsInstance(services, dict)
            self.assertTrue(services, f"{path.name} has no services")
            self.assertTrue(doc.get("name"), f"{path.name} missing top-level name")
            self.assertIsInstance(doc.get("networks"), dict)
            for svc, cfg in services.items():
                self.assertIsInstance(cfg, dict, f"{path.name}:{svc}")
                build = cfg.get("build")
                if build:
                    context = (path.parent / str(build.get("context", "."))).resolve()
                    self.assertEqual(context, REPO_ROOT, f"{path.name}:{svc} build context")
                    dockerfile = context / str(build.get("dockerfile"))
                    self.assertTrue(dockerfile.is_file(), f"missing build dockerfile: {dockerfile}")

        main = _load_yaml(DOCKER_DIR / "docker-compose.yml")
        for svc in ("cloud-auto-save-x", "ft-webdav", "openlist", "pansou", "ft-web", "ft-worker"):
            self.assertIn(svc, main["services"])
        self.assertIn("ft-multidrive-gateway", _load_yaml(DOCKER_DIR / "docker-compose.multidrive.yml")["services"])
        self.assertIn("ft-playback-pilot", _load_yaml(DOCKER_DIR / "docker-compose.playback-pilot.yml")["services"])

    def test_compose_env_vars_all_exist_in_env_example(self):
        env_keys = set(re.findall(r"^([A-Za-z_][A-Za-z0-9_]*)=", ENV_EXAMPLE_PATH.read_text(encoding="utf-8"), re.M))
        self.assertGreaterEqual(len(env_keys), 50)
        for path in COMPOSE_FILES:
            text = path.read_text(encoding="utf-8")
            refs = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)", text))
            refs |= set(re.findall(r"(?<!\$)\$([A-Za-z_][A-Za-z0-9_]*)", text))
            self.assertTrue(refs, f"{path.name} has no env references?")
            missing = sorted(refs - env_keys)
            self.assertEqual(missing, [], f"{path.name} references vars absent from .env.example: {missing}")

    def test_compose_has_no_sensitive_host_paths_or_privileged_escapes(self):
        for path in COMPOSE_FILES:
            text = path.read_text(encoding="utf-8")
            for forbidden in ("/Users/", "/vol1/", "docker.sock", "privileged: true"):
                self.assertNotIn(forbidden, text, f"{path.name} contains forbidden {forbidden}")
            doc = _load_yaml(path)
            for svc, cfg in (doc.get("services") or {}).items():
                if cfg.get("network_mode") == "host":
                    self.assertEqual(svc, "lucky", f"{path.name}:{svc} uses host networking")
                    self.assertIn("edge", _as_list(cfg.get("profiles")))
                user = cfg.get("user")
                if user is not None:
                    user_str = str(user)
                    self.assertNotIn(user_str, {"root", "0", "0:0"}, f"{path.name}:{svc} runs as root")
                    self.assertFalse(user_str.startswith("0:"), f"{path.name}:{svc} runs as root")

    def test_compose_ports_default_to_loopback_binding_without_collisions(self):
        main = _load_yaml(DOCKER_DIR / "docker-compose.yml")
        port_bearing = 0
        for lan_ip in ("127.0.0.1", "192.0.2.10"):
            seen = {}
            for svc, cfg in main["services"].items():
                for raw_port in _as_list(cfg.get("ports")):
                    port = str(raw_port)
                    self.assertNotIn("0.0.0.0", port)
                    rendered = re.sub(r"\$\{FT_HOST_LAN_IP:-[^}]*\}", lan_ip, port)
                    rendered = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-([^}]*)\}", r"\1", rendered)
                    self.assertTrue(
                        rendered.startswith("127.0.0.1:") or rendered.startswith("192.0.2.10:"),
                        f"{svc} port is not host-IP bound: {port} -> {rendered}",
                    )
                    parts = rendered.split(":")
                    self.assertEqual(len(parts), 3, f"unexpected port mapping format: {rendered}")
                    key = (parts[0], parts[1])
                    self.assertNotIn(key, seen, f"duplicate host binding {key}: {seen.get(key)} vs {svc}")
                    seen[key] = svc
                    port_bearing += 1
        self.assertGreaterEqual(port_bearing, 10)

        for path in COMPOSE_FILES:
            doc = _load_yaml(path)
            for svc, cfg in (doc.get("services") or {}).items():
                if path.name != "docker-compose.yml":
                    self.assertFalse(cfg.get("ports"), f"{path.name}:{svc} should not publish host ports")
                for raw_port in _as_list(cfg.get("ports")):
                    self.assertIn("127.0.0.1", str(raw_port), f"{path.name}:{svc} not loopback-bound")

    def test_compose_services_apply_capability_and_privilege_hardening(self):
        for path in COMPOSE_FILES:
            doc = _load_yaml(path)
            for svc, cfg in (doc.get("services") or {}).items():
                cap_drop = [str(x).upper() for x in _as_list(cfg.get("cap_drop"))]
                self.assertIn("ALL", cap_drop, f"{path.name}:{svc} missing cap_drop ALL")
                security_opt = [str(x) for x in _as_list(cfg.get("security_opt"))]
                self.assertIn("no-new-privileges:true", security_opt, f"{path.name}:{svc}")
                self.assertFalse(cfg.get("privileged"), f"{path.name}:{svc} privileged")

        for name in ("docker-compose.multidrive.yml", "docker-compose.playback-pilot.yml"):
            doc = _load_yaml(DOCKER_DIR / name)
            for svc, cfg in doc["services"].items():
                self.assertIs(cfg.get("read_only"), True, f"{name}:{svc} should be read_only")
                self.assertTrue(str(cfg.get("user", "")).startswith("${PUID:-1000}:${PGID:-1000}"))

        main = _load_yaml(DOCKER_DIR / "docker-compose.yml")
        for svc in ("ft-web", "ft-worker", "ft-webdav"):
            self.assertTrue(str(main["services"][svc].get("user", "")).startswith("${PUID:-1000}:${PGID:-1000}"))

    def test_compose_readonly_mounts_for_scripts_configs_and_media(self):
        markers = (
            ":/opt/ft/scripts",
            ":/etc/nginx",
            ":/strm_pub",
            ":/app/configs/nginx",
            ":/app/ft_policy.json",
            ":/app/strm_raw",
            ":/run/gw",
            ":/data",
        )
        checked = 0
        for path in COMPOSE_FILES:
            doc = _load_yaml(path)
            for svc, cfg in (doc.get("services") or {}).items():
                for raw_volume in _as_list(cfg.get("volumes")):
                    volume = str(raw_volume)
                    for marker in markers:
                        if marker in volume:
                            self.assertTrue(
                                volume.endswith(":ro"),
                                f"{path.name}:{svc} expected read-only mount for {volume}",
                            )
                            checked += 1
        self.assertGreaterEqual(checked, 10)
        main_text = (DOCKER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("../_fill:/app/_fill:rw", main_text)
        self.assertIn("../.env:/app/.env:rw", main_text)

    def test_compose_ft_web_worker_healthchecks_and_secret_defaults(self):
        main = _load_yaml(DOCKER_DIR / "docker-compose.yml")
        web = main["services"]["ft-web"]
        worker = main["services"]["ft-worker"]

        web_health = yaml.safe_dump(web.get("healthcheck") or {})
        self.assertIn("/api/health", web_health)
        self.assertIn("interval", web_health)
        worker_health = yaml.safe_dump(worker.get("healthcheck") or {})
        self.assertIn("ft_worker.py", worker_health)
        self.assertIn("--health", worker_health)
        self.assertIn("interval", worker_health)

        web_env = _service_env_map(web)
        self.assertTrue(web_env["FT_WEB_ADMIN_PASSWORD"].startswith("${FT_WEB_ADMIN_PASSWORD:-"))
        self.assertTrue(web_env["FT_WEB_SESSION_SECRET"].startswith("${FT_WEB_SESSION_SECRET:-"))
        self.assertEqual(web_env["FT_WEB_DEMO_MODE"], "${FT_WEB_DEMO_MODE:-false}")
        self.assertEqual(web_env["FT_WEB_ADMIN_USER"], "${FT_WEB_ADMIN_USER:-admin}")
        self.assertNotIn("network_mode", web)

        self.assertIn("worker", _as_list(worker.get("profiles")))
        self.assertFalse(worker.get("ports"))
        self.assertNotIn("network_mode", worker)
        worker_env = _service_env_map(worker)
        self.assertIn("healthcheck", worker_env["FT_WORKER_JOBS"])
        self.assertTrue(worker_env["FT_WORKER_INTERVAL_SEC"].startswith("${FT_WORKER_INTERVAL_SEC:-"))

    def test_playback_pilot_healthcheck_probes_configured_port(self):
        doc = _load_yaml(DOCKER_DIR / "docker-compose.playback-pilot.yml")
        cfg = doc["services"]["ft-playback-pilot"]
        env = _service_env_map(cfg)
        self.assertEqual(env.get("FT_PLAYBACK_PILOT_PORT"), "${FT_PLAYBACK_PILOT_PORT:-9011}")
        command = [str(x) for x in _as_list(cfg.get("command"))]
        self.assertIn("--port", command)
        self.assertEqual(command[command.index("--port") + 1], "${FT_PLAYBACK_PILOT_PORT:-9011}")
        health_text = yaml.safe_dump(cfg.get("healthcheck") or {})
        self.assertIn("FT_PLAYBACK_PILOT_PORT", health_text)
        self.assertIn("9011", health_text)
        self.assertIs(cfg.get("read_only"), True)

    def test_multidrive_gateway_contract_consistency(self):
        doc = _load_yaml(DOCKER_DIR / "docker-compose.multidrive.yml")
        cfg = doc["services"]["ft-multidrive-gateway"]
        self.assertEqual(cfg.get("image"), "python:3.12-slim")
        env = _service_env_map(cfg)
        self.assertEqual(env.get("FT_OPENLIST_API"), "http://openlist:5244")
        command = [str(x) for x in _as_list(cfg.get("command"))]
        self.assertIn("/guangya", command)
        self.assertIn("/115open", command)
        self.assertIs(cfg.get("read_only"), True)
        self.assertFalse(cfg.get("ports"))
        self.assertEqual(doc["networks"]["ft-net"].get("name"), "cmcc-theater_ft-net")
        self.assertIn("healthcheck", cfg)


class TestDockerfileAndIgnoreContracts(unittest.TestCase):
    def test_dockerfiles_pin_multiarch_base_images_without_arch_hardcoding(self):
        expected_bases = {
            "web": {"node:22-alpine", "python:3.12-slim"},
            "worker": {"python:3.12-slim"},
        }
        for kind, path in DOCKERFILES.items():
            text = path.read_text(encoding="utf-8")
            code_lines = [line.split("#", 1)[0] for line in text.splitlines()]
            code = "\n".join(code_lines)
            self.assertNotIn("amd64", code.lower(), f"{kind} Dockerfile hardcodes amd64")
            self.assertNotIn("x86_64", code.lower(), f"{kind} Dockerfile hardcodes x86_64")
            self.assertNotIn("--platform", code, f"{kind} Dockerfile hardcodes platform")

            instructions = _dockerfile_instructions(path)
            froms = [ins for ins in instructions if ins.upper().startswith("FROM ")]
            self.assertTrue(froms, f"{kind} Dockerfile has no FROM")
            bases = set()
            for ins in froms:
                match = re.match(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?$", ins, re.I)
                self.assertIsNotNone(match, f"unparseable FROM: {ins}")
                image = match.group(1)
                self.assertIn(":", image, f"base image must be version-pinned: {image}")
                self.assertFalse(image.endswith(":latest"), f"base image uses latest: {image}")
                bases.add(image)
            self.assertEqual(bases, expected_bases[kind])

    def test_dockerfiles_run_as_non_root_and_declare_healthcheck_and_cmd(self):
        for kind, path in DOCKERFILES.items():
            tail = _final_stage_instructions(path)
            users = [ins for ins in tail if ins.upper().startswith("USER ")]
            self.assertTrue(users, f"{kind} Dockerfile missing USER")
            final_user = users[-1].split(None, 1)[1].strip()
            self.assertEqual(final_user, "1000:1000", f"{kind} final user must be non-root UID/GID 1000")
            self.assertNotIn("root", final_user.lower())

            health = [ins for ins in tail if ins.upper().startswith("HEALTHCHECK ")]
            self.assertEqual(len(health), 1, f"{kind} Dockerfile must declare exactly one HEALTHCHECK")
            health_text = " ".join(health)
            self.assertIn("CMD", health_text)
            self.assertRegex(health_text, r"--interval=\d+s")
            self.assertRegex(health_text, r"--timeout=\d+s")
            self.assertRegex(health_text, r"--retries=\d+")

            self.assertTrue(any(ins.upper().startswith("CMD ") for ins in tail), f"{kind} Dockerfile missing CMD")
            tail_text = "\n".join(tail)
            for forbidden_env in (
                "FT_WEB_ADMIN_PASSWORD=",
                "FT_WEB_SESSION_SECRET=",
                "FT_TMDB_API_KEY=",
                "FT_LLM_API_KEY=",
                "FT_TG_BOT_TOKEN=",
            ):
                self.assertNotIn(forbidden_env, tail_text, f"{kind} Dockerfile bakes secret env {forbidden_env}")

    def test_dockerfiles_copy_only_explicit_safe_sources_no_secrets(self):
        for kind, path in DOCKERFILES.items():
            instructions = _dockerfile_instructions(path)
            self.assertFalse(
                [ins for ins in instructions if ins.upper().startswith("ADD ")],
                f"{kind} Dockerfile should not use ADD",
            )
            stage_aliases = set()
            copy_from_stages = []
            copy_sources = []
            for ins in instructions:
                if ins.upper().startswith("FROM "):
                    match = re.match(r"^FROM\s+\S+(?:\s+AS\s+(\S+))?$", ins, re.I)
                    if match and match.group(1):
                        stage_aliases.add(match.group(1))
                    continue
                if not ins.upper().startswith("COPY "):
                    continue
                tokens = ins.split()[1:]
                flags = [t for t in tokens if t.startswith("--")]
                args = [t for t in tokens if not t.startswith("--")]
                for flag in flags:
                    if flag.startswith("--from="):
                        stage = flag.split("=", 1)[1]
                        copy_from_stages.append(stage)
                if any(flag.startswith("--from=") for flag in flags):
                    continue
                self.assertGreaterEqual(len(args), 2, f"unparseable COPY: {ins}")
                sources = args[:-1]
                copy_sources.extend(sources)
                for src in sources:
                    self.assertNotIn(src, {".", "./", "..", "../", "*"}, f"{kind} broad COPY: {ins}")
                    rel = src.rstrip("/")
                    self.assertTrue(rel, f"{kind} empty COPY source: {ins}")
                    self.assertNotEqual(rel, ".env", f"{kind} Dockerfile copies .env")
                    parts = pathlib.PurePosixPath(rel).parts
                    for forbidden_part in (".git", "node_modules", ".venv", "_fill", "tests"):
                        self.assertNotIn(forbidden_part, parts, f"{kind} Dockerfile copies {forbidden_part}")
                    name = pathlib.PurePosixPath(rel).name
                    if name.startswith(".env."):
                        self.assertEqual(name, ".env.example", f"{kind} unexpected env file COPY: {src}")
                    self.assertTrue((REPO_ROOT / rel).exists(), f"{kind} COPY source missing: {src}")

            self.assertTrue(copy_sources, f"{kind} Dockerfile has no COPY sources")
            self.assertIn(".env.example", copy_sources)
            if kind == "web":
                self.assertIn("frontend-builder", copy_from_stages)
                self.assertTrue(any(ins.startswith("COPY --from=frontend-builder") for ins in instructions))
            else:
                self.assertFalse(copy_from_stages)

            copy_text = "\n".join(ins for ins in instructions if ins.upper().startswith("COPY "))
            self.assertIn("COPY .env.example /app/.env.example", copy_text)
            self.assertNotIn("COPY .env ", copy_text)
            self.assertNotRegex(copy_text, r"(?m)^COPY\s+\.env\s")
            self.assertNotIn("COPY configs/ /app/configs", copy_text)

    def test_dockerignore_blocks_secrets_vcs_venv_and_runtime_state(self):
        lines = [
            line.strip()
            for line in DOCKERIGNORE_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        joined = "\n".join(lines)
        for pattern in (
            ".git",
            ".env",
            ".env.*",
            "**/.env",
            "!.env.example",
            ".venv/",
            "_fill/",
            "node_modules/",
            "configs/llm.env",
            "configs/nginx/mv-public-only.conf",
            ".admin_pw",
            "tests",
        ):
            self.assertIn(pattern, joined, f".dockerignore missing pattern {pattern}")
        self.assertIn("!.env.example", lines)
        self.assertNotIn(".env.example", [line for line in lines if not line.startswith("!")])

    def test_dockerfiles_match_compose_runtime_python_and_expose(self):
        web_text = DOCKERFILES["web"].read_text(encoding="utf-8")
        worker_text = DOCKERFILES["worker"].read_text(encoding="utf-8")
        self.assertIn("python:3.12-slim", web_text)
        self.assertIn("python:3.12-slim", worker_text)
        self.assertIn("EXPOSE 8080", web_text)
        self.assertIn("FT_WEB_BIND_HOST", web_text)
        self.assertIn("--host ${FT_WEB_BIND_HOST:-0.0.0.0}", web_text)
        self.assertIn("--port ${FT_WEB_PORT:-8080}", web_text)
        self.assertIn("ft_worker.py", worker_text)
        self.assertIn("FT_SCHEDULER_OWNER=worker", worker_text)


if __name__ == "__main__":
    unittest.main()
