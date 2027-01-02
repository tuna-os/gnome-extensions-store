"""Loading Explore and following the "Only for GNOME X" switch.

GTK isn't installed in CI, so the real MainWindow methods run against a
stubbed gi, with the background work run by hand."""
import importlib
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from extstore import net  # noqa: E402
from extstore.model import Listing, Release  # noqa: E402
from extstore.sources.catalog import Catalog, Section  # noqa: E402
from extstore.store import Store  # noqa: E402


def import_ui(module):
    repo = mock.MagicMock()
    repo.Adw.ApplicationWindow = repo.Adw.NavigationPage = object
    stubs = {"gi": mock.MagicMock(repository=repo), "gi.repository": repo}
    for name in ("dialogs", "tuna_settings", "details", "widgets"):
        if name != module:
            stubs[f"extstore.ui.{name}"] = mock.MagicMock()
    with mock.patch.dict(sys.modules, stubs):
        return importlib.import_module(f"extstore.ui.{module}")


window = import_ui("window")
details = import_ui("details")

FITS = Listing("fits@x.org", "Fits", releases=[Release("1", ["48"])])
OLD = Listing("old@x.org", "Old", releases=[Release("1", ["45"])])
CATALOG = Catalog("c", "", [FITS, OLD], [Section("essentials", "Essentials", [FITS.uuid, OLD.uuid])])


class TestExploreWindow(unittest.TestCase):
    def setUp(self):
        self.jobs = []
        patcher = mock.patch.object(window.net, "run_async",
                                    lambda fn, cb=None, *a: self.jobs.append((fn, cb, a)))
        patcher.start()
        self.addCleanup(patcher.stop)

        self.down = set()  # sorts extensions.gnome.org fails to answer
        store = Store(shell=mock.Mock(shell_version="48.2"), cfg=mock.Mock(use_ego=True, catalogs=[]),
                      platform="gnome")
        store.refresh_catalogs = lambda max_age=0: setattr(store, "catalogs", [CATALOG])
        store.browse_ego = self.browse
        store.search_ego = self.newest

        win = self.win = window.MainWindow.__new__(window.MainWindow)
        win.store, win.tuna = store, False
        win.all_versions = win._home_versions = False
        win._home_id, win._home_loading, win._search_id = 0, False, 0
        win.banner, win.explore, win.explore_content = mock.Mock(), mock.Mock(), mock.Mock()
        win.search_entry = mock.Mock(get_text=lambda: "")
        win.check_updates, win.toast = lambda: None, mock.Mock()
        win._version_switch = lambda: None
        self.sections = {}
        win._section = lambda title, items, subtitle="": self.sections.__setitem__(title, [l.uuid for l in items])
        win._banner_carousel = lambda items: None
        self.lists = []  # the extensions.gnome.org list on each page built
        win._all_section = lambda items, pages, total: self.lists.append(items)

    def browse(self, text="", page=1, sort="downloads", every_version=False):
        if "downloads" in self.down:
            raise net.NetError("downloads is down")
        items = [Listing("every@x.org" if every_version else "mine@x.org", "E", releases=[Release("1", ["48"])])]
        return items, 1, 1

    def newest(self, text, page=1, sort="popularity"):
        if "created" in self.down:
            raise net.NetError("created is down")
        return [FITS], 1

    def run_jobs(self):
        while self.jobs:
            fn, cb, args = self.jobs.pop(0)
            try:
                res, err = fn(*args), None
            except Exception as e:  # noqa: BLE001
                res, err = None, e
            cb(res, err)

    def flip_on_search_page(self):
        self.win.all_versions = not self.win.all_versions
        self.win._on_search(self.win.search_entry)  # then the search is cleared

    def page(self):
        return self.win.explore.set_visible_child_name.call_args.args[0]

    def banner(self):
        return self.win.banner.set_title.call_args.args[0]

    def test_curated_sections_follow_the_switch(self):
        self.win.reload()
        self.run_jobs()
        self.assertEqual(self.sections["Essentials"], [FITS.uuid])
        self.flip_on_search_page()
        self.run_jobs()
        self.assertEqual(self.sections["Essentials"], [FITS.uuid, OLD.uuid])

    def test_switch_flipped_while_loading_keeps_the_load(self):
        self.win.reload()
        self.flip_on_search_page()
        self.assertEqual(self.page(), "loading")
        self.run_jobs()
        self.assertEqual(self.page(), "home")
        self.assertEqual(self.sections["Essentials"], [FITS.uuid, OLD.uuid])
        self.assertEqual(self.sections["New on extensions.gnome.org"], [FITS.uuid])
        self.assertEqual([[l.uuid for l in p] for p in self.lists], [["every@x.org"]])

    def test_banner_drops_errors_once_the_lists_load(self):
        for down in ({"downloads"}, {"created"}, {"downloads", "created"}):
            with self.subTest(down=down):
                self.down = down
                self.win.reload()
                self.run_jobs()
                for sort in down:
                    self.assertIn(f"{sort} is down", self.banner())
                self.down = set()
                self.sections.clear()
                self.flip_on_search_page()
                self.run_jobs()
                self.assertEqual(self.banner(), "")
                self.assertIn("New on extensions.gnome.org", self.sections)

    def test_banner_shows_this_fetch_error_after_a_flip(self):
        self.win.reload()
        self.run_jobs()
        self.down = {"downloads"}
        self.flip_on_search_page()
        self.run_jobs()
        self.assertIn("downloads is down", self.banner())
        self.assertIn("Essentials", self.sections)

    def test_show_more_keeps_the_versions_of_its_page(self):
        self.win.explore_content, self.win._load_more = mock.Mock(), {}
        self.win._tile = lambda l: None
        window.MainWindow._all_section(self.win, [FITS], 2, 30)
        clicked = window.Gtk.Button.return_value.connect.call_args.args[1]
        self.win.all_versions = True  # flipped on the search page, not rebuilt yet
        clicked(mock.Mock())
        self.assertEqual(self.jobs[-1][2], ("", 2, "downloads", False))

    def test_install_anyway_takes_the_newest_release(self):
        listing = Listing("two@x.org", "Two", releases=[Release("1", ["45"]), Release("2", ["46"])])
        self.win._confirm = lambda title, body, label, go: go()
        self.win._install_catalog = mock.Mock()
        self.win.install_listing(listing)
        self.win._install_catalog.assert_called_once_with(listing, listing.releases[1], True)

    def test_ego_install_records_the_version_for_this_shell(self):
        listing = Listing("e@x.org", "E", source_kind="ego",
                          releases=[Release("2", ["49"]), Release("1", ["48"])])
        self.win.shell = mock.Mock(available=False)
        self.win._install_ego(listing)
        with mock.patch.object(window.net, "download_to_file"), \
                mock.patch.object(window.installer, "install_zip"), \
                mock.patch.object(window.installer, "save_origin") as save:
            self.jobs[-1][0]()
        self.assertEqual(save.call_args.args[1]["version"], "1")


class TestDetailsPage(unittest.TestCase):
    def facts(self, releases, platform="gnome"):
        page = details.DetailsPage.__new__(details.DetailsPage)
        page.listing = Listing("a@x.org", "A", releases=releases, platform=platform)
        page.win = mock.Mock(installed={}, store=Store(shell=mock.Mock(shell_version="48"), cfg=mock.Mock(),
                                                       platform=platform))
        page.scroller = mock.Mock()
        rows = {}
        page._row = lambda title, value, **kw: rows.__setitem__(title, value)
        with mock.patch.object(details.installer, "load_origins", return_value={}):
            page.rebuild()
        return rows.get("Version"), rows.get("Commit")

    def test_shows_the_release_install_would_download(self):
        old = Release("1", ["48"], commit="one")
        newer = {"other shell": ("gnome", Release("2", ["49"], commit="two")),
                 "other arch": ("tuna", Release("2", ["48"], commit="two", arch="riscv-none"))}
        for case, (platform, new) in newer.items():
            with self.subTest(case):
                self.assertEqual(self.facts([old, new], platform), ("1", "one"))

    def test_shows_the_newest_of_the_compatible_releases(self):
        releases = [Release("1", ["48"], commit="one"), Release("2", ["48"], commit="two")]
        self.assertEqual(self.facts(releases), ("2", "two"))

    def test_shows_the_newest_release_when_none_is_compatible(self):
        releases = [Release("1", ["45"], commit="one"), Release("2", ["46"], commit="two")]
        self.assertEqual(self.facts(releases), ("2", "two"))


if __name__ == "__main__":
    unittest.main()
