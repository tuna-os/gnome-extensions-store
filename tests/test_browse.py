"""Paging through every extension on extensions.gnome.org."""
import sys
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from extstore.sources import ego  # noqa: E402
from extstore.store import Store  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
