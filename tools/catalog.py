#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Catalog maintenance for GNOME Extensions Store.

    catalog.py check  --repo URL --commit SHA [--subdir DIR] [--markdown]
        Fetch the code at that exact commit, run the automatic checks and
        print the result. Never runs any of the extension's code.

    catalog.py submission --issue-body FILE [--out-dir catalog/extensions]
        Turn a submission issue form into catalog/extensions/<uuid>.json
        (a new entry, or a new release on an existing one), always with
        review status "pending". Prints a JSON summary for the workflow.

    catalog.py build --base-url URL --out DIR [--include-pending]
        Build every reviewed release from source at its pinned commit, pack
        it the way `gnome-extensions pack` does, mirror icons and
        screenshots, and write DIR/index.json with sha256 checksums.

    catalog.py ego-snapshot --out FILE
        Copy every listing on extensions.gnome.org (names, summaries, icons,
        screenshots, supported GNOME versions; no code) into FILE.

    catalog.py tuna-snapshot --out FILE
        Read the first-party extension manifests that ship with Tuna Desktop
        (tuna-os/tuna-desktop, share/tuna/extensions) into FILE.

    catalog.py build ... --tuna-snapshot FILE
        List those as "Included with Tuna Desktop": entries marked bundled,
        with no download, since they come with Tuna itself. They're off by
        default there; the store shows them and turns them on.

    catalog.py build ... --ego-snapshot FILE
        Also publish DIR/ego.json for the web page, and put copies of the
        extensions.gnome.org listings that catalog.json's sections name into
        index.json, so the front page mixes both. Those still install from
        extensions.gnome.org.

Entries live in catalog/extensions/<uuid>.json, sections and the catalog's
name in catalog/catalog.json. See docs/catalog-format.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from extstore import installer, net, review, tuna  # noqa: E402
from extstore.model import CATEGORIES, UUID_RE  # noqa: E402
from extstore.sources import ego, gitsource  # noqa: E402

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_MAGIC = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpg", b"RIFF": "webp"}
MAX_IMAGE = 8 * 1024 * 1024


class CatalogToolError(Exception):
    pass


# --- fetching and checking ---------------------------------------------------

def fetch_at(repo: str, commit: str, subdir: str = ""):
    """Clone the repository at one commit. Returns (Fetched, Report)."""
    if not SHA_RE.match(commit):
        raise CatalogToolError("Use the full 40-character commit id, so the code can't change later.")
    gref = gitsource.parse(repo, commit, subdir.strip("/") or ".")
    if gref.forge == "zip":
        raise CatalogToolError("Submit a git repository, not a zip.")
    if urllib.parse.urlparse(gref.clone_url).scheme not in ("https", "file"):
        raise CatalogToolError("Use an https link to the repository.")
    fetched = gitsource.fetch_clone(gref)
    if fetched.commit != commit:
        fetched.cleanup()
        raise CatalogToolError(f"Fetched {fetched.commit}, not the pinned commit {commit}.")
    rep = review.check_tree(fetched.source_tree) if fetched.source_tree else review.Report([], {})
    return fetched, rep


BUILD_TIMEOUT = 20 * 60
IMAGE_RE = re.compile(r"^[a-z0-9.-]+(/[a-z0-9._-]+)+(:[A-Za-z0-9._-]+)?(@sha256:[0-9a-f]{64})?$")


def _run_recipe(tree: Path, build: dict) -> None:
    """Run an entry's build commands in a throwaway container with the source
    mounted, nothing else: no tokens, no secrets, no host files. The commands
    come from the entry file in this repository, which a maintainer reviewed
    along with the pinned commit."""
    image = str(build.get("image", ""))
    commands = [str(c) for c in build.get("commands", [])]
    if not IMAGE_RE.match(image) or not commands:
        raise CatalogToolError("A build needs a container image and at least one command.")
    script = "set -euo pipefail\n" + "\n".join(commands) + "\n"
    runner = os.environ.get("EXTSTORE_BUILD_RUNNER", "docker")
    if runner == "local":  # tests only: runs the commands on this machine
        cmd = ["bash", "-c", script]
        cwd = tree
    else:
        if not shutil.which("docker"):
            raise CatalogToolError("Building from source needs docker.")
        owner = f"{os.getuid()}:{os.getgid()}"
        # Hand the files back to this user so they can be cleaned up afterwards.
        script += f"chown -R {owner} /src\n"
        cmd = ["docker", "run", "--rm", "--pull", "missing", "-v", f"{tree}:/src", "-w", "/src",
               "-e", "HOME=/tmp", "--entrypoint", "bash", image, "-c", script]
        cwd = None
    print(f"building in {image}: " + " && ".join(shlex.quote(c) for c in commands), flush=True)
    try:
        subprocess.run(cmd, cwd=cwd, check=True, timeout=BUILD_TIMEOUT, stdin=subprocess.DEVNULL,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")})
    except subprocess.CalledProcessError as e:
        raise CatalogToolError(f"The build failed (exit {e.returncode}).") from e
    except subprocess.TimeoutExpired as e:
        raise CatalogToolError("The build took longer than 20 minutes.") from e


def build_at(repo: str, commit: str, build: dict):
    """Clone at one commit, build it with the entry's recipe, pack the output
    folder and check it. Returns (Fetched, Report)."""
    if not SHA_RE.match(commit):
        raise CatalogToolError("Use the full 40-character commit id, so the code can't change later.")
    gref = gitsource.parse(repo, commit, ".")
    if urllib.parse.urlparse(gref.clone_url).scheme not in ("https", "file"):
        raise CatalogToolError("Use an https link to the repository.")
    work = Path(tempfile.mkdtemp(prefix="extstore-build-"))
    tree = work / "src"
    # Symlinks stay as the project has them, since builds rely on them; any
    # left in the output are removed before this machine reads it.
    git = ["git", "-c",
           "protocol.file.allow=" + ("always" if os.environ.get("EXTSTORE_ALLOW_FILE_GIT") == "1" else "never")]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        subprocess.run(git + ["init", "-q", str(tree)], check=True, env=env)
        subprocess.run(git + ["-C", str(tree), "fetch", "-q", "--depth", "1", gref.clone_url, commit],
                       check=True, env=env, timeout=300)
        subprocess.run(git + ["-C", str(tree), "checkout", "-q", "FETCH_HEAD"], check=True, env=env)
        got = subprocess.run(git + ["-C", str(tree), "rev-parse", "HEAD"], check=True, env=env,
                             capture_output=True, text=True).stdout.strip()
        if got != commit:
            raise CatalogToolError(f"Fetched {got}, not the pinned commit {commit}.")
        _run_recipe(tree, build)
        out_rel = str(build.get("output", "")).strip("/")
        out = (tree / out_rel).resolve() if out_rel else None
        if out is None or tree.resolve() not in out.parents or not out.is_dir():
            raise CatalogToolError(f"The build didn't produce the folder {out_rel or '(none given)'}.")
        for dirpath, dirnames, filenames in os.walk(out):
            for n in dirnames + filenames:
                if os.path.islink(os.path.join(dirpath, n)):
                    os.unlink(os.path.join(dirpath, n))
            dirnames[:] = [d for d in dirnames if os.path.isdir(os.path.join(dirpath, d))]
        root = installer.find_extension_root(out)
        zip_path = work / "built.shell-extension.zip"
        installer.pack_dir(root, zip_path)
        rep = review.check_tree(root)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    fetched = gitsource.Fetched(ref=gref, zip_path=zip_path, commit=commit, kind="build",
                                source_tree=root, work_dir=work)
    return fetched, rep


def cmd_check(a) -> int:
    try:
        fetched, rep = fetch_at(a.repo, a.commit, a.subdir)
    except (CatalogToolError, gitsource.SourceError, installer.InstallError) as e:
        print(f"❌ {e}" if a.markdown else json.dumps({"passed": False, "error": str(e)}))
        return 1
    try:
        print(rep.to_markdown() if a.markdown else rep.to_json())
        return 0 if rep.passed else 1
    finally:
        fetched.cleanup()


# --- submissions ---------------------------------------------------------------

def parse_issue_form(body: str) -> dict:
    """GitHub issue forms render as '### Label\\n\\nvalue' blocks."""
    fields: dict[str, str] = {}
    for block in re.split(r"^### ", body or "", flags=re.M)[1:]:
        label, _, value = block.partition("\n")
        value = value.strip()
        if value == "_No response_":
            value = ""
        fields[label.strip().lower()] = value
    return fields


def _field(f: dict, *names: str) -> str:
    for n in names:
        for k, v in f.items():
            if k.startswith(n):
                return v
    return ""


def cmd_submission(a) -> int:
    body = Path(a.issue_body).read_text(encoding="utf-8")
    f = parse_issue_form(body)
    repo = _field(f, "repository").strip()
    commit = _field(f, "commit").strip().lower()
    subdir = _field(f, "folder").strip().strip("/")
    summary = " ".join(_field(f, "one-line summary", "summary").split())[:140]
    license_ = _field(f, "license").strip()[:64]
    category = _field(f, "category").strip()
    ok_prefix = ("https://", "file://") if os.environ.get("EXTSTORE_ALLOW_FILE_GIT") == "1" else ("https://",)
    shots = [ln.strip() for ln in _field(f, "screenshots").splitlines() if ln.strip().startswith(ok_prefix)][:6]
    out = {"ok": False, "uuid": "", "report": ""}
    try:
        if category not in CATEGORIES:
            category = "Other"
        if not shots:
            raise CatalogToolError("Add at least one https link to a screenshot.")
        if not re.match(r"^[A-Za-z0-9.+-]+( (OR|AND|WITH) [A-Za-z0-9.+-]+)*$", license_ or "x y"):
            raise CatalogToolError("Give the license as an SPDX id, for example GPL-2.0-or-later.")
        fetched, rep = fetch_at(repo, commit, subdir)
        try:
            insp = installer.inspect_zip(fetched.zip_path)
        finally:
            fetched.cleanup()
        meta = insp.metadata
        uuid = insp.uuid
        if not UUID_RE.match(uuid):
            raise CatalogToolError(f"{uuid!r} isn't a valid extension id.")
        out["uuid"] = uuid
        out["report"] = rep.to_markdown()
        version = str(meta.get("version-name") or meta.get("version") or commit[:7])

        path = Path(a.out_dir) / f"{uuid}.json"
        entry = json.loads(path.read_text()) if path.exists() else {}
        if entry and entry.get("source", {}).get("git") != repo:
            raise CatalogToolError("This extension id is already listed from another repository. "
                                   "Open an issue to move it.")
        entry.update({
            "uuid": uuid,
            "name": str(meta.get("name", uuid))[:80],
            "summary": summary or str(meta.get("description", "")).split("\n")[0][:140],
            "description": str(meta.get("description", ""))[:4000],
            "author": a.author or entry.get("author", ""),
            "license": license_,
            "homepage": str(meta.get("url", "")) or repo,
            "categories": [category],
            "screenshots": [{"url": u, "caption": ""} for u in shots],
            "source": {"git": repo, "subdir": subdir},
            "review": {"status": "pending", "by": "", "date": ""},
        })
        rels = [r for r in entry.get("releases", []) if r.get("commit") != commit]
        rels.append({"version": version, "commit": commit,
                     "shell_versions": [str(v) for v in meta.get("shell-version", [])]})
        entry["releases"] = rels[-5:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        out["ok"] = rep.passed
        out["path"] = str(path)
        out["name"] = entry["name"]
        out["version"] = version
    except (CatalogToolError, gitsource.SourceError, installer.InstallError) as e:
        out["error"] = str(e)
    print(json.dumps(out))
    return 0


# --- mirroring extensions.gnome.org ------------------------------------------------

def cmd_ego_snapshot(a) -> int:
    entries: dict[str, dict] = {}
    page, pages = 1, 1
    while page <= pages:
        for attempt in range(4):
            try:
                data = ego.query_raw(sort="downloads", page=page, per_page=a.per_page)
                break
            except net.NetError as e:
                if attempt == 3:
                    print(f"::error::extensions.gnome.org page {page}: {e}")
                    return 1
                time.sleep(5 * (attempt + 1))
        pages = int(data.get("numpages") or 1)
        if a.max_pages:
            pages = min(pages, a.max_pages)
        for d in data.get("extensions", []):
            if isinstance(d, dict) and isinstance(d.get("uuid"), str) and UUID_RE.match(d["uuid"]):
                entries.setdefault(d["uuid"], ego.catalog_entry(d))
        print(f"page {page}/{pages}: {len(entries)} extensions so far")
        page += 1
        time.sleep(a.delay)
    if not entries:
        print("::error::extensions.gnome.org returned no extensions")
        return 1
    snap = {"source": ego.BASE, "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "extensions": list(entries.values())}
    Path(a.out).write_text(json.dumps(snap, ensure_ascii=False) + "\n")
    print(f"wrote {a.out} with {len(entries)} extensions")
    return 0


def _site_entry(e: dict) -> dict:
    """The few fields the web page needs for its extensions.gnome.org list."""
    shells = sorted({v for r in e.get("releases", []) for v in r.get("shell_versions", [])},
                    key=lambda v: [int(x) if x.isdigit() else 0 for x in v.split(".")])
    shot = (e.get("screenshots") or [{}])[0].get("url", "")
    return {"uuid": e["uuid"], "name": e["name"], "summary": e.get("summary", ""),
            "author": e.get("author", ""), "icon": e.get("icon", ""), "screenshot": shot,
            "link": (e.get("ego") or {}).get("link", ""),
            "downloads": (e.get("ego") or {}).get("downloads", 0), "shell": shells[-3:]}


# --- building the published index ---------------------------------------------

def _mirror_image(url: str, dest_dir: Path, stem: str) -> str:
    """Download an image once, check it really is one, return its file name."""
    return _save_image(net.fetch_bytes(url), url, dest_dir, stem)


def _save_image(data: bytes, url: str, dest_dir: Path, stem: str) -> str:
    if len(data) > MAX_IMAGE:
        raise CatalogToolError(f"{url} is larger than 8 MB.")
    ext = next((e for m, e in IMAGE_MAGIC.items() if data.startswith(m)), None)
    if ext is None or (ext == "webp" and data[8:12] != b"WEBP"):
        raise CatalogToolError(f"{url} isn't a PNG, JPEG or WebP image.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{stem}-{hashlib.sha256(data).hexdigest()[:12]}.{ext}"
    (dest_dir / name).write_bytes(data)
    return name


# Rules about GNOME's packaging conventions rather than safety. A reviewer may
# accept these for one extension, with a reason, after reading the code.
WAIVABLE = {"legacy-imports", "gtk-in-shell", "shell-in-prefs"}


def _blocking(rep, review_info: dict) -> list:
    accepted = review_info.get("accepted") or {}
    ok = {c for c, why in accepted.items() if c in WAIVABLE and str(why).strip()}
    return [f for f in rep.errors if f.code not in ok]


TUNA_REPO = "tuna-os/tuna-desktop"
TUNA_MANIFESTS = f"https://api.github.com/repos/{TUNA_REPO}/contents/share/tuna/extensions"
TUNA_SECTION = {"id": "tuna-first-party", "title": "Included with Tuna Desktop", "style": "grid",
                "subtitle": "Built in and off by default. Turn them on when you want them."}


def tuna_bundled_entry(man: "tuna.Manifest") -> dict:
    """A catalog entry for an extension that ships inside Tuna Desktop."""
    desc = man.description.strip()
    if man.gnome_uuid:
        desc += ("\n\nTuna's version of the GNOME Shell extension"
                 + ("s " if len(man.gnome_uuid) > 1 else " ") + ", ".join(man.gnome_uuid)
                 + ", and it carries over their settings.")
    return {"uuid": man.id, "name": man.name, "summary": man.description.strip()[:160], "description": desc,
            "author": "Tuna Desktop", "license": man.license,
            "homepage": man.url or f"https://github.com/{TUNA_REPO}", "categories": ["System"],
            "platform": "tuna", "bundled": True, "capabilities": man.capabilities,
            "replaces": list(man.gnome_uuid),
            "review": {"status": "reviewed", "by": "Tuna Desktop", "date": "",
                       "notes": "First-party; built and shipped with Tuna Desktop."}}


def dress_tuna_entry(x: dict, overlays: Path, out: Path) -> None:
    """Add this repo's text, icon and screenshots (catalog/tuna) to a Tuna
    Desktop entry; its manifest only has a name and one line."""
    f = overlays / f"{x['uuid']}.json"
    if not f.is_file():
        return
    o = json.loads(f.read_text())
    for key in ("summary", "categories"):
        if o.get(key):
            x[key] = o[key]
    if o.get("description"):  # keep the snapshot's note about the GNOME extension replaced
        note = [p for p in x.get("description", "").split("\n\n") if p.startswith("Tuna's version of")]
        x["description"] = "\n\n".join([o["description"], *note])
    rel = Path("shots") / x["uuid"]

    def copy(name, stem):
        src = overlays / name
        return f"{rel.as_posix()}/{_save_image(src.read_bytes(), str(src), out / rel, stem)}"

    if o.get("icon"):
        x["icon"] = copy(o["icon"], "icon")
    x["screenshots"] = [{"url": copy(s["file"], str(i)), "caption": s.get("caption", "")}
                        for i, s in enumerate(o.get("screenshots", []))]


def use_ego_icon(x: dict, ego_by_uuid: dict, out: Path) -> bool:
    """Give a Tuna Desktop entry the extensions.gnome.org icon of the GNOME
    extension it replaces, so it looks like the extension people know. Takes
    the first replaced extension that has its own icon there; keeps the
    entry's current icon when none has one or the download fails."""
    for u in x.get("replaces") or []:
        url = (ego_by_uuid.get(u) or {}).get("icon")
        if not url:
            continue
        rel = Path("shots") / x["uuid"]
        try:
            x["icon"] = f"{rel.as_posix()}/{_mirror_image(url, out / rel, 'icon')}"
            return True
        except (CatalogToolError, net.NetError) as err:
            print(f"::warning::{x['uuid']}: couldn't use the icon of {u}: {err}")
    return False


def cmd_tuna_snapshot(a) -> int:
    entries = []
    for item in net.fetch_json(TUNA_MANIFESTS):
        if not str(item.get("name", "")).endswith(".toml") or not item.get("download_url"):
            continue
        try:
            man = tuna.parse_manifest(net.fetch_bytes(item["download_url"]).decode("utf-8"), user=False)
        except (installer.InstallError, UnicodeDecodeError) as err:
            print(f"::warning::{item['name']}: {err}")
            continue
        entries.append(tuna_bundled_entry(man))
    if not entries:
        print("::error::no Tuna Desktop extension manifests found")
        return 1
    Path(a.out).write_text(json.dumps({"source": f"https://github.com/{TUNA_REPO}",
                                       "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                       "extensions": entries}, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {a.out} with {len(entries)} Tuna Desktop extensions")
    return 0


def build_tuna_releases(uuid: str, e: dict, out: Path) -> tuple[list[dict], list[str]]:
    """Releases of a Tuna Desktop extension. Each pins a prebuilt package
    (<id>.toml and its program in a zip) per architecture by URL and sha256;
    the package is downloaded, checked against that checksum and its own
    manifest, and mirrored next to the catalog. Nothing here reads the
    program: a reviewer must, and says so in the entry's review notes."""
    releases, caps = [], None
    for r in e.get("releases", []):
        arch, url, digest = str(r.get("arch", "")), str(r.get("url", "")), str(r.get("sha256", "")).lower()
        if arch not in ("x86_64", "aarch64"):
            raise CatalogToolError(f"{uuid} {r.get('version')}: arch must be x86_64 or aarch64")
        if not url.startswith("https://") or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise CatalogToolError(f"{uuid} {r.get('version')} {arch}: needs an https url and a sha256")
        path = net.download_to_file(url, sha256=digest, suffix=".zip")
        try:
            insp = tuna.inspect_package(path)
            if insp.manifest.id != uuid:
                raise CatalogToolError(f"{uuid}: the package at {url} is {insp.manifest.id}")
            if caps is not None and insp.manifest.capabilities != caps:
                raise CatalogToolError(f"{uuid}: releases ask for different capabilities; list them separately")
            caps = insp.manifest.capabilities
            rel_path = Path("dl") / uuid / f"{r['version']}-{arch}{tuna.SUFFIX}"
            (out / rel_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, out / rel_path)
        finally:
            path.unlink(missing_ok=True)
        releases.append({"version": str(r["version"]), "arch": arch, "shell_versions": [str(tuna.API_VERSION)],
                         "download": str(rel_path), "sha256": digest})
    return releases, caps or []


def cmd_build(a) -> int:
    base = a.base_url.rstrip("/") + "/"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    cdir = Path(a.catalog_dir)
    meta = json.loads((cdir / "catalog.json").read_text())
    index = {"format": 1, "name": meta.get("name", "GNOME Extensions Store catalog"),
             "submit_url": meta.get("submit_url", ""), "sections": meta.get("sections", []),
             "extensions": []}
    problems: list[str] = []
    for path in sorted((cdir / "extensions").glob("*.json")):
        e = json.loads(path.read_text())
        uuid = e.get("uuid", "")
        status = (e.get("review") or {}).get("status")
        if path.stem != uuid or not UUID_RE.match(uuid):
            problems.append(f"{path.name}: file name must be the extension id")
            continue
        if status != "reviewed" and not a.include_pending:
            continue
        src = e.get("source") or {}
        listing = {k: e[k] for k in ("uuid", "name", "summary", "description", "author", "license",
                                     "homepage", "categories", "source", "review") if k in e}
        if e.get("build"):
            listing["built_from_source"] = True
        try:
            shots_dir = out / "shots" / uuid
            listing["screenshots"] = [
                {"url": f"shots/{uuid}/{_mirror_image(s['url'], shots_dir, str(i))}",
                 "caption": s.get("caption", "")}
                for i, s in enumerate(e.get("screenshots", [])) if s.get("url")]
            if e.get("icon"):
                listing["icon"] = f"shots/{uuid}/{_mirror_image(e['icon'], shots_dir, 'icon')}"
            releases = []
            is_tuna = e.get("platform") == "tuna"
            if is_tuna:
                releases, listing["capabilities"] = build_tuna_releases(uuid, e, out)
                listing["platform"] = "tuna"
            for r in ([] if is_tuna else e.get("releases", [])):
                if e.get("build"):
                    fetched, rep = build_at(src.get("git", ""), r.get("commit", ""), e["build"])
                else:
                    fetched, rep = fetch_at(src.get("git", ""), r.get("commit", ""), src.get("subdir", ""))
                try:
                    blocking = _blocking(rep, e.get("review") or {})
                    if blocking:
                        raise CatalogToolError(f"{uuid} {r.get('version')}: checks failed\n{rep.to_markdown()}")
                    if not rep.passed:
                        print(f"{uuid} {r.get('version')}: accepted by the reviewer\n{rep.to_markdown()}")
                    insp = installer.inspect_zip(fetched.zip_path)
                    if insp.uuid != uuid:
                        raise CatalogToolError(f"{uuid}: the code at {r['commit']} is {insp.uuid}")
                    rel_path = Path("dl") / uuid / f"{r['commit'][:12]}.shell-extension.zip"
                    (out / rel_path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(fetched.zip_path, out / rel_path)
                    digest = hashlib.sha256((out / rel_path).read_bytes()).hexdigest()
                    if r.get("sha256") and r["sha256"] != digest:
                        raise CatalogToolError(f"{uuid} {r['commit']}: rebuilt zip doesn't match the recorded checksum")
                    releases.append({
                        "version": str(r.get("version", "")),
                        "commit": r["commit"],
                        "shell_versions": [str(v) for v in insp.metadata.get("shell-version", [])],
                        "download": str(rel_path),
                        "sha256": digest,
                    })
                finally:
                    fetched.cleanup()
            listing["releases"] = releases
            index["extensions"].append(listing)
            print(f"built {uuid}: {len(releases)} release(s)")
        except (CatalogToolError, gitsource.SourceError, installer.InstallError, net.NetError,
                subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
            problems.append(f"{uuid}: {err}")
    known = {x["uuid"] for x in index["extensions"]}
    ego_by_uuid: dict[str, dict] = {}
    if a.ego_snapshot:
        snap = json.loads(Path(a.ego_snapshot).read_text())
        ego_by_uuid = {e["uuid"]: e for e in snap.get("extensions", []) if e.get("uuid")}
        for x in index["extensions"]:
            if x["uuid"] in ego_by_uuid:
                print(f"note: {x['uuid']} is also on extensions.gnome.org; the catalog's own build is used")
        (out / "ego.json").write_text(json.dumps(
            {"source": snap.get("source", ego.BASE), "fetched": snap.get("fetched", ""),
             "extensions": [_site_entry(e) for e in ego_by_uuid.values()]},
            ensure_ascii=False, separators=(",", ":")) + "\n")
        print(f"wrote {out / 'ego.json'} with {len(ego_by_uuid)} extensions.gnome.org listings")
    if a.tuna_snapshot:
        snap = json.loads(Path(a.tuna_snapshot).read_text())
        added = []
        for x in snap.get("extensions", []):
            if x["uuid"] not in known and UUID_RE.match(x["uuid"]):
                x["review"]["date"] = (snap.get("fetched") or "")[:10]
                dress_tuna_entry(x, cdir / "tuna", out)
                use_ego_icon(x, ego_by_uuid, out)
                index["extensions"].append(x)
                known.add(x["uuid"])
                added.append(x["uuid"])
        if added:
            index["sections"].insert(0, dict(TUNA_SECTION, uuids=added))
            print(f"listed {len(added)} extensions included with Tuna Desktop")
    for s in index["sections"]:
        uuids = []
        for u in s.get("uuids", []):
            if u in known:
                uuids.append(u)
            elif u in ego_by_uuid:
                index["extensions"].append(ego_by_uuid[u])
                known.add(u)
                uuids.append(u)
            elif ego_by_uuid:
                print(f"::warning::section {s.get('id')}: {u} is in neither the catalog nor extensions.gnome.org")
        s["uuids"] = uuids
    (out / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    tmpl = cdir / "site"
    if tmpl.is_dir():
        shutil.copytree(tmpl, out, dirs_exist_ok=True)
    print(f"wrote {out / 'index.json'} with {len(index['extensions'])} extension(s) for {base}")
    for p in problems:
        print(f"::error::{p}")
    return 1 if problems and a.strict else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--repo", required=True)
    c.add_argument("--commit", required=True)
    c.add_argument("--subdir", default="")
    c.add_argument("--markdown", action="store_true")
    s = sub.add_parser("submission")
    s.add_argument("--issue-body", required=True)
    s.add_argument("--author", default="")
    s.add_argument("--out-dir", default=str(ROOT / "catalog" / "extensions"))
    b = sub.add_parser("build")
    b.add_argument("--base-url", default="", help="only used in log output")
    b.add_argument("--out", required=True)
    b.add_argument("--include-pending", action="store_true")
    b.add_argument("--catalog-dir", default=str(ROOT / "catalog"))
    b.add_argument("--strict", action="store_true", help="fail if any entry can't be built")
    b.add_argument("--ego-snapshot", default="", help="output of ego-snapshot")
    b.add_argument("--tuna-snapshot", default="", help="output of tuna-snapshot")
    ts = sub.add_parser("tuna-snapshot")
    ts.add_argument("--out", required=True)
    e = sub.add_parser("ego-snapshot")
    e.add_argument("--out", required=True)
    e.add_argument("--per-page", type=int, default=100)
    e.add_argument("--max-pages", type=int, default=0, help="stop early (testing)")
    e.add_argument("--delay", type=float, default=0.5, help="seconds between requests")
    a = ap.parse_args(argv)
    return {"check": cmd_check, "submission": cmd_submission, "build": cmd_build,
            "ego-snapshot": cmd_ego_snapshot, "tuna-snapshot": cmd_tuna_snapshot}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
