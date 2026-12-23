"""Rate-limiter client IP behind a trusted proxy (Dec 2026).

The limiter used to key only on request.client.host. Behind Render's
(and Cloud Run's) proxy that is a shared proxy address, so every
visitor shared one bucket and limits were effectively global (login:
10 attempts / 10 min for the whole site). The fix trusts
X-Forwarded-For only when TRUST_PROXY_HEADERS is set, and then only
the entry the trusted infrastructure appended (TRUST_PROXY_HOPS from
the right); anything a client prepends is ignored.

Shapes pinned here:
  hops=1  Cloud Run direct:  "<spoofed...>, <client>"
  hops=2  Render today:      "<spoofed...>, <client>, <cloudflare>"
          GCP external ALB:  "<spoofed...>, <client>, <load-balancer>"

Also pinned: IPv6 clients bucket by /64 (one /64 must not rotate
unlimited buckets), and both shipped start commands (render.yaml,
Dockerfile) pass --no-proxy-headers -- uvicorn's default rewrites the
client address from X-Forwarded-For when the TCP peer is loopback,
which silently defeats both modes above (QA defect, Dec 22, 2026).
"""
import os
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from app import ratelimit
from app.ratelimit import check_rate_limit, client_ip

ROOT = Path(__file__).resolve().parents[2]
PEER = "10.0.0.9"  # the proxy's address, as the app sees the socket
CLIENT = "203.0.113.7"
OTHER_CLIENT = "198.51.100.23"
CLOUDFLARE = "104.23.160.178"


def _req(xff=None, peer=PEER):
    """Bare ASGI request. xff: str, or list of str for repeated lines."""
    headers = []
    if xff is not None:
        for value in [xff] if isinstance(xff, str) else xff:
            headers.append((b"x-forwarded-for", value.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/auth/login",
            "headers": headers,
            "client": (peer, 1234) if peer else None,
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )


class ClientIpTests(unittest.TestCase):
    def setUp(self):
        ratelimit._buckets.clear()

    def env(self, **kw):
        # Start from a clean slate so ambient env cannot leak in.
        base = {k: v for k, v in os.environ.items()
                if k not in ("TRUST_PROXY_HEADERS", "TRUST_PROXY_HOPS")}
        base.update(kw)
        return mock.patch.dict(os.environ, base, clear=True)

    # --- flag off: header is spoofable, must be ignored -----------------
    def test_flag_unset_ignores_forwarded_for(self):
        with self.env():
            self.assertEqual(client_ip(_req(CLIENT)), PEER)

    def test_flag_false_values_ignore_forwarded_for(self):
        for value in ("0", "false", "no", "off", "", "banana"):
            with self.subTest(value=value), self.env(TRUST_PROXY_HEADERS=value):
                self.assertEqual(client_ip(_req(CLIENT)), PEER)

    # --- hops=1: Cloud Run direct, rightmost is the client --------------
    def test_hops1_takes_rightmost_entry(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(client_ip(_req(CLIENT)), CLIENT)

    def test_hops1_spoofed_prefix_ignored(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            for spoof in ("1.2.3.4", "5.6.7.8, 9.10.11.12", OTHER_CLIENT):
                with self.subTest(spoof=spoof):
                    self.assertEqual(
                        client_ip(_req(f"{spoof}, {CLIENT}")), CLIENT)

    def test_flag_truthy_spellings(self):
        for value in ("1", "true", "TRUE", "yes", "on", " 1 "):
            with self.subTest(value=value), self.env(TRUST_PROXY_HEADERS=value):
                self.assertEqual(client_ip(_req(CLIENT)), CLIENT)

    # --- hops=2: Render / GCP load balancer shape -----------------------
    def test_hops2_render_shape_takes_client_not_cloudflare(self):
        with self.env(TRUST_PROXY_HEADERS="1", TRUST_PROXY_HOPS="2"):
            self.assertEqual(
                client_ip(_req(f"{CLIENT}, {CLOUDFLARE}")), CLIENT)
            # Rotating a forged prefix must not change the bucket.
            for spoof in ("1.2.3.4", "5.6.7.8, 9.10.11.12"):
                with self.subTest(spoof=spoof):
                    self.assertEqual(
                        client_ip(_req(f"{spoof}, {CLIENT}, {CLOUDFLARE}")),
                        CLIENT)

    def test_hops2_chain_shorter_than_hops_falls_back_to_peer(self):
        # A lone entry with hops=2 cannot be vouched for; taking it
        # would trust a purely client-supplied value.
        with self.env(TRUST_PROXY_HEADERS="1", TRUST_PROXY_HOPS="2"):
            self.assertEqual(client_ip(_req(CLIENT)), PEER)

    def test_hops_env_invalid_or_nonpositive_defaults_to_1(self):
        for value in ("banana", "0", "-3", ""):
            with self.subTest(value=value), self.env(
                    TRUST_PROXY_HEADERS="1", TRUST_PROXY_HOPS=value):
                self.assertEqual(
                    client_ip(_req(f"1.2.3.4, {CLIENT}")), CLIENT)

    # --- missing / malformed: fall back to peer, never walk left --------
    def test_missing_or_empty_header_falls_back_to_peer(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(client_ip(_req(None)), PEER)
            self.assertEqual(client_ip(_req("")), PEER)
            self.assertEqual(client_ip(_req("   ,  , ")), PEER)

    def test_malformed_trusted_entry_falls_back_to_peer(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(client_ip(_req("garbage")), PEER)
            # Parseable entry to the LEFT of a malformed trusted entry
            # is client-chosen territory: must not be used.
            self.assertEqual(client_ip(_req(f"{CLIENT}, garbage")), PEER)
            self.assertEqual(client_ip(_req("999.999.999.999")), PEER)

    def test_no_peer_and_no_header_is_unknown(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(client_ip(_req(None, peer=None)), "unknown")
            self.assertEqual(client_ip(_req(CLIENT, peer=None)), CLIENT)

    # --- parsing details --------------------------------------------------
    def test_whitespace_and_empty_entries(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(
                client_ip(_req(f"  1.2.3.4 ,   {CLIENT}  ")), CLIENT)
            self.assertEqual(client_ip(_req(f"{CLIENT},")), CLIENT)

    def test_ipv6_client_normalised(self):
        # Bucket key is the /64 network, however the address is spelled.
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(
                client_ip(_req("2001:0DB8:0000:0000:0000:0000:0000:0001")),
                "2001:db8::/64")
            self.assertEqual(
                client_ip(_req(f"1.2.3.4, [2001:db8::1]:443")),
                "2001:db8::/64")
            self.assertEqual(
                client_ip(_req("fe80::1%eth0")), "fe80::/64")

    def test_ipv6_same_slash64_same_bucket(self):
        # Rotating the host part inside one /64 (privacy addresses)
        # must not mint fresh buckets.
        with self.env(TRUST_PROXY_HEADERS="1"):
            bucket = client_ip(_req("2001:db8:abcd:1234::1"))
            self.assertEqual(bucket, "2001:db8:abcd:1234::/64")
            for addr in ("2001:db8:abcd:1234::2",
                         "2001:db8:abcd:1234:ffff:eeee:dddd:9999",
                         "[2001:db8:abcd:1234:1234:5678:9abc:def0]:443"):
                with self.subTest(addr=addr):
                    self.assertEqual(client_ip(_req(addr)), bucket)

    def test_ipv6_different_slash64_separate_buckets(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            bucket = client_ip(_req("2001:db8:abcd:1234::1"))
            for addr in ("2001:db8:abcd:1235::1",   # next /64
                         "2001:db8:abce:1234::1",   # different /48
                         "2001:db9:abcd:1234::1"):
                with self.subTest(addr=addr):
                    self.assertNotEqual(client_ip(_req(addr)), bucket)

    def test_peer_fallback_normalised_like_forwarded(self):
        # Flag off / malformed header: the TCP peer gets the same
        # normalisation (IPv6 /64, mapped-v4 collapse).
        with self.env():
            self.assertEqual(
                client_ip(_req(None, peer="2001:db8:abcd:1234::99")),
                "2001:db8:abcd:1234::/64")
            self.assertEqual(
                client_ip(_req(None, peer=f"::ffff:{CLIENT}")), CLIENT)

    def test_unparseable_peer_is_unknown_not_attacker_chosen(self):
        # Belt-and-braces for the uvicorn proxy-headers defect: if
        # something upstream rewrote the peer host from client input,
        # the fallback bucket must be shared, never attacker-chosen.
        with self.env():
            self.assertEqual(client_ip(_req(None, peer="garbage1")),
                             "unknown")
            self.assertEqual(client_ip(_req(None, peer="garbage2")),
                             "unknown")
        with self.env(TRUST_PROXY_HEADERS="1"):
            # Malformed trusted entry + rewritten peer: still shared.
            self.assertEqual(
                client_ip(_req(f"{CLIENT}, garbage", peer="garbage")),
                "unknown")

    def test_ipv4_mapped_ipv6_and_ipv4_with_port(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(
                client_ip(_req(f"::ffff:{CLIENT}")), CLIENT)
            self.assertEqual(
                client_ip(_req(f"{CLIENT}:51234")), CLIENT)

    def test_repeated_header_lines_are_joined_in_order(self):
        # headers.get() returns only the first line; if a proxy appends
        # its own line, trusting the first would trust the client.
        with self.env(TRUST_PROXY_HEADERS="1", TRUST_PROXY_HOPS="2"):
            self.assertEqual(
                client_ip(_req(["1.2.3.4", f"{CLIENT}, {CLOUDFLARE}"])),
                CLIENT)
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(
                client_ip(_req(["1.2.3.4", CLIENT])), CLIENT)


class LimiterIntegrationTests(unittest.TestCase):
    def setUp(self):
        ratelimit._buckets.clear()

    def env(self, **kw):
        base = {k: v for k, v in os.environ.items()
                if k not in ("TRUST_PROXY_HEADERS", "TRUST_PROXY_HOPS")}
        base.update(kw)
        return mock.patch.dict(os.environ, base, clear=True)

    def assert_limited(self, req, scope, limit=2):
        with self.assertRaises(HTTPException) as ctx:
            check_rate_limit(req, scope, limit=limit, window_seconds=600)
        self.assertEqual(ctx.exception.status_code, 429)

    def test_different_forwarded_ips_get_separate_buckets(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            for _ in range(2):
                check_rate_limit(_req(CLIENT), "login", 2, 600)
            self.assert_limited(_req(CLIENT), "login")
            # A different real client behind the same proxy is unaffected.
            check_rate_limit(_req(OTHER_CLIENT), "login", 2, 600)
            check_rate_limit(_req(OTHER_CLIENT), "login", 2, 600)
            self.assert_limited(_req(OTHER_CLIENT), "login")

    def test_rotating_spoofed_prefix_does_not_evade_limit(self):
        with self.env(TRUST_PROXY_HEADERS="1"):  # Cloud Run shape
            check_rate_limit(_req(f"1.1.1.1, {CLIENT}"), "login", 2, 600)
            check_rate_limit(_req(f"2.2.2.2, {CLIENT}"), "login", 2, 600)
            self.assert_limited(_req(f"3.3.3.3, {CLIENT}"), "login")
        ratelimit._buckets.clear()
        with self.env(TRUST_PROXY_HEADERS="1", TRUST_PROXY_HOPS="2"):
            # Render shape: forged prefix + real client + Cloudflare.
            check_rate_limit(
                _req(f"1.1.1.1, {CLIENT}, {CLOUDFLARE}"), "login", 2, 600)
            check_rate_limit(
                _req(f"2.2.2.2, {CLIENT}, {CLOUDFLARE}"), "login", 2, 600)
            self.assert_limited(
                _req(f"3.3.3.3, {CLIENT}, {CLOUDFLARE}"), "login")

    def test_flag_off_all_forwarded_ips_share_peer_bucket(self):
        with self.env():
            check_rate_limit(_req(CLIENT), "login", 2, 600)
            check_rate_limit(_req(OTHER_CLIENT), "login", 2, 600)
            self.assert_limited(_req("192.0.2.55"), "login")

    def test_ipv6_rotation_within_slash64_does_not_evade_limit(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            check_rate_limit(_req("2001:db8:abcd:1234::1"), "login", 2, 600)
            check_rate_limit(
                _req("2001:db8:abcd:1234:ffff::99"), "login", 2, 600)
            self.assert_limited(
                _req("2001:db8:abcd:1234:1234:5678:9abc:def0"), "login")
            # A different /64 is a different client: unaffected.
            check_rate_limit(_req("2001:db8:abcd:1235::1"), "login", 2, 600)
            check_rate_limit(_req("2001:db8:abcd:1235::2"), "login", 2, 600)
            self.assert_limited(_req("2001:db8:abcd:1235::3"), "login")


class RenderBlueprintTests(unittest.TestCase):
    def test_render_yaml_trusts_proxy_with_two_hops(self):
        # Without these the fix is inert on the live Render service and
        # limits stay global. hops=2: Render chain ends
        # "<client>, <cloudflare>".
        text = (ROOT / "render.yaml").read_text()
        self.assertIn("TRUST_PROXY_HEADERS", text)
        self.assertIn("TRUST_PROXY_HOPS", text)


class StartCommandTests(unittest.TestCase):
    """Both start commands must disable uvicorn's proxy-headers.

    Uvicorn's default (--proxy-headers, forwarded_allow_ips=127.0.0.1)
    rewrites scope["client"] from X-Forwarded-For whenever the TCP
    peer is loopback: flag OFF + rotating XFF then never 429s, and
    flag ON + malformed trusted entry falls back to an attacker-chosen
    bucket (QA defect, Dec 22, 2026). app/ratelimit.py parses the
    header itself; uvicorn must not touch it. On Render / Cloud Run
    the peer is the platform proxy (non-loopback), so the flag is a
    production no-op -- it only closes the loopback case.
    """

    def _command_line(self, filename, marker):
        for line in (ROOT / filename).read_text().splitlines():
            if marker in line and "uvicorn" in line:
                return line
        self.fail(f"no uvicorn {marker} line found in {filename}")

    def test_render_yaml_start_command_disables_proxy_headers(self):
        line = self._command_line("render.yaml", "startCommand:")
        self.assertIn("--no-proxy-headers", line)
        self.assertNotIn("--forwarded-allow-ips", line)

    def test_dockerfile_cmd_disables_proxy_headers(self):
        line = self._command_line("Dockerfile", "CMD")
        self.assertIn("--no-proxy-headers", line)
        self.assertNotIn("--forwarded-allow-ips", line)


if __name__ == "__main__":
    unittest.main()
