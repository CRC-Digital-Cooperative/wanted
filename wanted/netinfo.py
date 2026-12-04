"""Local, read-only network facts for the "Open on your phone" list.

Nothing here talks to the internet or to Tailscale's servers: it reads this
computer's own interface addresses and, if the tailscale command exists, asks
the local Tailscale daemon for this machine's 100.x address.
"""
from __future__ import annotations

import ipaddress
import shutil
import socket
import subprocess

CGNAT = ipaddress.ip_network("100.64.0.0/10")   # Tailscale addresses live here
SKIP_IFACE_PREFIXES = ("lo", "docker", "br-", "veth", "virbr", "vmnet", "vboxnet", "cni", "flannel", "podman")


def _ip_cmd_addrs() -> list[tuple[str, str]]:
    ip = shutil.which("ip")
    if not ip:
        return []
    try:
        out = subprocess.run([ip, "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            rows.append((parts[1], parts[3].split("/")[0]))
    return rows


def _fallback_addrs() -> list[tuple[str, str]]:
    rows = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            rows.append(("", info[4][0]))
    except Exception:
        pass
    try:  # UDP "connect" picks the outgoing interface; no packet is sent.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        rows.append(("", s.getsockname()[0]))
        s.close()
    except Exception:
        pass
    return rows


def _tailscale_cli_ip() -> str:
    ts = shutil.which("tailscale")
    if not ts:
        return ""
    try:
        out = subprocess.run([ts, "ip", "-4"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return ""
    for line in out.split():
        try:
            if ipaddress.ip_address(line.strip()) in CGNAT:
                return line.strip()
        except ValueError:
            continue
    return ""


def addresses(port: int) -> dict:
    rows = _ip_cmd_addrs() or _fallback_addrs()
    lan, ts_ip, seen = [], "", set()
    for iface, addr in rows:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or addr in seen:
            continue
        seen.add(addr)
        if ip in CGNAT or iface.startswith("tailscale"):
            ts_ip = ts_ip or addr
            continue
        if iface.startswith(SKIP_IFACE_PREFIXES) or not ip.is_private:
            continue
        lan.append({"iface": iface, "ip": addr, "url": f"http://{addr}:{port}/"})
    if not ts_ip:
        ts_ip = _tailscale_cli_ip()
    return {
        "lan": lan,
        "tailscale": {"ip": ts_ip, "url": f"http://{ts_ip}:{port}/" if ts_ip else "",
                      "installed": bool(ts_ip or shutil.which("tailscale"))},
    }
