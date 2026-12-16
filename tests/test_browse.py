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

        def fake(search="", *, sort="popularity", page=1, shell_version=None, per_page=24):
            self.calls.append((search, sort, page, shell_version, per_page))
            return {"extensions": [{"uuid": f"e{page}@x.org", "name": "E", "shell_version_map": {}},
                                   {"name": "no uuid"}],
                    "total": 3519, "numpages": 74}

        ego.query_raw = fake

    def tearDown(self):
        ego.query_raw = self._orig

    def test_browse_reports_pages_and_total(self):
        items, pages, total = ego.browse(page=3)
        self.assertEqual([l.uuid for l in items], ["e3@x.org"])
        self.assertEqual((pages, total), (74, 3519))
        self.assertEqual(self.calls[-1], ("", "popularity", 3, None, 48))

    def test_store_filters_by_gnome_only_when_asked(self):
        store = mock.Mock(ego_enabled=True, shell_version="48.2")
        Store.browse_ego(store, "", 1, "popularity", every_version=True)
        self.assertIsNone(self.calls[-1][3])
        Store.browse_ego(store, "clock", 2, "downloads", every_version=False)
        self.assertEqual(self.calls[-1][:4], ("clock", "downloads", 2, "48.2"))
        store.ego_enabled = False
        self.assertEqual(Store.browse_ego(store, "x"), ([], 0, 0))


if __name__ == "__main__":
    unittest.main()
