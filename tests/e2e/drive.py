"""Runs inside the installed Flatpak, against a real GNOME Shell.

`install` puts a sample extension in place through the app. A Wayland shell only
loads new extensions at login, so `verify` runs in a second session: it uses the
switches on the app's Installed page and checks what the shell reports.
"""
import json
import os
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(1, "/app/share/gnome-extensions-store")

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Graphene, Gtk  # noqa: E402

from extstore import paths  # noqa: E402
from extstore.app import StoreApp  # noqa: E402
from extstore.ui import dialogs  # noqa: E402

paths.link_host_dconf()  # what main() does

UUID = "hello@extstore.example"
OTHER = "already-on@extstore.example"  # enabled before the app ran
NAME = "Hello Panel"
ACTIVE, INACTIVE = 1, 2
WORK = Path(os.environ["E2E_DIR"])
PREFS_MARK = WORK / "prefs-opened"  # written by the sample's prefs.js in the shell's session


def pump(seconds: float):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.01)


def wait(what: str, cond, timeout: float = 20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            print(f"ok: {what}", flush=True)
            return
        pump(0.2)
    raise AssertionError(f"timed out: {what}")


def info(win) -> dict:
    return win.shell._call("GetExtensionInfo", GLib.Variant("(s)", (UUID,))).unpack()[0]


def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child:
        yield from walk(child)
        child = child.get_next_sibling()


def switch_for(win) -> Gtk.Switch | None:
    for w in walk(win):
        if isinstance(w, Adw.ActionRow) and w.get_title() == NAME:
            return next((c for c in walk(w) if isinstance(c, Gtk.Switch)), None)
    return None


def screenshot(win, name: str):
    paintable = Gtk.WidgetPaintable.new(win)
    width, height = win.get_width(), win.get_height()
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, width, height)
    texture = win.get_native().get_renderer().render_texture(
        snap.to_node(), Graphene.Rect().init(0, 0, width, height))
    texture.save_to_png(str(WORK / name))


def make_zip(shell_major: str) -> Path:
    src = WORK / "hello-extension"
    out = WORK / "hello.zip"
    with zipfile.ZipFile(out, "w") as zf:
        for f in sorted(src.rglob("*")):
            if f.name == "metadata.json":
                meta = json.loads(f.read_text())
                meta["shell-version"] = [shell_major]
                zf.writestr("metadata.json", json.dumps(meta))
            elif f.name == "prefs.js":
                code = f.read_text().replace("fillPreferencesWindow(window) {", "fillPreferencesWindow(window) {\n"
                    f"        GLib.file_set_contents('{PREFS_MARK}', 'opened');", 1)
                assert "file_set_contents" in code, "the sample's prefs.js changed"
                zf.writestr("prefs.js", "import GLib from 'gi://GLib';\n" + code)
            elif f.is_file():
                zf.write(f, f.relative_to(src))
    return out


def keeps_other(win):
    assert OTHER in win.shell._enabled_list(), f"another extension was turned off: {win.shell._enabled_list()}"


def install(win):
    keeps_other(win)
    major = win.shell.shell_version.split(".")[0]
    res = win.store.install_file(make_zip(major), set())
    assert res.uuid == UUID, res
    win.shell.set_enabled(UUID, True)
    wait("the app lists it as installed and enabled",
         lambda: any(i.uuid == UUID and i.enabled for i in win.shell.list_installed()))
    pump(3)  # the write has to survive the reply from dconf, not only be pending
    assert any(i.uuid == UUID and i.enabled for i in win.shell.list_installed()), "enabled state was lost"
    keeps_other(win)


def verify(win):
    wait("GNOME Shell loaded and started it", lambda: info(win).get("state") == ACTIVE)
    win.view_stack.set_visible_child_name("installed")
    win.refresh_installed()
    wait("the Installed page shows its switch, on",
         lambda: (s := switch_for(win)) is not None and s.get_active())
    switch_for(win).set_active(False)
    wait("switching it off stops it in the shell", lambda: info(win).get("state") == INACTIVE)
    pump(1)
    switch_for(win).set_active(True)
    wait("switching it on starts it again", lambda: info(win).get("state") == ACTIVE)
    assert not win.shell.errors(UUID), win.shell.errors(UUID)
    # The Settings button has to open the extension's own preferences.
    row_button = lambda: next((c for w in walk(win) if isinstance(w, Adw.ActionRow) and w.get_title() == NAME
                               for c in walk(w) if isinstance(c, Gtk.Button)
                               and c.get_tooltip_text() == "Settings"), None)
    wait("the extension's row has a Settings button", lambda: row_button() is not None)
    row_button().emit("clicked")
    wait("its preferences window opened", lambda: PREFS_MARK.exists(), 30)
    pump(2)
    screenshot(win, "installed.png")
    target = int(win.shell.shell_version.split(".")[0]) + 1
    dialog = dialogs.UpgradeDialog(win)
    dialog.present(win)
    wait("the upgrade check reports the extension as not ready",
         lambda: dialog.summary.get_title() == f"0 of 1 ready for GNOME {target}", 60)
    port = dialogs.PortDialog(win, win.shell.get(UUID), target)
    port.present(win)
    wait("Port sets up a folder for an agent", lambda: port.folder and (port.folder / "TASK.md").exists())
    pump(1)
    screenshot(win, "port.png")
    port.force_close()
    dialog.force_close()
    win.shell.uninstall(UUID)
    wait("removing it takes it out of the app",
         lambda: all(i.uuid != UUID for i in win.shell.list_installed()))
    keeps_other(win)
    print("ok: the extension that was already enabled still is")


def main() -> int:
    phase = sys.argv[1]
    app = StoreApp()
    result = []

    def go():
        try:
            win = app.get_active_window()
            assert win is not None, "no window"
            assert win.shell.available, "the app can't reach GNOME Shell"
            print(f"GNOME Shell {win.shell.shell_version}")
            {"install": install, "verify": verify}[phase](win)
            result.append(0)
        except BaseException:
            import traceback
            traceback.print_exc()
            result.append(1)
        app.quit()
        return False

    app.connect("startup", lambda *_: GLib.timeout_add_seconds(5, go))
    app.run(["gnome-extensions-store"])
    return result[0] if result else 1


if __name__ == "__main__":
    sys.exit(main())
