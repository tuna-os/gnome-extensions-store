# SPDX-License-Identifier: GPL-3.0-or-later
"""The Tuna Desktop counterpart of shellbridge.ShellBridge, with the same
methods and "changed" signal so the window doesn't care which desktop it's on.

Tuna's shell serves org.tuna.Shell.Extensions on the session bus:
  List() -> s (JSON)   Restart(s)   Reload()   signal Changed()
Which extensions run is the setting org.tuna.shell.extensions
enabled-extensions; the shell watches it, so turning one on or off is a
settings write. Installing is unpacking into ~/.local/share/tuna/extensions
and asking the shell to Reload. Without a running shell the extensions on
disk are still listed and can still be managed.
"""

from __future__ import annotations

import json

from gi.repository import Gio, GLib, GObject

from . import installer, tuna, tuna_settings
from .shellbridge import (STATE_ACTIVE, STATE_ERROR, STATE_INACTIVE, STATE_INITIALIZED, TYPE_PER_USER,
                          TYPE_SYSTEM, Installed)

BUS_NAME = "org.tuna.Shell.Extensions"
OBJ_PATH = "/org/tuna/Shell/Extensions"
SCHEMAS = ("org.tuna.shell.extensions", "org.tunaos.ExtensionsStore.TunaKeys")
SETTINGS_PATH = "/org/tuna/shell/extensions/"

_STATES = {"running": STATE_ACTIVE, "starting": STATE_ACTIVE, "restarting": STATE_ACTIVE,
           "failed": STATE_ERROR, "invalid": STATE_ERROR, "off": STATE_INACTIVE}


class TunaBridge(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, (str,))}

    # The extension API version is what a release declares support for, in
    # the place GNOME releases list shell versions.
    shell_version = str(tuna.API_VERSION)

    def __init__(self):
        super().__init__()
        self.proxy: Gio.DBusProxy | None = None
        self._settings = None
        try:
            self.proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, BUS_NAME, OBJ_PATH, BUS_NAME, None)
            if self.proxy.get_name_owner() is None:
                self.proxy = None
        except GLib.Error:
            self.proxy = None
        if self.proxy is not None:
            self.proxy.connect("g-signal", lambda _p, _s, sig, _a: sig == "Changed" and self.emit("changed", ""))
        s = self._tuna_settings()
        if s is not None:
            s.connect("changed", lambda *_: self.emit("changed", ""))

    @property
    def available(self) -> bool:
        return self.proxy is not None

    # --- reading ---------------------------------------------------------

    def _from_shell(self) -> dict[str, dict]:
        if self.proxy is None:
            return {}
        try:
            data = json.loads(self.proxy.call_sync("List", None, Gio.DBusCallFlags.NONE, 5000, None).unpack()[0])
        except (GLib.Error, ValueError):
            return {}
        return {e["id"]: e for e in data if isinstance(e, dict) and e.get("id")}

    def list_installed(self) -> list[Installed]:
        live = self._from_shell()
        enabled = set(self._enabled_list())
        origins = installer.load_origins()
        out: dict[str, Installed] = {}
        schemas = self.schemas = tuna_settings.Schemas()
        # What's on disk, plus what the shell reports: inside Flatpak the host's
        # system manifests aren't readable, but the shell lists them.
        on_disk = {m.id: (m, origin, path) for m, origin, path in tuna.scan_installed()}
        for ext_id in [*on_disk, *(i for i in live if i not in on_disk)]:
            e = live.get(ext_id, {})
            man, origin, path = on_disk.get(ext_id, (None, e.get("origin", "user"), e.get("path", "")))
            on = bool(e["enabled"]) if "enabled" in e else ext_id in enabled
            state = _STATES.get(e.get("state", ""), STATE_ACTIVE if on else STATE_INITIALIZED)
            if not on and state == STATE_ACTIVE:
                state = STATE_INACTIVE
            caps = e.get("capabilities") or [{"name": c, "description": tuna.CAPABILITIES.get(c, "")}
                                            for c in (man.capabilities if man else [])]
            out[ext_id] = Installed(
                uuid=ext_id, name=(man.name if man else e.get("name")) or ext_id,
                description=(man.description if man else e.get("description")) or "", state=state, enabled=on,
                type=TYPE_SYSTEM if origin == "system" else TYPE_PER_USER,
                platform="tuna", error=str(e.get("error") or ""), path=str(path),
                version=str(origins.get(ext_id, {}).get("version", "")),
                url=(man.url if man else e.get("url")) or "", loaded=self.proxy is None or ext_id in live,
                capabilities=[(c.get("name", ""), c.get("description", "")) for c in caps],
                revoked=[c.get("name", "") for c in caps if c.get("revoked")],
                has_prefs=bool(tuna_settings.resolve(schemas, tuna_settings.extension_rows(
                    schemas, ext_id, man.settings if man else None))),
            )
        return sorted(out.values(), key=lambda i: i.name.lower())

    def get(self, uuid: str) -> Installed | None:
        return next((i for i in self.list_installed() if i.uuid == uuid), None)

    @property
    def user_extensions_enabled(self) -> bool:
        s = self._tuna_settings()
        return not s.get_boolean("disable-user-extensions") if s is not None else True

    def set_user_extensions_enabled(self, value: bool) -> None:
        s = self._tuna_settings()
        if s is not None:
            s.set_boolean("disable-user-extensions", not value)

    # --- changing --------------------------------------------------------

    def set_enabled(self, uuid: str, enabled: bool) -> None:
        self._edit_enabled(uuid, enabled)
        self.emit("changed", uuid)

    def uninstall(self, uuid: str) -> None:
        tuna.remove_files(uuid)
        self._edit_enabled(uuid, False, required=False)
        installer.forget_origin(uuid)
        self.reload()
        self.emit("changed", uuid)

    def reload(self) -> None:
        """Make the shell re-read the manifests after files changed."""
        if self.proxy is not None:
            try:
                self.proxy.call_sync("Reload", None, Gio.DBusCallFlags.NONE, 5000, None)
            except GLib.Error:
                pass

    def restart(self, uuid: str) -> None:
        if self.proxy is not None:
            self.proxy.call_sync("Restart", GLib.Variant("(s)", (uuid,)), Gio.DBusCallFlags.NONE, 5000, None)

    def install_from_ego(self, uuid: str, callback) -> None:
        callback(None, RuntimeError("extensions.gnome.org extensions are for GNOME Shell, not Tuna Desktop."))

    def settings_rows(self, uuid: str):
        schemas = tuna_settings.Schemas()
        man = next((m for m, _, _ in tuna.scan_installed() if m.id == uuid), None)
        return tuna_settings.resolve(schemas, tuna_settings.extension_rows(
            schemas, uuid, man.settings if man else None))

    def set_revoked(self, uuid: str, capability: str, revoked: bool) -> None:
        s = tuna_settings.Schemas().settings("org.tuna.shell.extensions")
        if s is None or not s.props.settings_schema.has_key("revoked-capabilities"):
            raise RuntimeError("Couldn't reach Tuna's settings.")
        taken = dict(s.get_value("revoked-capabilities").unpack())
        caps = [c for c in taken.get(uuid, []) if c != capability] + ([capability] if revoked else [])
        if caps:
            taken[uuid] = caps
        else:
            taken.pop(uuid, None)
        s.set_value("revoked-capabilities", GLib.Variant("a{sas}", taken))
        self.emit("changed", uuid)

    def check_for_updates(self) -> None:
        pass

    def errors(self, uuid: str) -> list[str]:
        e = self._from_shell().get(uuid, {})
        return [str(e["error"])] if e.get("error") else []

    # --- settings --------------------------------------------------------

    def _tuna_settings(self):
        if self._settings is not None:
            return self._settings
        source = Gio.SettingsSchemaSource.get_default()
        if source is None:
            return None
        # Inside Flatpak the host's schema isn't visible, so the app ships a
        # copy of the two keys it needs at the same dconf path.
        for schema_id in SCHEMAS:
            schema = source.lookup(schema_id, True)
            if schema is not None:
                self._settings = Gio.Settings.new_full(schema, None, SETTINGS_PATH)
                return self._settings
        return None

    def _enabled_list(self) -> list[str]:
        s = self._tuna_settings()
        return list(s.get_strv("enabled-extensions")) if s is not None else []

    def _edit_enabled(self, uuid: str, add: bool, required: bool = True) -> None:
        s = self._tuna_settings()
        if s is None:
            if add and required:
                raise RuntimeError("Couldn't reach Tuna's settings to turn the extension on.")
            return
        items = list(s.get_strv("enabled-extensions"))
        if add and uuid not in items:
            items.append(uuid)
        elif not add and uuid in items:
            items.remove(uuid)
        else:
            return
        s.set_strv("enabled-extensions", items)
