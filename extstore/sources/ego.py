# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only client for extensions.gnome.org's public JSON API.

Installing an EGO extension goes through GNOME Shell's own
InstallRemoteExtension, so EGO's review and download path is unchanged.
"""

from __future__ import annotations

import html.parser
import math
import re
import urllib.parse
from dataclasses import dataclass

from .. import net
from ..model import Listing, Release, Screenshot, Trust

BASE = "https://extensions.gnome.org"
DEFAULT_ICON = "/static/images/plugin.png"

# Sort choices for search results, as Extension Manager offers them.
SORTS = [("popularity", "Popularity"), ("downloads", "Downloads"), ("updated", "Recently Updated"),
         ("created", "Newest"), ("relevance", "Relevance")]


# The API is not ours: a value of an unexpected type counts as missing.
def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _str(v) -> str:
    return v if isinstance(v, str) else ""


def _int(v) -> int | None:
    """v as an integer that fits in 64 bits, if it is or spells one."""
    if isinstance(v, float) and not v.is_integer():
        return None
    try:
        n = int(v) if not isinstance(v, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n is not None and -2**63 <= n < 2**63 else None


def _float(v) -> float:
    """v as a finite number, if it is or spells one, else 0."""
    try:
        n = float(v) if not isinstance(v, bool) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def _text(v) -> str:
    """A version, which may be a string or a number."""
    if isinstance(v, float):
        return str(v) if math.isfinite(v) else ""
    return v if isinstance(v, str) else str(n) if (n := _int(v)) is not None else ""


def _uuid(d) -> str:
    return _str(_dict(d).get("uuid"))


def _require_uuid(d) -> str:
    if not (uuid := _uuid(d)):
        raise ValueError("extension record has no usable uuid")
    return uuid


def _abs(url) -> str:
    if not isinstance(url, str) or not url or url == DEFAULT_ICON:
        return ""
    try:
        return urllib.parse.urljoin(BASE, url)
    except ValueError:  # e.g. an unclosed "[" in the host
        return ""


def _releases(version_map) -> list[Release]:
    by_version: dict[str, Release] = {}
    for shell, info in _dict(version_map).items():
        if not isinstance(info, dict):
            continue
        v = _text(info.get("version"))
        rel = by_version.setdefault(v, Release(version=v, ego_version_pk=_int(info.get("pk"))))
        rel.shell_versions.append(str(shell))
    rels = list(by_version.values())
    rels.sort(key=lambda r: _int(r.version) or 0, reverse=True)
    return rels


def listing_from_json(d: dict) -> Listing:
    """Raises ValueError if the record has no usable uuid."""
    uuid = _require_uuid(d)
    desc = _str(d.get("description")).strip()
    summary = desc.split("\n", 1)[0][:160]
    shot = _abs(d.get("screenshot"))
    return Listing(
        uuid=uuid,
        name=_str(d.get("name")) or uuid,
        summary=summary,
        description=desc,
        author=_str(d.get("creator")),
        homepage=_str(d.get("url")),
        icon=_abs(d.get("icon")),
        screenshots=[Screenshot(shot)] if shot else [],
        releases=_releases(d.get("shell_version_map")),
        trust=Trust.EGO,
        source_kind="ego",
        source_name="extensions.gnome.org",
        git_url=_str(d.get("url")),
        reviewed_by="extensions.gnome.org",
        popularity=_int(d.get("downloads")) or 0,
    )


def catalog_entry(d: dict) -> dict:
    """An EGO API record as a catalog entry with "origin": "ego", the shape
    tools/catalog.py mirrors into the published catalog. The app installs
    these through GNOME Shell from extensions.gnome.org, as for any EGO
    listing. Raises ValueError if the record has no usable uuid."""
    uuid = _require_uuid(d)
    desc = _str(d.get("description")).strip()
    rels = _releases(d.get("shell_version_map"))
    shot = _abs(d.get("screenshot"))
    entry = {
        "uuid": uuid,
        "name": _str(d.get("name")) or uuid,
        "summary": desc.split("\n", 1)[0][:160],
        "description": desc,
        "author": _str(d.get("creator")),
        "homepage": _str(d.get("url")),
        "icon": _abs(d.get("icon")),
        "screenshots": [{"url": shot}] if shot else [],
        "origin": "ego",
        "ego": {"pk": _int(d.get("pk")), "link": _abs(d.get("link")), "downloads": _int(d.get("downloads")) or 0},
        "releases": [{"version": r.version, "shell_versions": r.shell_versions,
                      "ego_version_pk": r.ego_version_pk} for r in rels],
    }
    return entry


def listing_from_entry(e: dict, source_name: str = "extensions.gnome.org") -> Listing:
    """The reverse of catalog_entry, for entries read back from a catalog.
    Raises ValueError if the entry has no usable uuid."""
    uuid = _require_uuid(e)
    rels = []
    for r in _list(e.get("releases")):
        if isinstance(r, dict):
            rels.append(Release(version=_text(r.get("version")),
                                shell_versions=[t for v in _list(r.get("shell_versions")) if (t := _text(v))],
                                ego_version_pk=_int(r.get("ego_version_pk"))))
    return Listing(
        uuid=uuid,
        name=_str(e.get("name")) or uuid,
        summary=_str(e.get("summary")),
        description=_str(e.get("description")),
        author=_str(e.get("author")),
        homepage=_str(e.get("homepage")),
        icon=_abs(e.get("icon")),
        screenshots=[Screenshot(url, _str(s.get("caption")))
                     for s in _list(e.get("screenshots")) if isinstance(s, dict) and (url := _abs(s.get("url")))],
        releases=rels,
        categories=[c for c in _list(e.get("categories")) if isinstance(c, str)],
        trust=Trust.EGO,
        source_kind="ego",
        source_name=source_name,
        git_url=_str(e.get("homepage")),
        reviewed_by="extensions.gnome.org",
        popularity=_int(_dict(e.get("ego")).get("downloads")) or 0,
    )


def query_raw(search: str = "", *, sort: str = "popularity", page: int = 1,
              shell_version: str | None = None, per_page: int = 24) -> dict:
    params = {"search": search, "sort": sort, "page": page, "n_per_page": per_page}
    if shell_version:
        params["shell_version"] = shell_version.split(".")[0]
    return net.fetch_json(f"{BASE}/extension-query/?{urllib.parse.urlencode(params)}")


def query(search: str = "", *, sort: str = "popularity", page: int = 1,
          shell_version: str | None = None, per_page: int = 24) -> tuple[list[Listing], int]:
    data = query_raw(search, sort=sort, page=page, shell_version=shell_version, per_page=per_page)
    data = _dict(data)
    items = [listing_from_json(e) for e in _list(data.get("extensions")) if _uuid(e)]
    return items, _int(data.get("numpages")) or 1


# extensions.gnome.org sends at most this many extensions a page, whatever
# n_per_page asks for, and its "total" field counts only that page.
PAGE_SIZE = 25


def browse(search: str = "", *, sort: str = "downloads", page: int = 1,
           shell_version: str | None = None) -> tuple[list[Listing], int, int]:
    """One page of every match, for paging through all of them: the
    listings, how many pages there are and, on the first page, how many
    extensions match (0 on later pages)."""
    data = query_raw(search, sort=sort, page=page, shell_version=shell_version, per_page=PAGE_SIZE)
    data = _dict(data)
    items = [listing_from_json(e) for e in _list(data.get("extensions")) if _uuid(e)]
    pages = _int(data.get("numpages")) or 1
    total = 0
    if page == 1:
        if pages <= 1:
            total = len(items)
        else:
            # Every page but the last is full; count the last one.
            last = query_raw(search, sort=sort, page=pages, shell_version=shell_version, per_page=PAGE_SIZE)
            total = (pages - 1) * len(items) + sum(bool(_uuid(e)) for e in _list(_dict(last).get("extensions")))
    return items, pages, total


def info(uuid: str, shell_version: str | None = None) -> Listing | None:
    params = {"uuid": uuid}
    if shell_version:
        params["shell_version"] = shell_version.split(".")[0]
    try:
        data = net.fetch_json(f"{BASE}/extension-info/?{urllib.parse.urlencode(params)}")
    except net.NetError:
        return None
    return listing_from_json(data) if _uuid(data) else None


# How many pages of matches "Recently Updated" orders (25 extensions a page).
UPDATED_POOL_PAGES = 4


def newest_upload(listing: Listing) -> int:
    """The id of the extension's newest version on extensions.gnome.org.
    Ids only grow, so a larger one was uploaded later."""
    return max((r.ego_version_pk or 0 for r in listing.releases), default=0)


def query_updated(search: str = "", *, shell_version: str | None = None,
                  pages: int = UPDATED_POOL_PAGES, per_page: int = 24) -> list[Listing]:
    """Matches for `search`, most recently updated first.

    extensions.gnome.org can't sort by this itself: the "updated" field its
    v1 API orders by stopped changing in 2023 (dash-to-dock's says 2023-10-09
    though it has had a GNOME 51 release since), and nothing else records
    uploads. So this takes the best matches, as extensions.gnome.org's own
    search orders them, and sorts them by their newest version. Those records
    also carry the GNOME versions each extension supports."""
    found: dict[str, Listing] = {}
    for page in range(1, pages + 1):
        items, numpages = query(search, sort="relevance", page=page, shell_version=shell_version)
        for l in items:
            found.setdefault(l.uuid, l)
        if page >= numpages:
            break
    return sorted(found.values(), key=newest_upload, reverse=True)[:per_page]


@dataclass
class Comment:
    author: str
    text: str
    date: str
    stars: int  # 0 when the comment carries no rating
    by_creator: bool


@dataclass
class Reviews:
    average: float
    count: int
    comments: list[Comment]


class _Text(html.parser.HTMLParser):
    """Comment markup to plain text: nothing from the site is used as markup."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "li", "pre"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(markup: str) -> str:
    p = _Text()
    try:
        p.feed(_str(markup))
        p.close()
    except (ValueError, AssertionError):
        # A character reference too long for int(), or on older Pythons a
        # bad "<![" section: keep what was parsed before it.
        pass
    return re.sub(r"\n{3,}", "\n\n", "".join(p.parts)).strip()


def parse_comments(data: list) -> list[Comment]:
    out = []
    for c in _list(data):
        if not isinstance(c, dict):
            continue
        text = plain_text(c.get("comment"))
        if not text:
            continue
        out.append(Comment(author=_str(_dict(c.get("author")).get("username")), text=text,
                           date=_str(_dict(c.get("date")).get("standard")),
                           stars=max(0, min(5, int(_float(c.get("rating"))))),
                           by_creator=bool(c.get("is_extension_creator"))))
    return out


def reviews(uuid: str, *, show_all: bool = False) -> Reviews:
    d = _dict(net.fetch_json(f"{BASE}/api/v1/extensions/{urllib.parse.quote(uuid, safe='@')}/"))
    pk = d.get("id")
    if not isinstance(pk, int) or _int(pk) is None:
        raise net.NetError(f"extensions.gnome.org sent no id for {uuid}")
    params = urllib.parse.urlencode({"pk": pk, "all": "true" if show_all else "false"})
    comments = parse_comments(net.fetch_json(f"{BASE}/comments/all/?{params}"))
    return Reviews(average=_float(d.get("rating")), count=_int(d.get("rated")) or 0, comments=comments)
