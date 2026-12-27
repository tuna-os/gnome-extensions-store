# SPDX-License-Identifier: GPL-3.0-or-later
"""User and distributor configuration.

config.json in the user config dir:
    {"catalogs": [{"name": "...", "url": "https://.../index.json"}],
     "use_ego": true}

Distributors add catalogs with files in <dir>/catalogs.d/*.json, each
{"name": ..., "url": ..., "curated": true}. A catalog marked curated
provides the sections on the Explore page.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

DEFAULT_CATALOGS = [
    {
        "name": "GNOME Extensions Store catalog",
        "url": "https://tuna-os.github.io/gnome-extensions-store/index.json",
        "curated": True,
    }
]


@dataclass
class CatalogRef:
    name: str
    url: str
    curated: bool = False
    origin: str = "user"  # "user", "distributor" or "default"


@dataclass
class Config:
    catalogs: list[CatalogRef] = field(default_factory=list)
    use_ego: bool = True
    path: Path | None = None

    def save(self) -> None:
        path = self.path or paths.app_config_dir() / "config.json"
        data = {
            "catalogs": [
                {"name": c.name, "url": c.url, "curated": c.curated}
                for c in self.catalogs
                if c.origin == "user"
            ],
            "use_ego": self.use_ego,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(path)

    def add_catalog(self, name: str, url: str) -> CatalogRef:
        for c in self.catalogs:
            if c.url == url:
                return c
        ref = CatalogRef(name=name, url=url, origin="user")
        self.catalogs.append(ref)
        self.save()
        return ref

    def remove_catalog(self, url: str) -> None:
        self.catalogs = [c for c in self.catalogs if not (c.url == url and c.origin == "user")]
        self.save()


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _valid_entry(data, default_name: str) -> bool:
    """A catalog entry needs a non-empty string url and, when present, a string name."""
    if not isinstance(data, dict):
        return False
    url = data.get("url")
    return isinstance(url, str) and bool(url) and isinstance(data.get("name", default_name), str)


def load() -> Config:
    cfg = Config(path=paths.app_config_dir() / "config.json")
    seen: set[str] = set()

    for d in paths.distributor_config_dirs():
        cdir = d / "catalogs.d"
        if not cdir.is_dir():
            continue
        for f in sorted(cdir.glob("*.json")):
            data = _read_json(f)
            if _valid_entry(data, f.stem) and data["url"] not in seen:
                seen.add(data["url"])
                cfg.catalogs.append(
                    CatalogRef(
                        name=str(data.get("name", f.stem)),
                        url=str(data["url"]),
                        curated=bool(data.get("curated", False)),
                        origin="distributor",
                    )
                )

    user = _read_json(cfg.path) if cfg.path and cfg.path.exists() else None
    if isinstance(user, dict):
        cfg.use_ego = bool(user.get("use_ego", True))
        entries = user.get("catalogs", [])
        for c in entries if isinstance(entries, list) else []:
            if _valid_entry(c, "") and c["url"] not in seen:
                seen.add(c["url"])
                cfg.catalogs.append(
                    CatalogRef(str(c.get("name", c["url"])), str(c["url"]), bool(c.get("curated")), "user")
                )

    if not any(c.origin == "distributor" for c in cfg.catalogs):
        for c in DEFAULT_CATALOGS:
            if c["url"] not in seen:
                cfg.catalogs.insert(0, CatalogRef(c["name"], c["url"], c["curated"], "default"))
    return cfg
