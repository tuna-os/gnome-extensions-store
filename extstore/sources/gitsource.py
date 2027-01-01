# SPDX-License-Identifier: GPL-3.0-or-later
"""Install straight from a git repository or a zip link.

Understands GitHub, GitLab (gitlab.com and self-hosted), Forgejo/Gitea
(Codeberg and others), SourceHut and any plain git URL. For the forges it
pins the exact commit through their APIs and downloads that commit's
archive, preferring a release's .shell-extension.zip when there is one
(that's what authors build for users). Anything else is cloned with git.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from .. import installer, net, paths


class SourceError(Exception):
    pass


@dataclass
class GitRef:
    url: str  # what the user gave
    forge: str  # github, gitlab, gitea, sourcehut, git, zip
    host: str = ""
    owner: str = ""  # for GitLab, the full group path
    repo: str = ""
    ref: str = ""  # branch, tag or commit; "" means latest release or default branch
    subdir: str = ""
    sha256: str = ""  # for a zip link: the checksum the download must match

    @property
    def clone_url(self) -> str:
        if self.forge == "git":
            return self.url
        if self.forge == "sourcehut":
            return f"https://{self.host}/{self.owner}/{self.repo}"
        return f"https://{self.host}/{self.owner}/{self.repo}.git"

    @property
    def web_url(self) -> str:
        if self.forge in ("git", "zip"):
            return self.url
        return f"https://{self.host}/{self.owner}/{self.repo}"

    @property
    def display(self) -> str:
        if self.forge in ("git", "zip"):
            return self.url
        s = f"{self.host}/{self.owner}/{self.repo}"
        if self.subdir:
            s += f" ({self.subdir})"
        return s


@dataclass
class Fetched:
    """A ready-to-install zip plus everything we know about where it came from."""

    ref: GitRef
    zip_path: Path
    commit: str = ""
    kind: str = ""  # "release", "archive", "clone" or "zip"
    release_tag: str = ""
    asset_name: str = ""
    source_tree: Path | None = None  # unpacked extension folder, kept for code checks
    work_dir: Path | None = None  # temp folder to delete afterwards
    notes: list[str] = field(default_factory=list)

    def cleanup(self):
        try:
            os.unlink(self.zip_path)
        except OSError:
            pass
        if self.work_dir:
            shutil.rmtree(self.work_dir, ignore_errors=True)


KNOWN_GITLAB = {"gitlab.com", "gitlab.gnome.org", "gitlab.freedesktop.org", "salsa.debian.org", "invent.kde.org"}
KNOWN_GITEA = {"codeberg.org", "gitea.com", "git.disroot.org", "git.gay"}
COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")  # full or abbreviated


def parse(url: str, ref: str = "", subdir: str = "", sha256: str = "") -> GitRef:
    url = url.strip()
    if not url:
        raise SourceError("Enter a link to a git repository or a zip file.")
    # git@host:owner/repo.git
    m = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?/?$", url)
    if m:
        url = f"https://{m.group(1)}/{m.group(2)}"
    if url.startswith("git+"):
        url = url[4:]
    if "://" not in url and re.match(r"^[\w.-]+\.[a-z]{2,}/", url):
        url = "https://" + url
    try:
        p = urllib.parse.urlparse(url)
    except ValueError as e:
        raise SourceError(f"That isn't a link this app understands: {e}") from e
    if p.scheme == "file" and os.environ.get("EXTSTORE_ALLOW_FILE_GIT") == "1":  # tests and demos only
        return GitRef(url=url, forge="git", host="", ref=ref, subdir=subdir)
    if p.scheme not in ("https", "http", "git"):
        raise SourceError("Only https and git links are supported.")
    host = (p.hostname or "").lower()
    parts = [x for x in p.path.split("/") if x]

    if p.path.endswith(".zip"):
        return GitRef(url=url, forge="zip", host=host, sha256=sha256)
    if sha256:  # nothing downstream would check it, so don't install unchecked
        raise SourceError("This link gives a sha256, but its address isn't a .zip file to check it against.")

    def strip_git(name: str) -> str:
        return name[:-4] if name.endswith(".git") else name

    if host in ("github.com", "www.github.com") and len(parts) >= 2:
        g = GitRef(url=url, forge="github", host="github.com", owner=parts[0], repo=strip_git(parts[1]))
        rest = parts[2:]
        if len(rest) >= 2 and rest[0] in ("tree", "blob", "commit"):
            g.ref = rest[1]
            g.subdir = "/".join(rest[2:])
        elif len(rest) >= 3 and rest[0] == "releases" and rest[1] == "tag":
            g.ref = rest[2]
        g.ref = ref or g.ref
        g.subdir = subdir or g.subdir
        return g

    if "-" in parts or host in KNOWN_GITLAB or host.startswith("gitlab."):
        path = parts
        rest: list[str] = []
        if "-" in parts:
            i = parts.index("-")
            path, rest = parts[:i], parts[i + 1:]
        if len(path) >= 2:
            g = GitRef(url=url, forge="gitlab", host=host, owner="/".join(path[:-1]), repo=strip_git(path[-1]))
            if len(rest) >= 2 and rest[0] in ("tree", "blob", "commit"):
                g.ref, g.subdir = rest[1], "/".join(rest[2:])
            elif len(rest) >= 2 and rest[0] in ("releases", "tags"):
                g.ref = rest[1]
            g.ref = ref or g.ref
            g.subdir = subdir or g.subdir
            return g

    if host in KNOWN_GITEA or host.startswith(("gitea.", "forgejo.")):
        if len(parts) >= 2:
            g = GitRef(url=url, forge="gitea", host=host, owner=parts[0], repo=strip_git(parts[1]))
            rest = parts[2:]
            if len(rest) >= 3 and rest[0] == "src" and rest[1] in ("branch", "tag", "commit"):
                g.ref, g.subdir = rest[2], "/".join(rest[3:])
            elif len(rest) >= 3 and rest[0] == "releases" and rest[1] == "tag":
                g.ref = rest[2]
            g.ref = ref or g.ref
            g.subdir = subdir or g.subdir
            return g

    if host == "git.sr.ht" and len(parts) >= 2:
        g = GitRef(url=url, forge="sourcehut", host=host, owner=parts[0], repo=parts[1])
        rest = parts[2:]
        if len(rest) >= 2 and rest[0] in ("tree", "commit"):
            g.ref = rest[1]
            if len(rest) > 3 and rest[2] == "item":
                g.subdir = "/".join(rest[3:])
        g.ref = ref or g.ref
        g.subdir = subdir or g.subdir
        return g

    return GitRef(url=url, forge="git", host=host, ref=ref, subdir=subdir)


# --- fetching --------------------------------------------------------------

def _gh_api(path: str):
    return net.fetch_json(f"https://api.github.com{path}",
                          headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})


def _pick_asset(assets: list[dict], name_key: str, url_key: str, repo: str) -> tuple[str, str] | None:
    zips = [(a.get(name_key, ""), a.get(url_key, "")) for a in assets if str(a.get(name_key, "")).endswith(".zip")]
    for n, u in zips:
        if n.endswith(".shell-extension.zip"):
            return n, u
    if len(zips) == 1:
        return zips[0]
    for n, u in zips:
        if repo.lower() in n.lower():
            return n, u
    return None


def _safe_extract_tar(data: bytes, dest: Path) -> Path:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        try:
            tf.extractall(dest, filter="data")
        except TypeError:  # Python < 3.12
            for m in tf.getmembers():
                if m.issym() or m.islnk() or m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise SourceError(f"The archive has an unsafe path: {m.name}") from None
            tf.extractall(dest)
    entries = [p for p in dest.iterdir()]
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest


def _tree_to_fetched(gref: GitRef, tree: Path, work: Path, commit: str, kind: str) -> Fetched:
    try:
        root = installer.find_extension_root(tree, gref.subdir)
    except installer.InstallError:
        shutil.rmtree(work, ignore_errors=True)
        raise
    fd, zname = tempfile.mkstemp(prefix="extstore-", suffix=".zip", dir=paths.app_cache_dir())
    os.close(fd)
    installer.pack_dir(root, Path(zname))
    return Fetched(ref=gref, zip_path=Path(zname), commit=commit, kind=kind, source_tree=root, work_dir=work)


def _new_src_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="extstore-src-", dir=paths.app_cache_dir()))


def _archive(gref: GitRef, url: str, commit: str) -> Fetched:
    data = net.fetch_bytes(url)
    work = _new_src_dir()
    try:
        tree = _safe_extract_tar(data, work)
    except (tarfile.TarError, SourceError, OSError) as e:
        shutil.rmtree(work, ignore_errors=True)
        raise SourceError(f"Couldn't unpack the source archive: {e}") from e
    return _tree_to_fetched(gref, tree, work, commit, "archive")


def _release_zip(gref: GitRef, tag: str, name: str, url: str, commit: str, sha256: str = "") -> Fetched:
    path = net.download_to_file(url, sha256=sha256 or None, suffix=".zip")
    f = Fetched(ref=gref, zip_path=path, commit=commit, kind="release", release_tag=tag, asset_name=name)
    # Unpack a copy for the code checks.
    import zipfile
    tree = _new_src_dir()
    try:
        insp = installer.inspect_zip(path)
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.filename.startswith(insp.prefix) and not info.is_dir():
                    rel = info.filename[len(insp.prefix):]
                    target = tree / rel
                    if tree.resolve() in target.resolve().parents:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(zf.read(info))
        f.source_tree = tree
        f.work_dir = tree
    except (installer.InstallError, *installer.UNPACK_ERRORS) as e:
        shutil.rmtree(tree, ignore_errors=True)
        os.unlink(path)
        if isinstance(e, installer.InstallError):
            raise
        raise installer.InstallError(f"The archive can't be unpacked: {e}") from e
    return f


def fetch_github(gref: GitRef) -> Fetched:
    o, r = gref.owner, gref.repo
    if not gref.subdir:
        try:
            rel = _gh_api(f"/repos/{o}/{r}/releases/tags/{urllib.parse.quote(gref.ref)}") if gref.ref \
                else _gh_api(f"/repos/{o}/{r}/releases/latest")
        except net.NetError:
            rel = None
        if rel:
            asset = _pick_asset(rel.get("assets", []), "name", "browser_download_url", r)
            if asset:
                commit = ""
                try:
                    commit = _gh_api(f"/repos/{o}/{r}/commits/{urllib.parse.quote(rel['tag_name'])}").get("sha", "")
                except net.NetError:
                    pass
                return _release_zip(gref, rel.get("tag_name", ""), asset[0], asset[1], commit)
    ref = gref.ref
    if not ref:
        ref = _gh_api(f"/repos/{o}/{r}").get("default_branch", "HEAD")
    commit = _gh_api(f"/repos/{o}/{r}/commits/{urllib.parse.quote(ref)}").get("sha")
    if not commit:
        raise SourceError(f"Couldn't find {ref} in {gref.display}.")
    return _archive(gref, f"https://codeload.github.com/{o}/{r}/tar.gz/{commit}", commit)


def fetch_gitlab(gref: GitRef) -> Fetched:
    pid = urllib.parse.quote(f"{gref.owner}/{gref.repo}", safe="")
    api = f"https://{gref.host}/api/v4/projects/{pid}"
    if not gref.subdir:
        try:
            rels = net.fetch_json(f"{api}/releases/{urllib.parse.quote(gref.ref)}") if gref.ref \
                else (net.fetch_json(f"{api}/releases") or [None])[0]
        except net.NetError:
            rels = None
        if isinstance(rels, dict):
            links = (rels.get("assets") or {}).get("links", [])
            asset = _pick_asset(links, "name", "url", gref.repo)
            if asset:
                return _release_zip(gref, rels.get("tag_name", ""), asset[0], asset[1],
                                    (rels.get("commit") or {}).get("id", ""))
    ref = gref.ref or net.fetch_json(api).get("default_branch", "main")
    commit = net.fetch_json(f"{api}/repository/commits/{urllib.parse.quote(ref, safe='')}").get("id")
    if not commit:
        raise SourceError(f"Couldn't find {ref} in {gref.display}.")
    return _archive(gref, f"{api}/repository/archive.tar.gz?sha={commit}", commit)


def fetch_gitea(gref: GitRef) -> Fetched:
    api = f"https://{gref.host}/api/v1/repos/{gref.owner}/{gref.repo}"
    if not gref.subdir:
        try:
            rel = net.fetch_json(f"{api}/releases/tags/{urllib.parse.quote(gref.ref)}") if gref.ref \
                else net.fetch_json(f"{api}/releases/latest")
        except net.NetError:
            rel = None
        if rel:
            asset = _pick_asset(rel.get("assets", []), "name", "browser_download_url", gref.repo)
            if asset:
                return _release_zip(gref, rel.get("tag_name", ""), asset[0], asset[1], "")
    ref = gref.ref or net.fetch_json(api).get("default_branch", "main")
    commits = net.fetch_json(f"{api}/commits?sha={urllib.parse.quote(ref)}&limit=1&stat=false")
    commit = commits[0]["sha"] if isinstance(commits, list) and commits else ""
    if not commit:
        raise SourceError(f"Couldn't find {ref} in {gref.display}.")
    return _archive(gref, f"https://{gref.host}/{gref.owner}/{gref.repo}/archive/{commit}.tar.gz", commit)


def fetch_clone(gref: GitRef) -> Fetched:
    git = shutil.which("git")
    if not git:
        raise SourceError("git isn't available to fetch this repository.")
    work = _new_src_dir()
    dest = work / "repo"
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true")
    file_ok = "always" if os.environ.get("EXTSTORE_ALLOW_FILE_GIT") == "1" else "never"  # tests only
    base = [git, "-c", f"protocol.file.allow={file_ok}", "-c", "core.symlinks=false"]
    try:
        args = base + ["clone", "--quiet", "--depth", "1", "--no-recurse-submodules"]
        if gref.ref and not COMMIT_ID.fullmatch(gref.ref):
            args += ["--branch", gref.ref]
        subprocess.run(args + ["--", gref.clone_url, str(dest)], check=True, capture_output=True,
                       timeout=180, env=env)
        if gref.ref and COMMIT_ID.fullmatch(gref.ref):
            subprocess.run(base + ["-C", str(dest), "fetch", "--quiet", "--depth", "1", "origin", gref.ref],
                           check=True, capture_output=True, timeout=180, env=env)
            subprocess.run(base + ["-C", str(dest), "checkout", "--quiet", "FETCH_HEAD"],
                           check=True, capture_output=True, timeout=60, env=env)
        commit = subprocess.run(base + ["-C", str(dest), "rev-parse", "HEAD"], check=True,
                                capture_output=True, text=True, timeout=30).stdout.strip()
    except subprocess.CalledProcessError as e:
        shutil.rmtree(dest.parent, ignore_errors=True)
        msg = (e.stderr or b"").decode(errors="replace").strip().splitlines()
        raise SourceError("git couldn't fetch it: " + (msg[-1] if msg else "unknown error")) from e
    except subprocess.TimeoutExpired as e:
        shutil.rmtree(dest.parent, ignore_errors=True)
        raise SourceError("Fetching the repository took too long.") from e
    return _tree_to_fetched(gref, dest, work, commit, "clone")


def fetch_zip(gref: GitRef) -> Fetched:
    out = _release_zip(gref, "", Path(urllib.parse.urlparse(gref.url).path).name, gref.url, "", gref.sha256)
    out.kind = "zip"
    return out


def fetch(gref: GitRef) -> Fetched:
    """Network and disk work; call from a worker thread."""
    try:
        if gref.forge == "github":
            return fetch_github(gref)
        if gref.forge == "gitlab":
            return fetch_gitlab(gref)
        if gref.forge == "gitea":
            return fetch_gitea(gref)
        if gref.forge == "zip":
            return fetch_zip(gref)
        return fetch_clone(gref)
    except net.NetError as e:
        if gref.forge in ("github", "gitlab", "gitea"):
            # API limits or a self-hosted forge without an API: fall back to git.
            try:
                return fetch_clone(gref)
            except installer.NeedsBuild as build:
                if isinstance(e, net.RateLimited):
                    # The clone has only the source; the release zip that would have been
                    # installed is found through the API, so it's the limit that's in the way.
                    raise SourceError(f"{e} This repository's source has to be built, so the app "
                                      "installs its release zip, which it looks up through that API. "
                                      "Try again once the limit resets.") from build
                raise
            except SourceError:
                pass
        raise SourceError(str(e)) from e


def latest_release(gref: GitRef) -> str:
    """Tag of the newest release that carries an extension zip, the one
    fetch() installs when no ref is given; "" when there is none or the
    forge has no releases API (update checks, worker thread)."""
    if gref.forge == "github":
        rel = _gh_api(f"/repos/{gref.owner}/{gref.repo}/releases/latest")
        assets, name_key, url_key = rel.get("assets", []), "name", "browser_download_url"
    elif gref.forge == "gitlab":
        pid = urllib.parse.quote(f"{gref.owner}/{gref.repo}", safe="")
        rels = net.fetch_json(f"https://{gref.host}/api/v4/projects/{pid}/releases")
        rel = rels[0] if isinstance(rels, list) and rels else {}
        assets, name_key, url_key = (rel.get("assets") or {}).get("links", []), "name", "url"
    elif gref.forge == "gitea":
        rel = net.fetch_json(f"https://{gref.host}/api/v1/repos/{gref.owner}/{gref.repo}/releases/latest")
        assets, name_key, url_key = rel.get("assets", []), "name", "browser_download_url"
    else:
        return ""
    if not isinstance(rel, dict) or not _pick_asset(assets, name_key, url_key, gref.repo):
        return ""
    return str(rel.get("tag_name", ""))


def latest_commit(gref: GitRef) -> str:
    """Newest commit on the tracked branch, for update checks."""
    if gref.forge == "github":
        ref = gref.ref or _gh_api(f"/repos/{gref.owner}/{gref.repo}").get("default_branch", "HEAD")
        return _gh_api(f"/repos/{gref.owner}/{gref.repo}/commits/{urllib.parse.quote(ref)}").get("sha", "")
    if gref.forge == "gitlab":
        pid = urllib.parse.quote(f"{gref.owner}/{gref.repo}", safe="")
        api = f"https://{gref.host}/api/v4/projects/{pid}"
        ref = gref.ref or net.fetch_json(api).get("default_branch", "main")
        return net.fetch_json(f"{api}/repository/commits/{urllib.parse.quote(ref, safe='')}").get("id", "")
    if gref.forge == "gitea":
        api = f"https://{gref.host}/api/v1/repos/{gref.owner}/{gref.repo}"
        ref = gref.ref or net.fetch_json(api).get("default_branch", "main")
        c = net.fetch_json(f"{api}/commits?sha={urllib.parse.quote(ref)}&limit=1&stat=false")
        return c[0]["sha"] if c else ""
    git = shutil.which("git")
    if not git or COMMIT_ID.fullmatch(gref.ref):  # a commit id is pinned: nothing newer to offer
        return ""
    # In the order `clone --branch` resolves a name: the branch, then the tag (^{} is the
    # commit an annotated tag points to).
    names = [f"refs/heads/{gref.ref}", f"refs/tags/{gref.ref}^{{}}", f"refs/tags/{gref.ref}"] \
        if gref.ref else ["HEAD"]
    out = subprocess.run([git, "ls-remote", gref.clone_url, *names], capture_output=True,
                         text=True, timeout=60, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    # ls-remote matches patterns against the end of a ref's name, so pick by the whole name.
    found = {name: sha for sha, _, name in (line.partition("\t") for line in out.stdout.splitlines())}
    return next((found[n] for n in names if n in found), "")
