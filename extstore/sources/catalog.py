# SPDX-License-Identifier: GPL-3.0-or-later
"""GNOME Extensions Store catalogs: a static index.json anyone can host (the project's
own is built by CI in this repository and served from GitHub Pages).

Format (version 1), see docs/catalog-format.md:
{
  "format": 1,
  "name": "GNOME Extensions Store catalog",
  "sections": [{"id": "featured", "title": "...", "style": "banner", "uuids": [...]}],
  "extensions": [{
     "uuid": "...", "name": "...", "summary": "...", "description": "...",
     "author": "...", "license": "...", "homepage": "...", "icon": "...",
     "categories": ["..."], "screenshots": [{"url": "...", "caption": "..."}],
     "source": {"git": "https://...", "subdir": ""},
     "review": {"status": "reviewed", "by": "...", "date": "..."},
     "releases": [{"version": "3", "commit": "<sha>", "shell_versions": ["48", "49"],
                   "download": "https://.../uuid-v3.shell-extension.zip", "sha256": "..."}]
  }]
}
Downloads are refused unless their sha256 matches. Entries with
"origin": "ego" are copies of extensions.gnome.org listings; they carry no
downloads and install from extensions.gnome.org.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field

from .. import net
from ..model import Listing, Release, Screenshot, Trust
from . import ego as ego_mod


@dataclass
class Section:
    id: str
    title: str
    uuids: list[str]
    style: str = "grid"  # "banner" or "grid"
    subtitle: str = ""


@dataclass
class Catalog:
    name: str
    url: str
    listings: list[Listing] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    submit_url: str = ""  # where authors send new extensions


class CatalogError(Exception):
    pass


def _abs(base: str, u: str) -> str:
    return urllib.parse.urljoin(base, u) if u else ""


def _str(v) -> str:
    """v as text if it's a string or a number, else ""."""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return ""
    try:
        return str(v)
    except ValueError:  # an integer too long to print
        return ""


def _only_str(v) -> str:
    """For what identifies or verifies something: a number doesn't count."""
    return v if isinstance(v, str) else ""


def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _url(v) -> str:
    """v if it's a string that parses as a URL, else ""."""
    if not isinstance(v, str):
        return ""
    try:
        urllib.parse.urlsplit(v)
    except ValueError:  # e.g. an unclosed "[" in the host
        return ""
    return v


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _strs(v) -> list[str]:
    return [_str(x) for x in _list(v) if _str(x)]


def _clean_entry(e) -> dict:
    """An entry with every field of the type expected; other values are emptied."""
    e = _dict(e)
    src, review = _dict(e.get("source")), _dict(e.get("review"))
    text = ("summary", "description", "author", "license", "origin", "platform")
    return {
        **{k: _str(e.get(k)) for k in text},
        "uuid": _only_str(e.get("uuid")),
        "name": _only_str(e.get("name")),
        "homepage": _url(e.get("homepage")),
        "icon": _url(e.get("icon")),
        "bundled": e.get("bundled") is True,
        "categories": _strs(e.get("categories")),
        "capabilities": _strs(e.get("capabilities")),
        "source": {"git": _url(src.get("git")), "subdir": _str(src.get("subdir"))},
        "review": {k: _str(review.get(k)) for k in ("status", "by")},
        "ego": {"downloads": _int(_dict(e.get("ego")).get("downloads")) or 0},
        "screenshots": [{"url": _url(s.get("url")), "caption": _str(s.get("caption"))}
                        for s in map(_dict, _list(e.get("screenshots")))],
        "releases": [{**{k: _str(r.get(k)) for k in ("version", "commit", "arch")},
                      "sha256": _only_str(r.get("sha256")),
                      "download": _url(r.get("download")),
                      "shell_versions": _strs(r.get("shell_versions")),
                      "ego_version_pk": _int(r.get("ego_version_pk"))}
                     for r in _list(e.get("releases")) if isinstance(r, dict)],
    }


def parse(data: dict, url: str, name: str = "") -> Catalog:
    if not isinstance(data, dict) or type(data.get("format")) is not int or data.get("format") != 1:
        raise CatalogError(f"{url} isn't a GNOME Extensions Store catalog (format 1).")
    entries = data.get("extensions", [])
    if not isinstance(entries, list):
        raise CatalogError(f"{url} has no list of extensions.")
    cat = Catalog(name=_only_str(data.get("name")) or name or url, url=url,
                  submit_url=_url(data.get("submit_url")))
    for e in map(_clean_entry, entries):
        if not e["uuid"] or not e["name"]:
            continue
        if e["origin"] == "ego":
            # A copy of an extensions.gnome.org listing, so curated sections
            # can mix EGO extensions with the catalog's own. Installed from
            # EGO through GNOME Shell, never from this catalog.
            cat.listings.append(ego_mod.listing_from_entry(e))
            continue
        review = e["review"]
        bundled = e["platform"] == "tuna" and e["bundled"]
        reviewed = review["status"] == "reviewed"
        rels = []
        for r in e["releases"]:
            if not r["download"] or not r["sha256"]:
                continue  # a release without a checksum is never offered
            rels.append(Release(
                version=r["version"],
                shell_versions=r["shell_versions"],
                download=_abs(url, r["download"]),
                sha256=r["sha256"],
                commit=r["commit"],
                arch=r["arch"],
            ))
        src = e["source"]
        cat.listings.append(Listing(
            uuid=e["uuid"],
            name=e["name"],
            summary=e["summary"],
            description=e["description"],
            author=e["author"],
            homepage=e["homepage"] or src["git"],
            license=e["license"],
            icon=_abs(url, e["icon"]),
            screenshots=[Screenshot(_abs(url, s["url"]), s["caption"]) for s in e["screenshots"] if s["url"]],
            releases=rels,
            categories=e["categories"],
            trust=Trust.SYSTEM if bundled else Trust.CATALOG if reviewed else Trust.UNREVIEWED,
            bundled=bundled,
            platform="tuna" if e["platform"] == "tuna" else "gnome",
            capabilities=e["capabilities"] if e["platform"] == "tuna" else [],
            source_kind="catalog",
            source_name=cat.name,
            git_url=src["git"],
            git_subdir=src["subdir"],
            reviewed_by=review["by"] if reviewed else "",
        ))
    for s in _list(data.get("sections")):
        if isinstance(s, dict) and (title := _only_str(s.get("title"))):
            cat.sections.append(Section(
                id=_str(s.get("id")) or title, title=title,
                uuids=_strs(s.get("uuids")),
                style=_str(s.get("style")) or "grid", subtitle=_str(s.get("subtitle")),
            ))
    return cat


def load(url: str, name: str = "", *, max_age: int = 3600) -> Catalog:
    try:
        raw = net.fetch_cached(url, max_age=max_age)
        data = json.loads(raw)
    except (ValueError, RecursionError) as e:  # RecursionError: nested too deeply
        raise CatalogError(f"{url} isn't valid JSON.") from e
    return parse(data, url, name)
