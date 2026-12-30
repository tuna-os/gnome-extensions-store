# SPDX-License-Identifier: GPL-3.0-or-later
"""An extension's own page: screenshots, description, facts, and the
buttons that install, turn on, configure, update or remove it."""

from __future__ import annotations

import urllib.parse

from gi.repository import Adw, Gtk, Pango

from .. import desktop, installer, links, net
from .. import tuna as tunamod
from ..model import Listing, Trust, shell_matches
from ..sources import ego
from .widgets import RemoteIcon, ScreenshotCarousel, TrustBadge


class DetailsPage(Adw.NavigationPage):
    def __init__(self, window, listing: Listing):
        super().__init__(title=listing.name, tag=f"details:{listing.uuid}")
        self.win = window
        self.listing = listing
        self._reviews = None  # (Reviews, error) once loaded
        self._reviews_box = None
        self._load_reviews()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        share = Gtk.MenuButton(icon_name="send-to-symbolic", tooltip_text="Share")
        share.set_popover(self._share_popover())
        header.pack_end(share)
        view.add_top_bar(header)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        view.set_content(self.scroller)
        self.set_child(view)
        self.rebuild()

    # Called by the window whenever install state changes.
    def rebuild(self):
        l = self.listing
        inst = self.win.installed.get(l.uuid)
        origin = installer.load_origins().get(l.uuid, {})
        clamp = Adw.Clamp(maximum_size=900, margin_top=24, margin_bottom=36, margin_start=16, margin_end=16)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        clamp.set_child(box)

        # --- header ---------------------------------------------------
        top = Gtk.Box(spacing=18)
        top.append(RemoteIcon(l.icon, 96))
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER, hexpand=True)
        name = Gtk.Label(label=l.name, xalign=0, wrap=True)
        name.add_css_class("title-1")
        col.append(name)
        if l.author:
            a = Gtk.Label(label=l.author, xalign=0)
            a.add_css_class("dim-label")
            col.append(a)
        badges = Gtk.Box(spacing=6)
        badges.append(TrustBadge(Trust.SYSTEM if inst and inst.is_system else l.trust))
        col.append(badges)
        top.append(col)
        top.append(self._actions(inst))
        box.append(top)

        if inst and inst.status_text:
            st = Gtk.Label(label=inst.status_text, xalign=0, wrap=True)
            st.add_css_class("warning-box" if inst.state == 3 or not inst.loaded else "dim-label")
            box.append(st)

        tuna = l.platform == "tuna"
        if inst and inst.platform == "tuna" and inst.error and hasattr(self.win.shell, "restart"):
            b = Gtk.Button(label="Restart Extension", halign=Gtk.Align.START)
            b.connect("clicked", lambda *_: self.win.shell.restart(l.uuid))
            box.append(b)
        if l.trust == Trust.UNREVIEWED:
            w = Gtk.Label(xalign=0, wrap=True, label=(
                "Nobody has reviewed this extension's code. It runs as a program with the same access to "
                "your files and accounts as you have, so install it only if you trust its author."
                if tuna else
                "Nobody has reviewed this extension's code. Extensions run inside GNOME Shell with the "
                "same access to your session as you have, so install it only if you trust its author."))
            w.add_css_class("warning-box")
            box.append(w)

        compatible = self.win.store.is_compatible(l) if l.releases else True
        if not compatible and not inst:
            v = self.win.store.shell_version
            w = Gtk.Label(xalign=0, wrap=True, label=(
                f"This extension isn't built for this computer ({desktop.machine()}). It's built for "
                f"{', '.join(sorted({r.arch for r in l.releases if r.arch})) or 'another extension API'}."
                if tuna else
                f"This extension doesn't list GNOME {v.split('.')[0] if v else ''} as supported. "
                f"It lists {', '.join(l.supported_shells()[:6]) or 'no versions'}."))
            w.add_css_class("warning-box")
            box.append(w)

        if l.screenshots:
            box.append(ScreenshotCarousel(l.screenshots))

        desc = l.description or l.summary
        if desc:
            d = Gtk.Label(label=desc, xalign=0, wrap=True, selectable=True)
            d.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            box.append(d)

        caps = [(c, tunamod.CAPABILITIES.get(c, "")) for c in l.capabilities] or (inst.capabilities if inst else [])
        if tuna or (inst and inst.platform == "tuna"):
            g = Adw.PreferencesGroup(title="What it can do", description=(
                "Enabling it grants exactly these. It runs as its own program and has no access to your "
                "windows, keyboard, clipboard or screen through the shell." if caps else
                "It asks for no capabilities, so it can't add anything to the shell."))
            for name, what in caps:
                if inst and inst.platform == "tuna" and hasattr(self.win.shell, "set_revoked"):
                    row = Adw.SwitchRow(title=what or name, subtitle=name, active=name not in inst.revoked)
                    row.connect("notify::active", lambda r, _p, c=name: self.win.shell.set_revoked(
                        l.uuid, c, not r.get_active()))
                else:
                    row = Adw.ActionRow(title=what or name, subtitle=name)
                g.add(row)
            box.append(g)

        # --- facts ----------------------------------------------------
        facts = Adw.PreferencesGroup(title="Details")
        # What Install would download; the newest only when nothing fits ("Install Anyway").
        latest = l.release_for(self.win.store.shell_version) or l.newest_release
        version = (inst.version if inst else "") or (latest.version if latest else "")
        if version:
            facts.add(self._row("Version", version))
        if tuna:
            arches = sorted({r.arch for r in l.releases if r.arch})
            if arches:
                facts.add(self._row("Built for", ", ".join(arches)))
        else:
            shells = l.supported_shells() or (inst.shell_versions if inst else [])
            if shells:
                facts.add(self._row("Works with GNOME", ", ".join(shells[:8])))
        if l.license:
            facts.add(self._row("License", l.license))
        src = l.git_url or l.homepage or (inst.url if inst else "")
        if src:
            facts.add(self._row("Source code", src, link=src))
        commit = origin.get("commit") or (latest.commit if latest else "")
        if commit:
            facts.add(self._row("Commit", commit[:12], copy=commit))
        if origin.get("release"):
            facts.add(self._row("Release", origin["release"]))
        if l.reviewed_by:
            facts.add(self._row("Reviewed by", l.reviewed_by))
        facts.add(self._row("Listed by", l.source_name or "Installed on this computer"))
        facts.add(self._row("Extension id", l.uuid, copy=l.uuid))
        box.append(facts)

        self._reviews_box = None
        if self._has_reviews():
            self._reviews_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self._fill_reviews()
            box.append(self._reviews_box)

        self.scroller.set_child(clamp)

    def _has_reviews(self) -> bool:
        return self.listing.source_kind == "ego" and self.win.store.ego_enabled

    def _load_reviews(self):
        if not self._has_reviews():
            return

        def done(res, err):
            self._reviews = (res, err)
            if self._reviews_box is not None:
                self._fill_reviews()

        net.run_async(ego.reviews, done, self.listing.uuid)

    def _fill_reviews(self):
        while child := self._reviews_box.get_first_child():
            self._reviews_box.remove(child)
        g = Adw.PreferencesGroup(title="Ratings and Reviews", description="From extensions.gnome.org")
        self._reviews_box.append(g)
        if self._reviews is None:
            g.add(Adw.ActionRow(title="Loading…"))
            return
        res, err = self._reviews
        if err or res is None:
            g.add(Adw.ActionRow(title="Couldn't load reviews"))
            return
        if res.count:
            g.add(Adw.ActionRow(title=f"{res.average:.1f} out of 5",
                                subtitle=f"{res.count} rating{'s' if res.count != 1 else ''}"))
        if not res.comments:
            g.add(Adw.ActionRow(title="No comments yet"))
        for c in res.comments:
            item = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=10,
                           margin_bottom=10, margin_start=12, margin_end=12)
            bits = [c.author + (" (developer)" if c.by_creator else ""), c.date]
            if c.stars:
                bits.append("★" * c.stars + "☆" * (5 - c.stars))
            head = Gtk.Label(label=" · ".join(b for b in bits if b), xalign=0, wrap=True)
            head.add_css_class("dim-label")
            item.append(head)
            body = Gtk.Label(label=c.text, xalign=0, wrap=True, selectable=True)
            body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            item.append(body)
            g.add(Adw.PreferencesRow(child=item, activatable=False))
        more = Gtk.Button(label="Read All on extensions.gnome.org", halign=Gtk.Align.START, margin_top=12)
        more.connect("clicked", lambda *_: Gtk.UriLauncher(
            uri=f"{ego.BASE}/extension/{urllib.parse.quote(self.listing.uuid, safe='@')}/"
        ).launch(self.win, None, None, None))
        g.add(more)

    def _row(self, title, value, link=None, copy=None):
        row = Adw.ActionRow(title=title, subtitle=value, subtitle_selectable=True)
        row.add_css_class("property")
        if link and link.startswith(("https://", "http://")):
            b = Gtk.Button(icon_name="web-browser-symbolic", valign=Gtk.Align.CENTER,
                           tooltip_text="Open in browser")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: Gtk.UriLauncher(uri=link).launch(self.win, None, None, None))
            row.add_suffix(b)
        if copy:
            b = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Copy")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: (self.get_clipboard().set(copy), self.win.toast("Copied")))
            row.add_suffix(b)
        return row

    def _actions(self, inst):
        box = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
        l = self.listing
        if inst is None and l.bundled:
            lab = Gtk.Label(label="Comes with Tuna Desktop,\nnot on this system", xalign=1,
                            justify=Gtk.Justification.RIGHT)
            lab.add_css_class("dim-label")
            box.append(lab)
            return box
        if inst is None:
            b = Gtk.Button(label="Install")
            b.add_css_class("suggested-action")
            b.add_css_class("pill")
            b.connect("clicked", lambda *_: self.win.install_listing(l))
            box.append(b)
            return box
        upd = self.win.update_for(l.uuid)
        if upd:
            b = Gtk.Button(label="Update")
            b.add_css_class("suggested-action")
            b.add_css_class("pill")
            b.connect("clicked", lambda *_: self.win.apply_update(upd))
            box.append(b)
        if inst.has_prefs and inst.loaded:
            b = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="Settings", valign=Gtk.Align.CENTER)
            b.add_css_class("circular")
            b.connect("clicked", lambda *_: self.win.open_prefs(l.uuid))
            box.append(b)
        sw = Gtk.Switch(active=inst.enabled, valign=Gtk.Align.CENTER, sensitive=inst.can_change,
                        tooltip_text="Turn on or off")
        sw.connect("notify::active", lambda s, _p: self.win.set_enabled(l.uuid, s.get_active()))
        box.append(sw)
        if not inst.is_system:
            b = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove", valign=Gtk.Align.CENTER)
            b.add_css_class("circular")
            b.connect("clicked", lambda *_: self.win.confirm_remove(l.uuid, l.name))
            box.append(b)
        return box

    def _share_popover(self):
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        l = self.listing

        def add(label, text):
            b = Gtk.Button(label=label)
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: (self.get_clipboard().set(text), pop.popdown(), self.win.toast("Copied")))
            box.append(b)

        add("Copy link to this page", f"{links.SCHEME}://extension/{l.uuid}")
        if l.git_url and l.platform != "tuna":
            add("Copy install link", links.make_install_link(l.git_url, subdir=l.git_subdir))
        pop.set_child(box)
        return pop


def listing_for_installed(inst, origins: dict) -> Listing:
    """A Listing for something installed that no source knows about."""
    o = origins.get(inst.uuid, {})
    trust = Trust.SYSTEM if inst.is_system else Trust(o.get("trust", "unknown")) if o.get("trust") else Trust.UNKNOWN
    return Listing(uuid=inst.uuid, name=inst.name, summary=inst.description.split("\n")[0],
                   description=inst.description, homepage=inst.url, git_url=o.get("git", "") or inst.url,
                   git_subdir=o.get("subdir", ""), trust=trust, source_kind=o.get("source", "local"),
                   platform=inst.platform, capabilities=[n for n, _ in inst.capabilities],
                   source_name={"git": "A git repository", "file": "A zip file", "zip": "A zip link",
                                "catalog": o.get("catalog", "A catalog")}.get(o.get("source", ""), ""))


__all__ = ["DetailsPage", "listing_for_installed", "shell_matches"]
