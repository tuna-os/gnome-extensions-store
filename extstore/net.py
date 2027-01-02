# SPDX-License-Identifier: GPL-3.0-or-later
"""Small HTTP helpers. Network work runs on a thread pool; results come
back on the GTK main loop through run_async's callback."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__, paths

USER_AGENT = f"GnomeExtensionsStore/{__version__} (+https://github.com/tuna-os/gnome-extensions-store)"
MAX_DOWNLOAD = 64 * 1024 * 1024  # an extension bigger than this is suspicious

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="extstore-net")


class NetError(Exception):
    pass


class RateLimited(NetError):
    """GitHub turned the request down because its hourly limit is used up."""


def _rate_limited(url: str, e: urllib.error.HTTPError) -> RateLimited | None:
    if urllib.parse.urlparse(url).hostname != "api.github.com" or e.code not in (403, 429):
        return None
    h = e.headers
    if h is None or (h.get("X-RateLimit-Remaining") != "0" and not h.get("Retry-After")):
        return None  # a plain 403: no access, not a limit
    when = ""
    try:
        reset = int(h.get("X-RateLimit-Reset") or 0) or time.time() + int(h.get("Retry-After") or 0)
        when = " until " + time.strftime("%H:%M", time.localtime(reset))
    except ValueError:
        pass
    signed = "" if os.environ.get("EXTSTORE_GITHUB_TOKEN") else " for requests without an account"
    return RateLimited(f"GitHub's API limit{signed} is used up{when}.")


def run_async(fn, callback=None, *args, **kwargs):
    """Run fn(*args) on the pool and call callback(result, error) on the
    main loop. Without GLib (tests, CLI) the callback runs on the worker."""

    def done(fut):
        try:
            res, err = fut.result(), None
        except Exception as e:  # noqa: BLE001 - handed to the UI
            res, err = None, e
        if callback is None:
            return
        try:
            from gi.repository import GLib

            # Default priority: an animating spinner can starve idle-priority sources.
            GLib.idle_add(lambda: (callback(res, err), False)[1], priority=GLib.PRIORITY_DEFAULT)
        except ImportError:
            callback(res, err)

    fut = _pool.submit(fn, *args, **kwargs)
    fut.add_done_callback(done)
    return fut


def _request(url: str, headers: dict | None = None):
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    token = os.environ.get("EXTSTORE_GITHUB_TOKEN")
    if token and urllib.parse.urlparse(url).hostname == "api.github.com":
        h["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=h)


def _check_scheme(url: str) -> None:
    scheme = urllib.parse.urlparse(url).scheme
    if scheme not in ("https", "http", "file"):
        raise NetError(f"Unsupported address: {url}")  # pragma: no mutate -- error wording only


def _check_length(url: str, resp, received: int) -> None:
    """http.client reports a body cut short of Content-Length as a normal end."""
    headers = getattr(resp, "headers", None)
    if headers is None or "chunked" in headers.get("Transfer-Encoding", "").lower():
        return
    expected = headers.get("Content-Length", "").strip()
    if expected.isdecimal() and int(expected) != received:
        raise NetError(f"{url} sent {received} of {expected} bytes")


def fetch_bytes(url: str, *, headers: dict | None = None, timeout: int = 30,
                limit: int = MAX_DOWNLOAD) -> bytes:
    _check_scheme(url)
    try:
        with urllib.request.urlopen(_request(url, headers), timeout=timeout) as resp:
            data = resp.read(limit + 1)
            if len(data) <= limit:
                _check_length(url, resp, len(data))
    except urllib.error.HTTPError as e:
        raise _rate_limited(url, e) or NetError(f"{url} answered {e.code}") from e
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise NetError(f"Couldn't reach {urllib.parse.urlparse(url).hostname or url}: {e}") from e
    if len(data) > limit:
        raise NetError(f"{url} is larger than {limit // (1024 * 1024)} MB")
    return data


def fetch_json(url: str, *, headers: dict | None = None, timeout: int = 30):
    data = fetch_bytes(url, headers=headers, timeout=timeout, limit=16 * 1024 * 1024)
    try:
        return json.loads(data)
    except ValueError as e:
        raise NetError(f"{url} did not return JSON") from e


def fetch_cached(url: str, *, max_age: int = 6 * 3600, timeout: int = 30) -> bytes:
    """Fetch with a disk cache; falls back to a stale copy when offline."""
    key = hashlib.sha256(url.encode()).hexdigest()
    path = paths.app_cache_dir() / "http" / key
    if path.exists() and time.time() - path.stat().st_mtime < max_age:
        return path.read_bytes()
    try:
        data = fetch_bytes(url, timeout=timeout)
    except NetError:
        if path.exists():
            return path.read_bytes()
        raise
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return data


def download_to_file(url: str, *, sha256: str | None = None, suffix: str = "") -> Path:
    """Download into a private temp file, checking the hash when given."""
    _check_scheme(url)
    fd, name = tempfile.mkstemp(prefix="extstore-", suffix=suffix, dir=paths.app_cache_dir())
    h = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(_request(url), timeout=60) as resp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD:
                    raise NetError(f"{url} is larger than {MAX_DOWNLOAD // (1024 * 1024)} MB")
                h.update(chunk)
                out.write(chunk)
            _check_length(url, resp, total)
    except urllib.error.HTTPError as e:
        os.unlink(name)
        raise NetError(f"{url} answered {e.code}") from e
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        os.unlink(name)
        raise NetError(f"Download failed: {e}") from e
    except BaseException:
        os.unlink(name)
        raise
    if sha256 and h.hexdigest().lower() != sha256.lower():
        os.unlink(name)
        raise NetError("The download doesn't match the checksum it was published with, so it wasn't installed.")
    return Path(name)


def copy_local(path: str | Path, suffix: str = "") -> Path:
    fd, name = tempfile.mkstemp(prefix="extstore-", suffix=suffix, dir=paths.app_cache_dir())
    os.close(fd)
    shutil.copyfile(path, name)
    return Path(name)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
