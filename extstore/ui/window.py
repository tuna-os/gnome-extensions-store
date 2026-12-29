# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: Explore, Installed and Updates, plus search."""

from __future__ import annotations

import urllib.parse

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from .. import desktop, installer, links, net, tuna_settings
from ..model import Listing, Trust
from ..shellbridge import ShellBridge
from ..tunabridge import TunaBridge
from ..sources import ego, gitsource
from ..store import Store, UpdateInfo, all_section_heading
from . import dialogs
from . import tuna_settings as settings_ui
from .details import DetailsPage, listing_for_installed
from .widgets import BannerTile, ExtensionTile, flowbox, loading_page, status_page


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, shell: ShellBridge | None = None, store: Store | None = None):
        super().__init__(application=app, title="GNOME Extensions Store", default_width=1080, default_height=760)
        self.set_size_request(360, 400)
        self.shell = shell or (TunaBridge() if desktop.detect() == desktop.TUNA else ShellBridge())
        self.store = store or Store(shell=self.shell)
        self.tuna = self.store.platform == desktop.TUNA
        self.installed: dict = {}
        self.updates: list[UpdateInfo] = []
        self._search_id = 0
        self.search_sort = "popularity"
        # The extensions.gnome.org lists start with the extensions that have a
        # release for this GNOME; the "Only for GNOME X" switch widens them.
        self.all_versions = self.store.every_version_default
        self.all_section: Gtk.Widget | None = None
        self._refresh_pending = False
        self._home_id = 0
        self._home_versions = self.all_versions  # what Explore was last built for
        self._home_data = ([], None)  # recent listings and errors, kept for rebuilds

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        # --- root page -------------------------------------------------
        self.view_stack = Adw.ViewStack(vexpand=True)
        root_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        switcher = Adw.ViewSwitcher(stack=self.view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        self.search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search")
        header.pack_start(self.search_btn)
        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append("Install from a Link…", "win.install-link")
        sec.append("Install from a Zip File…", "win.install-file")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        if self.store.platform == desktop.GNOME:  # Tuna extensions aren't submitted through the form yet
            sec.append("Submit an Extension…", "win.submit")
        if self.store.platform == desktop.GNOME:
            sec.append("Check GNOME Upgrade…", "win.upgrade-check")
        sec.append("Sources…", "win.sources")
        sec.append("Refresh", "win.refresh")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("About GNOME Extensions Store", "app.about")
        menu.append_section(None, sec)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                       tooltip_text="Main Menu"))
        root_view.add_top_bar(header)

        self.search_bar = Gtk.SearchBar()
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search extensions", hexpand=True)
        clamp = Adw.Clamp(maximum_size=600, child=self.search_entry)
        self.search_bar.set_child(clamp)
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.set_key_capture_widget(self)
        self.search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)
        self.search_entry.connect("search-changed", self._on_search)
        root_view.add_top_bar(self.search_bar)

        self.banner = Adw.Banner(button_label="Sources")
        self.banner.set_use_markup(False)  # error text is shown as written
        self.banner.connect("button-clicked", lambda *_: self.activate_action("win.sources"))
        root_view.add_top_bar(self.banner)

        self.explore = Gtk.Stack()
        self.installed_page = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.updates_page = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.view_stack.add_titled_with_icon(self.explore, "explore", "Explore", "system-search-symbolic")
        self.view_stack.add_titled_with_icon(self.installed_page, "installed", "Installed",
                                                 "application-x-addon-symbolic")
        self.updates_vsp = self.view_stack.add_titled_with_icon(self.updates_page, "updates", "Updates",
                                                                "software-update-available-symbolic")
        self.view_stack.connect("notify::visible-child-name", lambda *_: self._on_tab())
        root_view.set_content(self.view_stack)
        bar = Adw.ViewSwitcherBar(stack=self.view_stack)
        root_view.add_bottom_bar(bar)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 600sp"))
        bp.add_setter(bar, "reveal", True)
        bp.add_setter(switcher, "visible", False)
        self.add_breakpoint(bp)

        self.nav.add(Adw.NavigationPage(title="GNOME Extensions Store", tag="root", child=root_view))
        self.nav.connect("popped", lambda *_: None)

        self.explore_content = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.search_content = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self._load_more: dict = {}
        for sc in (self.explore_content, self.search_content):
            sc.connect("edge-reached", self._edge_reached)
        self.explore.add_named(loading_page("Loading extensions…"), "loading")
        self.explore.add_named(self.explore_content, "home")
        self.explore.add_named(self.search_content, "search")

        self._actions()
        self.shell.connect("changed", lambda *_: self._queue_refresh())
        self.refresh_installed()
        self.reload()

    # --- plumbing ---------------------------------------------------------

    def _actions(self):
        for name, cb in (("install-link", lambda *_: self.show_link_install()),
                         ("install-file", lambda *_: self.show_link_install(choose_file=True)),
                         ("submit", lambda *_: dialogs.SubmitDialog(self).present(self)),
                         ("sources", lambda *_: dialogs.SourcesDialog(self).present(self)),
                         ("upgrade-check", lambda *_: dialogs.UpgradeDialog(self).present(self)),
                         ("refresh", lambda *_: self.reload(force=True)),
                         ("search", lambda *_: self.search_btn.set_active(True))):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", cb)
            self.add_action(a)
        app = self.get_application()
        if app:
            app.set_accels_for_action("win.search", ["<Control>f"])
            app.set_accels_for_action("win.install-link", ["<Control>l"])
            app.set_accels_for_action("win.refresh", ["<Control>r"])

        # Drop a zip file or a repository link anywhere on the window.
        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.COPY)
        drop.set_gtypes([Gio.File.__gtype__, GObject.TYPE_STRING])
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

    def _on_drop(self, _t, value, _x, _y):
        if isinstance(value, Gio.File):
            if value.get_path():
                self.show_link_install(file_path=value.get_path())
                return True
            value = value.get_uri()
        if isinstance(value, str) and value.strip():
            self.open_link(value.strip().splitlines()[0])
            return True
        return False

    def toast(self, text: str, timeout: int = 4):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout))

    def loaded_uuids(self) -> set[str]:
        return {u for u, i in self.installed.items() if i.loaded and self.shell.available}

    def submit_repo(self) -> str:
        for c in self.store.catalogs:
            if c.submit_url:
                return c.submit_url
        return ""

    # --- data -------------------------------------------------------------

    def reload(self, force: bool = False):
        self.explore.set_visible_child_name("loading")
        self._home_id += 1
        hid = self._home_id
        every = self._home_versions = self.all_versions

        def work():
            self.store.refresh_catalogs(max_age=0 if force else 3600)
            popular, recent = [], []
            errs = []
            if self.store.ego_enabled:
                # Independent queries: one failing leaves the other section.
                # (extensions.gnome.org's sorts are popularity, downloads,
                # created, name and relevance; "recent" now answers 404.)
                try:
                    popular = self.store.browse_ego("", 1, "downloads", every)
                except net.NetError as e:
                    errs.append(str(e))
                try:
                    recent, _ = self.store.search_ego("", sort="created")
                except net.NetError as e:
                    errs.append(str(e))
            return popular or ([], 0, 0), recent, "; ".join(errs) or None

        net.run_async(work, lambda res, err: hid == self._home_id and self._loaded(res, err))
        self.check_updates()

    def _queue_refresh(self):
        if self._refresh_pending:
            return
        self._refresh_pending = True

        def go():
            self._refresh_pending = False
            self.refresh_installed()
            return False

        GLib.timeout_add(250, go)

    def refresh_installed(self):
        self.installed = {i.uuid: i for i in self.shell.list_installed()}
        self._build_installed()
        self._build_updates()
        page = self.nav.get_visible_page()
        if isinstance(page, DetailsPage):
            page.rebuild()

    def check_updates(self):
        uuids = [u for u, i in self.installed.items() if not i.is_system]

        def work():
            return self.store.find_updates(uuids)

        def done(res, err):
            self.updates = res or []
            self._build_updates()

        net.run_async(work, done)

    def update_for(self, uuid) -> UpdateInfo | None:
        for u in self.updates:
            if u.uuid == uuid:
                return u
        return None

    # --- Explore ----------------------------------------------------------

    def _version_switch(self) -> Gtk.Widget:
        major = str(self.store.shell_version).split(".")[0]
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        row.append(Gtk.Label(label=f"Only for GNOME {major}"))
        sw = Gtk.Switch(active=not self.all_versions, valign=Gtk.Align.CENTER)
        sw.update_property([Gtk.AccessibleProperty.LABEL], [f"Only extensions for GNOME {major}"])

        def flipped(s, _p):
            self.all_versions = not s.get_active()
            s.set_sensitive(False)
            self._rebuild_explore()

        sw.connect("notify::active", flipped)
        row.append(sw)
        return row

    def _rebuild_explore(self):
        """Explore again for the switch's new position. The curated sections
        follow it even when extensions.gnome.org can't be reached."""
        self._home_id += 1
        hid = self._home_id
        every = self._home_versions = self.all_versions

        def done(res, err):
            if hid != self._home_id:
                return
            if err:
                self.toast(f"Couldn't load extensions.gnome.org: {err}")
            recent, ego_err = self._home_data
            self._loaded((res or ([], 0, 0), recent, ego_err), None)

        net.run_async(self.store.browse_ego, done, "", 1, "downloads", every)

    def _loaded(self, res, err):
        everything, recent, ego_err = res if res else (([], 0, 0), [], str(err))
        popular = everything[0]
        self._home_data = (recent, ego_err)
        problems = list(self.store.catalog_errors)
        if ego_err:
            problems.append(f"extensions.gnome.org: {ego_err}")
        self.banner.set_title(("Some sources couldn't be loaded. " + "; ".join(problems))[:240]
                              if problems else "")
        self.banner.set_revealed(bool(problems))

        clamp = Adw.Clamp(maximum_size=1100, margin_top=18, margin_bottom=36, margin_start=16, margin_end=16)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        clamp.set_child(box)
        by_uuid = {l.uuid: l for l in self.store.catalog_listings()}
        for l in popular + recent:
            # Live data from extensions.gnome.org beats a catalog's copy of it.
            if l.uuid not in by_uuid or by_uuid[l.uuid].source_kind == "ego":
                by_uuid[l.uuid] = l
        shown_any = False
        if self.store.platform == desktop.GNOME and self.store.shell_version:
            box.append(self._version_switch())

        def visible(items):
            return self.store.visible_listings(items, self._home_versions)

        for cat in self.store.catalogs:
            sectioned = set()
            for sec in cat.sections:
                items = visible([by_uuid[u] for u in sec.uuids if u in by_uuid])
                if not items:
                    continue
                shown_any = True
                if sec.style == "banner":
                    box.append(self._banner_carousel(items))
                else:
                    box.append(self._section(sec.title, items, sec.subtitle))
                sectioned.update(l.uuid for l in items)
            # Only what no section above already shows.
            listed = visible([l for l in self.store.own_listings(cat) if l.uuid not in sectioned])
            if listed:
                shown_any = True
                box.append(self._section(f"Beyond extensions.gnome.org: {cat.name}", listed,
                                         "Extensions this catalog lists itself, with pinned downloads"))
        recent = visible(recent)
        if recent:
            shown_any = True
            box.append(self._section("New on extensions.gnome.org", recent[:12]))
        if popular:
            shown_any = True
            box.append(self._all_section(*everything))

        if not shown_any and len(visible(list(by_uuid.values()))) < len(by_uuid):
            major = str(self.store.shell_version).split(".")[0]
            box.append(status_page("application-x-addon-symbolic", f"Nothing Listed for GNOME {major}",
                                   "Turn off the switch above to see extensions for other versions."))
        elif not shown_any:
            btn = Gtk.Button(label="Install from a Link…" if not self.tuna else "Install from a Package…",
                             halign=Gtk.Align.CENTER)
            btn.add_css_class("pill")
            btn.add_css_class("suggested-action")
            btn.connect("clicked", lambda *_: self.show_link_install())
            if self.tuna and not problems:
                box.append(status_page("application-x-addon-symbolic", "No Tuna Extensions Listed Yet",
                                       "Extensions that come with Tuna Desktop are under Installed. You can "
                                       "also install one from a .tuna-extension.zip package.", btn))
            else:
                box.append(status_page("network-offline-symbolic", "Nothing to Show Yet",
                                       "No source could be reached. You can still install from "
                                       + ("a package file" if self.tuna else "a git link or a zip file")
                                       + ", and manage what's installed.", btn))
        self.explore_content.set_child(clamp)
        if not self.search_entry.get_text():
            self.explore.set_visible_child_name("home")

    def _tile(self, l: Listing) -> Gtk.Widget:
        t = ExtensionTile(l, compatible=self.store.is_compatible(l), installed=l.uuid in self.installed)
        t.connect("clicked", lambda *_: self.show_details(l))
        return t

    def _section(self, title, items, subtitle="") -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("title-3")
        t.add_css_class("section-title")
        box.append(t)
        if subtitle:
            s = Gtk.Label(label=subtitle, xalign=0)
            s.add_css_class("dim-label")
            box.append(s)
        fb = flowbox()
        for l in items:
            fb.append(self._tile(l))
        box.append(fb)
        return box

    def _all_section(self, first, numpages, total) -> Gtk.Widget:
        """The extensions.gnome.org list, most popular first, a page at a time.
        It holds the extensions with a release for this GNOME version until
        the switch at the top of Explore widens it to every extension."""
        holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        heading, sub = all_section_heading(total, self.store.shell_version, self._home_versions)
        self.all_section = holder
        holder.append(self._paged_section(heading, "", "downloads", first, numpages, total, sub,
                                          scroller=self.explore_content))
        return holder

    def _paged_section(self, title, text, sort, first, numpages, total, subtitle="",
                       scroller=None) -> Gtk.Widget:
        """A section that pages through every extensions.gnome.org match with
        a Show More button, and loads the next page by itself when the
        scroller reaches the bottom."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("title-3")
        t.add_css_class("section-title")
        box.append(t)
        count = Gtk.Label(xalign=0)
        count.add_css_class("dim-label")
        box.append(count)
        fb = flowbox()
        box.append(fb)
        more = Gtk.Button(label="Show More", halign=Gtk.Align.CENTER, margin_top=6)
        more.add_css_class("pill")
        box.append(more)
        shown: set[str] = set()
        state = {"page": 1, "pages": numpages}

        def add(items):
            for l in items:
                if l.uuid not in shown:
                    shown.add(l.uuid)
                    fb.append(self._tile(l))
            parts = [subtitle] if subtitle else []
            if total:
                parts.append(f"Showing {len(shown):,} of {total:,}.")
            count.set_label(" ".join(parts))
            count.set_visible(bool(parts))
            more.set_visible(state["page"] < state["pages"])

        def clicked(b):
            b.set_sensitive(False)
            b.set_label("Loading…")
            nxt = state["page"] + 1

            def done(res, err):
                b.set_sensitive(True)
                b.set_label("Show More")
                if err or not res:
                    self.toast(f"Couldn't load more from extensions.gnome.org: {err}")
                    return
                items, pages, _total = res
                state["page"], state["pages"] = nxt, pages
                add(items)

            net.run_async(self.store.browse_ego, done, text, nxt, sort, self.all_versions)

        more.connect("clicked", clicked)
        add(first)
        if scroller is not None:
            def at_bottom():
                if more.get_visible() and more.get_sensitive() and more.get_mapped():
                    clicked(more)
            self._load_more[scroller] = at_bottom
        return box

    def _edge_reached(self, scroller, pos):
        if pos == Gtk.PositionType.BOTTOM and scroller in self._load_more:
            self._load_more[scroller]()

    def _banner_carousel(self, items) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        car = Adw.Carousel(spacing=12, allow_scroll_wheel=False)
        for l in items:
            b = BannerTile(l)
            b.set_hexpand(True)
            b.connect("clicked", lambda *_, l=l: self.show_details(l))
            car.append(b)
        box.append(car)
        if len(items) > 1:
            box.append(Adw.CarouselIndicatorLines(carousel=car))

            def advance():
                if car.get_root() is None:
                    return False  # Explore was rebuilt without this carousel
                if not car.get_mapped():
                    return True
                n = car.get_n_pages()
                car.scroll_to(car.get_nth_page((round(car.get_position()) + 1) % n), True)
                return True

            GLib.timeout_add_seconds(7, advance)
        return box

    # --- search -----------------------------------------------------------

    def _on_search(self, entry):
        text = entry.get_text().strip()
        self._search_id += 1
        sid = self._search_id
        if not text:
            self.explore.set_visible_child_name("home")
            if self._home_versions != self.all_versions:  # switched on the search page
                self._rebuild_explore()
            return
        self.view_stack.set_visible_child_name("explore")
        if text.startswith(("https://", "http://", "git@", f"{links.SCHEME}:")):
            box = status_page("folder-download-symbolic", "Install From This Link?", text)
            b = Gtk.Button(label="Look Up", halign=Gtk.Align.CENTER)
            b.add_css_class("pill")
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: self.open_link(text))
            box.set_child(b)
            self.search_content.set_child(box)
            self.explore.set_visible_child_name("search")
            return
        local = self.store.search_catalogs(text)
        self._render_search(text, local, None, loading=self.store.ego_enabled)
        if self.store.ego_enabled:
            sort = self.search_sort

            def fetch():
                if sort == "updated":  # one reordered page; it can't be paged through
                    items, _ = self.store.search_ego(text, sort="updated")
                    return items, 1, 0
                return self.store.browse_ego(text, 1, sort, self.all_versions)

            def done(res, err):
                if sid != self._search_id:
                    return
                remote, pages, total = res if res else ([], 0, 0)
                seen = {l.uuid for l in local}
                self._render_search(text, local, [l for l in remote if l.uuid not in seen], err=err,
                                    sort=sort, pages=pages, total=total)

            GLib.timeout_add(300, lambda: (sid == self._search_id and
                                           net.run_async(fetch, done), False)[1])

    def _sort_row(self):
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        row.append(Gtk.Label(label="Sort extensions.gnome.org by"))
        ids = [i for i, _ in ego.SORTS]
        drop = Gtk.DropDown.new_from_strings([label for _, label in ego.SORTS])
        drop.set_selected(ids.index(self.search_sort))
        drop.update_property([Gtk.AccessibleProperty.LABEL], ["Sort search results"])

        def changed(d, _p):
            self.search_sort = ids[d.get_selected()]
            self._on_search(self.search_entry)

        drop.connect("notify::selected", changed)
        row.append(drop)
        if self.store.shell_version:
            major = str(self.store.shell_version).split(".")[0]
            row.append(Gtk.Label(label=f"Only for GNOME {major}", margin_start=12))
            sw = Gtk.Switch(active=not self.all_versions, valign=Gtk.Align.CENTER)
            sw.update_property([Gtk.AccessibleProperty.LABEL], [f"Only extensions for GNOME {major}"])

            def flipped(s, _p):
                self.all_versions = not s.get_active()
                self._on_search(self.search_entry)

            sw.connect("notify::active", flipped)
            row.append(sw)
        return row

    def _render_search(self, text, local, remote, loading=False, err=None, sort="popularity",
                       pages=1, total=0):
        clamp = Adw.Clamp(maximum_size=1100, margin_top=18, margin_bottom=36, margin_start=16, margin_end=16)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        clamp.set_child(box)
        if local:
            box.append(self._section("In your catalogs", local))
        if self.store.ego_enabled:
            box.append(self._sort_row())
        if remote:
            box.append(self._paged_section("On extensions.gnome.org", text, sort, remote, pages, total,
                                           scroller=self.search_content))
        if loading and remote is None:
            box.append(loading_page("Searching extensions.gnome.org…"))
        if err:
            lab = Gtk.Label(label=f"Couldn't search extensions.gnome.org: {err}", wrap=True)
            lab.add_css_class("dim-label")
            box.append(lab)
        if not local and not remote and not loading:
            box.append(status_page("system-search-symbolic", "No Results",
                                   f"Nothing matches “{text}”. You can also paste a git link here."))
        self.search_content.set_child(clamp)
        self.explore.set_visible_child_name("search")

    # --- Installed --------------------------------------------------------

    def _build_installed(self):
        page = Adw.PreferencesPage()
        top = Adw.PreferencesGroup()
        sw = Adw.SwitchRow(title="Use Extensions", subtitle="Turn off to pause every extension you installed",
                           active=self.shell.user_extensions_enabled)
        sw.connect("notify::active", lambda r, _p: self.shell.set_user_extensions_enabled(r.get_active()))
        top.add(sw)
        if not self.shell.available:
            lab = Gtk.Label(wrap=True, xalign=0, margin_top=12, label=(
                f"{self.store.platform_name} isn't reachable, so changes take effect the next time you log in."))
            lab.add_css_class("warning-box")
            top.add(lab)
        page.add(top)
        if self.tuna:
            builtins = self._builtins_group()
            if builtins:
                page.add(builtins)
        origins = installer.load_origins()
        user = [i for i in self.installed.values() if not i.is_system]
        system = [i for i in self.installed.values() if i.is_system]
        g = Adw.PreferencesGroup(title="Installed by You")
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Install from a link or file",
                         valign=Gtk.Align.CENTER)
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: self.show_link_install())
        g.set_header_suffix(add)
        if not user:
            g.set_description("Nothing yet. Find extensions in Explore, or install one from "
                              + ("a package file." if self.tuna else "a git link."))
        for i in user:
            g.add(self._installed_row(i, origins))
        page.add(g)
        if system:
            g2 = Adw.PreferencesGroup(title="Part of the System",
                                      description="These came with your operating system. You can turn them "
                                                  "off but not remove them.")
            for i in system:
                g2.add(self._installed_row(i, origins))
            page.add(g2)
        self.installed_page.set_child(page)
        n = sum(1 for i in user if not i.loaded)
        self.view_stack.get_page(self.installed_page).set_needs_attention(n > 0)

    def _installed_row(self, inst, origins) -> Adw.ActionRow:
        o = origins.get(inst.uuid, {})
        bits = []
        if inst.version:
            bits.append(f"Version {inst.version}")
        src = {"git": "from git", "file": "from a file", "zip": "from a zip link",
               "catalog": f"from {o.get('catalog', 'a catalog')}"}.get(o.get("source", ""))
        if src:
            bits.append(src)
        if inst.status_text:
            bits.append(inst.status_text)
        row = Adw.ActionRow(title=GLib.markup_escape_text(inst.name),
                            subtitle=GLib.markup_escape_text(" · ".join(bits)), activatable=True)
        if inst.state == 3:
            row.add_css_class("error")
        row.connect("activated", lambda *_: self.show_details(self._listing_for(inst, origins)))
        if inst.has_prefs and inst.loaded and self.shell.available:
            b = Gtk.Button(icon_name="emblem-system-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Settings")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: self.open_prefs(inst.uuid))
            row.add_suffix(b)
        sw = Gtk.Switch(active=inst.enabled, valign=Gtk.Align.CENTER, sensitive=inst.can_change)
        sw.update_property([Gtk.AccessibleProperty.LABEL], [f"Turn {inst.name} on or off"])
        sw.connect("notify::active", lambda s, _p: self.set_enabled(inst.uuid, s.get_active()))
        row.add_suffix(sw)
        if not inst.is_system:
            b = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: self.confirm_remove(inst.uuid, inst.name))
            row.add_suffix(b)
        return row

    def _listing_for(self, inst, origins) -> Listing:
        for l in self.store.catalog_listings():
            if l.uuid == inst.uuid:
                return l
        return listing_for_installed(inst, origins)

    # --- Updates ----------------------------------------------------------

    def _build_updates(self):
        pending = [i for i in self.installed.values() if i.has_update]
        page = Adw.PreferencesPage()
        if not self.updates and not pending:
            btn = Gtk.Button(label="Check Now", halign=Gtk.Align.CENTER)
            btn.add_css_class("pill")
            btn.connect("clicked", lambda *_: (self.shell.check_for_updates(), self.check_updates()))
            self.updates_page.set_child(status_page("emblem-ok-symbolic", "Everything Is Up to Date",
                                                    "Extensions from extensions.gnome.org are updated by GNOME "
                                                    "itself; this checks catalogs and git sources too.", btn))
            self.updates_vsp.set_badge_number(0)
            self.updates_vsp.set_needs_attention(False)
            return
        if self.updates:
            g = Adw.PreferencesGroup(title="Available")
            all_btn = Gtk.Button(label="Update All", valign=Gtk.Align.CENTER)
            all_btn.add_css_class("suggested-action")
            all_btn.connect("clicked", lambda *_: [self.apply_update(u) for u in list(self.updates)])
            g.set_header_suffix(all_btn)
            for u in self.updates:
                row = Adw.ActionRow(title=GLib.markup_escape_text(u.name),
                                    subtitle=GLib.markup_escape_text(
                                        f"{u.current} → {u.available} · from {'git' if u.source == 'git' else 'catalog'}"))
                b = Gtk.Button(label="Update", valign=Gtk.Align.CENTER)
                b.connect("clicked", lambda *_, u=u: self.apply_update(u))
                row.add_suffix(b)
                g.add(row)
            page.add(g)
        if pending:
            g = Adw.PreferencesGroup(title="Ready at Next Login",
                                     description="Downloaded and waiting. Log out and back in to finish.")
            for i in pending:
                g.add(Adw.ActionRow(title=GLib.markup_escape_text(i.name)))
            page.add(g)
        self.updates_page.set_child(page)
        self.updates_vsp.set_badge_number(len(self.updates))
        self.updates_vsp.set_needs_attention(bool(self.updates))

    def apply_update(self, u: UpdateInfo):
        loaded = self.loaded_uuids()
        self.toast(f"Updating {u.name}…")

        def work():
            if u.source == "catalog" and u.listing:
                rel = u.listing.release_for(self.store.shell_version)
                return self.store.install_catalog_release(u.listing, rel, loaded)
            f = gitsource.fetch(u.gref)
            try:
                return self.store.install_fetched(f, loaded)
            finally:
                f.cleanup()

        def done(res, err):
            if err:
                self.toast(f"Couldn't update {u.name}: {err}", 8)
                return
            self.updates = [x for x in self.updates if x.uuid != u.uuid]
            self.after_install(res, update=True)

        net.run_async(work, done)

    def _on_tab(self):
        if self.view_stack.get_visible_child_name() == "updates":
            self.check_updates()

    # --- actions ----------------------------------------------------------

    def show_details(self, listing: Listing):
        self.nav.push(DetailsPage(self, listing))

    def show_uuid(self, uuid: str):
        def work():
            return self.store.find(uuid)

        def done(l, err):
            if l is None and uuid in self.installed:
                l = listing_for_installed(self.installed[uuid], installer.load_origins())
            if l is None:
                self.toast(f"Couldn't find {uuid} in your sources.")
                return
            self.show_details(l)

        net.run_async(work, done)

    def show_link_install(self, url="", ref="", subdir="", file_path="", choose_file=False, sha256=""):
        if self.tuna:
            if url and not url.split("?")[0].endswith(".zip"):
                self.toast("Tuna extensions install from a catalog or a .tuna-extension.zip package, "
                           "not from a git repository.", 8)
                return
            d = dialogs.TunaPackageDialog(self, url, file_path, sha256=sha256)
            d.present(self)
            if choose_file:
                d._choose_file()
            return
        d = dialogs.LinkInstallDialog(self, url, ref, subdir, file_path, sha256=sha256)
        d.present(self)
        if choose_file:
            d._choose_file()

    def open_link(self, text: str):
        try:
            act = links.parse(text)
        except links.LinkError as e:
            self.toast(str(e))
            return
        if act.kind == "install-git":
            self.show_link_install(act.target, act.ref, act.subdir)
        elif act.kind == "install-zip":
            self.show_link_install(act.target, sha256=act.sha256)
        elif act.kind == "install-file":
            self.show_link_install(file_path=act.target)
        elif act.kind == "show":
            self.show_uuid(act.target)
        elif act.kind == "add-catalog":
            dialogs.confirm_add_catalog(self, act.target)

    def install_listing(self, l: Listing):
        if l.source_kind == "ego":
            self._install_ego(l)
            return
        if l.bundled:
            self.toast(f"{l.name} comes with Tuna Desktop, but this system doesn't have it. "
                       "Update Tuna Desktop to get it.", 8)
            return
        rel = l.release_for(self.store.shell_version)
        if rel is None:
            if not l.releases:
                self.toast("This listing has no download.")
                return
            if self.tuna:  # built for another architecture or API: it can't run here, so no "anyway"
                self.toast(f"{l.name} isn't built for this computer ({desktop.machine()}) and Tuna's "
                           f"extension API {self.store.shell_version}.", 8)
                return
            self._confirm(f"Install {l.name} Anyway?",
                          f"It doesn't list GNOME {self.store.shell_version} as supported, so it may not start.",
                          "Install Anyway", lambda: self._install_catalog(l, l.releases[0], True))
            return
        if l.trust == Trust.UNREVIEWED:
            body = ("Nobody has reviewed this extension yet. It will run inside GNOME Shell with the "
                    "same access to your session as you have.")
            if self.tuna:
                body = ("Nobody has reviewed this extension yet. It runs as a program with the same access "
                        "to your files and accounts as you have; its capabilities only limit what it can "
                        "do to the Tuna shell.")
            self._confirm("Install Unreviewed Code?", body, "Install",
                          lambda: self._install_catalog(l, rel, False))
            return
        self._install_catalog(l, rel, False)

    def _install_catalog(self, l, rel, allow):
        loaded = self.loaded_uuids()
        self.toast(f"Installing {l.name}…")
        net.run_async(self.store.install_catalog_release,
                      lambda res, err: self._installed_cb(l.name, res, err), l, rel, loaded, allow)

    def _install_ego(self, l):
        if self.shell.available:
            def done(result, err):
                if err:
                    self.toast(f"Couldn't install {l.name}: {err}", 8)
                elif result == "successful":
                    self.toast(f"Installed {l.name}")
                self.refresh_installed()

            self.shell.install_from_ego(l.uuid, done)
            return
        # No running shell (another desktop, or testing): download EGO's
        # reviewed zip and place it for the next GNOME login.
        sv = self.store.shell_version
        q = urllib.parse.urlencode({"shell_version": sv.split(".")[0]} if sv else {})
        url = f"{ego.BASE}/download-extension/{urllib.parse.quote(l.uuid)}.shell-extension.zip?{q}"

        def work():
            path = net.download_to_file(url, suffix=".zip")
            try:
                res = installer.install_zip(path, shell_version=sv, expect_uuid=l.uuid)
            finally:
                path.unlink(missing_ok=True)
            installer.save_origin(l.uuid, {"source": "ego", "trust": "ego", "version": l.releases[0].version
                                           if l.releases else ""})
            return res

        net.run_async(work, lambda res, err: self._installed_cb(l.name, res, err))

    def _installed_cb(self, name, res, err):
        if err:
            self.toast(f"Couldn't install {name}: {err}", 8)
            return
        self.after_install(res)

    def after_install(self, res, update=False):
        try:
            if hasattr(self.shell, "reload"):
                self.shell.reload()  # Tuna: re-read manifests, so it can start now
            if not res.staged:
                self.shell.set_enabled(res.uuid, True)
        except Exception as e:  # noqa: BLE001
            self.toast(str(e), 8)
        name = res.metadata.get("name", res.uuid)
        if self.tuna:
            msg = f"{'Updated' if update else 'Installed'} {name} and turned it on."
        elif res.staged:
            msg = f"{'Updated' if update else 'Installed'} {name}. The new version starts after you log out and back in."
        elif self.shell.available:
            msg = f"Installed {name}. It starts after you log out and back in."
        else:
            msg = f"Installed {name}. It starts the next time you log in to GNOME."
        for w in res.warnings:
            msg += " " + w
        self.toast(msg, 8)
        self.refresh_installed()
        self.check_updates()

    def set_enabled(self, uuid, on):
        inst = self.installed.get(uuid)
        if inst and inst.enabled == on:
            return
        try:
            self.shell.set_enabled(uuid, on)
        except Exception as e:  # noqa: BLE001
            self.toast(str(e), 8)
        self._queue_refresh()

    def _builtins_group(self):
        schemas = tuna_settings.Schemas()
        items = tuna_settings.available_builtins(schemas)
        if not items:
            return None
        g = Adw.PreferencesGroup(title="Built-in Features",
                                 description="Part of Tuna Desktop, in place of the GNOME Shell extensions they replace.")
        for b, s, has_page in items:
            row = Adw.ActionRow(title=b.title, subtitle=GLib.markup_escape_text(b.description))
            if has_page:
                gear = Gtk.Button(icon_name="emblem-system-symbolic", valign=Gtk.Align.CENTER,
                                  tooltip_text=f"{b.title} Settings")
                gear.add_css_class("flat")
                gear.connect("clicked", lambda _w, b=b, s=s: self.nav.push(settings_ui.page_for(
                    b.title, tuna_settings.resolve(tuna_settings.Schemas(), b.rows),
                    s if b.audio_devices else None)))
                row.add_suffix(gear)
                row.set_activatable_widget(gear)
            if b.toggle:
                sw = Gtk.Switch(valign=Gtk.Align.CENTER)
                sw.update_property([Gtk.AccessibleProperty.LABEL], [f"Turn on {b.title}"])
                s.bind(b.toggle, sw, "active", Gio.SettingsBindFlags.DEFAULT)
                row.add_suffix(sw)
                row.set_activatable_widget(sw)
            g.add(row)
        return g

    def open_prefs(self, uuid):
        if self.tuna:
            name = self.installed[uuid].name if uuid in self.installed else uuid
            self.nav.push(settings_ui.page_for(name, self.shell.settings_rows(uuid)))
            return
        try:
            self.shell.open_prefs(uuid)
        except GLib.Error as e:
            self.toast(f"Couldn't open its settings: {e.message}")

    def confirm_remove(self, uuid, name):
        self._confirm(f"Remove {name}?", "Its files are deleted. Its saved settings stay, in case you "
                      "install it again.", "Remove", lambda: self._remove(uuid, name), destructive=True)

    def _remove(self, uuid, name):
        try:
            self.shell.uninstall(uuid)
        except Exception as e:  # noqa: BLE001
            self.toast(f"Couldn't remove {name}: {e}", 8)
            return
        self.toast(f"Removed {name}")
        self.refresh_installed()
        if isinstance(self.nav.get_visible_page(), DetailsPage):
            self.nav.pop()

    def _confirm(self, heading, body, verb, cb, destructive=False):
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("ok", verb)
        dlg.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                    else Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("cancel" if destructive else "ok")
        dlg.connect("response", lambda _d, r: r == "ok" and cb())
        dlg.present(self)
