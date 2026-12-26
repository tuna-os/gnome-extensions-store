# SPDX-License-Identifier: GPL-3.0-or-later
"""Links that open GNOME Extensions Store.

The app registers the URL scheme `gnome-extensions-store:` and the file type
application/x-gnome-shell-extension (*.shell-extension.zip), so a button
on a README or web page, or a downloaded zip, opens straight into the
app. Accepted forms:

  gnome-extensions-store://install?git=<repo url>[&ref=<branch|tag|commit>][&subdir=<folder>]
  gnome-extensions-store://install?zip=<https url>[&sha256=<hex>]
  gnome-extensions-store://extension/<uuid>            show an extension's page
  gnome-extensions-store://catalog?url=<index.json>     offer to add a catalog
  gnome-extensions-store:https://github.com/owner/repo  shorthand for install?git=
  any https git URL, git@host:owner/repo, or a local .zip path

Nothing is ever installed from a link without the user confirming in the
app first.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

SCHEME = "gnome-extensions-store"
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


@dataclass
class LinkAction:
    kind: str  # "install-git", "install-zip", "install-file", "show", "add-catalog"
    target: str
    ref: str = ""
    subdir: str = ""
    sha256: str = ""


class LinkError(ValueError):
    pass


def _url_scheme(url: str, arg: str) -> str:
    try:
        return urllib.parse.urlparse(url).scheme
    except ValueError as e:  # e.g. "http://[" (invalid IPv6 host)
        raise LinkError(f"GNOME Extensions Store doesn't understand this link: {arg}") from e


def parse(arg: str) -> LinkAction:
    arg = arg.strip()
    if not arg:
        raise LinkError("Empty link.")
    try:
        p = urllib.parse.urlparse(arg)
    except ValueError as e:  # e.g. "http://[" (invalid IPv6 host)
        raise LinkError(f"GNOME Extensions Store doesn't understand this link: {arg}") from e

    if p.scheme == "file":
        return LinkAction("install-file", urllib.parse.unquote(p.path))
    if p.scheme == "":
        try:
            if arg.endswith(".zip") or Path(arg).exists():
                return LinkAction("install-file", str(Path(arg).expanduser().resolve()))
        except (ValueError, OSError, RuntimeError) as e:  # NUL bytes, ~user, loops
            raise LinkError(f"GNOME Extensions Store doesn't understand this link: {arg}") from e

    if p.scheme == SCHEME:
        rest = arg[len(SCHEME) + 1:]
        if rest.startswith(("http://", "https://", "git@", "ssh://")):
            return LinkAction("install-git", rest)
        # gnome-extensions-store://install?..., gnome-extensions-store:install?..., gnome-extensions-store://extension/uuid
        if rest.startswith("//"):
            rest = rest[2:]
        path, _, query = rest.partition("?")
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(query, keep_blank_values=False).items()}
        parts = [x for x in path.split("/") if x]
        verb = parts[0] if parts else ""
        if verb == "install":
            if q.get("git"):
                return LinkAction("install-git", q["git"], ref=q.get("ref", ""), subdir=q.get("subdir", ""))
            if q.get("zip"):
                z = q["zip"]
                if _url_scheme(z, arg) != "https":
                    raise LinkError("Zip links must use https.")
                sha = q.get("sha256", "")
                if sha and not SHA256_RE.fullmatch(sha):
                    raise LinkError("This install link's sha256 isn't a SHA-256 checksum (64 hex digits).")
                return LinkAction("install-zip", z, sha256=sha.lower())
            raise LinkError("This install link doesn't say what to install.")
        if verb == "extension" and len(parts) >= 2:
            return LinkAction("show", urllib.parse.unquote(parts[1]))
        if verb == "catalog" and q.get("url"):
            if _url_scheme(q["url"], arg) != "https":
                raise LinkError("Catalogs must use https.")
            return LinkAction("add-catalog", q["url"])
        raise LinkError(f"GNOME Extensions Store doesn't understand this link: {arg}")

    if p.scheme in ("http", "https") and p.path.endswith(".zip"):
        return LinkAction("install-zip", arg)
    if p.scheme in ("http", "https", "git", "ssh") or arg.startswith("git@"):
        return LinkAction("install-git", arg)
    raise LinkError(f"GNOME Extensions Store doesn't understand this link: {arg}")


def make_install_link(git_url: str, ref: str = "", subdir: str = "") -> str:
    q = {"git": git_url}
    if ref:
        q["ref"] = ref
    if subdir:
        q["subdir"] = subdir
    return f"{SCHEME}://install?{urllib.parse.urlencode(q)}"
