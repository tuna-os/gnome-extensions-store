# SPDX-License-Identifier: GPL-3.0-or-later
import email.message
import hashlib
import io
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from extstore import net  # noqa: E402


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def http_error(url, code, **headers):
    m = email.message.Message()
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    return urllib.error.HTTPError(url, code, "x", m, None)


SHORT_BODY = b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nConnection: close\r\n\r\n" + b"x" * 21
CUT_CHUNKED = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
               b"3e8\r\n" + b"x" * 21)


def serve(test, reply):
    """A local server that sends reply and hangs up; returns its URL."""

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            while self.rfile.readline().strip():
                pass
            self.wfile.write(reply)

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(thread.join)
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    os.environ["no_proxy"] = "127.0.0.1"
    return f"http://127.0.0.1:{server.server_address[1]}/x"


class NetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._env = dict(os.environ)
        os.environ["XDG_CACHE_HOME"] = str(self.tmp)
        os.environ.pop("EXTSTORE_GITHUB_TOKEN", None)
        self.cache = self.tmp / "gnome-extensions-store"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scheme_rejected(self):
        with mock.patch("urllib.request.urlopen") as op:
            for url in ("ftp://example.com/a", "gopher://x/a", "javascript:alert(1)", "/etc/passwd"):
                with self.assertRaises(net.NetError):
                    net.fetch_bytes(url)
                with self.assertRaises(net.NetError):
                    net.download_to_file(url)
            op.assert_not_called()

    def test_scheme_check_allows_only_supported_schemes(self):
        for scheme in ("https", "http", "file"):
            with self.subTest(scheme=scheme):
                net._check_scheme(f"{scheme}://example.com/file")
        for scheme in ("ftp", "gopher", "javascript", ""):
            with self.subTest(scheme=scheme), self.assertRaisesRegex(net.NetError, "Unsupported address"):
                net._check_scheme(f"{scheme}://example.com/file")

    def test_sha256_mismatch_leaves_no_temp_file(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(b"payload")):
            with self.assertRaises(net.NetError):
                net.download_to_file("https://example.com/a.zip", sha256="0" * 64)
        self.assertEqual([p.name for p in self.cache.iterdir()], [])

    def test_sha256_match(self):
        digest = hashlib.sha256(b"payload").hexdigest().upper()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(b"payload")):
            p = net.download_to_file("https://example.com/a.zip", sha256=digest)
        self.assertEqual(p.read_bytes(), b"payload")

    def test_cache_fresh_and_expired(self):
        url = "https://example.com/x"
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: FakeResp(b"one")) as op:
            self.assertEqual(net.fetch_cached(url, max_age=60), b"one")
            self.assertEqual(op.call_count, 1)
            self.assertEqual(net.fetch_cached(url, max_age=60), b"one")
            self.assertEqual(op.call_count, 1)  # fresh: not re-fetched
            f = next((self.cache / "http").iterdir())
            old = time.time() - 3600
            os.utime(f, (old, old))
            net.fetch_cached(url, max_age=60)
            self.assertEqual(op.call_count, 2)  # expired: re-fetched

    def test_rate_limited(self):
        url = "https://api.github.com/repos/a/b"
        for code, hdr in ((403, {"X_RateLimit_Remaining": "0", "X_RateLimit_Reset": str(int(time.time()) + 60)}),
                          (429, {"Retry_After": "30"})):
            err = http_error(url, code, **hdr)
            with mock.patch("urllib.request.urlopen", side_effect=err):
                with self.assertRaises(net.RateLimited):
                    net.fetch_bytes(url)

    def test_plain_403_is_not_rate_limit(self):
        url = "https://api.github.com/repos/a/b"
        with mock.patch("urllib.request.urlopen", side_effect=http_error(url, 403)):
            with self.assertRaises(net.NetError) as cm:
                net.fetch_bytes(url)
        self.assertNotIsInstance(cm.exception, net.RateLimited)

    def test_truncated_body_is_an_error(self):
        for name, reply in (("short Content-Length", SHORT_BODY), ("cut chunked", CUT_CHUNKED)):
            url = serve(self, reply)
            for fetch in (net.fetch_bytes, net.download_to_file):
                with self.subTest(name, fetch=fetch.__name__), self.assertRaises(net.NetError):
                    fetch(url)

    def test_failed_download_leaves_no_temp_file(self):
        for name, reply in (("short Content-Length", SHORT_BODY), ("cut chunked", CUT_CHUNKED)):
            with self.subTest(name):
                try:
                    net.download_to_file(serve(self, reply))
                except Exception:  # which error is the test above
                    pass
                self.assertEqual(list(self.cache.glob("extstore-*")), [])

    def test_truncated_refresh_keeps_cached_copy(self):
        for name, reply in (("short Content-Length", SHORT_BODY), ("cut chunked", CUT_CHUNKED)):
            with self.subTest(name):
                url = serve(self, reply)
                f = self.cache / "http" / hashlib.sha256(url.encode()).hexdigest()
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"good")
                old = time.time() - 3600
                os.utime(f, (old, old))
                self.assertEqual(net.fetch_cached(url, max_age=60), b"good")
                self.assertEqual(f.read_bytes(), b"good")


if __name__ == "__main__":
    unittest.main()
