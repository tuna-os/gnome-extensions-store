# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import unittest
import zipfile

from tests.test_core import Env

MANIFEST = """\
id = "org.example.Clock"
name = "Clock"
description = "A clock"
exec = "org.example.Clock/clock"
api = 1
capabilities = ["add-indicator", "send-notification"]
license = "GPL-3.0-or-later"
"""


class TunaCase(Env):
    def package(self, manifest=MANIFEST, files=None, name="clock.tuna-extension.zip"):
        z = self.tmp / name
        files = {"org.example.Clock.toml": manifest, "org.example.Clock/clock": "#!/bin/sh\nexit 0\n"} \
            if files is None else files
        with zipfile.ZipFile(z, "w") as zf:
            for n, data in files.items():
                zf.writestr(n, data)
        return z


class DesktopDetection(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        for k in ("EXTSTORE_DESKTOP", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP"):
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def test_detect(self):
        from extstore import desktop
        self.assertEqual(desktop.detect(), "gnome")
        os.environ["XDG_CURRENT_DESKTOP"] = "GNOME"
        self.assertEqual(desktop.detect(), "gnome")
        os.environ["XDG_CURRENT_DESKTOP"] = "Tuna:GNOME"  # Tuna's session also says GNOME
        self.assertEqual(desktop.detect(), "tuna")
        os.environ["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"
        os.environ["XDG_SESSION_DESKTOP"] = "tuna"
        self.assertEqual(desktop.detect(), "tuna")
        os.environ["EXTSTORE_DESKTOP"] = "gnome"
        self.assertEqual(desktop.detect(), "gnome")


class Manifests(TunaCase):
    def test_valid(self):
        from extstore import tuna
        m = tuna.parse_manifest(MANIFEST)
        self.assertEqual((m.id, m.capabilities), ("org.example.Clock", ["add-indicator", "send-notification"]))

    def test_rejects(self):
        from extstore import tuna
        from extstore.installer import InstallError
        bad = [MANIFEST.replace("add-indicator", "read-clipboard"),
               MANIFEST + 'surprise = 1\n',
               MANIFEST.replace("api = 1", "api = 2"),
               MANIFEST.replace('exec = "org.example.Clock/clock"', 'exec = "/usr/bin/clock"'),
               MANIFEST.replace('exec = "org.example.Clock/clock"', 'exec = "org.example.Clock/../x"'),
               MANIFEST.replace('exec = "org.example.Clock/clock"', 'exec = "other/clock"'),
               MANIFEST.replace("org.example.Clock\"\nname", "clock\"\nname"),
               "not = toml = at all"]
        for text in bad:
            with self.assertRaises(InstallError, msg=text):
                tuna.parse_manifest(text)

    def test_rejects_deeply_nested_toml(self):
        from extstore import tuna
        from extstore.installer import InstallError
        with self.assertRaisesRegex(InstallError, "nested too deeply"):
            tuna.parse_manifest("x = " + "[" * 5000 + "]" * 5000)

    def test_rejects_id_with_trailing_newline(self):
        from extstore import tuna
        from extstore.installer import InstallError
        # The id and exec agree, so only the id check can refuse this one.
        text = MANIFEST.replace("org.example.Clock", r"org.example.Clock\n")
        with self.assertRaisesRegex(InstallError, "no valid id"):
            tuna.parse_manifest(text)
        with self.assertRaisesRegex(InstallError, "Not a valid extension id"):
            tuna.remove_files("org.example.Clock\n")

    def test_scan_skips_a_manifest_that_is_not_utf8(self):
        from extstore import tuna
        base = tuna.user_dir()
        base.mkdir(parents=True)
        (base / "bad.toml").write_bytes(b"\xff\xfe")
        (base / "good.toml").write_text(MANIFEST, encoding="utf-8")
        self.assertEqual([p.name for _, _, p in tuna.scan_installed()], ["good.toml"])

    def test_system_manifest_may_use_absolute_exec(self):
        from extstore import tuna
        m = tuna.parse_manifest(MANIFEST.replace('exec = "org.example.Clock/clock"', 'exec = "/usr/libexec/x"'),
                                user=False)
        self.assertEqual(m.exec, "/usr/libexec/x")


class Packages(TunaCase):
    def test_install_and_remove(self):
        from extstore import tuna
        res = tuna.install_package(self.package(), expect_id="org.example.Clock")
        self.assertEqual(res.uuid, "org.example.Clock")
        base = tuna.user_dir()
        self.assertTrue((base / "org.example.Clock.toml").is_file())
        self.assertTrue(os.access(base / "org.example.Clock" / "clock", os.X_OK))
        found = tuna.scan_installed()
        self.assertEqual([(m.id, o) for m, o, _ in found], [("org.example.Clock", "user")])
        tuna.install_package(self.package())  # replacing keeps one copy
        tuna.remove_files("org.example.Clock")
        self.assertEqual(tuna.scan_installed(), [])
        self.assertEqual([p.name for p in base.iterdir()], [])

    def test_refuses_bad_packages(self):
        from extstore import tuna
        from extstore.installer import InstallError
        cases = {
            "stray file": {"org.example.Clock.toml": MANIFEST, "org.example.Clock/clock": "x", "evil": "x"},
            "missing exec": {"org.example.Clock.toml": MANIFEST},
            "traversal": {"org.example.Clock.toml": MANIFEST, "../x": "x"},
            "two manifests": {"org.example.Clock.toml": MANIFEST, "b.toml": MANIFEST,
                              "org.example.Clock/clock": "x"},
        }
        for label, files in cases.items():
            with self.assertRaises(InstallError, msg=label):
                tuna.install_package(self.package(files=files))
        with self.assertRaises(InstallError):
            tuna.install_package(self.package(), expect_id="org.example.Other")

    def damage(self, z, original):
        """Overwrite a stored member's bytes, leaving its CRC stale."""
        data = z.read_bytes()
        self.assertIn(original, data)
        z.write_bytes(data.replace(original, b"X" * len(original), 1))
        return z

    def test_damaged_manifest(self):
        from extstore import tuna
        from extstore.installer import InstallError
        z = self.damage(self.package(), b'name = "Clock"')
        for call in (tuna.inspect_package, tuna.install_package):
            with self.assertRaisesRegex(InstallError, "manifest can't be read", msg=call.__name__):
                call(z)

    def test_unsupported_zip_version(self):
        from extstore import tuna
        from extstore.installer import InstallError
        z = self.package()
        data = bytearray(z.read_bytes())
        data[data.index(b"PK\x01\x02") + 6] = 255  # central directory: version needed to extract
        z.write_bytes(data)
        with self.assertRaisesRegex(InstallError, "valid zip archive"):
            tuna.inspect_package(z)

    def test_damaged_program_leaves_the_installed_copy(self):
        from extstore import tuna
        from extstore.installer import InstallError
        tuna.install_package(self.package())
        z = self.damage(self.package(), b"#!/bin/sh")
        with self.assertRaisesRegex(InstallError, "can't be unpacked"):
            tuna.install_package(z)
        base = tuna.user_dir()
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["org.example.Clock", "org.example.Clock.toml"])
        self.assertEqual((base / "org.example.Clock" / "clock").read_text(), "#!/bin/sh\nexit 0\n")

    def test_gnome_installer_explains_a_tuna_package(self):
        from extstore import installer
        with self.assertRaises(installer.InstallError) as cm:
            installer.inspect_zip(self.package())
        self.assertIn("Tuna Desktop", str(cm.exception))


class Filtering(TunaCase):
    def catalog(self):
        from extstore.sources import catalog
        sha = "0" * 64
        data = {"format": 1, "name": "T", "sections": [{"id": "s", "title": "S", "uuids": ["a@b.c", "org.example.Clock"]}],
                "extensions": [
                    {"uuid": "a@b.c", "name": "Gnome One", "releases": [
                        {"version": "1", "shell_versions": ["48"], "download": "a.zip", "sha256": sha}]},
                    {"uuid": "org.example.Clock", "name": "Clock", "platform": "tuna",
                     "capabilities": ["add-indicator"], "releases": [
                         {"version": "2", "arch": "aarch64", "shell_versions": ["1"], "download": "t-a.zip", "sha256": sha},
                         {"version": "2", "arch": "x86_64", "shell_versions": ["1"], "download": "t-x.zip", "sha256": sha}]},
                    {"uuid": "ego@x.y", "name": "From EGO", "origin": "ego"}]}
        return catalog.parse(data, "https://example.org/index.json")

    def store(self, platform):
        from extstore.store import Store
        from extstore.config import Config
        s = Store(shell=type("S", (), {"shell_version": "1" if platform == "tuna" else "48.2"})(),
                  cfg=Config(), platform=platform)
        s.catalogs = [self.catalog()]
        return s

    def test_each_desktop_sees_only_its_own(self):
        self.assertEqual([l.uuid for l in self.store("gnome").catalog_listings()], ["a@b.c", "ego@x.y"])
        t = self.store("tuna")
        self.assertEqual([l.uuid for l in t.catalog_listings()], ["org.example.Clock"])
        self.assertEqual([l.uuid for l in t.own_listings(t.catalogs[0])], ["org.example.Clock"])
        self.assertEqual(t.search_catalogs("gnome"), [])
        self.assertEqual(t.search_ego("anything"), ([], 0))  # extensions.gnome.org is GNOME-only
        self.assertFalse(t.ego_enabled)
        self.assertTrue(self.store("gnome").ego_enabled)

    def test_release_matches_machine_arch(self):
        from extstore import desktop
        l = self.store("tuna").catalog_listings()[0]
        self.assertEqual(l.capabilities, ["add-indicator"])
        rel = l.release_for("1")
        self.assertEqual(rel.arch, desktop.machine() if desktop.machine() in ("x86_64", "aarch64") else None)
        self.assertIsNone(l.release_for("2"))  # a different extension API

    def test_catalog_install_goes_through_tuna(self):
        import hashlib
        from extstore import net, tuna
        from extstore.store import Store
        from extstore.config import Config
        z = self.package()
        digest = hashlib.sha256(z.read_bytes()).hexdigest()
        from extstore.model import Listing, Release
        l = Listing(uuid="org.example.Clock", name="Clock", platform="tuna",
                    releases=[Release(version="2", download=z.as_uri(), sha256=digest)])
        s = Store(shell=object(), cfg=Config(), platform="tuna")
        res = s.install_catalog_release(l, l.releases[0], set())
        self.assertEqual(res.uuid, "org.example.Clock")
        self.assertEqual(json.loads((net.paths.app_data_dir() / "installed.json").read_text())
                         ["org.example.Clock"]["version"], "2")
        self.assertTrue((tuna.user_dir() / "org.example.Clock.toml").exists())


if __name__ == "__main__":
    unittest.main()


class Bundled(TunaCase):
    def test_first_party_entries(self):
        import sys
        sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "tools"))
        import catalog as tool
        from extstore import tuna
        from extstore.sources import catalog
        man = tuna.parse_manifest(MANIFEST.replace('exec = "org.example.Clock/clock"', 'exec = "/usr/libexec/x"')
                                  + 'gnome-uuid = ["clock@example.org"]\n', user=False)
        entry = tool.tuna_bundled_entry(man)
        index = {"format": 1, "name": "T", "sections": [dict(tool.TUNA_SECTION, uuids=[man.id])],
                 "extensions": [entry]}
        cat = catalog.parse(index, "https://example.org/index.json")
        l = cat.listings[0]
        self.assertTrue(l.bundled)
        self.assertEqual((l.platform, l.trust.value, l.releases), ("tuna", "system", []))
        self.assertIn("clock@example.org", l.description)
        self.assertEqual(entry["replaces"], ["clock@example.org"])

    def test_uses_the_replaced_extensions_icon(self):
        import sys
        from pathlib import Path
        from unittest import mock
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import catalog as tool
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
        x = {"uuid": "org.example.Clock", "icon": "shots/org.example.Clock/icon-placeholder.png",
             "replaces": ["noicon@example.org", "clock@example.org"]}
        ego = {"noicon@example.org": {"icon": ""},
               "clock@example.org": {"icon": "https://extensions.gnome.org/extension-data/icons/icon_1.png"}}
        with mock.patch.object(tool.net, "fetch_bytes", return_value=png) as fetch:
            self.assertTrue(tool.use_ego_icon(x, ego, self.tmp))
        fetch.assert_called_once_with("https://extensions.gnome.org/extension-data/icons/icon_1.png")
        self.assertRegex(x["icon"], r"^shots/org\.example\.Clock/icon-[0-9a-f]{12}\.png$")
        self.assertTrue((self.tmp / x["icon"]).is_file())

    def test_keeps_its_own_icon_without_one_on_ego(self):
        import sys
        from pathlib import Path
        from unittest import mock
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import catalog as tool
        x = {"uuid": "org.example.Clock", "icon": "shots/org.example.Clock/icon-own.png",
             "replaces": ["clock@example.org"]}
        with mock.patch.object(tool.net, "fetch_bytes", side_effect=tool.net.NetError("offline")):
            self.assertFalse(tool.use_ego_icon(x, {"clock@example.org": {"icon": "https://e.org/i.png"}}, self.tmp))
        self.assertFalse(tool.use_ego_icon(x, {}, self.tmp))
        self.assertEqual(x["icon"], "shots/org.example.Clock/icon-own.png")


class SettingsTable(TunaCase):
    def test_settings_table_is_accepted(self):
        from extstore import tuna
        m = tuna.parse_manifest(
            'id = "org.example.Clock"\nname = "Clock"\nexec = "org.example.Clock/run"\napi = 1\n'
            '[settings]\nschema = "org.example.clock"\n[[settings.row]]\nkey = "k"\ntitle = "T"\n')
        self.assertEqual(m.id, "org.example.Clock")

    def test_valid_settings_rows_are_accepted(self):
        from extstore import tuna
        valid = [
            (
                '[settings]\nschema = "org.example.clock"\n[[settings.row]]\n'
                'key = "mode"\ntitle = "Mode"\nsubtitle = "Pick one"\ngroup = "General"\n'
                'widget = "combo"\n'
                'choices = [{ value = "a", label = "A" }, { value = "b", label = "B" }]\n'
            ),
            '[settings]\nschema = "org.example.clock"\n[[settings.row]]\nwidget = "command-list"\ntitle = "Commands"\n',
            '[settings]\nschema = "org.example.clock"\n[[settings.row]]\nwidget = "command-list"\n',
            '[settings]\n[[settings.row]]\nkey = "interval"\ntitle = "Interval"\nwidget = "spin"\nmin = 0\nmax = 60.5\nstep = 0.5\n',
            '[settings]\n[[settings.row]]\nkey = "on"\nwidget = "switch"\n',
            '[settings]\n[[settings.row]]\nkey = "label"\nwidget = "entry"\n',
            '[settings]\n[[settings.row]]\nkey = "items"\nwidget = "string-list"\n',
        ]
        for section in valid:
            with self.subTest(section=section):
                m = tuna.parse_manifest(MANIFEST + section)
                self.assertEqual(m.id, "org.example.Clock")

    def test_rejects_malformed_settings_rows(self):
        from extstore import tuna
        from extstore.installer import InstallError
        bad = [
            '[settings]\nextra = 1\n',
            '[settings]\nrow = [1]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nchoices = [1]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nchoices = "abc"\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nchoices = 1\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\nchoices = [{ value = "a" }]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\nchoices = [{ label = "A" }]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\nchoices = [{ value = 1, label = "A" }]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\nchoices = [{ value = "a", label = "A", extra = 1 }]\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nsurprise = 1\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nwidget = "slider"\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nwidget = ""\n',
            '[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nwidget = 1\n',
            '[settings]\n[[settings.row]]\ntitle = "Missing key"\n',
            '[settings]\n[[settings.row]]\nkey = ""\ntitle = "Empty key"\n',
            '[settings]\n[[settings.row]]\nkey = 1\ntitle = "Int key"\n',
            '[settings]\n[[settings.row]]\nkey = "k"\ntitle = 1\n',
            '[settings]\n[[settings.row]]\nkey = "k"\nsubtitle = 1\n',
            '[settings]\n[[settings.row]]\nkey = "k"\ngroup = 1\n',
            '[settings]\n[[settings.row]]\nkey = "k"\nmin = "0"\n',
            '[settings]\n[[settings.row]]\nkey = "k"\nmax = true\n',
            '[settings]\n[[settings.row]]\nkey = "k"\nstep = nan\n',
            '[settings]\n[[settings.row]]\nkey = "k"\nmin = inf\n',
        ]
        for section in bad:
            with self.subTest(section=section):
                with self.assertRaises(InstallError):
                    tuna.parse_manifest(MANIFEST + section)

    def test_inspect_package_rejects_malformed_choices(self):
        from extstore import tuna
        from extstore.installer import InstallError
        for choices in ("[1]", '"abc"', "1"):
            manifest = MANIFEST + f'[settings]\n[[settings.row]]\nkey = "mode"\ntitle = "Mode"\nchoices = {choices}\n'
            with self.subTest(choices=choices):
                with self.assertRaises(InstallError):
                    tuna.inspect_package(self.package(manifest=manifest))


class CurrentContract(unittest.TestCase):
    BASE = 'id = "org.example.Clock"\nname = "Clock"\nexec = "/usr/libexec/tuna-extensions/clock"\napi = 1\n'

    def test_accepts_new_capabilities(self):
        from extstore import tuna
        from extstore.installer import InstallError

        for cap in ("set-clipboard", "decorate-shell", "read-system-status"):
            self.assertTrue(tuna.CAPABILITIES.get(cap))
            self.assertEqual(tuna.parse_manifest(self.BASE + f'capabilities = ["{cap}"]\n', user=False).capabilities, [cap])

        m = tuna.parse_manifest(self.BASE + 'capabilities = ["add-search-provider"]\nsearch-prefix = "ck "\n', user=False)
        self.assertEqual((m.capabilities, m.search_prefix), (["add-search-provider"], "ck "))

        for bad in (
            'capabilities = ["add-search-provider"]\n',
            'search-prefix = "ck "\n',
            'capabilities = ["add-search-provider"]\nsearch-prefix = "c "\n',
            'capabilities = ["add-search-provider"]\nsearch-prefix = "ck"\n',
            'capabilities = ["add-search-provider"]\nsearch-prefix = "CK "\n',
            'capabilities = ["unknown-cap"]\n',
        ):
            with self.assertRaises(InstallError, msg=bad):
                tuna.parse_manifest(self.BASE + bad, user=False)

    def test_accepts_and_validates_sandbox(self):
        from extstore import tuna
        from extstore.installer import InstallError

        m = tuna.parse_manifest(
            self.BASE + '[sandbox]\nfs-read = ["~/.config/dconf", "/etc/foo"]\nfs-write = ["$XDG_RUNTIME_DIR/dconf"]\n'
            'net-connect = ["127.0.0.1:8384", "[::1]:80"]\ndbus-talk = ["org.bluez", "org.gnome.SessionManager"]\n',
            user=False,
        )
        self.assertEqual(m.sandbox["net-connect"], ["127.0.0.1:8384", "[::1]:80"])
        self.assertEqual(tuna.parse_manifest(self.BASE + "[sandbox]\n", user=False).sandbox, {})
        self.assertEqual(tuna.parse_manifest(self.BASE + "[sandbox]\ndbus-talk = []\n", user=False).sandbox["dbus-talk"], [])

        for bad in (
            "sandbox = false\n", "[sandbox]\ntypo = []\n", '[sandbox]\nfs-read = "relative"\n',
            '[sandbox]\nfs-read = ["relative"]\n', '[sandbox]\nfs-read = ["/a/../b"]\n', '[sandbox]\nfs-write = ["/"]\n',
            '[sandbox]\nnet-connect = ["host"]\n', '[sandbox]\nnet-connect = ["h:0"]\n', '[sandbox]\nnet-connect = ["h:65536"]\n',
            '[sandbox]\ndbus-talk = [""]\n', '[sandbox]\ndbus-talk = ["UPower"]\n', '[sandbox]\ndbus-talk = ["org.freedesktop.*"]\n',
            '[sandbox]\ndbus-talk = ["org.1password"]\n', '[sandbox]\ndbus-talk = [":1.5"]\n',
            '[sandbox]\ndbus-talk = ["org.freedesktop.systemd1"]\n', '[sandbox]\ndbus-talk = ["org.freedesktop.Flatpak"]\n',
            '[sandbox]\ndbus-talk = [' + ", ".join(['"a.b"'] * 33) + "]\n",
        ):
            with self.assertRaises(InstallError, msg=bad):
                tuna.parse_manifest(self.BASE + bad, user=False)

    def test_accepts_and_validates_screenshots(self):
        from extstore import tuna
        from extstore.installer import InstallError

        m = tuna.parse_manifest(
            self.BASE + '[[screenshot]]\nfile = "org.example.Clock/menu.png"\ncaption = "Clock menu"\n'
            '[[screenshot]]\nfile = "org.example.Clock/tile.png"\ncaption = "Clock tile"\n',
            user=False,
        )
        self.assertEqual(len(m.screenshots), 2)

        for bad in (
            'screenshot = "not-a-list"\n', '[[screenshot]]\nfile = "a.png"\ncaption = "c"\nextra = 1\n',
            '[[screenshot]]\nfile = "/etc/passwd.png"\ncaption = "c"\n', '[[screenshot]]\nfile = "../x.png"\ncaption = "c"\n',
            '[[screenshot]]\nfile = "./x.png"\ncaption = "c"\n', '[[screenshot]]\nfile = "a/../../x.png"\ncaption = "c"\n',
            '[[screenshot]]\nfile = "x.jpg"\ncaption = "c"\n', '[[screenshot]]\nfile = ".png"\ncaption = "c"\n',
            '[[screenshot]]\nfile = "x.png"\ncaption = " "\n', '[[screenshot]]\nfile = "x.png"\n',
            '[[screenshot]]\ncaption = "c"\n', '[[screenshot]]\nfile = "x.png"\ncaption = "' + ("a" * 129) + '"\n',
            '[[screenshot]]\nfile = "x.png"\ncaption = "c"\n' * 9,
        ):
            with self.assertRaises(InstallError, msg=bad):
                tuna.parse_manifest(self.BASE + bad, user=False)

    def test_shipped_manifest_fixtures(self):
        from extstore import tuna

        power_status = (
            'id = "org.tuna.extensions.PowerStatus"\nname = "Power Status"\n'
            'description = "A yellow restart icon while an update waits"\n'
            'exec = "/usr/libexec/tuna-extensions/tuna-ext-power-status"\napi = 1\n'
            'capabilities = ["add-panel-menu", "decorate-shell", "read-system-status"]\n'
            'license = "GPL-3.0-or-later"\ngnome-uuid = ["power-status-color@projectbluefin.io"]\n'
            '[settings]\nschema = "org.tuna.extensions.power-status"\n[[settings.row]]\nkey = "power-button"\n'
            'title = "Mark the Power Button"\n'
            '[sandbox]\nfs-read = ["~/.config/dconf"]\nfs-write = ["$XDG_RUNTIME_DIR/dconf"]\n'
            'dbus-talk = ["org.gnome.SessionManager"]\n'
            '[[screenshot]]\nfile = "org.tuna.extensions.PowerStatus/menu.png"\n'
            'caption = "A yellow restart icon once an update is staged"\n'
        )
        tailscale = (
            'id = "org.tuna.extensions.Tailscale"\nname = "Tailscale"\n'
            'description = "Show Tailscale\'s status in the top bar"\n'
            'exec = "/usr/libexec/tuna-extensions/tuna-ext-tailscale"\napi = 1\n'
            'capabilities = ["add-indicator", "add-quick-settings-toggle", "send-notification", "set-clipboard", "supersede-tray-items"]\n'
            'license = "GPL-3.0-or-later"\ngnome-uuid = ["tailscale-gnome-qs@tailscale-qs.github.io"]\n'
            '[[supersedes-tray-item]]\nid = "tailscale"\nprocess = "tailscale"\n'
            '[[screenshot]]\nfile = "org.tuna.extensions.Tailscale/menu.png"\n'
            'caption = "Exit nodes, devices, preferences, profiles and tailnet files in Quick Settings"\n'
        )
        for text in (power_status, tailscale):
            self.assertTrue(tuna.parse_manifest(text, user=False).screenshots)
