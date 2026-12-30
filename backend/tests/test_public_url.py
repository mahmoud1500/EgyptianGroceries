"""Canonical / OG public base URL behind TLS-terminating ingress.

Azure Container Apps (like Cloud Run / Render) terminates TLS at its
ingress and forwards plain HTTP to the container, and uvicorn runs with
--no-proxy-headers, so request.base_url is http:// even for HTTPS
visitors. The SEO shell used to canonicalise every public page to that
http:// URL. app/public_url.py resolves the public base instead:
FRONTEND_URL first (same variable as Stripe redirects / email links,
pins the canonical domain across simultaneous hosts), else the request
base with the scheme taken from X-Forwarded-Proto only when
TRUST_PROXY_HEADERS is set (same trust gate as app/ratelimit.py).
"""
import os
import unittest
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("DISABLE_CYCLE_SCHEDULER", "1")

from starlette.requests import Request  # noqa: E402

from app.public_url import public_base_url  # noqa: E402

HOST = "osiris.example.eastus.azurecontainerapps.io"


def _req(xfp=None, host=HOST, scheme="http"):
    headers = [(b"host", host.encode())]
    if xfp is not None:
        headers.append((b"x-forwarded-proto", xfp.encode()))
    return Request({
        "type": "http", "method": "GET", "path": "/",
        "headers": headers, "client": ("10.0.0.9", 1234),
        "query_string": b"", "server": (host, 8080), "scheme": scheme,
    })


class PublicBaseUrlTests(unittest.TestCase):
    def env(self, **kw):
        base = {k: v for k, v in os.environ.items()
                if k not in ("FRONTEND_URL", "TRUST_PROXY_HEADERS")}
        base.update(kw)
        return mock.patch.dict(os.environ, base, clear=True)

    def test_frontend_url_wins_and_pins_canonical_domain(self):
        # Proving host (Azure) serving while Render is still public:
        # canonical must name the public domain, not the proving host.
        with self.env(FRONTEND_URL="https://egyptian-groceries.example.com/"):
            self.assertEqual(
                public_base_url(_req(xfp="https")),
                "https://egyptian-groceries.example.com",
            )

    def test_malformed_frontend_url_falls_back_to_request(self):
        for bad in ("", "not-a-url", "ftp://example.com", "https://"):
            with self.subTest(bad=bad), self.env(FRONTEND_URL=bad):
                self.assertEqual(public_base_url(_req()), f"http://{HOST}")

    def test_forwarded_proto_upgrades_scheme_when_trusted(self):
        # Azure ingress overwrites X-Forwarded-Proto with the client's
        # protocol; the container still sees plain HTTP.
        with self.env(TRUST_PROXY_HEADERS="1"):
            self.assertEqual(
                public_base_url(_req(xfp="https")), f"https://{HOST}")

    def test_forwarded_proto_ignored_when_not_trusted(self):
        for value in ("", "0", "false", "banana"):
            with self.subTest(value=value), \
                    self.env(TRUST_PROXY_HEADERS=value):
                self.assertEqual(
                    public_base_url(_req(xfp="https")), f"http://{HOST}")

    def test_forwarded_proto_garbage_never_used(self):
        with self.env(TRUST_PROXY_HEADERS="1"):
            for xfp in ("javascript", "https://evil.example", ""):
                with self.subTest(xfp=xfp):
                    self.assertEqual(
                        public_base_url(_req(xfp=xfp)), f"http://{HOST}")

    def test_plain_local_request_unchanged(self):
        with self.env():
            self.assertEqual(
                public_base_url(_req(host="localhost:8000")),
                "http://localhost:8000",
            )


class SeoShellCanonicalTests(unittest.TestCase):
    """The rendered shell must carry https canonical/OG, not http."""

    def _shell(self, **env_kw):
        from app.main import _seo_shell

        base = {k: v for k, v in os.environ.items()
                if k not in ("FRONTEND_URL", "TRUST_PROXY_HEADERS")}
        base.update(env_kw)
        with mock.patch.dict(os.environ, base, clear=True):
            return _seo_shell(
                _req(xfp="https"), title="T", description="D",
                canonical_path="/dish/1", content="<p>x</p>",
            )

    def test_canonical_and_og_use_frontend_url(self):
        html = self._shell(FRONTEND_URL="https://www.example.com")
        self.assertIn(
            '<link rel="canonical" href="https://www.example.com/dish/1">',
            html)
        self.assertIn(
            '<meta property="og:url" '
            'content="https://www.example.com/dish/1">', html)
        self.assertIn(
            '<meta property="og:image" '
            'content="https://www.example.com/img/logo.png">', html)
        self.assertNotIn("http://", html.split("</head>")[0]
                         .replace("http://www.w3.org", ""))

    def test_canonical_https_via_trusted_forwarded_proto(self):
        html = self._shell(TRUST_PROXY_HEADERS="1")
        self.assertIn(
            f'<link rel="canonical" href="https://{HOST}/dish/1">', html)


if __name__ == "__main__":
    unittest.main()
