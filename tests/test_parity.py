import unittest
from types import SimpleNamespace
from unittest import mock

from extstore.sources import ego
from extstore.store import Store


class Comments(unittest.TestCase):
    def test_markup_becomes_plain_text(self):
        got = ego.parse_comments([{"comment": "<p>Hi<br>there &amp; <a href='x'>you</a></p>", "rating": 9,
                                   "author": {"username": "a"}, "date": {"standard": "today"},
                                   "is_extension_creator": True}, {"comment": "<p> </p>"}])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].text, "Hi\nthere & you")
        self.assertEqual((got[0].stars, got[0].by_creator), (5, True))


class Upgrade(unittest.TestCase):
    def test_yes_no_unknown(self):
        def inst(uuid, shells):
            return SimpleNamespace(uuid=uuid, name=uuid, shell_versions=shells)

        listed = mock.Mock(releases=[1], supported_shells=lambda: ["50", "51"])
        old = mock.Mock(releases=[1], supported_shells=lambda: ["49"])
        store = mock.Mock(ego_enabled=True, catalog_listings=lambda: [])
        with mock.patch.object(ego, "info", side_effect=lambda u: {"new": listed, "old": old}.get(u)):
            got = Store.upgrade_support(store, [inst("new", ["50"]), inst("old", ["49"]),
                                                inst("local", ["50"]), inst("mine", ["51.0"])], 51)
        self.assertEqual([s for _, s in got], ["yes", "no", "unknown", "yes"])


class Porting(unittest.TestCase):
    def test_folder_is_set_up_once_and_never_overwritten(self):
        import os, tempfile
        from pathlib import Path
        from extstore import porting

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"EXTSTORE_PORTS_DIR": tmp}):
            f = porting.prepare("hello@extstore.example", "Hello\nPanel", "tests/fixtures/hello-extension", 51)
            self.assertIn("Hello Panel to GNOME 51", (f / "TASK.md").read_text())
            self.assertIn("FEDORA=45", (f / "test.sh").read_text())
            self.assertTrue(os.access(f / "test.sh", os.X_OK))
            (f / "extension" / "extension.js").write_text("agent's work")
            porting.prepare("hello@extstore.example", "Hello", "tests/fixtures/hello-extension", 51)
            self.assertEqual((f / "extension" / "extension.js").read_text(), "agent's work")
            self.assertIn("claude 'Read TASK.md", porting.command(["claude"], Path("/a b")))
            with self.assertRaises(ValueError):
                porting.prepare("../x", "x", tmp, 51)


class TunaSettingsRules(unittest.TestCase):
    def test_widgets_follow_type_and_range(self):
        try:
            from extstore import tuna_settings as ts
        except ImportError:
            self.skipTest("needs PyGObject")

        def c(vtype, kind="type", allowed=None, **kw):
            got = ts.control_for(vtype, kind, allowed, ts.Row("s", "k", "t", **kw))
            return got and got.kind

        self.assertEqual(c("b"), "switch")
        self.assertEqual(c("s"), "entry")
        self.assertEqual(c("s", "enum", ["a", "b"]), "combo")
        self.assertEqual(c("i", "range", (0, 5)), "spin")
        self.assertEqual(c("i", choices=[("0", "Zero")]), "combo")
        self.assertEqual(c("as"), "string-list")
        self.assertIsNone(c("a{ss}"))
