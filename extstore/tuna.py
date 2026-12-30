# SPDX-License-Identifier: GPL-3.0-or-later
"""Tuna Desktop extensions: a TOML manifest plus a program the shell starts.

Layout in an XDG data dir (user: ~/.local/share, system: /usr/share):

    tuna/extensions/<id>.toml     the manifest (exec, capabilities, ...)
    tuna/extensions/<id>/...      the program and its files (user installs)

A user manifest names its program relative to the manifest's own directory,
so a package is a zip holding `<id>.toml` and an `<id>/` folder, and `exec`
points inside that folder. Enabling an extension (org.tuna.shell.extensions
enabled-extensions) grants the capabilities its manifest declares, so the app
always shows them before installing. Format: docs/extensions.md in
tuna-os/tuna-desktop; the shell rejects unknown keys and capabilities, and so
do we.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import stat
import tempfile
import time
import tomllib
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import paths
from .installer import (
    MAX_FILES, MAX_UNPACKED, UNPACK_ERRORS, InstallError, InstallResult, _safe_member,
)

API_VERSION = 1
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9][A-Za-z0-9_-]*){2,}$")
SUFFIX = ".tuna-extension.zip"

CAPABILITIES = {
    "add-indicator": "Show an icon in the top bar that reports when you press it",
    "add-panel-menu": "Add a top-bar button that opens a menu",
    "add-quick-settings-toggle": "Add a toggle to Quick Settings",
    "send-notification": "Show notifications",
    "supersede-tray-items": "Hide the tray icons of the apps it replaces",
    "set-clipboard": "Copy to the clipboard when you choose a menu row",
    "decorate-shell": "Mark the Quick Settings power button with a colour and a badge",
    "read-system-status": "See how long the system has been on and whether an update is waiting for a restart",
    "add-search-provider": "See what you type in search after its prefix",
}

_TOP_KEYS = {"id", "name", "description", "exec", "api", "capabilities", "license", "url",
             "gnome-uuid", "supersedes-tray-item", "search-prefix", "settings", "sandbox", "screenshot"}
_TRAY_KEYS = {"id", "title", "process"}
_SANDBOX_KEYS = {"fs-read", "fs-write", "net-connect", "dbus-talk"}
_SCREENSHOT_KEYS = {"file", "caption"}
MAX_SANDBOX_ENTRIES = 32
MAX_SCREENSHOTS = 8
_SEARCH_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,15} ")
_DBUS_SEGMENT_RE = re.compile(r"[A-Za-z_-][A-Za-z0-9_-]*")
_DBUS_REFUSED = {"org.freedesktop.systemd1", "org.freedesktop.Flatpak"}
_SETTINGS_KEYS = {"schema", "row"}
_ROW_KEYS = {"key", "title", "subtitle", "group", "widget", "choices", "min", "max", "step"}
_ROW_WIDGETS = {"switch", "combo", "spin", "entry", "string-list", "command-list"}
_CHOICE_KEYS = {"value", "label"}


def user_dir() -> Path:
    return paths.host_data_home() / "tuna" / "extensions"


def system_dirs() -> list[Path]:
    dirs: list[Path] = []
    prefixes = ["/run/host/usr/share", "/run/host/usr/local/share"] if paths.in_flatpak() else []
    if not paths.in_flatpak():
        prefixes += os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")
    for p in prefixes:
        d = Path(p) / "tuna" / "extensions"
        if d not in dirs:
            dirs.append(d)
    return dirs


@dataclass
class Manifest:
    id: str
    name: str
    exec: str
    description: str = ""
    license: str = ""
    url: str = ""
    capabilities: list[str] = field(default_factory=list)
    gnome_uuid: list[str] = field(default_factory=list)
    settings: dict | None = None
    sandbox: dict | None = None
    screenshots: list[dict] = field(default_factory=list)
    search_prefix: str | None = None

    def as_metadata(self) -> dict:
        return {"uuid": self.id, "name": self.name, "description": self.description,
                "license": self.license, "url": self.url}


def _text(d: dict, key: str) -> str:
    """The value of `key` as text. str() itself refuses integers with
    thousands of digits and values nested too deeply."""
    try:
        return str(d.get(key, ""))
    except (ValueError, RecursionError) as e:
        raise InstallError(f"The manifest's {key} is malformed.") from e


def _validate_search_prefix(caps: list[str], prefix: object) -> str | None:
    if "add-search-provider" not in caps:
        if prefix is not None:
            raise InstallError("search-prefix needs the add-search-provider capability.")
        return None
    if not isinstance(prefix, str) or not _SEARCH_PREFIX_RE.fullmatch(prefix):
        raise InstallError(
            "add-search-provider needs a search-prefix of 2-16 lowercase letters, digits or '-', followed by one space."
        )
    return prefix


def _validate_sandbox_path(path: str) -> None:
    if (
        path == "/"
        or not path.startswith(("/", "~/", "$XDG_RUNTIME_DIR/"))
        or len(path.encode("utf-8")) > 4096
        or "\0" in path
        or ".." in PurePosixPath(path).parts
    ):
        raise InstallError(
            f"sandbox path {path!r} must be absolute, ~/... or $XDG_RUNTIME_DIR/..., without '..'."
        )


def _validate_net_connect(entry: str) -> None:
    host, sep, port = entry.rpartition(":")
    host = host.lstrip("[").rstrip("]")
    if (
        not sep
        or not host
        or not all(c.isascii() and (c.isalnum() or c in ".-:") for c in host)
        or not (port.isascii() and port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535)
    ):
        raise InstallError(f"sandbox net-connect {entry!r} is not host:port.")


def _validate_dbus_name(name: str) -> None:
    if len(name) > 255 or "." not in name or not all(_DBUS_SEGMENT_RE.fullmatch(p) for p in name.split(".")):
        raise InstallError(f"sandbox dbus-talk {name!r} is not a well-known bus name.")
    if name in _DBUS_REFUSED:
        raise InstallError(f"sandbox dbus-talk {name!r} can start unconfined programs.")


def _validate_sandbox(sb: object) -> dict | None:
    if sb is None:
        return None
    if not isinstance(sb, dict):
        raise InstallError("The manifest's [sandbox] table is malformed.")
    unknown = set(sb) - _SANDBOX_KEYS
    if unknown:
        raise InstallError(f"The manifest's [sandbox] table has keys Tuna doesn't know: {', '.join(sorted(unknown))}.")
    for key in _SANDBOX_KEYS:
        if key not in sb:
            continue
        items = sb[key]
        if not isinstance(items, list) or not all(isinstance(v, str) for v in items):
            raise InstallError(f"sandbox {key} must be a list of strings.")
        if len(items) > MAX_SANDBOX_ENTRIES:
            raise InstallError(f"sandbox {key} has more than {MAX_SANDBOX_ENTRIES} entries.")
    for path in [*sb.get("fs-read", ()), *sb.get("fs-write", ())]:
        _validate_sandbox_path(path)
    for entry in sb.get("net-connect", ()):
        _validate_net_connect(entry)
    for name in sb.get("dbus-talk", ()):
        _validate_dbus_name(name)
    return sb


def _validate_screenshots(shots: object) -> list[dict]:
    if shots is None:
        return []
    if not isinstance(shots, list):
        raise InstallError("screenshot must be a list of tables.")
    if len(shots) > MAX_SCREENSHOTS:
        raise InstallError(f"The manifest lists more than {MAX_SCREENSHOTS} screenshots.")
    out: list[dict] = []
    for s in shots:
        if not isinstance(s, dict) or set(s) - _SCREENSHOT_KEYS:
            raise InstallError("A screenshot entry has keys Tuna doesn't know.")
        file, caption = s.get("file"), s.get("caption")
        if not isinstance(file, str) or not isinstance(caption, str):
            raise InstallError("Each screenshot entry needs string file and caption fields.")
        p = PurePosixPath(file)
        if (
            not file
            or "\\" in file
            or "\0" in file
            or any(part in ("", ".", "..") for part in file.split("/"))
            or p.suffix != ".png"
            or p.name == ".png"
        ):
            raise InstallError(f"screenshot {file!r} is not a relative .png path.")
        if not caption.strip() or len(caption.encode("utf-8")) > 128:
            raise InstallError(f"screenshot {file!r}: caption must be 1-128 bytes.")
        out.append({"file": file, "caption": caption})
    return out


def _is_finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_settings_row(r) -> None:
    """Validate one [[settings.row]] table."""
    if not isinstance(r, dict):
        raise InstallError("Each [settings.row] entry must be a table.")
    if set(r) - _ROW_KEYS:
        raise InstallError("A [settings.row] entry has keys Tuna doesn't know.")
    widget = r.get("widget")
    if widget is not None and (not isinstance(widget, str) or widget not in _ROW_WIDGETS):
        raise InstallError("A [settings.row] entry has an unknown widget.")
    if widget == "command-list":
        if "key" in r and not isinstance(r["key"], str):
            raise InstallError("A [settings.row] key must be a string.")
    elif not isinstance(r.get("key"), str) or not r["key"].strip():
        raise InstallError("Each [settings.row] entry needs a key.")
    for text_key in ("title", "subtitle", "group"):
        if text_key in r and not isinstance(r[text_key], str):
            raise InstallError(f"A [settings.row] {text_key} must be a string.")
    if "choices" in r:
        choices = r["choices"]
        if not isinstance(choices, list):
            raise InstallError("A [settings.row] choices must be a list of tables.")
        for c in choices:
            if (not isinstance(c, dict) or set(c) - _CHOICE_KEYS
                    or not isinstance(c.get("value"), str) or not isinstance(c.get("label"), str)):
                raise InstallError("Each [settings.row] choice must be a table with string value and label.")
    for num_key in ("min", "max", "step"):
        if num_key in r and not _is_finite_number(r[num_key]):
            raise InstallError(f"A [settings.row] {num_key} must be a finite number.")


def _validate_settings(st) -> None:
    """Validate a manifest's [settings] table."""
    if not isinstance(st, dict) or set(st) - _SETTINGS_KEYS:
        raise InstallError("The manifest's [settings] table is malformed.")
    if not isinstance(st.get("schema", ""), str):
        raise InstallError("The manifest's [settings] schema must be a string.")
    rows = st.get("row", [])
    if not isinstance(rows, list):
        raise InstallError("The manifest's [settings] row must be a list of tables.")
    for r in rows:
        _validate_settings_row(r)


def parse_manifest(text: str, *, user: bool = True) -> Manifest:
    """Parse and validate a manifest the way the shell does."""
    try:
        d = tomllib.loads(text)
    except RecursionError as e:
        raise InstallError("The manifest is nested too deeply.") from e
    except ValueError as e:  # TOMLDecodeError, or an integer with too many digits
        raise InstallError(f"The manifest isn't valid TOML: {e}") from e
    unknown = set(d) - _TOP_KEYS
    if unknown:
        raise InstallError(f"The manifest has keys Tuna doesn't know: {', '.join(sorted(unknown))}.")
    ext_id = d.get("id")
    if not isinstance(ext_id, str) or not ID_RE.fullmatch(ext_id):
        raise InstallError("The manifest has no valid id (a reverse-DNS name such as org.example.Clock).")
    for key in ("name", "exec"):
        if not isinstance(d.get(key), str) or not d[key].strip():
            raise InstallError(f"The manifest has no {key}.")
    if d.get("api") != API_VERSION:
        raise InstallError(f"It was written for extension API {_text(d, 'api') or 'none'}; this Tuna runs API {API_VERSION}.")
    caps = d.get("capabilities", [])
    if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        raise InstallError("The manifest's capabilities must be a list of names.")
    bad = [c for c in caps if c not in CAPABILITIES]
    if bad:
        raise InstallError(f"The manifest asks for capabilities Tuna doesn't have: {', '.join(bad)}.")
    tray = d.get("supersedes-tray-item") or []
    if not isinstance(tray, list):
        raise InstallError("supersedes-tray-item must be a list of tables.")
    for t in tray:
        if not isinstance(t, dict) or set(t) - _TRAY_KEYS:
            raise InstallError("A supersedes-tray-item entry has keys Tuna doesn't know.")
    search_prefix = _validate_search_prefix(caps, d.get("search-prefix"))
    st = d.get("settings")
    if st is not None:
        _validate_settings(st)
    sandbox = _validate_sandbox(d.get("sandbox"))
    screenshots = _validate_screenshots(d.get("screenshot"))
    gu = d.get("gnome-uuid", [])
    if not isinstance(gu, list) or not all(isinstance(u, str) for u in gu):
        raise InstallError("gnome-uuid must be a list of GNOME extension ids.")
    exe = d["exec"]
    if user:
        p = PurePosixPath(exe)
        if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != ext_id or len(p.parts) < 2:
            raise InstallError(f"exec must point inside the extension's own folder ({ext_id}/...), not {exe!r}.")
    return Manifest(id=ext_id, name=d["name"].strip(), exec=exe, description=_text(d, "description"),
                    license=_text(d, "license"), url=_text(d, "url"),
                    capabilities=list(caps), gnome_uuid=list(gu), settings=st,
                    sandbox=sandbox, screenshots=screenshots, search_prefix=search_prefix)


def looks_like_package(path: str | Path) -> bool:
    """True for a zip that holds a Tuna manifest, so the GNOME installer can
    say what it is instead of 'no metadata.json'."""
    try:
        with zipfile.ZipFile(path) as zf:
            return any(n.endswith(".toml") and "/" not in n for n in zf.namelist())
    except (zipfile.BadZipFile, OSError):
        return False


@dataclass
class Inspected:
    manifest: Manifest
    files: list[str]
    unpacked_size: int

    @property
    def uuid(self) -> str:  # the same name the GNOME side uses
        return self.manifest.id

    @property
    def metadata(self) -> dict:
        return self.manifest.as_metadata()


def inspect_package(path: str | Path) -> Inspected:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, NotImplementedError, EOFError, zlib.error, ValueError) as e:
        raise InstallError("This file isn't a valid zip archive.") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise InstallError("This archive has too many files to be an extension.")
        total, names = 0, []
        for info in infos:
            if not _safe_member(info.filename):
                raise InstallError(f"The archive has an unsafe path: {info.filename}")
            if (info.external_attr >> 16) & 0o170000 == stat.S_IFLNK:
                raise InstallError(f"The archive contains a symbolic link ({info.filename}).")
            total += info.file_size
            names.append(info.filename)
        if total > MAX_UNPACKED:
            raise InstallError("This archive unpacks to more than 200 MB.")
        tomls = [n for n in names if n.endswith(".toml") and "/" not in n]
        if len(tomls) != 1:
            raise InstallError("A Tuna extension package holds exactly one <id>.toml at its top level.")
        try:
            text = zf.read(tomls[0]).decode("utf-8")
        except UnicodeDecodeError as e:
            raise InstallError("The manifest isn't UTF-8 text.") from e
        except UNPACK_ERRORS as e:
            raise InstallError("The manifest can't be read from this archive.") from e
        man = parse_manifest(text)
        if tomls[0] != f"{man.id}.toml":
            raise InstallError(f"The manifest is named {tomls[0]}, not {man.id}.toml.")
        stray = [n for n in names if n != tomls[0] and not n.startswith(man.id + "/")]
        if stray:
            raise InstallError(f"Everything must be inside {man.id}/; found {stray[0]}.")
        if man.exec not in names:
            raise InstallError(f"The manifest runs {man.exec}, which isn't in the archive.")
        return Inspected(manifest=man, files=[n for n in names if not n.endswith("/")], unpacked_size=total)


def install_package(zip_path: str | Path, *, expect_id: str | None = None) -> InstallResult:
    zip_path = Path(zip_path)
    insp = inspect_package(zip_path)
    ext_id = insp.manifest.id
    if expect_id and ext_id != expect_id:
        raise InstallError(f"The download is {ext_id}, not the {expect_id} it was listed as.")
    base = user_dir()
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".extstore-{ext_id}-", dir=base))
    try:
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    target = tmp / info.filename
                    if tmp.resolve() not in target.resolve().parents:
                        raise InstallError(f"The archive has an unsafe path: {info.filename}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    runnable = info.filename == insp.manifest.exec or (info.external_attr >> 16) & 0o111
                    os.chmod(target, 0o755 if runnable else 0o644)
        except UNPACK_ERRORS as e:
            raise InstallError(f"The archive can't be unpacked: {e}") from e
        folder, manifest = base / ext_id, base / f"{ext_id}.toml"
        old = base / f".extstore-old-{ext_id}-{int(time.time())}"
        old.mkdir()
        for p in (folder, manifest):
            if p.exists() or p.is_symlink():
                p.rename(old / p.name)
        (tmp / ext_id).rename(folder)
        (tmp / f"{ext_id}.toml").rename(manifest)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return InstallResult(uuid=ext_id, path=base / f"{ext_id}.toml", staged=False, metadata=insp.metadata)


def remove_files(ext_id: str) -> None:
    """Delete a user-installed extension (never a system one)."""
    if not ID_RE.fullmatch(ext_id):
        raise InstallError("Not a valid extension id.")
    base = user_dir()
    folder = base / ext_id
    if folder.is_symlink():
        folder.unlink()
    elif folder.is_dir() and folder.resolve().parent == base.resolve():
        shutil.rmtree(folder)
    (base / f"{ext_id}.toml").unlink(missing_ok=True)


def scan_installed() -> list[tuple[Manifest, str, Path]]:
    """(manifest, "user" | "system", manifest path) for everything on disk.
    A system copy wins over a user one with the same id, as in the shell."""
    out, seen = [], set()
    for base, origin in [(d, "system") for d in system_dirs()] + [(user_dir(), "user")]:
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*.toml")):
            try:
                man = parse_manifest(p.read_text(encoding="utf-8"), user=False)
            except (OSError, UnicodeDecodeError, InstallError):
                continue
            if man.id in seen:
                continue
            seen.add(man.id)
            out.append((man, origin, p))
    return out
