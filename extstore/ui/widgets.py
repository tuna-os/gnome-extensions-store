# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable widgets: remote images, extension tiles, the screenshot
carousel and the trust badge."""

from __future__ import annotations

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .. import net
from ..model import Listing, Trust

_textures: dict[str, Gdk.Texture] = {}
_waiting: dict[str, list] = {}


def load_texture(url: str, callback) -> None:
    """callback(texture or None) on the main loop; shared cache."""
    if not url:
        callback(None)
        return
    if url in _textures:
        callback(_textures[url])
        return
    if url in _waiting:
        _waiting[url].append(callback)
        return
    _waiting[url] = [callback]

    def done(data, err):
        tex = None
        if data and not err:
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                _textures[url] = tex
            except GLib.Error:
                tex = None
        for cb in _waiting.pop(url, []):
            cb(tex)

    net.run_async(net.fetch_cached, done, url, max_age=7 * 24 * 3600)


class RemoteIcon(Gtk.Stack):
    """An extension icon with a puzzle-piece fallback."""

    def __init__(self, url: str = "", size: int = 48):
        super().__init__()
        self.set_size_request(size, size)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.fallback = Gtk.Image(icon_name="application-x-addon-symbolic", pixel_size=size // 2)
        self.fallback.add_css_class("extension-icon-fallback")
        frame = Gtk.Frame(child=self.fallback)
        frame.add_css_class("extension-icon-frame")
        # Gtk.Image, not Picture: a Picture asks for the file's own width and
        # would make loaded icons wider than the fallback.
        self.picture = Gtk.Image(pixel_size=size)
        self.add_named(frame, "fallback")
        self.add_named(self.picture, "picture")
        self.set_visible_child_name("fallback")
        self.set_url(url)

    def set_url(self, url: str):
        if not url:
            self.set_visible_child_name("fallback")
            return

        def got(tex):
            if tex is not None:
                self.picture.set_from_paintable(tex)
                self.set_visible_child_name("picture")

        load_texture(url, got)


class TrustBadge(Gtk.Label):
    def __init__(self, trust: Trust, short: bool = False):
        text = {Trust.EGO: "Reviewed", Trust.CATALOG: "Reviewed", Trust.UNREVIEWED: "Not reviewed",
                Trust.SYSTEM: "System", Trust.UNKNOWN: "Unknown origin"}[trust] if short else trust.label
        super().__init__(label=text, xalign=0)
        self.add_css_class("trust-badge")
        self.add_css_class(trust.css_class)
        self.set_tooltip_text(trust.label)


class ExtensionTile(Gtk.Button):
    """A card in the Explore grids."""

    def __init__(self, listing: Listing, compatible: bool = True, installed: bool = False):
        super().__init__()
        self.listing = listing
        self.add_css_class("card")
        self.add_css_class("extension-tile")
        self.set_size_request(300, -1)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        box.append(RemoteIcon(listing.icon, 56))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER, hexpand=True)
        title = Gtk.Label(label=listing.name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        title.add_css_class("heading")
        text.append(title)
        summary = Gtk.Label(label=listing.summary or listing.description[:120], xalign=0, wrap=True,
                            lines=2, ellipsize=Pango.EllipsizeMode.END, max_width_chars=34)
        summary.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        summary.add_css_class("dim-label")
        summary.add_css_class("caption")
        text.append(summary)
        meta = Gtk.Box(spacing=6)
        meta.append(TrustBadge(listing.trust, short=True))
        if installed:
            lab = Gtk.Label(label="Installed")
            lab.add_css_class("trust-badge")
            lab.add_css_class("accent")
            meta.append(lab)
        elif not compatible:
            lab = Gtk.Label(label="Not for your GNOME version")
            lab.add_css_class("trust-badge")
            lab.add_css_class("dim-label")
            meta.append(lab)
        text.append(meta)
        box.append(text)
        self.set_child(box)
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{listing.name}. {listing.summary}"])


class BannerTile(Gtk.Button):
    """A wide featured card with a screenshot behind the title."""

    def __init__(self, listing: Listing):
        super().__init__()
        self.listing = listing
        self.add_css_class("card")
        self.add_css_class("banner-tile")
        overlay = Gtk.Overlay()
        pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True, height_request=220, hexpand=True)
        pic.add_css_class("banner-picture")
        overlay.set_child(pic)
        if listing.screenshots:
            load_texture(listing.screenshots[0].url, lambda t: t and pic.set_paintable(t))
        shade = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.END, spacing=2)
        shade.add_css_class("banner-shade")
        t = Gtk.Label(label=listing.name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        t.add_css_class("title-2")
        s = Gtk.Label(label=listing.summary, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        shade.append(t)
        shade.append(s)
        overlay.add_overlay(shade)
        self.set_child(overlay)


class ScreenshotCarousel(Gtk.Box):
    """Screenshots with arrows, dots and captions. Click opens full size."""

    def __init__(self, screenshots):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.shots = screenshots
        self.add_css_class("screenshot-carousel")
        overlay = Gtk.Overlay()
        self.carousel = Adw.Carousel(allow_scroll_wheel=False, spacing=12, height_request=340, hexpand=True)
        overlay.set_child(self.carousel)
        self.caption = Gtk.Label(xalign=0.5, wrap=True)
        self.caption.add_css_class("dim-label")
        for shot in screenshots:
            pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, hexpand=True, vexpand=True)
            pic.set_alternative_text(shot.caption or "Screenshot")
            stack = Gtk.Stack(hexpand=True)
            spinner = Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                                  width_request=32, height_request=32)
            stack.add_named(spinner, "loading")
            stack.add_named(pic, "pic")
            failed = Gtk.Label(label="Couldn't load this screenshot")
            failed.add_css_class("dim-label")
            stack.add_named(failed, "failed")

            def got(tex, pic=pic, stack=stack):
                if tex is None:
                    stack.set_visible_child_name("failed")
                else:
                    pic.set_paintable(tex)
                    stack.set_visible_child_name("pic")

            load_texture(shot.url, got)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, s=shot: self._open_full(s))
            stack.add_controller(click)
            self.carousel.append(stack)

        if len(screenshots) > 1:
            for icon, delta, align in (("go-previous-symbolic", -1, Gtk.Align.START),
                                       ("go-next-symbolic", 1, Gtk.Align.END)):
                b = Gtk.Button(icon_name=icon, halign=align, valign=Gtk.Align.CENTER,
                               margin_start=8, margin_end=8)
                b.add_css_class("circular")
                b.add_css_class("osd")
                b.set_tooltip_text("Previous screenshot" if delta < 0 else "Next screenshot")
                b.connect("clicked", lambda _b, d=delta: self._step(d))
                overlay.add_overlay(b)
        self.append(overlay)
        if len(screenshots) > 1:
            self.append(Adw.CarouselIndicatorDots(carousel=self.carousel))
        self.append(self.caption)
        self.carousel.connect("page-changed", self._on_page)
        self._on_page(self.carousel, 0)

    def _step(self, d):
        n = self.carousel.get_n_pages()
        if not n:
            return
        i = (round(self.carousel.get_position()) + d) % n
        self.carousel.scroll_to(self.carousel.get_nth_page(i), True)

    def _on_page(self, _c, index):
        if 0 <= index < len(self.shots):
            self.caption.set_label(self.shots[index].caption)
            self.caption.set_visible(bool(self.shots[index].caption))

    def _open_full(self, shot):
        win = self.get_root()
        dialog = Adw.Window(transient_for=win, modal=True, default_width=1100, default_height=760,
                            title=shot.caption or "Screenshot")
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
        load_texture(shot.url, lambda t: t and pic.set_paintable(t))
        view.set_content(pic)
        dialog.set_content(view)
        dialog.present()


def status_page(icon: str, title: str, description: str = "", child=None) -> Adw.StatusPage:
    sp = Adw.StatusPage(icon_name=icon, title=title, description=description)
    if child is not None:
        sp.set_child(child)
    return sp


def loading_page(text: str = "Loading…") -> Gtk.Widget:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER,
                  halign=Gtk.Align.CENTER, vexpand=True)
    sp = Gtk.Spinner(spinning=True, width_request=32, height_request=32)
    box.append(sp)
    lab = Gtk.Label(label=text)
    lab.add_css_class("dim-label")
    box.append(lab)
    return box


def flowbox() -> Gtk.FlowBox:
    fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=1,
                     max_children_per_line=3, column_spacing=12, row_spacing=12, valign=Gtk.Align.START)
    return fb


CSS = """
.extension-tile { padding: 0; }
.extension-icon-frame { border-radius: 12px; background: alpha(@accent_bg_color, 0.12); }
.extension-icon-fallback { color: @accent_color; }
.trust-badge { font-size: 0.8em; font-weight: 600; padding: 1px 8px; border-radius: 99px;
               background: alpha(currentColor, 0.12); }
.banner-tile { padding: 0; border-radius: 12px; }
.banner-tile picture { border-radius: 12px; background: alpha(@accent_bg_color, 0.25); }
.banner-shade { padding: 18px 20px; color: white; border-radius: 0 0 12px 12px;
                background: linear-gradient(to bottom, transparent, rgba(0,0,0,0.72)); }
.screenshot-carousel picture { border-radius: 8px; }
.section-title { margin-top: 18px; }
.warning-box { padding: 12px 14px; border-radius: 12px; background: alpha(@warning_bg_color, 0.16); }
.code-findings label { font-size: 0.92em; }
"""
