#!/usr/bin/env python3
"""CLI and private HTTP gateway for the isolated playback pilot."""
import argparse
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_playback_pilot import (DEFAULT_CDN_HOSTS, PilotError, PilotHTTPServer, Registry,
                                   bind, export_device, issue, private_json, revoke, status)


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise PilotError("invalid_arguments")


def parser():
    result = SafeParser(description=__doc__)
    result.add_argument("--registry", default=os.environ.get("FT_PILOT_REGISTRY", "/data/registry.json"))
    commands = result.add_subparsers(dest="command", required=True, parser_class=SafeParser)
    command = commands.add_parser("init")
    command.add_argument("--cdn-host", action="append")
    command = commands.add_parser("bind")
    command.add_argument("--id", dest="resource_id")
    command.add_argument("--target", required=True)
    command.add_argument("--kind", choices=("video", "sidecar"), default="video")
    command.add_argument("--label")
    command.add_argument("--rebind", action="store_true")
    fallback = command.add_mutually_exclusive_group()
    fallback.add_argument("--unaired-fallback", dest="unaired_fallback", action="store_true")
    fallback.add_argument("--no-unaired-fallback", dest="unaired_fallback", action="store_false")
    command.set_defaults(unaired_fallback=None)
    command.add_argument("--out")
    command = commands.add_parser("issue")
    command.add_argument("--device", required=True)
    command.add_argument("--resource", action="append", required=True)
    expires = command.add_mutually_exclusive_group(required=True)
    expires.add_argument("--ttl-hours", type=float)
    expires.add_argument("--expires-at")
    command.add_argument("--out", required=True)
    command.add_argument("--replace", action="store_true")
    command = commands.add_parser("revoke")
    command.add_argument("--device", required=True)
    command = commands.add_parser("status")
    command.add_argument("--out")
    command = commands.add_parser("export")
    command.add_argument("--secret-file", required=True)
    command.add_argument("--base-url", required=True)
    command.add_argument("--out-dir", required=True)
    command.add_argument("--resource", action="append")
    command.add_argument("--inventory-out")
    command = commands.add_parser("serve")
    command.add_argument("--listen", default="127.0.0.1")
    command.add_argument("--port", type=int, default=9011)
    command.add_argument("--workers", type=int, default=4)
    command.add_argument("--timeout", type=float, default=5)
    command.add_argument("--cdn-host", action="append")
    return result


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        registry = Registry(args.registry)
        if args.command == "init":
            registry.init(args.cdn_host or DEFAULT_CDN_HOSTS)
            output = {"resource_count": 0, "device_count": 0}
        elif args.command == "bind":
            binding = bind(registry, args.target, args.kind, args.label, args.resource_id, args.rebind, args.unaired_fallback)
            if args.out:
                private_json(args.out, binding)
            output = {"resource_count": 1, "rebound_count": int(args.rebind)}
        elif args.command == "issue":
            if args.ttl_hours is not None:
                if not 0 < args.ttl_hours <= 8760:
                    raise PilotError("invalid_expiry")
                expires_at = int(time.time() + args.ttl_hours * 3600)
            else:
                parsed = dt.datetime.fromisoformat(args.expires_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise PilotError("expiry_timezone_required")
                expires_at = int(parsed.timestamp())
            output = issue(registry, args.device, args.resource, expires_at, args.out, replace=args.replace)
        elif args.command == "revoke":
            output = revoke(registry, args.device)
        elif args.command == "status":
            output, inventory = status(registry)
            if args.out:
                private_json(args.out, inventory)
        elif args.command == "export":
            output = export_device(registry, args.secret_file, args.base_url, args.out_dir,
                                   resource_ids=args.resource, inventory_out=args.inventory_out)
        else:
            env_hosts = os.environ.get("FT_PILOT_CDN_HOSTS")
            hosts = args.cdn_host or (env_hosts.split(",") if env_hosts else None)
            with PilotHTTPServer((args.listen, args.port), registry, workers=args.workers,
                                 timeout=args.timeout, cdn_hosts=hosts) as server:
                print('{"ok":true,"command":"serve","ready_count":1}', flush=True)
                server.serve_forever(poll_interval=0.2)
            return 0
        print(json.dumps(dict(ok=True, command=args.command, **output), sort_keys=True), flush=True)
        return 0
    except KeyboardInterrupt:
        return 0
    except PilotError as exc:
        print(json.dumps({"ok": False, "error": exc.code}), file=sys.stderr, flush=True)
        return 1
    except Exception:
        print('{"ok":false,"error":"operation_failed"}', file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
