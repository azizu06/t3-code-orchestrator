"""Tests for host-side Tailscale Serve remote-access checks."""
from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from t3_orchestrator import remote_access


class RemoteAccessTests(unittest.TestCase):
    def fake_tailscale(self, status, serve, dns):
        def call(*args):
            if args == ("status",):
                return status
            if args == ("serve", "status"):
                return serve
            if args == ("dns", "status"):
                return dns
            raise AssertionError(args)

        return call

    def test_same_private_page_and_dns(self):
        status = {
            "BackendState": "Running",
            "Self": {"Online": True, "DNSName": "devbox.example-tailnet.ts.net.", "TailscaleIPs": ["100.64.0.10"]},
        }
        serve = {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"devbox.example-tailnet.ts.net:443": {"Handlers": {"/": {"Proxy": remote_access.LOCAL}}}},
        }
        dns = {"CurrentTailnet": {"MagicDNSEnabled": True}, "Resolvers": []}
        with patch.object(remote_access, "tailscale", side_effect=self.fake_tailscale(status, serve, dns)), patch.object(
            remote_access, "page", return_value=b"<html><title>T3 Code</title></html>"
        ):
            self.assertEqual(remote_access.check(), [])

    def test_public_funnel_stops_before_fetch(self):
        status = {
            "BackendState": "Running",
            "Self": {"Online": True, "DNSName": "devbox.example-tailnet.ts.net.", "TailscaleIPs": ["100.64.0.10"]},
        }
        serve = {
            "AllowFunnel": {"devbox.example-tailnet.ts.net:443": True},
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"devbox.example-tailnet.ts.net:443": {"Handlers": {"/": {"Proxy": remote_access.LOCAL}}}},
        }
        with patch.object(remote_access, "tailscale", side_effect=self.fake_tailscale(status, serve, {})), patch.object(
            remote_access, "page", side_effect=AssertionError("should not fetch")
        ):
            self.assertEqual(remote_access.check(), ["T3 endpoint allows public access"])

    def test_bad_identity_and_missing_tunnel(self):
        status = {"BackendState": "Stopped", "Self": {"Online": False}}
        with patch.object(remote_access, "tailscale", return_value=status):
            self.assertEqual(remote_access.check(), ["Tailscale disconnected"])
        bad_ip = {
            "BackendState": "Running",
            "Self": {"Online": True, "DNSName": "devbox.example-tailnet.ts.net.", "TailscaleIPs": ["192.0.2.10"]},
        }
        with patch.object(remote_access, "tailscale", return_value=bad_ip):
            self.assertEqual(remote_access.check(), ["Tailscale identity unavailable"])

    def test_page_mismatch_and_timeout_are_redacted(self):
        status = {
            "BackendState": "Running",
            "Self": {"Online": True, "DNSName": "devbox.example-tailnet.ts.net.", "TailscaleIPs": ["100.64.0.10"]},
        }
        serve = {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"devbox.example-tailnet.ts.net:443": {"Handlers": {"/": {"Proxy": remote_access.LOCAL}}}},
        }
        dns = {"CurrentTailnet": {"MagicDNSEnabled": True}, "Resolvers": []}
        with patch.object(remote_access, "tailscale", side_effect=self.fake_tailscale(status, serve, dns)), patch.object(
            remote_access, "page", side_effect=[b"<title>T3 Code</title>", b"<title>Other</title>"]
        ):
            self.assertEqual(remote_access.check(), ["T3 private HTTPS mismatch"])
        with patch.object(remote_access, "tailscale", side_effect=subprocess.TimeoutExpired("tailscale", 5)):
            self.assertEqual(remote_access.check(), ["Tailscale status unavailable"])


if __name__ == "__main__":
    unittest.main()
