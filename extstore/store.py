# SPDX-License-Identifier: GPL-3.0-or-later
"""Glue between sources, the installer and GNOME Shell. No widgets here;
every method that touches the network or disk is safe to run on a worker
thread, apart from those that talk to the shell (main thread)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

from . import config as config_mod
from . import desktop, installer, net, tuna
from .model import Listing, Release, Trust, shell_matches, version_key
from .sources import catalog as catalog_mod
from .sources import ego, gitsource


def all_section_heading(total: int, shell_version: str | None, all_versions: bool) -> tuple[str, str]:
    """Title and subtitle of the extensions.gnome.org list at the end of Explore.
    They name the GNOME version while the list is limited to it."""
    if shell_version and not all_versions:
        major = str(shell_version).split(".")[0]
        title = f"{total:,} for GNOME {major}" if total else f"Extensions for GNOME {major}"
        return title, "Most downloaded first, with a release for your GNOME version."
    title = f"All {total:,} on extensions.gnome.org" if total else "All of extensions.gnome.org"
    return title, "Most downloaded first."


@dataclass
class UpdateInfo:
    uuid: str
    name: str
    current: str
    available: str
    source: str  # "catalog", "git" or "ego"
    listing: Listing | None = None
    gref: gitsource.GitRef | None = None


@dataclass
class Store:
    shell: object  # ShellBridge; kept loose so tests can pass a fake
    cfg: config_mod.Config = field(default_factory=config_mod.load)
    catalogs: list[catalog_mod.Catalog] = field(default_factory=list)
    catalog_errors: list[str] = field(default_factory=list)
    platform: str = field(default_factory=desktop.detect)  # "gnome" or "tuna"

    @property
    def shell_version(self) -> str | None:
        """GNOME Shell's version, or Tuna's extension API version."""
        return getattr(self.shell, "shell_version", None)

    @property
    def every_version_default(self) -> bool:
        """Whether extensions.gnome.org lists start with every GNOME version.
        They start compatible-only whenever the running version is known."""
        return not self.shell_version

    @property
    def ego_enabled(self) -> bool:
        """extensions.gnome.org only has GNOME Shell extensions."""
        return self.cfg.use_ego and self.platform == desktop.GNOME

    @property
    def platform_name(self) -> str:
        return desktop.NAMES[self.platform]

    # --- browsing -------------------------------------------------------

    def refresh_catalogs(self, max_age: int = 3600) -> list[catalog_mod.Catalog]:
        cats, errs = [], []
        for ref in self.cfg.catalogs:
            try:
                cats.append(catalog_mod.load(ref.url, ref.name, max_age=max_age))
            except (catalog_mod.CatalogError, net.NetError) as e:
                errs.append(f"{ref.name}: {e}")
        self.catalogs, self.catalog_errors = cats, errs
        return cats

    def catalog_listings(self) -> list[Listing]:
        """Every listing the catalogs carry, their own extensions first and
        then their copies of extensions.gnome.org listings (left out when
        extensions.gnome.org is turned off)."""
        seen, own, mirrored = set(), [], []
        for c in self.catalogs:
            for l in c.listings:
                if l.uuid in seen or l.platform != self.platform:
                    continue
                if l.source_kind == "ego":
                    if self.ego_enabled:
                        mirrored.append(l)
                    continue
                seen.add(l.uuid)
                own.append(l)
        mirrored = [l for l in mirrored if l.uuid not in seen and not seen.add(l.uuid)]
        return own + mirrored

    def own_listings(self, catalog) -> list[Listing]:
        """A catalog's own extensions: those beyond extensions.gnome.org."""
        return [l for l in catalog.listings if l.source_kind != "ego" and l.platform == self.platform]

    def find(self, uuid: str) -> Listing | None:
        for l in self.catalog_listings():
            if l.uuid == uuid:
                return l
        if self.ego_enabled:
            return ego.info(uuid, self.shell_version)
        return None

    def search_catalogs(self, text: str) -> list[Listing]:
        words = text.lower().split()
        out = []
        for l in self.catalog_listings():
            if l.source_kind == "ego":
                continue  # found by the extensions.gnome.org search instead
            hay = " ".join([l.name, l.summary, l.description, l.author, l.uuid, *l.categories]).lower()
            if all(w in hay for w in words):
                out.append(l)
        out.sort(key=lambda l: (text.lower() not in l.name.lower(), l.name.lower()))
        return out

    def search_ego(self, text: str, page: int = 1, sort: str = "popularity"):
        if not self.ego_enabled:
            return [], 0
        if sort == "updated":
            return ego.query_updated(text, shell_version=self.shell_version), 1
        return ego.query(text, sort=sort, page=page, shell_version=self.shell_version)

    def browse_ego(self, text: str = "", page: int = 1, sort: str = "downloads",
                   every_version: bool = False):
        """A page of all extensions.gnome.org matches: (listings, pages, total).
        With every_version, also those with no release for this GNOME."""
        if not self.ego_enabled:
            return [], 0, 0
        return ego.browse(text, sort=sort, page=page,
                          shell_version=None if every_version else self.shell_version)

    def explore_lists(self, every_version: bool, recent: list[Listing] | None = None):
        """Explore's extensions.gnome.org lists: (a browse_ego page, the newest,
        error). The newest are only asked for when `recent` is None, and stay
        None if that fails (worker thread)."""
        popular, errs = ([], 0, 0), []
        if self.ego_enabled:
            # Independent queries: one failing leaves the other section.
            # (extensions.gnome.org's sorts are popularity, downloads,
            # created, name and relevance; "recent" now answers 404.)
            try:
                popular = self.browse_ego("", 1, "downloads", every_version)
            except net.NetError as e:
                errs.append(str(e))
            if recent is None:
                try:
                    recent, _ = self.search_ego("", sort="created")
                except net.NetError as e:
                    errs.append(str(e))
        return popular, recent, "; ".join(errs) or None

    def upgrade_support(self, installed, target: int) -> list[tuple[object, str]]:
        """For each extension, whether it has a release for GNOME `target`:
        "yes", "no", or "unknown" when nothing lists it (worker thread)."""
        known = {l.uuid: l for l in self.catalog_listings()}
        out = []
        for inst in installed:
            listing = ego.info(inst.uuid) if self.ego_enabled else None
            listing = listing or known.get(inst.uuid)
            shells = list(inst.shell_versions)
            if listing and listing.releases:
                shells += listing.supported_shells()
            if any(str(v).split(".")[0] == str(target) for v in shells):
                out.append((inst, "yes"))
            else:
                out.append((inst, "no" if listing and listing.releases else "unknown"))
        return out

    def is_compatible(self, listing: Listing) -> bool:
        return self.shell_version is None or listing.release_for(self.shell_version) is not None

    def visible_listings(self, listings: list[Listing], every_version: bool) -> list[Listing]:
        """What an Explore section shows: while the "Only for GNOME X" switch is
        on, only what works with this GNOME. Tuna has no switch."""
        if every_version or self.platform != desktop.GNOME:
            return listings
        return [l for l in listings if self.is_compatible(l)]

    # --- installing (worker thread) ----------------------------------------

    def _should_stage(self, uuid: str, loaded_uuids: set[str]) -> bool:
        """An extension the shell already has in memory keeps running that code;
        its new files take effect at the next login."""
        return uuid in loaded_uuids

    def install_catalog_release(self, listing: Listing, release: Release, loaded_uuids: set[str],
                                allow_unsupported: bool = False) -> installer.InstallResult:
        if not release.sha256:
            raise installer.InstallError("The catalog didn't publish a checksum for this download.")
        path = net.download_to_file(release.download, sha256=release.sha256, suffix=".zip")
        try:
            if listing.platform == desktop.TUNA:
                res = tuna.install_package(path, expect_id=listing.uuid)
            else:
                res = installer.install_zip(path, shell_version=self.shell_version,
                                            allow_unsupported=allow_unsupported,
                                            stage=self._should_stage(listing.uuid, loaded_uuids),
                                            expect_uuid=listing.uuid)
        finally:
            path.unlink(missing_ok=True)
        installer.save_origin(listing.uuid, {
            "source": "catalog", "catalog": listing.source_name, "version": release.version,
            "commit": release.commit, "sha256": release.sha256, "trust": listing.trust.value,
            "git": listing.git_url, "subdir": listing.git_subdir,
        })
        return res

    def install_fetched(self, fetched: gitsource.Fetched, loaded_uuids: set[str],
                        allow_unsupported: bool = False) -> installer.InstallResult:
        insp = installer.inspect_zip(fetched.zip_path)
        res = installer.install_zip(fetched.zip_path, shell_version=self.shell_version,
                                    allow_unsupported=allow_unsupported,
                                    stage=self._should_stage(insp.uuid, loaded_uuids))
        g = fetched.ref
        installer.save_origin(res.uuid, {
            "source": "git" if g.forge != "zip" else "zip",
            "git": g.url, "forge": g.forge, "ref": g.ref, "subdir": g.subdir,
            "commit": fetched.commit, "release": fetched.release_tag, "kind": fetched.kind,
            "sha256": net.sha256_file(fetched.zip_path), "trust": Trust.UNREVIEWED.value,
            "version": str(res.metadata.get("version-name") or res.metadata.get("version") or ""),
        })
        return res

    def install_file(self, path, loaded_uuids: set[str], allow_unsupported: bool = False):
        if self.platform == desktop.TUNA:
            res = tuna.install_package(path)
        else:
            insp = installer.inspect_zip(path)
            res = installer.install_zip(path, shell_version=self.shell_version,
                                        allow_unsupported=allow_unsupported,
                                        stage=self._should_stage(insp.uuid, loaded_uuids))
        installer.save_origin(res.uuid, {
            "source": "file", "sha256": net.sha256_file(path), "trust": Trust.UNREVIEWED.value,
            "version": str(res.metadata.get("version-name") or res.metadata.get("version") or ""),
        })
        return res

    # --- updates (worker thread) ------------------------------------------

    def find_updates(self, installed_uuids: list[str]) -> list[UpdateInfo]:
        origins = installer.load_origins()
        by_uuid = {l.uuid: l for l in self.catalog_listings()}
        out = []
        for uuid in installed_uuids:
            o = origins.get(uuid)
            if not o:
                continue
            meta = (installer.read_installed_metadata(uuid) if self.platform == desktop.GNOME else None) or {}
            name = str(meta.get("name", uuid))
            if o.get("source") == "catalog" and uuid in by_uuid:
                listing = by_uuid[uuid]
                rel = listing.release_for(self.shell_version)
                if rel and (version_key(rel.version) > version_key(o.get("version", "0"))
                            or (rel.commit and o.get("commit") and rel.commit != o["commit"]
                                and rel.version == o.get("version"))):
                    out.append(UpdateInfo(uuid, name, o.get("version", ""), rel.version, "catalog", listing=listing))
            elif o.get("source") == "git" and o.get("git") and self.platform == desktop.GNOME:
                try:
                    g = gitsource.parse(o["git"], o.get("ref", ""), o.get("subdir", ""))
                    if o.get("kind") == "release" or (not o.get("ref") and o.get("release")):
                        # Installed from a release's zip. A link to one tag stays on it; otherwise
                        # it follows the newest release, which is what fetch() installs.
                        tag = "" if o.get("ref") else gitsource.latest_release(g)
                        if tag and tag != o.get("release"):
                            out.append(UpdateInfo(uuid, name, o.get("release") or o.get("version", ""),
                                                  tag, "git", gref=g))
                        continue
                    head = gitsource.latest_commit(g)
                except (gitsource.SourceError, net.NetError, OSError, subprocess.SubprocessError):
                    continue
                if head and o.get("commit") and head != o["commit"]:
                    out.append(UpdateInfo(uuid, name, o["commit"][:8], head[:8], "git", gref=g))
        return out


def compatible_release(listing: Listing, shell_version: str | None) -> Release | None:
    return listing.release_for(shell_version)


__all__ = ["Store", "UpdateInfo", "compatible_release", "shell_matches"]
