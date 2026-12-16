#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Take the README screenshots from the real app, with live data.

    python3 tools/screenshots.py [--out docs/screenshots] [--only 01-explore,...]

The app runs against the published catalog and extensions.gnome.org, with a
stand-in for GNOME Shell (tests/fake_shell.py) that lists a few real
extensions installed from extensions.gnome.org and this catalog into a
throwaway home. Nothing on your machine is read or changed.

Needs Xvfb, dbus-run-session, PyGObject, GTK 4.14+ and libadwaita 1.5+. It
starts those itself; run it as is, with network access.

Each screen is written twice: light style to OUT/NAME.png and dark style to
OUT/dark/NAME.png. A screen that can't be taken (a source is down) makes the
script exit non-zero without touching the files it already has.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Real extensions to show as installed: (uuid, enabled). Fetched from
# extensions.gnome.org; one that has gone away is skipped.
INSTALLED = [
    ("dash-to-dock@micxgx.gmail.com", True),
    ("blur-my-shell@aunetx", True),
    ("appindicatorsupport@rgcjonas.gmail.com", True),
    ("caffeine@patapon.info", False),
    ("just-perfection-desktop@just-perfection", True),
]
# Shipped with the OS in the screenshots: shown as part of the system.
SYSTEM = ["places-menu@gnome-shell-extensions.gcampax.github.com"]
# Shown on the details page (reviewed, from the catalog) and as the
# not-reviewed example for the link, warning and submit screens.
DETAILS_UUID = "pop-shell@system76.com"
UNREVIEWED_GIT = "https://github.com/aunetx/blur-my-shell"
UNREVIEWED_REF = "v69"
# A repository that runs as it is (no build step), for the submit screen.
SUBMIT_GIT = "https://github.com/Tudmotu/gnome-shell-extension-clipboard-indicator"
SUBMIT_REF = "v73"
SHELL_VERSION = "48.2"

# Tuna Desktop's own extensions: the manifests of the ones that ship with it,
# read live from its repository and shown as part of the system.
TUNA_MANIFESTS_API = "https://api.github.com/repos/tuna-os/tuna-desktop/contents/share/tuna/extensions"
TUNA_DETAILS_ID = "org.tuna.extensions.Tailscale"
TUNA_NAMES = ["01-explore", "02-details", "05-installed"]

NAMES = ["01-explore", "02-details", "03-details-unreviewed", "04-confirm-unreviewed",
         "05-installed", "06-search", "07-all", "08-link-review", "09-submit"]


def reexec_in_session() -> None:
    """Run again under Xvfb and a private D-Bus session, so the fake shell
    and the app have a display and a bus of their own."""
    if os.environ.get("EXTSTORE_SHOTS_INNER"):
        return
    for tool in ("xvfb-run", "dbus-run-session"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is needed to take screenshots.")
    env = dict(os.environ, EXTSTORE_SHOTS_INNER="1", GDK_BACKEND="x11", GSK_RENDERER="cairo",
               LIBGL_ALWAYS_SOFTWARE="1", NO_AT_BRIDGE="1", GTK_USE_PORTAL="0",
               GDK_DEBUG="no-portals", ADW_DISABLE_PORTAL="1")
    os.execvpe("xvfb-run", ["xvfb-run", "-a", "-s", "-screen 0 1400x1000x24",
                            "dbus-run-session", "--", sys.executable, *sys.argv], env)


def prepare_home(tmp: Path) -> dict[str, str]:
    env = {
        "HOME": str(tmp / "home"),
        "XDG_DATA_HOME": str(tmp / "data"),
        "XDG_CACHE_HOME": str(tmp / "cache"),
        "XDG_CONFIG_HOME": str(tmp / "config"),
        "EXTSTORE_SHELL_DATA_HOME": str(tmp / "shell"),
        "EXTSTORE_CONFIG_DIRS": str(tmp / "etc"),
        "FAKE_SHELL_SYSTEM_DIR": str(tmp / "system-extensions"),
        "TUNA_SYSTEM_SHARE": str(tmp / "system-share"),
        "XDG_DATA_DIRS": f"{tmp / 'system-share'}:/usr/share" if os.environ.get("EXTSTORE_SHOTS_DESKTOP") == "tuna"
        else os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share"),
        "EXTSTORE_DESKTOP": os.environ.get("EXTSTORE_SHOTS_DESKTOP", "gnome"),
        "FAKE_SHELL_VERSION": SHELL_VERSION,
        "GSETTINGS_BACKEND": "memory",
        "LANG": "C.UTF-8",
    }
    for v in env.values():
        if v.startswith(str(tmp)):
            Path(v).mkdir(parents=True, exist_ok=True)
    return env


def seed_tuna(env: dict[str, str]) -> list[str]:
    """Put Tuna's real manifests where a Tuna system keeps them. Returns the
    ids to show as running."""
    import json
    import urllib.request
    sys.path.insert(0, str(ROOT))
    from extstore import net, tuna

    dest = Path(env["TUNA_SYSTEM_SHARE"]) / "tuna" / "extensions"
    dest.mkdir(parents=True, exist_ok=True)
    for item in net.fetch_json(TUNA_MANIFESTS_API):
        if item.get("name", "").endswith(".toml") and item.get("download_url"):
            (dest / item["name"]).write_bytes(net.fetch_bytes(item["download_url"]))
    return [m.id for m, _o, _p in tuna.scan_installed()][:4]


def seed_extensions(env: dict[str, str]) -> list[str]:
    """Install real extensions the way the app does without a running shell.
    Returns the uuids that ended up enabled."""
    sys.path.insert(0, str(ROOT))
    from extstore import installer, net
    from extstore.sources import ego

    enabled: list[str] = []
    major = SHELL_VERSION.split(".")[0]
    for uuid, on in INSTALLED + [(u, True) for u in SYSTEM]:
        url = f"{ego.BASE}/download-extension/{uuid}.shell-extension.zip?shell_version={major}"
        try:
            zpath = net.download_to_file(url, suffix=".zip")
        except net.NetError as e:
            print(f"skipping {uuid}: {e}", file=sys.stderr)
            continue
        try:
            if uuid in SYSTEM:
                # Unpack where the stand-in shell reports system extensions.
                import zipfile
                dest = Path(env["FAKE_SHELL_SYSTEM_DIR"]) / uuid
                with zipfile.ZipFile(zpath) as zf:
                    zf.extractall(dest)
            else:
                installer.install_zip(zpath, shell_version=SHELL_VERSION, expect_uuid=uuid)
                installer.save_origin(uuid, {"source": "ego", "trust": "ego", "version": ""})
        except installer.InstallError as e:
            print(f"skipping {uuid}: {e}", file=sys.stderr)
            continue
        finally:
            zpath.unlink(missing_ok=True)
        if on:
            enabled.append(uuid)
    return enabled


# --- the app, driven --------------------------------------------------------

def main_inner(a) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="extstore-shots-"))
    env = prepare_home(tmp)
    os.environ.update(env)
    fake = None
    try:
        tuna_mode = env["EXTSTORE_DESKTOP"] == "tuna"
        enabled = seed_tuna(env) if tuna_mode else seed_extensions(env)
        if not enabled:
            print("Couldn't fetch any extensions to show.", file=sys.stderr)
            return 1
        os.environ["FAKE_TUNA_ENABLED" if tuna_mode else "FAKE_SHELL_ENABLED"] = __import__("json").dumps(enabled)
        fake = subprocess.Popen([sys.executable, str(ROOT / "tests" / ("fake_tuna_shell.py" if tuna_mode
                                                                       else "fake_shell.py"))],
                                stdout=subprocess.PIPE, text=True, env=os.environ)
        if "ready" not in (fake.stdout.readline() or ""):
            print("The stand-in GNOME Shell didn't start.", file=sys.stderr)
            return 1
        return Shooter(a, tmp).run()
    finally:
        if fake:
            fake.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


class Shooter:
    def __init__(self, a, tmp: Path):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, GLib, Gtk
        sys.path.insert(0, str(ROOT))
        from extstore import net
        from extstore.app import StoreApp

        self.Adw, self.GLib, self.Gtk, self.net = Adw, GLib, Gtk, net
        self.a, self.tmp = a, tmp
        self.out = Path(a.out)
        self.only = [n for n in a.only.split(",") if n] or (TUNA_NAMES if a.desktop == "tuna" else NAMES)
        self.stage = tmp / "stage"
        self.failed: list[str] = []
        self.inflight = 0
        real = net.run_async

        def counted(fn, callback=None, *args, **kwargs):
            self.inflight += 1

            def cb(res, err):
                self.inflight -= 1
                if callback:
                    callback(res, err)

            return real(fn, cb, *args, **kwargs)

        net.run_async = counted
        self.app = StoreApp()
        self.app.connect("startup", self._startup)
        self.rc = 0

    def run(self) -> int:
        self.app.run([sys.argv[0]])
        return 1 if self.failed else self.rc

    # -- helpers --

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        ctx = self.GLib.MainContext.default()
        while time.monotonic() < end:
            while ctx.pending():
                ctx.iteration(False)
            time.sleep(0.01)

    def settle(self, quiet: float = 1.5, timeout: float = 60) -> None:
        """Wait until nothing is loading (pages, icons, screenshots) and the
        window has been still for a moment."""
        end = time.monotonic() + timeout
        still = None
        while time.monotonic() < end:
            self.pump(0.1)
            if self.inflight == 0:
                still = still or time.monotonic()
                if time.monotonic() - still >= quiet:
                    return
            else:
                still = None
        raise TimeoutError("the app was still loading")

    def wait_for(self, cond, what: str, timeout: float = 90) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(0.1)
            if cond():
                return
        raise TimeoutError(f"timed out waiting for {what}")

    def shot(self, name: str, scheme) -> None:
        win = self.win
        self.pump(0.4)
        w, h = win.get_width(), win.get_height()
        paintable = self.Gtk.WidgetPaintable.new(win)
        snap = self.Gtk.Snapshot()
        paintable.snapshot(snap, w, h)
        node = snap.to_node()
        tex = win.get_native().get_renderer().render_texture(node, None)
        dark = scheme == self.Adw.ColorScheme.FORCE_DARK
        dest = self.stage / ("dark" if dark else "") / f"{name}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not tex.save_to_png(str(dest)):
            raise RuntimeError("couldn't write the PNG")
        print(f"took {'dark/' if dark else ''}{name}")

    # -- screens --

    def _startup(self, app) -> None:
        # The command-line handler creates and shows the window after startup.
        self.GLib.timeout_add(1000, self._start)

    def _start(self) -> bool:
        self.win = self.app.window()
        try:
            self._all()
        except Exception as e:  # noqa: BLE001
            print(f"failed: {e}", file=sys.stderr)
            self.rc = 1
        else:
            if not self.failed:
                self._publish()
        self.app.quit()
        return False

    def _all(self) -> None:
        win, Adw = self.win, self.Adw
        self.wait_for(lambda: win.explore.get_visible_child_name() == "home", "the Explore page")
        self.settle()
        if win.banner.get_revealed():
            raise RuntimeError("a source couldn't be loaded: " + win.banner.get_title())
        sm = Adw.StyleManager.get_default()
        for scheme in (Adw.ColorScheme.FORCE_LIGHT, Adw.ColorScheme.FORCE_DARK):
            sm.set_color_scheme(scheme)
            self.pump(0.5)
            for name in self.only:
                try:
                    getattr(self, "s_" + name.split("-", 1)[0])(name, scheme)
                except Exception as e:  # noqa: BLE001
                    print(f"{name}: {e}", file=sys.stderr)
                    self.failed.append(name)
                    self._home()

    def _home(self) -> None:
        win = self.win
        while win.nav.get_visible_page().get_tag() != "root" and win.nav.pop():
            self.pump(0.3)
        for d in (win.get_visible_dialog(),) if hasattr(win, "get_visible_dialog") else ():
            if d:
                d.force_close()
        win.search_entry.set_text("")
        win.search_btn.set_active(False)
        win.view_stack.set_visible_child_name("explore")
        win.explore.set_visible_child_name("home")
        self.pump(0.6)

    def _listing(self, uuid):
        l = self.win.store.find(uuid)
        if l is None:
            raise RuntimeError(f"{uuid} isn't in the catalog or on extensions.gnome.org")
        return l

    def s_01(self, name, scheme):
        self._home()
        self.shot(name, scheme)

    def s_02(self, name, scheme):
        self._home()
        if self.a.desktop == "tuna":
            from extstore import installer
            inst = self.win.installed[TUNA_DETAILS_ID]
            self.win.show_details(self.win._listing_for(inst, installer.load_origins()))
        else:
            self.win.show_details(self._listing(DETAILS_UUID))
        self.settle()
        self.shot(name, scheme)
        self._home()

    def s_03(self, name, scheme):
        self._home()
        from extstore.model import Trust
        l = self._listing(DETAILS_UUID)
        l.trust = Trust.UNREVIEWED
        self.win.show_details(l)
        self.settle()
        self.shot(name, scheme)
        self._home()

    def s_04(self, name, scheme):
        self._home()
        from extstore.model import Trust
        l = self._listing(DETAILS_UUID)
        l.trust = Trust.UNREVIEWED
        self.win.show_details(l)
        self.settle()
        self.win.install_listing(l)  # asks first
        self.pump(1.0)
        self.shot(name, scheme)
        self._home()

    def s_05(self, name, scheme):
        self._home()
        self.win.view_stack.set_visible_child_name("installed")
        self.settle()
        self.shot(name, scheme)
        self._home()

    def s_06(self, name, scheme):
        self._home()
        self.win.search_btn.set_active(True)
        self.win.search_entry.set_text("blur")
        self.wait_for(lambda: self.win.explore.get_visible_child_name() == "search", "search")
        self.settle(quiet=2.5)
        self.shot(name, scheme)
        self._home()

    def s_07(self, name, scheme):
        """Explore scrolled down to the list of every extensions.gnome.org
        extension."""
        self._home()
        from gi.repository import Graphene
        win = self.win
        if win.all_section is None:
            raise RuntimeError("the list of all extensions.gnome.org extensions isn't there")
        content = win.explore_content.get_child().get_child()
        ok, pt = win.all_section.compute_point(content, Graphene.Point())
        if not ok:
            raise RuntimeError("couldn't find the list of all extensions")
        win.explore_content.get_vadjustment().set_value(max(pt.y - 12, 0))
        self.settle()
        self.shot(name, scheme)
        win.explore_content.get_vadjustment().set_value(0)
        self._home()

    def s_08(self, name, scheme):
        self._home()
        self.win.show_link_install(UNREVIEWED_GIT, UNREVIEWED_REF)
        dlg = self.win.get_visible_dialog()
        self.wait_for(lambda: dlg.stack.get_visible_child_name() == "review", "the link review", 120)
        self.settle()
        self.shot(name, scheme)
        self._home()

    def s_09(self, name, scheme):
        self._home()
        from extstore.ui import dialogs
        d = dialogs.SubmitDialog(self.win)
        d.present(self.win)
        d.url.set_text(SUBMIT_GIT)
        d.ref.set_text(SUBMIT_REF)
        d._check()
        self.wait_for(lambda: d.stack.get_visible_child_name() == "result", "the submit checks", 120)
        self.settle()
        self.shot(name, scheme)
        self._home()

    # -- publish --

    def _publish(self) -> None:
        """Replace the screenshots only once every screen was taken."""
        for p in self.stage.rglob("*.png"):
            dest = self.out / p.relative_to(self.stage)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest)
        print(f"wrote screenshots to {self.out}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(ROOT / "docs" / "screenshots"))
    ap.add_argument("--desktop", choices=["gnome", "tuna"], default="gnome",
                    help="which desktop's store to shoot; tuna writes OUT/tuna/")
    ap.add_argument("--only", default="", help="comma-separated screen names, e.g. 01-explore,05-installed")
    a = ap.parse_args()
    if a.desktop == "tuna" and a.out == str(ROOT / "docs" / "screenshots"):
        a.out = str(ROOT / "docs" / "screenshots" / "tuna")
    os.environ["EXTSTORE_SHOTS_DESKTOP"] = a.desktop
    reexec_in_session()
    if os.environ.get("EXTSTORE_SHOTS_DEBUG"):
        import faulthandler
        faulthandler.dump_traceback_later(int(os.environ["EXTSTORE_SHOTS_DEBUG"]), exit=True)
    return main_inner(a)


if __name__ == "__main__":
    sys.exit(main())
