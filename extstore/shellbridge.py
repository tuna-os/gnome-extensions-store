# SPDX-License-Identifier: GPL-3.0-or-later
"""Talk to GNOME Shell's org.gnome.Shell.Extensions D-Bus service.

Methods used (GNOME Shell 3.36 to 49):
  ListExtensions() -> a{sa{sv}}       GetExtensionInfo(s) -> a{sv}
  GetExtensionErrors(s) -> as         EnableExtension(s) -> b
  DisableExtension(s) -> b            UninstallExtension(s) -> b
  InstallRemoteExtension(s) -> s      OpenExtensionPrefs(s, s, a{sv})
  CheckForUpdates()                   property UserExtensionsEnabled b
  signal ExtensionStateChanged(s, a{sv})

When the shell isn't running (another desktop, a test box), a small
file-system backend lists what's on disk so the app still works.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from gi.repository import Gio, GLib, GObject

from . import paths

BUS_NAME = "org.gnome.Shell.Extensions"
OBJ_PATH = "/org/gnome/Shell/Extensions"
IFACE = "org.gnome.Shell.Extensions"

# ExtensionState from GNOME Shell's misc/extensionUtils.js
STATE_ACTIVE = 1
STATE_INACTIVE = 2
STATE_ERROR = 3
STATE_OUT_OF_DATE = 4
STATE_DOWNLOADING = 5
STATE_INITIALIZED = 6
STATE_DEACTIVATING = 7
STATE_ACTIVATING = 8
STATE_UNINSTALLED = 99

TYPE_SYSTEM = 1
TYPE_PER_USER = 2


@dataclass
class Installed:
    uuid: str
    name: str
    description: str = ""
    state: int = STATE_INITIALIZED
    enabled: bool = False
    type: int = TYPE_PER_USER
    has_prefs: bool = False
    has_update: bool = False
    can_change: bool = True
    error: str = ""
    path: str = ""
    version: str = ""
    shell_versions: list[str] = field(default_factory=list)
    url: str = ""
    loaded: bool = True  # False: files are on disk but the shell hasn't read them yet
    capabilities: list[tuple[str, str]] = field(default_factory=list)  # Tuna: (name, what it allows)
    platform: str = "gnome"
    revoked: list = field(default_factory=list)  # Tuna capabilities taken back

    @property
    def is_system(self) -> bool:
        return self.type == TYPE_SYSTEM

    @property
    def status_text(self) -> str:
        if not self.loaded:
            return "Starts after you log out and back in"
        if self.state == STATE_ERROR:
            return "Error: " + (self.error or "it failed to start")
        if self.state == STATE_OUT_OF_DATE:
            return "Not compatible with this GNOME version"
        if self.state == STATE_INACTIVE and self.error:
            return self.error
        if self.has_update:
            return "Update ready, applies at next login"
        return ""

    @classmethod
    def from_info(cls, uuid: str, info: dict) -> "Installed":
        def g(k, d=None):
            v = info.get(k, d)
            return v.unpack() if isinstance(v, GLib.Variant) else v

        state = int(g("state", STATE_INITIALIZED) or 0)
        enabled = g("enabled")
        if enabled is None:
            enabled = state in (STATE_ACTIVE, STATE_ACTIVATING)
        version = g("version-name") or g("version") or ""
        return cls(
            uuid=uuid,
            name=g("name", uuid) or uuid,
            description=g("description", "") or "",
            state=state,
            enabled=bool(enabled),
            type=int(g("type", TYPE_PER_USER) or TYPE_PER_USER),
            has_prefs=bool(g("hasPrefs", False)),
            has_update=bool(g("hasUpdate", False)),
            can_change=bool(g("canChange", True)),
            error=g("error", "") or "",
            path=g("path", "") or "",
            version=str(version),
            shell_versions=list(g("shell-version", []) or []),
            url=g("url", "") or "",
        )


class ShellBridge(GObject.Object):
    """Wraps the D-Bus service and emits 'changed' when any extension moves."""

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self):
        super().__init__()
        self.proxy: Gio.DBusProxy | None = None
        self.shell_version: str | None = None
        self._settings = None
        try:
            self.proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, BUS_NAME, OBJ_PATH, IFACE, None
            )
            if self.proxy.get_name_owner() is None:
                self.proxy = None
        except GLib.Error:
            self.proxy = None
        if self.proxy is not None:
            v = self.proxy.get_cached_property("ShellVersion")
            self.shell_version = v.unpack() if v else None
            self.proxy.connect("g-signal", self._on_signal)
            self.proxy.connect("g-properties-changed", lambda *a: self.emit("changed", ""))
        if not self.shell_version:
            self.shell_version = _guess_shell_version()

    @property
    def available(self) -> bool:
        return self.proxy is not None

    def _on_signal(self, _proxy, _sender, signal, params):
        if signal in ("ExtensionStateChanged", "ExtensionStatusChanged"):
            uuid = params.unpack()[0]
            self.emit("changed", uuid)

    def _call(self, method: str, params: GLib.Variant | None = None, timeout: int = 10000):
        if self.proxy is None:
            raise GLib.Error("GNOME Shell isn't running")
        return self.proxy.call_sync(method, params, Gio.DBusCallFlags.NONE, timeout, None)

    # --- reading ---------------------------------------------------------

    def list_installed(self) -> list[Installed]:
        loaded: dict[str, Installed] = {}
        if self.proxy is not None:
            try:
                res = self._call("ListExtensions").unpack()[0]
                for uuid, info in res.items():
                    loaded[uuid] = Installed.from_info(uuid, info)
            except GLib.Error:
                pass
        enabled = set(self._enabled_list())
        # Files on disk the shell hasn't picked up yet (installed this session).
        for inst in _scan_disk(enabled):
            if inst.uuid not in loaded:
                inst.loaded = self.proxy is None
                loaded[inst.uuid] = inst
        return sorted(loaded.values(), key=lambda i: i.name.lower())

    def get(self, uuid: str) -> Installed | None:
        for inst in self.list_installed():
            if inst.uuid == uuid:
                return inst
        return None

    @property
    def user_extensions_enabled(self) -> bool:
        if self.proxy is not None:
            v = self.proxy.get_cached_property("UserExtensionsEnabled")
            if v is not None:
                return v.unpack()
        s = self._shell_settings()
        return not s.get_boolean("disable-user-extensions") if s and _has_key(s, "disable-user-extensions") else True

    def set_user_extensions_enabled(self, value: bool) -> None:
        if self.proxy is not None:
            try:
                self.proxy.call_sync(
                    "org.freedesktop.DBus.Properties.Set",
                    GLib.Variant("(ssv)", (IFACE, "UserExtensionsEnabled", GLib.Variant("b", value))),
                    Gio.DBusCallFlags.NONE, 5000, None,
                )
                return
            except GLib.Error:
                pass
        s = self._shell_settings()
        if s and _has_key(s, "disable-user-extensions"):
            s.set_boolean("disable-user-extensions", not value)

    # --- changing --------------------------------------------------------

    def set_enabled(self, uuid: str, enabled: bool) -> None:
        ok = False
        if self.proxy is not None:
            try:
                method = "EnableExtension" if enabled else "DisableExtension"
                ok = self._call(method, GLib.Variant("(s)", (uuid,))).unpack()[0]
            except GLib.Error:
                ok = False
        if not ok:
            # The shell refuses for extensions it hasn't loaded yet; write
            # the setting it reads at startup instead, like gnome-extensions does.
            self._edit_list("enabled-extensions", uuid, add=enabled)
            self._edit_list("disabled-extensions", uuid, add=not enabled)
        self.emit("changed", uuid)

    def uninstall(self, uuid: str) -> None:
        from . import installer

        done = False
        if self.proxy is not None:
            try:
                done = self._call("UninstallExtension", GLib.Variant("(s)", (uuid,))).unpack()[0]
            except GLib.Error:
                done = False
        installer.remove_files(uuid)  # also clears anything staged for next login
        if not done:
            self._edit_list("enabled-extensions", uuid, add=False)
        installer.forget_origin(uuid)
        self.emit("changed", uuid)

    def install_from_ego(self, uuid: str, callback) -> None:
        """Ask the shell to install from extensions.gnome.org. The shell shows
        its own confirmation and loads the extension straight away."""
        if self.proxy is None:
            callback(None, RuntimeError("GNOME Shell isn't running, so it can't install from extensions.gnome.org."))
            return

        def done(proxy, res):
            try:
                result = proxy.call_finish(res).unpack()[0]
                callback(result, None)
            except GLib.Error as e:
                callback(None, e)

        # The shell waits for the user to answer its dialog, so no timeout.
        self.proxy.call("InstallRemoteExtension", GLib.Variant("(s)", (uuid,)),
                        Gio.DBusCallFlags.NONE, GLib.MAXINT, None, done)

    def open_prefs(self, uuid: str, parent_handle: str = "") -> None:
        if self.proxy is None:
            raise GLib.Error("GNOME Shell isn't running")
        try:
            self._call("OpenExtensionPrefs", GLib.Variant("(ssa{sv})", (uuid, parent_handle, {})))
        except GLib.Error:
            self._call("LaunchExtensionPrefs", GLib.Variant("(s)", (uuid,)))

    def check_for_updates(self) -> None:
        if self.proxy is not None:
            try:
                self._call("CheckForUpdates", None, 60000)
            except GLib.Error:
                pass

    def errors(self, uuid: str) -> list[str]:
        if self.proxy is None:
            return []
        try:
            return list(self._call("GetExtensionErrors", GLib.Variant("(s)", (uuid,))).unpack()[0])
        except GLib.Error:
            return []

    # --- settings fallback ----------------------------------------------

    def _shell_settings(self):
        if self._settings is not None:
            return self._settings
        source = Gio.SettingsSchemaSource.get_default()
        if source is None:
            return None
        # Inside Flatpak the host's org.gnome.shell schema isn't visible, so the
        # app ships a two-key copy at the same dconf path.
        for schema_id in ("org.gnome.shell", "org.tunaos.ExtensionsStore.ShellKeys"):
            schema = source.lookup(schema_id, True)
            if schema is not None:
                self._settings = Gio.Settings.new_full(schema, None, "/org/gnome/shell/")
                return self._settings
        return None

    def _enabled_list(self) -> list[str]:
        s = self._shell_settings()
        if s is None or not _has_key(s, "enabled-extensions"):
            return []
        return list(s.get_strv("enabled-extensions"))

    def _edit_list(self, key: str, uuid: str, add: bool) -> None:
        s = self._shell_settings()
        if s is None or not _has_key(s, key):
            if key == "enabled-extensions" and add:
                raise RuntimeError("Couldn't reach GNOME's settings to turn the extension on.")
            return
        items = list(s.get_strv(key))
        if add and uuid not in items:
            items.append(uuid)
        elif not add and uuid in items:
            items.remove(uuid)
        else:
            return
        s.set_strv(key, items)


def _has_key(settings, key: str) -> bool:
    return settings.props.settings_schema.has_key(key)


def _scan_disk(enabled: set[str]) -> list[Installed]:
    out = []
    dirs = [(paths.user_extensions_dir(), TYPE_PER_USER)] + [(d, TYPE_SYSTEM) for d in paths.system_extension_dirs()]
    seen = set()
    for base, typ in dirs:
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            meta_p = d / "metadata.json"
            if d.name.startswith(".") or d.name in seen or not meta_p.exists():
                continue
            try:
                meta = json.loads(meta_p.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            seen.add(d.name)
            sv = meta.get("shell-version")
            out.append(Installed(
                uuid=d.name,
                name=str(meta.get("name", d.name)),
                description=str(meta.get("description", "")),
                enabled=d.name in enabled,
                state=STATE_ACTIVE if d.name in enabled else STATE_INITIALIZED,
                type=typ,
                has_prefs=(d / "prefs.js").exists(),
                path=str(d),
                version=str(meta.get("version-name") or meta.get("version") or ""),
                shell_versions=[str(v) for v in sv] if isinstance(sv, list) else [],
                url=str(meta.get("url", "")),
            ))
    return out


def _guess_shell_version() -> str | None:
    import os
    import re
    import subprocess

    env = os.environ.get("EXTSTORE_SHELL_VERSION")
    if env:
        return env
    cmd = ["gnome-shell", "--version"]
    if paths.in_flatpak():
        return None  # can't run host programs; extension lists still work
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+(?:\.\w+)*)", out)
    return m.group(1) if m else None
