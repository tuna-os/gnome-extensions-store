# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
FIXTURE = HERE / "fixtures" / "hello-extension"


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._env = dict(os.environ)
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "data")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")
        os.environ["EXTSTORE_SHELL_DATA_HOME"] = str(self.tmp / "shell")
        os.environ["EXTSTORE_CONFIG_DIRS"] = str(self.tmp / "etc")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_zip(self, name="hello.shell-extension.zip", prefix="", extra=None, meta=None):
        from extstore import installer
        z = self.tmp / name
        if not prefix and not extra and not meta:
            return installer.pack_dir(FIXTURE, z)
        with zipfile.ZipFile(z, "w") as zf:
            for p in FIXTURE.rglob("*"):
                if p.is_file():
                    data = p.read_bytes()
                    if p.name == "metadata.json" and meta:
                        data = json.dumps(dict(json.loads(data), **meta)).encode()
                    zf.writestr(prefix + str(p.relative_to(FIXTURE)), data)
            for n, d in (extra or {}).items():
                zf.writestr(n, d)
        return z


class TestModel(unittest.TestCase):
    def test_shell_matches(self):
        from extstore.model import shell_matches
        self.assertTrue(shell_matches(["47", "48"], "48.2"))
        self.assertTrue(shell_matches(["3.38"], "3.38.4"))
        self.assertFalse(shell_matches(["46"], "47.0"))
        self.assertFalse(shell_matches(["3.36"], "3.38.1"))

    def test_version_key_non_decimal_digits(self):
        from extstore.model import Listing, Release, version_key
        self.assertEqual(version_key("48.²"), [(0, 48), (1, "²")])
        huge = "9" * 5000  # over int()'s digit limit
        self.assertEqual(version_key(huge), [(1, huge)])
        listing = Listing(uuid="a@b.c", name="A",
                          releases=[Release(version="1", shell_versions=["48", "²"])])
        self.assertEqual(listing.supported_shells(), ["²", "48"])


class TestNewestRelease(Env):
    def catalog(self, platform, releases):
        from extstore.sources import catalog
        rels = [dict({"shell_versions": ["48"], "download": f"{r['version']}.zip", "sha256": "0" * 64}, **r)
                for r in releases]
        return catalog.parse({"format": 1, "extensions": [
            {"uuid": "a@b.c", "name": "A", "platform": platform, "releases": rels}]},
            "https://example.org/index.json")

    def test_newest_compatible_release_in_any_order(self):
        for platform in ("gnome", "tuna"):
            for order in (["1", "2"], ["2", "1"]):
                with self.subTest(platform=platform, order=order):
                    l = self.catalog(platform, [{"version": v} for v in order]).listings[0]
                    self.assertEqual(l.release_for("48").version, "2")
                    self.assertEqual(l.release_for(None).version, "2")
                    self.assertEqual(l.newest_release.version, "2")

    def test_newer_incompatible_release_is_skipped(self):
        newer = {"gnome": [{"shell_versions": ["49"]}],
                 "tuna": [{"shell_versions": ["49"]}, {"arch": "riscv-none"}]}
        for platform, variants in newer.items():
            for extra in variants:
                with self.subTest(platform=platform, extra=extra):
                    l = self.catalog(platform, [{"version": "1"}, dict({"version": "2"}, **extra)]).listings[0]
                    self.assertEqual(l.release_for("48").version, "1")

    def test_equal_versions_take_the_later_listed(self):
        for platform in ("gnome", "tuna"):
            with self.subTest(platform=platform):
                l = self.catalog(platform, [{"version": "1", "commit": "old"},
                                            {"version": "1", "commit": "new"}]).listings[0]
                self.assertEqual(l.release_for("48").commit, "new")

    def test_update_offers_the_newest_release(self):
        from extstore import installer
        from extstore.config import Config
        from extstore.store import Store
        for platform in ("gnome", "tuna"):
            with self.subTest(platform=platform):
                s = Store(shell=type("S", (), {"shell_version": "48"})(), cfg=Config(), platform=platform)
                s.catalogs = [self.catalog(platform, [{"version": "1"}, {"version": "2"}])]
                installer.save_origin("a@b.c", {"source": "catalog", "version": "1"})
                self.assertEqual([u.available for u in s.find_updates(["a@b.c"])], ["2"])


class TestLinks(unittest.TestCase):
    def test_forms(self):
        from extstore import links
        a = links.parse("gnome-extensions-store://install?git=https://github.com/a/b&ref=v2&subdir=ext")
        self.assertEqual((a.kind, a.target, a.ref, a.subdir), ("install-git", "https://github.com/a/b", "v2", "ext"))
        self.assertEqual(links.parse("gnome-extensions-store:https://codeberg.org/a/b").kind, "install-git")
        self.assertEqual(links.parse("gnome-extensions-store://extension/x@y.z").target, "x@y.z")
        self.assertEqual(links.parse("https://github.com/a/b").kind, "install-git")
        self.assertEqual(links.parse("https://example.org/x.shell-extension.zip").kind, "install-zip")
        self.assertEqual(links.parse("gnome-extensions-store://catalog?url=https://e.org/index.json").kind, "add-catalog")
        with self.assertRaises(links.LinkError):
            links.parse("gnome-extensions-store://install?zip=http://insecure/x.zip")
        with self.assertRaises(links.LinkError):
            links.parse("javascript:alert(1)")
        link = links.make_install_link("https://github.com/a/b", "main")
        self.assertEqual(links.parse(link).ref, "main")

    def test_malformed_query_url(self):
        from extstore import links
        for link in ("gnome-extensions-store://install?zip=http://[",
                     "gnome-extensions-store://catalog?url=http://["):
            with self.subTest(link=link), self.assertRaises(links.LinkError):
                links.parse(link)

    def test_zip_link_checksum(self):
        from extstore import links
        sha = "AB" * 32
        a = links.parse(f"gnome-extensions-store://install?zip=https://e.org/x.shell-extension.zip&sha256={sha}")
        self.assertEqual((a.kind, a.sha256), ("install-zip", sha.lower()))
        with self.assertRaises(links.LinkError):  # not a checksum: refuse rather than install unchecked
            links.parse("gnome-extensions-store://install?zip=https://e.org/x.zip&sha256=1234")


class TestGitParse(unittest.TestCase):
    def test_parse(self):
        from extstore.sources.gitsource import parse
        g = parse("https://github.com/owner/repo/tree/dev/src/ext")
        self.assertEqual((g.forge, g.owner, g.repo, g.ref, g.subdir), ("github", "owner", "repo", "dev", "src/ext"))
        g = parse("git@github.com:owner/repo.git")
        self.assertEqual((g.forge, g.repo), ("github", "repo"))
        g = parse("https://gitlab.gnome.org/World/sub/thing/-/tree/main/ext")
        self.assertEqual((g.forge, g.owner, g.repo, g.ref, g.subdir), ("gitlab", "World/sub", "thing", "main", "ext"))
        g = parse("https://codeberg.org/me/proj/src/branch/main")
        self.assertEqual((g.forge, g.ref), ("gitea", "main"))
        g = parse("https://git.sr.ht/~me/proj/tree/main/item/ext")
        self.assertEqual((g.forge, g.owner, g.subdir), ("sourcehut", "~me", "ext"))
        g = parse("https://git.example.net/proj.git", ref="v1")
        self.assertEqual((g.forge, g.ref), ("git", "v1"))
        g = parse("github.com/owner/repo/releases/tag/v3")
        self.assertEqual((g.forge, g.ref), ("github", "v3"))

    def test_malformed_url_raises_source_error(self):
        from extstore.sources.gitsource import SourceError, parse
        for url in ("http://[", "git@[:a/b"):
            with self.subTest(url=url), self.assertRaises(SourceError):
                parse(url)


class TestInstaller(Env):
    def test_safe_member_rejects_unsafe_paths(self):
        from extstore.installer import _safe_member

        for name in ("", "/absolute", "\\absolute", "nested\\file", "C:/file", "../outside",
                     "nested/../outside"):
            with self.subTest(name=name):
                self.assertFalse(_safe_member(name))
        for name in ("extension.js", "nested/file.js"):
            with self.subTest(name=name):
                self.assertTrue(_safe_member(name))

    def test_validate_metadata_requires_valid_fields(self):
        from extstore.installer import InstallError, validate_metadata

        base = {"uuid": "hello@extstore.example", "name": "Hello", "shell-version": ["48", 49]}
        validated = validate_metadata(dict(base))
        self.assertEqual(validated["shell-version"], ["48", "49"])
        with self.assertRaisesRegex(InstallError, "JSON object"):
            validate_metadata(None)
        for changes, message in (
            ({"uuid": "../outside"}, "valid uuid"),
            ({"name": "  "}, "has no name"),
            ({"shell-version": []}, "shell-version"),
            ({"shell-version": "48"}, "shell-version"),
            ({"shell-version": ["48", None]}, "shell-version"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(InstallError, message):
                validate_metadata(dict(base, **changes))

    def test_validate_metadata_blocks_dot_uuids_if_pattern_is_relaxed(self):
        from extstore import installer

        base = {"name": "Hello", "shell-version": ["48"]}
        relaxed_pattern = mock.Mock(match=mock.Mock(return_value=True))
        with mock.patch.object(installer, "UUID_RE", relaxed_pattern):
            for uuid in (".", ".."):
                with self.subTest(uuid=uuid), self.assertRaises(installer.InstallError):
                    installer.validate_metadata(dict(base, uuid=uuid))

    def test_install_and_remove(self):
        from extstore import installer, paths
        z = self.make_zip(prefix="hello@extstore.example/")
        res = installer.install_zip(z, shell_version="48.1")
        self.assertEqual(res.uuid, "hello@extstore.example")
        target = paths.user_extensions_dir() / res.uuid
        self.assertTrue((target / "extension.js").exists())
        if shutil.which("glib-compile-schemas"):
            self.assertTrue((target / "schemas" / "gschemas.compiled").exists())
        # An update to a running extension replaces its files in place: GNOME Shell
        # only applies extension-updates/ when the Extensions app is installed.
        # One left there by an older version is cleared, so it can't come back later.
        stale = paths.user_updates_dir() / res.uuid
        stale.mkdir(parents=True)
        (stale / "metadata.json").write_text("{}")
        (target / "extension.js").write_text("old")
        res2 = installer.install_zip(z, shell_version="48.1", stage=True)
        self.assertTrue(res2.staged)
        self.assertEqual(res2.path, target)
        self.assertNotEqual((target / "extension.js").read_text(), "old")
        self.assertFalse(stale.exists())
        self.assertEqual([p.name for p in paths.user_extensions_dir().iterdir()], [res.uuid])
        installer.remove_files(res.uuid)
        self.assertFalse(target.exists())
        self.assertFalse((paths.user_updates_dir() / res.uuid).exists())

    def test_rejects_wrong_shell(self):
        from extstore import installer
        z = self.make_zip()
        with self.assertRaises(installer.InstallError):
            installer.install_zip(z, shell_version="45.0")
        res = installer.install_zip(z, shell_version="45.0", allow_unsupported=True)
        self.assertTrue(res.warnings)

    def test_rejects_traversal_and_symlink(self):
        from extstore import installer
        z = self.make_zip(extra={"../evil.js": "x"})
        with self.assertRaises(installer.InstallError):
            installer.inspect_zip(z)
        z2 = self.tmp / "link.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.write(FIXTURE / "metadata.json", "metadata.json")
            zf.write(FIXTURE / "extension.js", "extension.js")
            info = zipfile.ZipInfo("link")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "/etc/passwd")
        with self.assertRaises(installer.InstallError):
            installer.inspect_zip(z2)

    def test_bad_uuid(self):
        from extstore import installer
        z = self.make_zip(meta={"uuid": "../../x"})
        with self.assertRaises(installer.InstallError):
            installer.inspect_zip(z)

    def test_expect_uuid(self):
        from extstore import installer
        z = self.make_zip()
        with self.assertRaises(installer.InstallError):
            installer.install_zip(z, expect_uuid="other@x.y")

    def broken_zips(self):
        """Archives that pass inspect_zip but fail while unpacking."""
        meta = (FIXTURE / "metadata.json").read_text()
        crc = self.tmp / "crc.zip"
        with zipfile.ZipFile(crc, "w") as zf:
            zf.writestr("metadata.json", meta)
            zf.writestr("extension.js", "original")
        crc.write_bytes(crc.read_bytes().replace(b"original", b"tampered"))
        clash = self.tmp / "clash.zip"
        with zipfile.ZipFile(clash, "w") as zf:
            for name, data in (("metadata.json", meta), ("extension.js", "x"), ("a", "x"), ("a/b", "x")):
                zf.writestr(name, data)
        return crc, clash

    def test_broken_member_raises_install_error(self):
        from extstore import installer, paths
        for z in self.broken_zips():
            with self.subTest(z.name):
                installer.inspect_zip(z)
                with self.assertRaises(installer.InstallError):
                    installer.install_zip(z)
                self.assertEqual(list(paths.user_extensions_dir().iterdir()), [])

    def test_release_zip_cleans_up_broken_archive(self):
        from extstore import installer, net, paths
        from extstore.sources import gitsource
        gref = gitsource.GitRef(url="https://example.com/x.zip", forge="zip")
        for z in self.broken_zips():
            with self.subTest(z.name):
                with mock.patch.object(net, "download_to_file", return_value=z):
                    with self.assertRaises(installer.InstallError):
                        gitsource._release_zip(gref, "", z.name, gref.url, "")
                self.assertFalse(z.exists())
                self.assertEqual(list(paths.app_cache_dir().iterdir()), [])

    def test_find_root_and_needs_build(self):
        from extstore import installer
        tree = self.tmp / "repo"
        shutil.copytree(FIXTURE, tree / "src" / "ext")
        self.assertEqual(installer.find_extension_root(tree), tree / "src" / "ext")
        bare = self.tmp / "ts"
        bare.mkdir()
        (bare / "package.json").write_text("{}")
        (bare / "metadata.json.in").write_text("{}")
        with self.assertRaises(installer.NeedsBuild):
            installer.find_extension_root(bare)


class TestReview(Env):
    def test_clean_fixture_passes(self):
        from extstore import review
        rep = review.check_tree(FIXTURE)
        self.assertTrue(rep.passed, rep.to_markdown())

    def test_flags_problems(self):
        from extstore import review
        bad = self.tmp / "bad"
        shutil.copytree(FIXTURE, bad)
        (bad / "extension.js").write_text(
            "import Gtk from 'gi://Gtk';\nconst Lang = imports.lang;\n"
            "export default class X { enable() { eval('1'); GLib.spawn_command_line_sync('ls'); } }\n")
        (bad / "helper.so").write_bytes(b"\x7fELF....")
        rep = review.check_tree(bad)
        codes = {f.code for f in rep.findings}
        for c in ("gtk-in-shell", "legacy-imports", "eval", "no-disable", "binary", "sync-io"):
            self.assertIn(c, codes)
        self.assertFalse(rep.passed)

    def test_non_object_metadata(self):
        from extstore import review
        for text in ('[]', '"x"', 'null', '1'):
            with self.subTest(text=text):
                (self.tmp / "metadata.json").write_text(text)
                rep = review.check_tree(self.tmp)
                self.assertFalse(rep.passed)
                self.assertEqual([f.code for f in rep.findings], ["bad-metadata"])
                self.assertEqual(rep.metadata, {})

    def test_deeply_nested_metadata(self):
        # The indented report grows with the square of the depth.
        from extstore import review
        for text in ('{"uuid": ' + "[" * 100 + "]" * 100 + "}", '{"a": ' * 100 + "1" + "}" * 100):
            with self.subTest(text=text[:20]):
                (self.tmp / "metadata.json").write_text(text)
                rep = review.check_tree(self.tmp)
                self.assertEqual([f.code for f in rep.findings], ["bad-metadata"])
                self.assertEqual(rep.metadata, {})

    def test_separate_gjs_program_may_use_gtk(self):
        from extstore import review
        ext = self.tmp / "ext"
        shutil.copytree(FIXTURE, ext)
        (ext / "renderer").mkdir()
        (ext / "renderer" / "main.js").write_text(
            "#!/usr/bin/env -S gjs -m\nimport Gtk from 'gi://Gtk';\nimport {x} from './util.js';\n")
        (ext / "renderer" / "util.js").write_text("import Gdk from 'gi://Gdk';\nexport const x = 1;\n")
        (ext / "auto.js").write_text("export class A { eval() { return 1; } run() { this.eval(); } }\n")
        (ext / "classic.js").write_text("#!/usr/bin/env gjs\nimports.gi.versions.Gtk = '4.0';\n"
                                        "const {Gtk} = imports.gi;\n")
        rep = review.check_tree(ext)
        self.assertTrue(rep.passed, rep.to_markdown())
        self.assertNotIn("eval", {f.code for f in rep.findings})
        self.assertNotIn("legacy-imports", {f.code for f in rep.findings})
        # The same GTK import reached from extension.js is still refused.
        (ext / "extension.js").write_text((FIXTURE / "extension.js").read_text()
                                          + "\nimport {x} from './renderer/util.js';\n")
        rep = review.check_tree(ext)
        self.assertIn("gtk-in-shell", {f.code for f in rep.findings})


class TestCatalogAndStore(Env):
    def _catalog(self, sha):
        z = self.make_zip()
        data = {
            "format": 1, "name": "Test catalog",
            "sections": [{"id": "featured", "title": "Featured", "style": "banner",
                          "uuids": ["hello@extstore.example"]}],
            "extensions": [{
                "uuid": "hello@extstore.example", "name": "Hello Panel", "summary": "Waves",
                "screenshots": [{"url": "shots/1.png", "caption": "Top bar"}],
                "review": {"status": "reviewed", "by": "tester"},
                "source": {"git": "https://github.com/tuna-os/gnome-extensions-store"},
                "releases": [{"version": "2", "shell_versions": ["48", "49"], "download": z.as_uri(),
                              "sha256": sha or hashlib.sha256(z.read_bytes()).hexdigest()},
                             {"version": "1", "shell_versions": ["47"], "download": "nosha.zip"}],
            }],
        }
        p = self.tmp / "index.json"
        p.write_text(json.dumps(data))
        return p

    def test_bundled_requires_boolean_true(self):
        from extstore.model import Trust
        from extstore.sources import catalog

        for value in ("false", "true", 1):
            with self.subTest(bundled=value):
                (listing,) = catalog.parse({
                    "format": 1,
                    "extensions": [{
                        "uuid": "org.example.Extension",
                        "name": "Extension",
                        "platform": "tuna",
                        "bundled": value,
                    }],
                }, "https://example.org/index.json").listings
                self.assertFalse(listing.bundled)
                self.assertNotEqual(listing.trust, Trust.SYSTEM)

        (listing,) = catalog.parse({
            "format": 1,
            "extensions": [{
                "uuid": "org.example.Extension",
                "name": "Extension",
                "platform": "tuna",
                "bundled": True,
            }],
        }, "https://example.org/index.json").listings
        self.assertTrue(listing.bundled)
        self.assertEqual(listing.trust, Trust.SYSTEM)

    def test_format_bool_is_rejected(self):
        from extstore.sources import catalog
        with self.assertRaises(catalog.CatalogError):
            catalog.parse({"format": True, "extensions": []}, "https://x/index.json")

    def test_parse_and_install(self):
        from extstore import config, installer, paths
        from extstore.model import Trust
        from extstore.store import Store
        idx = self._catalog(None)
        cfg = config.Config(catalogs=[config.CatalogRef("Test", idx.as_uri(), True, "user")], use_ego=False,
                            path=self.tmp / "cfg.json")
        shell = type("S", (), {"shell_version": "48.0"})()
        st = Store(shell=shell, cfg=cfg)
        st.refresh_catalogs()
        self.assertEqual(st.catalog_errors, [])
        (l,) = st.catalog_listings()
        self.assertEqual(l.trust, Trust.CATALOG)
        self.assertEqual(len(l.releases), 1, "release without sha256 must be dropped")
        self.assertTrue(l.screenshots[0].url.endswith("/shots/1.png"))
        self.assertEqual(st.catalogs[0].sections[0].uuids, ["hello@extstore.example"])
        self.assertEqual(st.search_catalogs("wave")[0].uuid, l.uuid)
        st.install_catalog_release(l, l.releases[0], set())
        self.assertTrue((paths.user_extensions_dir() / l.uuid / "extension.js").exists())
        self.assertEqual(installer.load_origins()[l.uuid]["source"], "catalog")
        self.assertEqual(st.find_updates([l.uuid]), [])

    def test_checksum_mismatch(self):
        from extstore import config, net
        from extstore.store import Store
        idx = self._catalog("0" * 64)
        cfg = config.Config(catalogs=[config.CatalogRef("Test", idx.as_uri())], use_ego=False,
                            path=self.tmp / "cfg.json")
        st = Store(shell=type("S", (), {"shell_version": "48.0"})(), cfg=cfg)
        st.refresh_catalogs()
        (l,) = st.catalog_listings()
        with self.assertRaises(net.NetError):
            st.install_catalog_release(l, l.releases[0], set())

    def test_zip_link_checksum_is_checked(self):
        from extstore.sources import gitsource
        z = self.make_zip()
        good = hashlib.sha256(z.read_bytes()).hexdigest()
        self.assertEqual(gitsource.parse("https://e.org/x.shell-extension.zip", sha256=good).sha256, good)
        with self.assertRaises(gitsource.SourceError):
            gitsource.fetch(gitsource.GitRef(url=z.as_uri(), forge="zip", sha256="0" * 64))
        with self.assertRaises(gitsource.SourceError):  # would be cloned, checksum ignored
            gitsource.parse("https://e.org/download?id=1", sha256=good)
        f = gitsource.fetch(gitsource.GitRef(url=z.as_uri(), forge="zip", sha256=good))
        self.assertEqual(f.kind, "zip")
        f.cleanup()

    def test_release_installs_follow_new_releases(self):
        from unittest import mock
        from extstore import installer
        from extstore.sources import gitsource
        from extstore.store import Store
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        installer.save_origin("follows@x", {"source": "git", "git": "https://github.com/o/follows", "ref": "",
                                            "kind": "release", "release": "v1", "commit": "a" * 40})
        installer.save_origin("pinned@x", {"source": "git", "git": "https://github.com/o/pinned", "ref": "v1",
                                           "kind": "release", "release": "v1", "commit": "b" * 40})
        installer.save_origin("current@x", {"source": "git", "git": "https://github.com/o/current", "ref": "",
                                            "kind": "release", "release": "v2", "commit": "c" * 40})
        calls = []

        def api(path):
            calls.append(path)
            zip_asset = [{"name": "x.shell-extension.zip", "browser_download_url": "https://e.org/x.zip"}]
            return {"tag_name": "v2", "assets": zip_asset}

        st = Store(shell=type("S", (), {"shell_version": "49"})(),
                   cfg=type("C", (), {"catalogs": [], "use_ego": False})())
        with mock.patch.object(gitsource, "_gh_api", side_effect=api):
            ups = st.find_updates(["follows@x", "pinned@x", "current@x"])
        self.assertEqual([(u.uuid, u.current, u.available) for u in ups], [("follows@x", "v1", "v2")])
        self.assertEqual(ups[0].gref.ref, "", "the update installs the newest release again")
        self.assertNotIn("/repos/o/pinned/releases/latest", calls, "a link to one tag stays on it")
        with mock.patch.object(gitsource, "_gh_api", return_value={"tag_name": "v3", "assets": []}):
            self.assertEqual(st.find_updates(["follows@x"]), [], "a release without a zip isn't offered")

    def test_malformed_origin_does_not_abort_update_check(self):
        from extstore import installer
        from extstore.sources import gitsource
        from extstore.store import Store
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        installer.save_origin("malformed@x", {"source": "git", "git": "http://["})
        installer.save_origin("healthy@x", {"source": "git", "git": "https://github.com/o/healthy",
                                            "commit": "a" * 40})
        st = Store(shell=type("S", (), {"shell_version": "49"})(),
                   cfg=type("C", (), {"catalogs": [], "use_ego": False})())
        with mock.patch.object(gitsource, "latest_commit", return_value="b" * 40):
            updates = st.find_updates(["malformed@x", "healthy@x"])
        self.assertEqual([(u.uuid, u.available) for u in updates], [("healthy@x", "b" * 8)])

    def _write_origins(self, data):
        from extstore import paths
        (paths.app_data_dir() / "installed.json").write_text(json.dumps(data))

    def _write_installed_metadata(self, uuid, text):
        from extstore import paths
        d = paths.user_extensions_dir() / uuid
        d.mkdir(parents=True)
        (d / "metadata.json").write_text(text)

    def _update_store(self):
        from extstore.store import Store
        return Store(shell=type("S", (), {"shell_version": "49"})(),
                     cfg=type("C", (), {"catalogs": [], "use_ego": False})())

    def test_non_dict_origin_value_does_not_abort_update_check(self):
        from extstore import installer
        from extstore.sources import gitsource
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        self._write_origins({
            "str@x": "x", "list@x": [1], "num@x": 3,
            "healthy@x": {"source": "git", "git": "https://github.com/o/healthy", "commit": "a" * 40},
        })
        self.assertEqual(list(installer.load_origins()), ["healthy@x"])
        with mock.patch.object(gitsource, "latest_commit", return_value="b" * 40):
            updates = self._update_store().find_updates(["str@x", "list@x", "num@x", "healthy@x"])
        self.assertEqual([(u.uuid, u.available) for u in updates], [("healthy@x", "b" * 8)])

    def test_non_dict_installed_metadata_does_not_abort_update_check(self):
        from extstore import installer
        from extstore.sources import gitsource
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        git = {"source": "git", "git": "https://github.com/o/x", "commit": "a" * 40}
        installer.save_origin("bad@x", dict(git))
        installer.save_origin("healthy@x", dict(git))
        self._write_installed_metadata("bad@x", "[1]")
        self._write_installed_metadata("healthy@x", '{"name": "Healthy"}')
        self.assertIsNone(installer.read_installed_metadata("bad@x"))
        self.assertEqual(installer.read_installed_metadata("healthy@x"), {"name": "Healthy"})
        with mock.patch.object(gitsource, "latest_commit", return_value="b" * 40):
            updates = self._update_store().find_updates(["bad@x", "healthy@x"])
        self.assertEqual({u.uuid: u.name for u in updates}, {"bad@x": "bad@x", "healthy@x": "Healthy"})

    def test_git_timeout_does_not_hide_catalog_updates(self):
        import subprocess
        from extstore import config, installer
        from extstore.sources import gitsource
        from extstore.store import Store

        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        idx = self._catalog(None)
        cfg = config.Config(catalogs=[config.CatalogRef("Test", idx.as_uri())], use_ego=False,
                            path=self.tmp / "cfg.json")
        st = Store(shell=type("S", (), {"shell_version": "48.0"})(), cfg=cfg)
        st.refresh_catalogs()
        installer.save_origin("slow@x", {"source": "git", "git": "https://example.net/slow",
                                         "commit": "a" * 40})
        installer.save_origin("hello@extstore.example", {"source": "catalog", "version": "1"})

        timeout = subprocess.TimeoutExpired(["git", "ls-remote"], timeout=60)
        with mock.patch.object(gitsource, "latest_commit", side_effect=timeout):
            updates = st.find_updates(["slow@x", "hello@extstore.example"])

        self.assertEqual([(u.uuid, u.available) for u in updates],
                         [("hello@extstore.example", "2")])

    def test_github_rate_limit_is_named(self):
        import email.message
        import urllib.error
        from unittest import mock
        from extstore import installer, net
        from extstore.sources import gitsource

        def limited(req, timeout=30):
            h = email.message.Message()
            h["X-RateLimit-Remaining"] = "0"
            h["X-RateLimit-Reset"] = "1797444336"
            raise urllib.error.HTTPError(req.full_url, 403, "rate limit exceeded", h, None)

        def needs_build(gref):
            raise installer.NeedsBuild("This repository has to be built before it can run (it has Makefile).")

        g = gitsource.parse("https://github.com/o/r", "v1")
        with mock.patch.object(net.urllib.request, "urlopen", side_effect=limited), \
                mock.patch.object(gitsource, "fetch_clone", side_effect=needs_build):
            with self.assertRaises(net.RateLimited):
                net.fetch_json("https://api.github.com/repos/o/r")
            with self.assertRaises(gitsource.SourceError) as cm:
                gitsource.fetch(g)
        self.assertIn("API limit", str(cm.exception))
        self.assertNotIn("Ask its author", str(cm.exception), "the release zip exists; the limit is the problem")

        def forbidden(req, timeout=30):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", email.message.Message(), None)

        with mock.patch.object(net.urllib.request, "urlopen", side_effect=forbidden), \
                mock.patch.object(gitsource, "fetch_clone", side_effect=needs_build):
            with self.assertRaises(installer.NeedsBuild):  # not a limit: the build message stands
                gitsource.fetch(g)

    def test_git_clone_install(self):
        if not shutil.which("git"):
            self.skipTest("git missing")
        import subprocess
        from extstore import installer, paths
        from extstore.sources import gitsource
        from extstore.store import Store
        repo = self.tmp / "upstream"
        shutil.copytree(FIXTURE, repo / "ext")
        (repo / "README.md").write_text("hi")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env=env)
        # file:// is blocked for submodules but allowed as the main URL here for the test.
        os.environ["EXTSTORE_ALLOW_FILE_GIT"] = "1"
        g = gitsource.GitRef(url=str(repo), forge="git")
        f = gitsource.fetch_clone(g)
        self.assertEqual(len(f.commit), 40)
        self.assertEqual(f.source_tree.name, "ext")
        st = Store(shell=type("S", (), {"shell_version": "49"})(), cfg=type("C", (), {"catalogs": [], "use_ego": False})())
        res = st.install_fetched(f, set())
        f.cleanup()
        self.assertTrue((paths.user_extensions_dir() / res.uuid / "prefs.js").exists())
        self.assertEqual(installer.load_origins()[res.uuid]["commit"], f.commit)


class TestGitUpdates(Env):
    """latest_commit() against a real local repository (#103)."""

    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git missing")
        os.environ.update(EXTSTORE_ALLOW_FILE_GIT="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                          GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e",
                          GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.repo = self.tmp / "upstream"
        shutil.copytree(FIXTURE, self.repo / "ext")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("tag", "-am", "annotated", "v1")
        self.git("tag", "light")
        self.git("tag", "both")
        self.git("checkout", "-qb", "feature/main")
        self.git("commit", "-qm", "newer", "--allow-empty")
        self.git("branch", "both")  # a branch and a tag with one name, on different commits
        self.git("checkout", "-q", "main")

    def git(self, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def parse(self, ref=""):
        from extstore.sources import gitsource
        return gitsource.parse(self.repo.as_uri(), ref)

    def assert_latest(self, ref):
        from extstore.sources import gitsource
        self.assertEqual(gitsource.latest_commit(self.parse(ref)),
                         self.git("rev-parse", f"{ref or 'HEAD'}^{{commit}}"))

    def test_annotated_tag(self):
        self.assert_latest("v1")

    def test_lightweight_tag(self):
        self.assert_latest("light")

    def test_branch_that_is_the_tail_of_another(self):
        self.assert_latest("main")

    def test_no_ref(self):
        self.assert_latest("")

    def test_branch_wins_over_tag_as_in_clone(self):
        from extstore.sources import gitsource
        f = gitsource.fetch_clone(self.parse("both"))
        f.cleanup()
        self.assertEqual(f.commit, self.git("rev-parse", "refs/heads/both"))
        self.assertEqual(gitsource.latest_commit(self.parse("both")), f.commit)

    def test_missing_ref_and_pinned_commit(self):
        from extstore.sources import gitsource
        head = self.git("rev-parse", "HEAD")
        for ref in ("nope", head, head[:8]):
            self.assertEqual(gitsource.latest_commit(self.parse(ref)), "", ref)

    def test_fresh_tag_install_has_no_update(self):
        from extstore.sources import gitsource
        from extstore.store import Store
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        st = Store(shell=type("S", (), {"shell_version": "49"})(),
                   cfg=type("C", (), {"catalogs": [], "use_ego": False})())
        f = gitsource.fetch_clone(self.parse("v1"))
        res = st.install_fetched(f, set())
        f.cleanup()
        self.assertEqual(st.find_updates([res.uuid]), [])


class TestConfig(Env):
    def test_distributor_catalog_replaces_default(self):
        from extstore import config
        d = self.tmp / "etc" / "catalogs.d"
        d.mkdir(parents=True)
        (d / "10-distro.json").write_text(json.dumps({"name": "Distro picks", "url": "https://d/index.json",
                                                      "curated": True}))
        cfg = config.load()
        self.assertEqual([c.url for c in cfg.catalogs], ["https://d/index.json"])
        cfg.add_catalog("Mine", "https://m/index.json")
        self.assertEqual(len(config.load().catalogs), 2)

    def _user_config(self, data):
        d = self.tmp / "config" / "gnome-extensions-store"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text(json.dumps(data))

    def _distributor_file(self, data):
        d = self.tmp / "etc" / "catalogs.d"
        d.mkdir(parents=True, exist_ok=True)
        (d / "a.json").write_text(json.dumps(data))

    def _assert_defaults_only(self, cfg):
        self.assertTrue(cfg.catalogs)
        self.assertTrue(all(c.origin == "default" for c in cfg.catalogs))

    def test_user_config_malformed_catalogs_values(self):
        from extstore import config
        for bad in (None, 5, "x", {"url": "https://u/"}):
            with self.subTest(catalogs=bad):
                self._user_config({"catalogs": bad})
                self._assert_defaults_only(config.load())

    def test_user_config_skips_wrong_typed_entries(self):
        from extstore import config
        entries = [{"url": ["a"]}, {"url": {"a": 1}}, {"url": 5}, {"url": ""}, {"url": None},
                   {"url": "https://u/index.json", "name": ["n"]}, "str", 3, None]
        for e in entries:
            with self.subTest(entry=e):
                self._user_config({"catalogs": [e]})
                self._assert_defaults_only(config.load())

    def test_user_config_keeps_valid_entries_among_bad(self):
        from extstore import config
        self._user_config({"catalogs": [{"url": ["a"]}, {"url": "https://ok/index.json", "name": "Ok"}]})
        user = [c for c in config.load().catalogs if c.origin == "user"]
        self.assertEqual([(c.name, c.url) for c in user], [("Ok", "https://ok/index.json")])

    def test_distributor_file_wrong_typed_values_skipped(self):
        from extstore import config
        for bad in ({"url": ["x"]}, {"url": {"a": 1}}, {"url": 5}, {"url": ""},
                    {"url": "https://d/index.json", "name": ["n"]}):
            with self.subTest(data=bad):
                self._distributor_file(bad)
                self._assert_defaults_only(config.load())


def _import_shellbridge():
    """Import extstore.shellbridge, stubbing gi when PyGObject is absent."""
    try:
        from extstore import shellbridge
        return shellbridge
    except ImportError:
        import sys
        import types

        gi = types.ModuleType("gi")
        repo = types.ModuleType("gi.repository")
        repo.Gio = types.SimpleNamespace()
        repo.GLib = types.SimpleNamespace(Variant=object, Error=Exception)
        repo.GObject = types.SimpleNamespace(
            Object=object,
            SignalFlags=types.SimpleNamespace(RUN_LAST=0),
        )
        gi.repository = repo
        with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repo}):
            from extstore import shellbridge
            return shellbridge


class TestShellBridge(Env):
    def test_scan_disk_skips_non_object_metadata(self):
        from extstore import paths

        shellbridge = _import_shellbridge()
        ext_dir = paths.user_extensions_dir()
        for uuid, content in (
            ("bad-list@x", "[]"),
            ("bad-null@x", "null"),
            ("bad-num@x", "42"),
            ("bad-str@x", '"text"'),
            ("healthy@x", '{"name": "Healthy"}'),
        ):
            d = ext_dir / uuid
            d.mkdir(parents=True)
            (d / "metadata.json").write_text(content)

        with mock.patch.object(paths, "system_extension_dirs", return_value=[]):
            got = shellbridge._scan_disk(set())

        self.assertEqual(len(got), 1)
        self.assertIsInstance(got[0], shellbridge.Installed)
        self.assertEqual((got[0].uuid, got[0].name), ("healthy@x", "Healthy"))

    def test_scan_disk_handles_non_list_shell_version(self):
        from extstore import paths

        shellbridge = _import_shellbridge()
        ext_dir = paths.user_extensions_dir()
        for uuid, content, want in (
            ("sv-null@x", '{"name": "x", "shell-version": null}', []),
            ("sv-num@x", '{"shell-version": 45}', []),
            ("sv-str@x", '{"shell-version": "45"}', []),
            ("sv-list@x", '{"shell-version": ["48", 49]}', ["48", "49"]),
        ):
            with self.subTest(uuid=uuid):
                d = ext_dir / uuid
                d.mkdir(parents=True)
                (d / "metadata.json").write_text(content)
                try:
                    with mock.patch.object(paths, "system_extension_dirs", return_value=[]):
                        got = shellbridge._scan_disk(set())
                    self.assertEqual(len(got), 1)
                    self.assertEqual(got[0].uuid, uuid)
                    self.assertEqual(got[0].shell_versions, want)
                finally:
                    shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
