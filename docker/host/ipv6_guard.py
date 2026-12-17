#!/usr/bin/env python3
"""
Host IPv6 Guard (Optional Utility for Home Broadband Dynamic IPv6 Prefixes):
1. Detects IPv6 prefix changes (SLAAC /64 vs static DHCPv6 /128 suffix) and
   forces immediate NetworkManager IPv6-only rebind without touching IPv4 or
   active LAN sessions.
2. Cleans up stale/deprecated /128 addresses when a newer active address exists.
3. Sends a lightweight ICMPv6 keepalive to public IPv6 DNS so upstream router
   NDP neighbor tables remain warm.

Environment variables:
  FT_NET_IFACE          Network interface name (default: eth0)
  FT_IPV6_SUFFIX        Optional DHCPv6 /128 suffix to guard (e.g. ::100)
  FT_IPV6_PROBE_TARGETS Comma-separated IPv6 ping probe targets
"""
import ipaddress
import json
import os
import subprocess
import sys
import time

IFACE = os.environ.get("FT_NET_IFACE", "eth0").strip() or "eth0"
SUFFIX = os.environ.get("FT_IPV6_SUFFIX", "").strip()
PROBE_TARGETS = [
    t.strip()
    for t in os.environ.get("FT_IPV6_PROBE_TARGETS", "2400:3200::1,2400:3200:baba::1").split(",")
    if t.strip()
]
COOLDOWN_FILE = os.environ.get("FT_IPV6_COOLDOWN_FILE", "/run/cmcc-theater-ipv6-guard.last_rebind")
COOLDOWN_SEC = int(os.environ.get("FT_IPV6_COOLDOWN_SEC", "180"))


def log(msg: str) -> None:
    subprocess.run(["logger", "-t", "cmcc-theater-ipv6-guard", msg], check=False)


def get_v6_addrs():
    out = subprocess.check_output(
        ["ip", "-6", "-j", "addr", "show", "dev", IFACE], text=True
    )
    data = json.loads(out)
    if not data:
        return []
    return data[0].get("addr_info", [])


def prefix64(addr_str: str) -> str:
    net = ipaddress.IPv6Network(f"{addr_str}/64", strict=False)
    return str(net.network_address)


def is_public_gua(addr_str: str) -> bool:
    ip = ipaddress.IPv6Address(addr_str)
    return ip.is_global and not ip.is_private and not ip.is_link_local


def can_rebind() -> bool:
    try:
        with open(COOLDOWN_FILE, encoding="utf-8") as f:
            last = float(f.read().strip())
        return (time.time() - last) >= COOLDOWN_SEC
    except Exception:
        return True


def mark_rebind() -> None:
    try:
        with open(COOLDOWN_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


def rebind_ipv6_only(reason: str) -> None:
    if not can_rebind():
        log(f"skip rebind ({reason}): in {COOLDOWN_SEC}s cooldown")
        return
    mark_rebind()
    log(f"triggering IPv6-only rebind on {IFACE}: {reason}")
    subprocess.run(
        ["nmcli", "device", "modify", IFACE, "ipv6.method", "disabled"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(1.5)
    subprocess.run(
        ["nmcli", "device", "modify", IFACE, "ipv6.method", "auto"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def ping_probe(src_ip: str) -> bool:
    for target in PROBE_TARGETS:
        res = subprocess.run(
            ["ping", "-6", "-I", src_ip, "-c", "1", "-W", "2", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            return True
    return False


def main() -> int:
    addrs = get_v6_addrs()
    slaac = []
    static_active = []
    static_deprecated = []

    for a in addrs:
        if a.get("scope") != "global":
            continue
        local = a.get("local", "")
        if not is_public_gua(local):
            continue
        pref = int(a.get("preferred_life_time", 0))
        plen = int(a.get("prefixlen", 0))
        if SUFFIX and local.endswith(SUFFIX) and plen == 128:
            if pref > 0 and not a.get("deprecated", False):
                static_active.append((pref, local))
            else:
                static_deprecated.append(local)
        elif plen == 64 and pref > 0 and not a.get("deprecated", False):
            slaac.append((pref, local))

    if not SUFFIX:
        # Without a static DHCPv6 suffix, simply send keepalive from latest SLAAC GUA
        slaac.sort(reverse=True)
        if slaac and not ping_probe(slaac[0][1]):
            log(f"IPv6 probe failed from SLAAC {slaac[0][1]}")
        return 0

    if static_active and static_deprecated:
        for old_ip in static_deprecated:
            log(f"removing deprecated {old_ip}/128 from {IFACE}")
            subprocess.run(
                ["ip", "-6", "addr", "del", f"{old_ip}/128", "dev", IFACE],
                check=False,
            )

    slaac.sort(reverse=True)
    static_active.sort(reverse=True)
    latest_slaac_prefix = prefix64(slaac[0][1]) if slaac else None

    if latest_slaac_prefix:
        matching = [ip for _, ip in static_active if prefix64(ip) == latest_slaac_prefix]
        if not matching:
            cur = [ip for _, ip in static_active]
            rebind_ipv6_only(
                f"SLAAC prefix={latest_slaac_prefix}/64 but active {SUFFIX}={cur}"
            )
            return 0
        for _, ip in static_active:
            if prefix64(ip) != latest_slaac_prefix:
                log(f"removing mismatched old {ip}/128 (current prefix {latest_slaac_prefix}/64)")
                subprocess.run(
                    ["ip", "-6", "addr", "del", f"{ip}/128", "dev", IFACE],
                    check=False,
                )
        active_ip = matching[0]
    elif static_active:
        active_ip = static_active[0][1]
    else:
        log(f"no global IPv6 on {IFACE}, skipping")
        return 0

    if not ping_probe(active_ip):
        if slaac and ping_probe(slaac[0][1]):
            rebind_ipv6_only(f"{active_ip} probe failed while SLAAC {slaac[0][1]} succeeded")
        else:
            log(f"IPv6 probe failed from {active_ip} (upstream may be reconnecting)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
