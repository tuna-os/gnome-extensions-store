"""The catalog maintainer tool: submission issue -> entry -> published index."""
import importlib.util
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from test_core import FIXTURE, Env  # noqa: E402

spec = importlib.util.spec_from_file_location("catalog_tool", HERE.parent / "tools" / "catalog.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


class TestCatalogTool(Env):
    def run_tool(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = tool.main(list(args))
        return code, buf.getvalue()

    def test_submission_then_build(self):
        os.environ["EXTSTORE_ALLOW_FILE_GIT"] = "1"
        repo = self.tmp / "upstream"
        subprocess.run(["cp", "-r", str(FIXTURE), str(repo)], check=True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "v1"], check=True, env=env)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                capture_output=True, text=True).stdout.strip()
        shot = self.tmp / "shot.png"
        shot.write_bytes(PNG)
        body = self.tmp / "body.md"
        body.write_text(
            f"### Repository\n\nfile://{repo}\n\n### Commit\n\n{commit}\n\n"
            "### Folder inside the repository\n\n_No response_\n\n### One-line summary\n\nWaves.\n\n"
            "### License\n\nGPL-2.0-or-later\n\n### Category\n\nPanel\n\n"
            f"### Screenshots\n\nfile://{shot}\nnot a link\n")
        cat = self.tmp / "cat"
        (cat / "extensions").mkdir(parents=True)
        (cat / "catalog.json").write_text(json.dumps({"name": "Test", "sections": [
            {"id": "f", "title": "Featured", "uuids": ["hello@extstore.example", "gone@x"]}]}))

        code, out = self.run_tool("submission", "--issue-body", str(body), "--out-dir", str(cat / "extensions"))
        res = json.loads(out)
        self.assertTrue(res["ok"], res)
        entry = json.loads((cat / "extensions" / "hello@extstore.example.json").read_text())
        self.assertEqual(entry["review"]["status"], "pending")
        self.assertEqual(entry["releases"][0]["commit"], commit)
        self.assertEqual(len(entry["screenshots"]), 1)

        # Pending entries are left out of the published index.
        self.run_tool("build", "--out", str(self.tmp / "site"), "--catalog-dir", str(cat), "--strict")
        idx = json.loads((self.tmp / "site" / "index.json").read_text())
        self.assertEqual(idx["extensions"], [])

        entry["review"] = {"status": "reviewed", "by": "someone", "date": "2026-12-14"}
        (cat / "extensions" / "hello@extstore.example.json").write_text(json.dumps(entry))
        code, out = self.run_tool("build", "--out", str(self.tmp / "site"), "--catalog-dir", str(cat), "--strict")
        self.assertEqual(code, 0, out)
        idx = json.loads((self.tmp / "site" / "index.json").read_text())
        rel = idx["extensions"][0]["releases"][0]
        self.assertTrue((self.tmp / "site" / rel["download"]).exists())
        self.assertEqual(idx["sections"][0]["uuids"], ["hello@extstore.example"])

        # The app reads it and installs the pinned zip after checking its sha256.
        from extstore.sources import catalog
        c = catalog.parse(idx, (self.tmp / "site" / "index.json").as_uri())
        self.assertEqual(c.listings[0].releases[0].sha256, rel["sha256"])

    def _commit_fixture(self, sub=""):
        repo = self.tmp / "upstream"
        (repo / sub).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cp", "-r", str(FIXTURE), str(repo / sub) if sub else str(repo)], check=True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "v1"], check=True, env=env)
        return repo, subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                    capture_output=True, text=True).stdout.strip()

    def test_build_from_source(self):
        os.environ["EXTSTORE_ALLOW_FILE_GIT"] = "1"
        os.environ["EXTSTORE_BUILD_RUNNER"] = "local"
        repo, commit = self._commit_fixture("src")
        cat = self.tmp / "cat"
        (cat / "extensions").mkdir(parents=True)
        (cat / "catalog.json").write_text(json.dumps({"name": "Test", "sections": [
            {"id": "p", "title": "Picks", "uuids": ["hello@extstore.example"]}]}))
        entry = {
            "uuid": "hello@extstore.example", "name": "Hello", "summary": "Waves.",
            "source": {"git": f"file://{repo}", "subdir": ""},
            "build": {"image": "docker.io/library/debian:trixie", "output": "_build",
                      "commands": ["cp -r src _build",
                                   "printf '#!/usr/bin/env gjs\\nprint(1);\\n' > _build/helper.js",
                                   "chmod 755 _build/helper.js",
                                   "ln -s /etc/hostname _build/outside.txt"]},
            "review": {"status": "reviewed", "by": "someone", "date": "2026-12-15"},
            "releases": [{"version": "1", "commit": commit}]}
        (cat / "extensions" / "hello@extstore.example.json").write_text(json.dumps(entry))
        code, out = self.run_tool("build", "--out", str(self.tmp / "site"), "--catalog-dir", str(cat), "--strict")
        self.assertEqual(code, 0, out)
        idx = json.loads((self.tmp / "site" / "index.json").read_text())
        ext = idx["extensions"][0]
        self.assertTrue(ext["built_from_source"])
        zpath = self.tmp / "site" / ext["releases"][0]["download"]
        import zipfile
        with zipfile.ZipFile(zpath) as zf:
            modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in zf.infolist()}
        # The separate program keeps its exec bit; everything else doesn't get one.
        self.assertEqual(modes["helper.js"], 0o755)
        self.assertEqual(modes["metadata.json"], 0o644)
        self.assertNotIn("outside.txt", modes)
        from extstore import installer
        insp = installer.inspect_zip(zpath)
        dest = self.tmp / "installed"
        installer._extract(zpath, insp, dest)
        self.assertEqual((dest / "helper.js").stat().st_mode & 0o777, 0o755)
        self.assertEqual((dest / "metadata.json").stat().st_mode & 0o777, 0o644)

        # An output folder outside the checkout is refused.
        entry["build"]["output"] = "../.."
        with self.assertRaises(tool.CatalogToolError):
            tool.build_at(f"file://{repo}", commit, entry["build"])
        # So is a recipe with no image.
        with self.assertRaises(tool.CatalogToolError):
            tool.build_at(f"file://{repo}", commit, {"commands": ["true"], "output": "src"})

    def test_reviewer_can_accept_packaging_rules_only(self):
        from extstore import review as rv
        rep = rv.Report([rv.Finding(rv.ERROR, "legacy-imports", "x"), rv.Finding(rv.ERROR, "eval", "y")], {})
        self.assertEqual([f.code for f in tool._blocking(rep, {})], ["legacy-imports", "eval"])
        accepted = {"accepted": {"legacy-imports": "read it", "eval": "trust me"}}
        self.assertEqual([f.code for f in tool._blocking(rep, accepted)], ["eval"])
        self.assertEqual(len(tool._blocking(rep, {"accepted": {"legacy-imports": " "}})), 2)

    def test_rejects_short_commit(self):
        with self.assertRaises(tool.CatalogToolError):
            tool.fetch_at("https://example.org/x.git", "abc123")


EGO_RECORD = {
    "uuid": "dash-to-dock@micxgx.gmail.com", "name": "Dash to Dock", "creator": "michele_g", "pk": 307,
    "description": "A dock for the Gnome Shell.\nMore text.", "link": "/extension/307/dash-to-dock/",
    "icon": "/static/images/plugin.png", "screenshot": "/extension-data/screenshots/s_307.webp",
    "shell_version_map": {"48": {"pk": 1, "version": 100}, "49": {"pk": 2, "version": 101}},
    "downloads": 9000000, "url": "https://github.com/micheleg/dash-to-dock",
}


class TestEgoMirror(Env):
    run_tool = TestCatalogTool.run_tool

    def test_snapshot_and_sections(self):
        from extstore.sources import catalog, ego
        pages = {1: {"extensions": [EGO_RECORD, {"uuid": "bad uuid", "name": "x"},
                                   {"uuid": 12345, "name": "x"}], "numpages": 2},
                 2: {"extensions": [dict(EGO_RECORD, uuid="caffeine@patapon.info", name="Caffeine",
                                         shell_version_map={})], "numpages": 2}}
        orig = ego.query_raw
        ego.query_raw = lambda search="", **kw: pages[kw["page"]]
        try:
            code, out = self.run_tool("ego-snapshot", "--out", str(self.tmp / "snap.json"), "--delay", "0")
        finally:
            ego.query_raw = orig
        self.assertEqual(code, 0, out)
        snap = json.loads((self.tmp / "snap.json").read_text())
        self.assertEqual([e["uuid"] for e in snap["extensions"]],
                         ["dash-to-dock@micxgx.gmail.com", "caffeine@patapon.info"])

        cat = self.tmp / "cat"
        (cat / "extensions").mkdir(parents=True)
        (cat / "catalog.json").write_text(json.dumps({"name": "Test", "sections": [
            {"id": "f", "title": "Featured", "uuids": ["dash-to-dock@micxgx.gmail.com", "missing@x"]}]}))
        code, out = self.run_tool("build", "--out", str(self.tmp / "site"), "--catalog-dir", str(cat),
                                  "--ego-snapshot", str(self.tmp / "snap.json"), "--strict")
        self.assertEqual(code, 0, out)
        self.assertIn("missing@x", out)
        idx = json.loads((self.tmp / "site" / "index.json").read_text())
        self.assertEqual(idx["sections"][0]["uuids"], ["dash-to-dock@micxgx.gmail.com"])
        (e,) = idx["extensions"]
        self.assertEqual(e["origin"], "ego")
        site = json.loads((self.tmp / "site" / "ego.json").read_text())
        self.assertEqual(len(site["extensions"]), 2)
        self.assertEqual(site["extensions"][0]["shell"], ["48", "49"])
        self.assertTrue(site["extensions"][0]["link"].startswith("https://extensions.gnome.org/"))

        # The app reads the copy as an extensions.gnome.org listing, installed from there.
        from extstore import config
        from extstore.model import Trust
        from extstore.store import Store
        (self.tmp / "site" / "index.json").write_text(json.dumps(idx))
        url = (self.tmp / "site" / "index.json").as_uri()
        c = catalog.parse(idx, url)
        (l,) = c.listings
        self.assertEqual((l.trust, l.source_kind), (Trust.EGO, "ego"))
        self.assertEqual(l.releases[0].ego_version_pk, 2)
        self.assertEqual(l.icon, "")
        self.assertTrue(l.screenshots[0].url.startswith("https://extensions.gnome.org/extension-data/"))
        self.assertEqual(l.summary, "A dock for the Gnome Shell.")
        for use_ego, expect in ((True, 1), (False, 0)):
            cfg = config.Config(catalogs=[config.CatalogRef("Test", url, True, "user")], use_ego=use_ego,
                                path=self.tmp / "cfg.json")
            st = Store(shell=type("S", (), {"shell_version": "49"})(), cfg=cfg)
            st.refresh_catalogs(max_age=0)
            self.assertEqual(len(st.catalog_listings()), expect)
            self.assertEqual(st.own_listings(st.catalogs[0]), [])
            self.assertEqual(st.search_catalogs("dock"), [], "found by the live search instead")
