#!/usr/bin/env python3
"""Why does Binance REST time out?  Run: python scripts/net_check.py [base_url]

Tests DNS, a raw TCP connect per address (IPv4 and IPv6) and an HTTPS /fapi/v1/ping, so the
cause (blocked host, broken IPv6, proxy needed) is visible at a glance.
"""
from __future__ import annotations

import os
import socket
import sys
import time
from urllib.parse import urlparse

import httpx

base = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BINANCE_DEMO_REST_URL", "https://demo-fapi.binance.com")).rstrip("/")
host = urlparse(base).hostname or base
print(f"target: {base}\n")

try:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
except OSError as exc:
    sys.exit(f"DNS FAILED for {host}: {exc}\n-> DNS is blocked/broken: try another DNS (1.1.1.1 / 8.8.8.8) or a VPN.")

seen = []
for family, _t, _p, _c, addr in infos:
    if addr[0] in seen:
        continue
    seen.append(addr[0])
    label = "IPv6" if family == socket.AF_INET6 else "IPv4"
    t0 = time.monotonic()
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(6)
            s.connect(addr[:2])
        print(f"TCP  {label} {addr[0]:<40} OK   {time.monotonic() - t0:.2f}s")
    except OSError as exc:
        print(f"TCP  {label} {addr[0]:<40} FAIL {type(exc).__name__} after {time.monotonic() - t0:.2f}s")


def ping(name: str, **kwargs) -> None:
    t0 = time.monotonic()
    try:
        r = httpx.get(f"{base}/fapi/v1/ping", timeout=12, **kwargs)
        print(f"HTTP {name:<22} {r.status_code} {time.monotonic() - t0:.2f}s")
    except Exception as exc:  # noqa: BLE001
        print(f"HTTP {name:<22} FAIL {type(exc).__name__} after {time.monotonic() - t0:.2f}s")


ping("default")
ping("IPv4 only", transport=httpx.HTTPTransport(local_address="0.0.0.0"))  # noqa: S104
proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("ALL_PROXY")
if proxy:
    ping(f"proxy {proxy}", proxy=proxy)

print("\nReading it: IPv4 OK but IPv6 FAIL -> IPv4-only (now the default) fixes it."
      "\nAll TCP FAIL -> the host is blocked on your network: use a VPN or set BINANCE_REST_PROXY."
      "\nTCP OK but HTTP FAIL -> TLS/proxy/firewall issue.")
