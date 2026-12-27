# SPDX-License-Identifier: GPL-3.0-or-later
"""Unpacking, checking and placing extension files.

GNOME Shell has no D-Bus call to install an extension from a file (only
InstallRemoteExtension, which downloads from extensions.gnome.org). So
for every other source we do what `gnome-extensions install` does: unpack
the zip into ~/.local/share/gnome-shell/extensions/<uuid>. The running
shell only scans that folder at startup, so a brand-new extension starts
after the next login.

An update to an extension that is already running replaces its files in
place too, as `gnome-extensions install --force` does: the shell keeps the
code it loaded and runs the new version from the next login. GNOME Shell's
own updater stages updates in extension-updates/<uuid> instead, but the
shell only moves them into place when the Extensions app or Extension
Manager is installed (ExtensionManager.updatesSupported). Without either,
which is how GNOME OS and Fedora Silverblue ship, an update staged there
never applies.
"""

from __future__ import annotations

import json
import lzma
import os
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import paths
from .model import UUID_RE, shell_matches

MAX_FILES = 5000
MAX_UNPACKED = 200 * 1024 * 1024
# What zipfile and the file writes can raise while members are unpacked.
UNPACK_ERRORS: tuple[type[Exception], ...] = (
    zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, OSError,
    RuntimeError, NotImplementedError, ValueError,
)
try:
    from compression.zstd import ZstdError
except ImportError:  # Python < 3.14, or built without zstd
    pass
else:
    UNPACK_ERRORS += (ZstdError,)
PACK_SKIP = {
    ".git", ".github", ".gitlab", ".gitlab-ci.yml", ".gitignore", ".gitmodules",
    "node_modules", ".vscode", ".idea", "__pycache__", ".eslintrc.yml",
    ".eslintrc.json", ".editorconfig", "screenshots", "docs",
}


class InstallError(Exception):
    pass


class NeedsBuild(InstallError):
    """The source has no ready-to-run extension; it must be built first."""


@dataclass
class Inspected:
    metadata: dict
    prefix: str  # folder inside the zip that holds metadata.json, "" for root
    files: list[str] = field(default_factory=list)
    unpacked_size: int = 0

    @property
    def uuid(self) -> str:
        return self.metadata["uuid"]


def _safe_member(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return False
    p = PurePosixPath(name)
    if not p.parts or ":" in p.parts[0]:
        return False
    return ".." not in p.parts


def validate_metadata(meta: dict) -> dict:
    if not isinstance(meta, dict):
        raise InstallError("metadata.json isn't a JSON object.")  # pragma: no mutate -- error wording only
    uuid = meta.get("uuid")
    if not isinstance(uuid, str) or not UUID_RE.match(uuid):
        raise InstallError("metadata.json has no valid uuid.")  # pragma: no mutate -- error wording only
    # Keep this redundant traversal check: uuid becomes a directory name, and UUID_RE may be relaxed later.
    if uuid in (".", ".."):  # pragma: no mutate
        raise InstallError("metadata.json has no valid uuid.")  # pragma: no mutate -- traversal defense
    if not isinstance(meta.get("name"), str) or not meta["name"].strip():
        raise InstallError("metadata.json has no name.")  # pragma: no mutate -- error wording only
    sv = meta.get("shell-version")
    if not isinstance(sv, list) or not sv or not all(isinstance(v, (str, int, float)) for v in sv):
        raise InstallError("metadata.json doesn't list the GNOME versions it works with (shell-version).")  # pragma: no mutate -- error wording only
    meta["shell-version"] = [str(v) for v in sv]
    return meta


def inspect_zip(path: str | Path) -> Inspected:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, NotImplementedError, EOFError, zlib.error, ValueError) as e:
        raise InstallError("This file isn't a valid zip archive.") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise InstallError("This archive has too many files to be an extension.")
        total = 0
        names = []
        for info in infos:
            if not _safe_member(info.filename):
                raise InstallError(f"The archive has an unsafe path: {info.filename}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise InstallError(f"The archive contains a symbolic link ({info.filename}), which extensions don't need.")
            total += info.file_size
            names.append(info.filename)
        if total > MAX_UNPACKED:
            raise InstallError("This archive unpacks to more than 200 MB.")

        candidates = [n for n in names if PurePosixPath(n).name == "metadata.json"]
        if not candidates:
            if any(n.endswith(".toml") and "/" not in n for n in names):
                raise InstallError("This is a Tuna Desktop extension. GNOME Shell can't run it; "
                                   "install it on Tuna Desktop instead.")
            raise InstallError("There's no metadata.json in this archive, so it isn't a GNOME Shell extension.")
        meta_name = min(candidates, key=lambda n: (len(PurePosixPath(n).parts), n))
        prefix = str(PurePosixPath(meta_name).parent)
        prefix = "" if prefix == "." else prefix + "/"
        try:
            meta = json.loads(zf.read(meta_name).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise InstallError("metadata.json isn't valid JSON.") from e
        except UNPACK_ERRORS as e:
            raise InstallError("metadata.json can't be read from this archive.") from e
        meta = validate_metadata(meta)
        files = [n[len(prefix):] for n in names if n.startswith(prefix) and not n.endswith("/")]
        if "extension.js" not in files:
            raise InstallError("The archive has no extension.js next to metadata.json.")
        return Inspected(metadata=meta, prefix=prefix, files=files, unpacked_size=total)


def _extract(zip_path: Path, insp: Inspected, dest: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if not info.filename.startswith(insp.prefix) or info.is_dir():
                    continue
                rel = info.filename[len(insp.prefix):]
                if not rel:
                    continue
                target = dest / rel
                if dest.resolve() not in target.resolve().parents:
                    raise InstallError(f"The archive has an unsafe path: {info.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    head = src.read(2)
                    out.write(head)
                    shutil.copyfileobj(src, out)
                # Scripts the extension starts as their own process (a "#!" file
                # marked executable in the zip) stay runnable; nothing else does.
                runnable = head == b"#!" and (info.external_attr >> 16) & 0o111
                os.chmod(target, 0o755 if runnable else 0o644)
    except UNPACK_ERRORS as e:
        raise InstallError(f"The archive can't be unpacked: {e}") from e


def compile_schemas(ext_dir: Path) -> str | None:
    """Compile GSettings schemas if the extension ships sources only.
    Returns a warning string on failure, None otherwise."""
    sdir = ext_dir / "schemas"
    if not sdir.is_dir() or not list(sdir.glob("*.gschema.xml")):
        return None
    if (sdir / "gschemas.compiled").exists():
        return None
    exe = shutil.which("glib-compile-schemas")
    if not exe:
        return "glib-compile-schemas isn't available, so the extension's settings may not load."
    try:
        subprocess.run([exe, str(sdir)], check=True, capture_output=True, timeout=60)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        err = getattr(e, "stderr", b"") or b""
        return "Its settings schema didn't compile: " + err.decode(errors="replace").strip()[:300]
    return None


@dataclass
class InstallResult:
    uuid: str
    path: Path
    staged: bool  # True when the shell is running the old version until the next login
    warnings: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


def install_zip(zip_path: str | Path, *, shell_version: str | None = None,
                allow_unsupported: bool = False, stage: bool = False,
                expect_uuid: str | None = None) -> InstallResult:
    zip_path = Path(zip_path)
    insp = inspect_zip(zip_path)
    uuid = insp.uuid
    if expect_uuid and uuid != expect_uuid:
        raise InstallError(f"The download is {uuid}, not the {expect_uuid} it was listed as.")
    warnings = []
    if shell_version and not shell_matches(insp.metadata["shell-version"], shell_version):
        msg = (f"It says it works with GNOME {', '.join(insp.metadata['shell-version'])}, "
               f"and you have GNOME {shell_version}.")
        if not allow_unsupported:
            raise InstallError(msg)
        warnings.append(msg)

    base = paths.user_extensions_dir()
    base.mkdir(parents=True, exist_ok=True)
    target = base / uuid
    tmp = Path(tempfile.mkdtemp(prefix=f".extstore-{uuid}-", dir=base))
    try:
        _extract(zip_path, insp, tmp)
        w = compile_schemas(tmp)
        if w:
            warnings.append(w)
        os.chmod(tmp, 0o755)
        backup = None
        if target.exists() or target.is_symlink():
            backup = base / f".extstore-old-{uuid}-{int(time.time())}"
            target.rename(backup)
        tmp.rename(target)
        if backup:
            shutil.rmtree(backup, ignore_errors=True)
        # An older update waiting there would replace this one at a later login,
        # should the shell start applying them (see the module docstring).
        _remove_staged(uuid)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return InstallResult(uuid=uuid, path=target, staged=stage, warnings=warnings, metadata=insp.metadata)


def find_extension_root(tree: Path, subdir: str = "") -> Path:
    """Find the folder holding a ready-to-run extension in a source tree."""
    root = (tree / subdir) if subdir else tree
    try:
        resolved_tree, resolved_root = tree.resolve(), root.resolve()
    except (OSError, RuntimeError, ValueError) as e:
        raise InstallError(f"That folder is invalid: {e}") from e
    if subdir and resolved_tree not in resolved_root.parents and resolved_root != resolved_tree:
        raise InstallError("That folder is outside the repository.")
    if not root.is_dir():
        raise InstallError(f"There's no folder called {subdir} in the repository.")
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [d for d in dirnames if d not in PACK_SKIP and not d.startswith(".")]
        if depth > 3:
            dirnames[:] = []
            continue
        if "metadata.json" in filenames and "extension.js" in filenames:
            found.append(Path(dirpath))
    if found:
        return min(found, key=lambda p: (len(p.parts), str(p)))
    # Nothing ready to run. Explain what's there instead.
    markers = [m for m in ("metadata.json.in", "package.json", "meson.build", "Makefile", "tsconfig.json")
               if any(root.glob(f"**/{m}"))]
    if markers:
        raise NeedsBuild(
            "This repository has to be built before it can run (it has "
            + ", ".join(markers)
            + "). Ask its author to attach a .shell-extension.zip to a release, or use a release link."
        )
    raise InstallError("There's no GNOME Shell extension (metadata.json with extension.js) in this repository.")


def pack_dir(ext_root: Path, dest_zip: Path) -> Path:
    """Zip a source folder the way `gnome-extensions pack` lays it out."""
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(ext_root):
            dirnames[:] = sorted(d for d in dirnames if d not in PACK_SKIP and not d.startswith("."))
            for fn in sorted(filenames):
                if fn.startswith(".") or fn in PACK_SKIP:
                    continue
                full = Path(dirpath) / fn
                if full.is_symlink():
                    continue
                # Fixed timestamps and modes so the same commit always packs
                # to the same bytes, and so the same checksum.
                info = zipfile.ZipInfo(str(full.relative_to(ext_root)), date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                data = full.read_bytes()
                runnable = data[:2] == b"#!" and os.access(full, os.X_OK)
                info.external_attr = (0o755 if runnable else 0o644) << 16
                zf.writestr(info, data)
    return dest_zip


def _remove_staged(uuid: str) -> None:
    base = paths.user_updates_dir()
    staged = base / uuid
    if staged.is_symlink():
        staged.unlink()
    elif staged.is_dir() and staged.resolve().parent == base.resolve():
        shutil.rmtree(staged, ignore_errors=True)


def remove_files(uuid: str) -> None:
    """Delete a user-installed extension's files (never system ones)."""
    if not UUID_RE.match(uuid):
        raise InstallError("Not a valid extension id.")
    for base in (paths.user_extensions_dir(), paths.user_updates_dir()):
        target = base / uuid
        if target.is_symlink():
            target.unlink()
        elif target.is_dir() and target.resolve().parent == base.resolve():
            shutil.rmtree(target)


def read_installed_metadata(uuid: str) -> dict | None:
    for d in [paths.user_extensions_dir(), *paths.system_extension_dirs()]:
        p = d / uuid / "metadata.json"
        if p.exists():
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError):
                return None
            return data if isinstance(data, dict) else None
    return None


# --- where each extension came from --------------------------------------

def _origins_path() -> Path:
    return paths.app_data_dir() / "installed.json"


def load_origins() -> dict:
    try:
        data = json.loads(_origins_path().read_text())
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        return {}


def save_origin(uuid: str, origin: dict) -> None:
    data = load_origins()
    origin = dict(origin, installed_at=int(time.time()))
    data[uuid] = origin
    p = _origins_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(p)


def forget_origin(uuid: str) -> None:
    data = load_origins()
    if data.pop(uuid, None) is not None:
        p = _origins_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(p)
