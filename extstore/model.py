# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain data types shared by the sources, the installer and the UI."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

UUID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{2,127}$")


class Trust(Enum):
    """How much review an extension's code has had before it reaches you."""

    EGO = "ego"  # reviewed by extensions.gnome.org volunteers
    CATALOG = "catalog"  # reviewed by the maintainers of a Extensions Store catalog
    UNREVIEWED = "unreviewed"  # straight from a git repository or a file
    SYSTEM = "system"  # shipped by the operating system
    UNKNOWN = "unknown"  # already installed, origin not recorded

    @property
    def label(self) -> str:
        return {
            Trust.EGO: "Reviewed on extensions.gnome.org",
            Trust.CATALOG: "Reviewed in catalog",
            Trust.UNREVIEWED: "Not reviewed",
            Trust.SYSTEM: "Part of the system",
            Trust.UNKNOWN: "Origin unknown",
        }[self]

    @property
    def css_class(self) -> str:
        return {
            Trust.EGO: "success",
            Trust.CATALOG: "success",
            Trust.UNREVIEWED: "warning",
            Trust.SYSTEM: "accent",
            Trust.UNKNOWN: "dim-label",
        }[self]


@dataclass
class Screenshot:
    url: str
    caption: str = ""


@dataclass
class Release:
    version: str
    shell_versions: list[str] = field(default_factory=list)
    download: str = ""  # URL of a .shell-extension.zip
    sha256: str = ""
    commit: str = ""
    ego_version_pk: int | None = None
    arch: str = ""  # Tuna builds are per architecture; "" fits any


@dataclass
class Listing:
    uuid: str
    name: str
    summary: str = ""
    description: str = ""
    author: str = ""
    homepage: str = ""
    license: str = ""
    icon: str = ""
    screenshots: list[Screenshot] = field(default_factory=list)
    releases: list[Release] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    trust: Trust = Trust.UNREVIEWED
    source_kind: str = "git"  # "ego", "catalog" or "git"
    source_name: str = ""  # human name of the catalog or forge
    git_url: str = ""
    git_subdir: str = ""
    reviewed_by: str = ""
    popularity: int = 0
    platform: str = "gnome"  # "gnome" (a GNOME Shell extension) or "tuna" (a Tuna Desktop one)
    capabilities: list[str] = field(default_factory=list)  # Tuna: what enabling it grants
    bundled: bool = False  # ships inside the desktop itself: nothing to download, off until turned on

    @property
    def newest_release(self) -> Release | None:
        """The newest release listed, whether or not it works here."""
        return _newest(self.releases)

    def release_for(self, shell_version: str | None) -> Release | None:
        """Newest release that works here: for GNOME, one that says it works
        with this GNOME Shell; for Tuna, one built for this machine's
        architecture (shell_version is then the extension API version)."""
        if self.platform == "tuna":
            from .desktop import machine
            return _newest([r for r in self.releases
                            if r.arch in ("", machine()) and (not shell_version or not r.shell_versions
                                                              or shell_version in r.shell_versions)])
        return _newest([r for r in self.releases
                        if not shell_version or shell_matches(r.shell_versions, shell_version)])

    def supported_shells(self) -> list[str]:
        seen: list[str] = []
        for rel in self.releases:
            for v in rel.shell_versions:
                if v not in seen:
                    seen.append(v)
        return sorted(seen, key=version_key, reverse=True)


def _newest(releases: list[Release]) -> Release | None:
    """The highest version, in any list order. Of equal versions the later
    listed wins: the submission tool appends new commits."""
    return max(reversed(releases), key=lambda r: version_key(r.version), default=None)


def shell_major(shell_version: str) -> str:
    """'47.2' -> '47', '3.38.4' -> '3.38', '48.beta' -> '48'."""
    parts = shell_version.split(".")
    if parts and parts[0] == "3" and len(parts) > 1:
        return f"3.{parts[1]}"
    return parts[0] if parts else shell_version


def shell_matches(declared: list[str], shell_version: str) -> bool:
    """Same rule GNOME Shell uses: a declared entry matches the running
    major version (or the full version for pre-40 shells)."""
    major = shell_major(shell_version)
    for entry in declared:
        entry = str(entry).strip()
        if entry == shell_version or entry == major:
            return True
        if shell_major(entry) == major and not entry.startswith("3."):
            # '47.0' style entries
            return True
    return False


def version_key(v: str):
    out = []
    for part in re.split(r"[.\-]", str(v)):
        try:
            # isdigit() also accepts characters such as '²' that int() rejects
            out.append((0, int(part)) if part.isdecimal() else (1, part))
        except ValueError:  # more digits than int() is willing to convert
            out.append((1, part))
    return out


# Categories offered when submitting; the issue form lists the same ones.
CATEGORIES = ["Appearance", "Panel", "Windows", "Workspaces", "Productivity", "Media",
              "Notifications", "System", "Accessibility", "Fun", "Other"]
