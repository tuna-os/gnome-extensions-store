"""Paging through every extension on extensions.gnome.org."""
import ast
import sys
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from extstore.model import Listing, Release  # noqa: E402
from extstore.sources import ego  # noqa: E402
from extstore.store import Store, all_section_heading  # noqa: E402


class TestBrowse(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._orig = ego.query_raw

        def fake(search="", *, sort="downloads", page=1, shell_version=None, per_page=24):
            # Like extensions.gnome.org: 25 a page whatever is asked, "total"
            # counts the page, and the last of 142 pages holds 19.
            self.calls.append((search, sort, page, shell_version, per_page))
            n = 19 if page == 142 else 25
            exts = [{"uuid": f"e{page}-{i}@x.org", "name": "E", "shell_version_map": {}} for i in range(n)]
            return {"extensions": exts + [{"name": "no uuid"}], "total": n, "numpages": 142}

        ego.query_raw = fake

    def tearDown(self):
        ego.query_raw = self._orig

    def test_first_page_counts_every_extension(self):
        items, pages, total = ego.browse()
        self.assertEqual(len(items), 25)
        self.assertEqual((pages, total), (142, 141 * 25 + 19))
        self.assertEqual([c[2] for c in self.calls], [1, 142], "reads the last page once to count it")
        self.assertEqual(self.calls[0], ("", "downloads", 1, None, ego.PAGE_SIZE))

    def test_later_pages_dont_recount(self):
        items, pages, total = ego.browse(page=3)
        self.assertEqual(items[0].uuid, "e3-0@x.org")
        self.assertEqual((pages, total), (142, 0))
        self.assertEqual(len(self.calls), 1)

    def test_store_filters_by_gnome_only_when_asked(self):
        store = mock.Mock(ego_enabled=True, shell_version="48.2")
        Store.browse_ego(store, "", 1, "popularity", every_version=True)
        self.assertIsNone(self.calls[-1][3])
        Store.browse_ego(store, "clock", 2, "downloads", every_version=False)
        self.assertEqual(self.calls[-1][:4], ("clock", "downloads", 2, "48.2"))
        store.ego_enabled = False
        self.assertEqual(Store.browse_ego(store, "x"), ([], 0, 0))

    def test_listing_starts_compatible_only_when_the_gnome_version_is_known(self):
        self.assertFalse(Store.every_version_default.fget(mock.Mock(shell_version="48.2")))
        self.assertTrue(Store.every_version_default.fget(mock.Mock(shell_version=None)))
        # The window's first request filters by that default.
        store = mock.Mock(ego_enabled=True, shell_version="48.2")
        Store.browse_ego(store, "", 1, "downloads", Store.every_version_default.fget(store))
        self.assertEqual(self.calls[-1][3], "48.2")

    def test_window_starts_from_the_store_default(self):
        # GTK isn't installed in CI, so read the window's source instead.
        tree = ast.parse((HERE.parent / "extstore" / "ui" / "window.py").read_text())
        init = next(f for c in ast.walk(tree) if isinstance(c, ast.ClassDef) and c.name == "MainWindow"
                    for f in c.body if isinstance(f, ast.FunctionDef) and f.name == "__init__")
        values = [n.value for n in ast.walk(init) if isinstance(n, ast.Assign)
                  for t in n.targets if ast.unparse(t) == "self.all_versions"]
        self.assertEqual([ast.unparse(v) for v in values], ["self.store.every_version_default"])

    def test_sections_omit_incompatible_listings_while_filtered(self):
        fits = Listing("fits@x.org", "Fits", releases=[Release("1", ["48"])])
        old = Listing("old@x.org", "Old", releases=[Release("1", ["45"])])
        store = Store(shell=mock.Mock(shell_version="48.2"), cfg=mock.Mock(), platform="gnome")
        self.assertEqual(store.visible_listings([old, fits], every_version=False), [fits])
        self.assertEqual(store.visible_listings([old, fits], every_version=True), [old, fits])
        store.shell.shell_version = None
        self.assertEqual(store.visible_listings([old, fits], every_version=False), [old, fits])
        # Tuna has no switch, and its bundled extensions have no releases.
        bundled = Listing("org.tuna.extensions.X", "X", platform="tuna", bundled=True)
        store = Store(shell=mock.Mock(shell_version="1"), cfg=mock.Mock(), platform="tuna")
        self.assertEqual(store.visible_listings([bundled], every_version=False), [bundled])

    def test_version_switch_is_first_on_explore(self):
        # GTK isn't installed in CI, so read the window's source instead.
        tree = ast.parse((HERE.parent / "extstore" / "ui" / "window.py").read_text())
        loaded = next(f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "_loaded")
        calls = sorted((n for n in ast.walk(loaded) if isinstance(n, ast.Call)
                        and ast.unparse(n.func) == "box.append"), key=lambda n: n.lineno)
        self.assertEqual(ast.unparse(calls[0].args[0]), "self._version_switch()")

    def test_heading_names_the_gnome_version_while_filtered(self):
        self.assertEqual(all_section_heading(1234, "48.2", False),
                         ("1,234 for GNOME 48", "Most downloaded first, with a release for your GNOME version."))
        self.assertEqual(all_section_heading(0, "48.2", False)[0], "Extensions for GNOME 48")

    def test_heading_keeps_the_all_wording_otherwise(self):
        self.assertEqual(all_section_heading(1234, "48.2", True),
                         ("All 1,234 on extensions.gnome.org", "Most downloaded first."))
        self.assertEqual(all_section_heading(1234, None, False)[0], "All 1,234 on extensions.gnome.org")
        self.assertEqual(all_section_heading(0, None, True)[0], "All of extensions.gnome.org")


if __name__ == "__main__":
    unittest.main()
