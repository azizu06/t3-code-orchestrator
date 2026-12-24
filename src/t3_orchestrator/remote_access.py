"""Host-side T3 remote health over Tailscale Serve. No login, repair, redirects, or phone access."""
from __future__ import annotations

from ipaddress import ip_address, ip_network
import json
import os
import re
import shutil
import subprocess

LOCAL = os.environ.get("T3_ORCHESTRATOR_LOCAL_URL", "http://127.0.0.1:3773")
NETWORK = ip_network("100.64.0.0/10")


def read(*args):
    result = subprocess.run(
        list(args),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
        check=True,
    )
    return result.stdout


def tailscale(*args):
    binary = shutil.which("tailscale") or "/usr/local/bin/tailscale"
    return json.loads(read(binary, *args, "--json"))


def page(url, *extra):
    curl = shutil.which("curl") or "/usr/bin/curl"
    return read(
        curl,
        "-q",
        "--noproxy",
        "*",
        "--max-time",
        "4",
        "--max-filesize",
        "1048576",
        "--fail",
        "--silent",
        *extra,
        url,
    )


def check():
    failure = "Tailscale status unavailable"
    try:
        status = tailscale("status")
        if status["BackendState"] != "Running" or status["Self"]["Online"] is not True:
            return ["Tailscale disconnected"]
        failure = "Tailscale identity unavailable"
        host = status["Self"]["DNSName"].rstrip(".")
        address = next(
            (
                addr
                for addr in status["Self"]["TailscaleIPs"]
                if isinstance(addr, str) and ip_address(addr) in NETWORK
            ),
            None,
        )
        if not address or not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net", host):
            return [failure]
        failure = "T3 private proxy mismatch"
        serve = tailscale("serve", "status")
        key = host + ":443"
        if (serve.get("AllowFunnel") or {}).get(key):
            return ["T3 endpoint allows public access"]
        if (
            serve["TCP"]["443"]["HTTPS"] is not True
            or serve["Web"][key]["Handlers"]["/"]["Proxy"] != LOCAL
        ):
            return [failure]
        failure = "Tailscale DNS status unavailable"
        dns = tailscale("dns", "status")
        issues = []
        if dns["CurrentTailnet"]["MagicDNSEnabled"] is not True:
            issues.append("Tailscale MagicDNS disabled")
        if dns.get("Resolvers"):
            issues.append("Tailscale DNS override active")
        failure = "T3 local service unavailable"
        local = page(LOCAL + "/")
        if b"<title>T3 Code" not in local:
            return issues + [failure]
        failure = "T3 private HTTPS unavailable"
        remote = page("https://" + host + "/", "--resolve", key + ":" + address)
        if local != remote:
            issues.append("T3 private HTTPS mismatch")
        return issues
    except (OSError, subprocess.SubprocessError, AttributeError, TypeError, KeyError, ValueError):
        return [failure]
