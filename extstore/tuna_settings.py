# SPDX-License-Identifier: GPL-3.0-or-later
"""What Tuna's own Extensions window lets you change: each extension's
settings and Tuna's built-in features.

Rows come from a manifest's [settings] table, or from the GSettings schema
itself. The built-in list mirrors tuna-desktop's
crates/shell-gtk/src/extension_settings.rs. Nothing here has a default of its
own: a row shows what its key holds.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from gi.repository import Gio, GLib

from . import paths

COMMAND_SLOTS = 99


def schema_dirs() -> list[Path]:
    """Highest priority first. The Flatpak reads the host's through /run/host."""
    usr = Path("/run/host/usr/share" if paths.in_flatpak() else "/usr/share")
    dirs = [usr / "tuna" / "extensions" / "schemas", usr / "glib-2.0" / "schemas"]
    override = os.environ.get("TUNA_EXTENSION_SCHEMA_DIR")
    return ([Path(override)] if override else []) + dirs


class Schemas:
    def __init__(self, dirs: list[Path] | None = None):
        source = Gio.SettingsSchemaSource.get_default()
        for d in reversed(dirs if dirs is not None else schema_dirs()):
            if (d / "gschemas.compiled").is_file():
                try:
                    source = Gio.SettingsSchemaSource.new_from_directory(str(d), source, False)
                except GLib.Error:
                    pass
        self.source = source
        self._cache: dict[str, Gio.Settings | None] = {}

    def settings(self, schema_id: str) -> Gio.Settings | None:
        if schema_id not in self._cache:
            schema = self.source.lookup(schema_id, True) if self.source else None
            self._cache[schema_id] = (Gio.Settings.new_full(schema, None, None)
                                      if schema and schema.get_path() else None)
        return self._cache[schema_id]


@dataclass
class Row:
    schema: str
    key: str
    title: str
    subtitle: str = ""
    group: str = ""
    widget: str = ""
    choices: list[tuple[str, str]] = field(default_factory=list)  # value, label
    min: float | None = None
    max: float | None = None
    step: float | None = None


@dataclass
class Control:
    kind: str  # switch, combo, spin, entry, string-list, command-list
    choices: list[tuple[str, str]] = field(default_factory=list)
    min: float = 0
    max: float = 0
    step: float = 1


_BOUNDS = {"y": (0, 255), "n": (-32768, 32767), "q": (0, 65535), "i": (-2**31, 2**31 - 1),
           "u": (0, 2**32 - 1), "x": (-2**53, 2**53), "t": (0, 2**53), "d": (-1e12, 1e12)}


def control_for(vtype: str, kind: str, allowed, row: Row) -> Control | None:
    """The widget for a key of GVariant type `vtype` whose schema range is
    (`kind`, `allowed`); None when there's no generic editor for it."""
    widget = row.widget or None
    if widget == "command-list":
        return Control("command-list")
    if kind not in ("type", "enum", "range"):
        return None
    enum = list(allowed) if kind == "enum" else []

    def combo():
        if enum:
            labels = dict(row.choices)
            values = [v for v, _ in row.choices if v in enum] or enum
            return Control("combo", [(v, labels.get(v, v.replace("-", " ").title())) for v in values])
        return Control("combo", row.choices) if row.choices else None

    if widget in (None, "switch") and vtype == "b":
        return Control("switch")
    if widget in (None, "string-list") and vtype == "as":
        return Control("string-list")
    if widget in (None, "combo") and vtype == "s" and (enum or row.choices):
        return combo()
    if widget in (None, "entry") and vtype == "s":
        return Control("entry")
    if widget in (None, "combo") and vtype in _BOUNDS and vtype != "d" and row.choices:
        return combo()
    if widget in (None, "spin") and vtype in _BOUNDS:
        lo, hi = _BOUNDS[vtype]
        if kind == "range":
            lo, hi = max(lo, allowed[0]), min(hi, allowed[1])
        lo = lo if row.min is None else max(lo, row.min)
        hi = hi if row.max is None else min(hi, row.max)
        step = row.step if row.step is not None else (0.05 if vtype == "d" else 1)
        return Control("spin", min=lo, max=hi, step=step) if lo <= hi else None
    return None


def resolve(schemas: Schemas, rows: list[Row]) -> list[tuple[Gio.Settings, Row, Control]]:
    """The rows this system can show: an uninstalled schema or key is left out."""
    out = []
    for row in rows:
        s = schemas.settings(row.schema)
        if s is None:
            continue
        schema = s.props.settings_schema
        if row.widget == "command-list":
            if schema.has_key("command1") and schema.has_key("command-order"):
                out.append((s, row, Control("command-list")))
            continue
        if not schema.has_key(row.key):
            continue
        key = schema.get_key(row.key)
        kind, allowed = key.get_range().unpack()
        control = control_for(key.get_value_type().dup_string(), kind, allowed, row)
        if control:
            out.append((s, row, control))
    return out


def extension_rows(schemas: Schemas, ext_id: str, spec: dict | None) -> list[Row]:
    """A manifest's [settings] rows; without any, every key of its schema."""
    spec = spec or {}
    schema_id = spec.get("schema") or ext_id
    listed = [r for r in spec.get("row", []) if isinstance(r, dict)][:64]
    if listed:
        return [Row(schema_id, str(r.get("key", "")), str(r.get("title", "")), str(r.get("subtitle", "")),
                    str(r.get("group", "")), str(r.get("widget", "")),
                    [(str(c.get("value")), str(c.get("label"))) for c in r.get("choices", [])[:32]],
                    r.get("min"), r.get("max"), r.get("step")) for r in listed]
    s = schemas.settings(schema_id)
    if s is None:
        return []
    schema = s.props.settings_schema
    return [Row(schema_id, k, schema.get_key(k).get_summary() or k) for k in sorted(schema.list_keys())][:64]


@dataclass
class Builtin:
    id: str
    title: str
    description: str
    schema: str
    toggle: str | None
    rows: list[Row] = field(default_factory=list)
    audio_devices: bool = False


def _rows(schema, group, *items):
    out = []
    for key, title, *rest in items:
        extra = dict(rest[1]) if len(rest) > 1 else {}
        out.append(Row(schema, key, title, rest[0] if rest else "", group, **extra))
    return out


_DOCK, _BLUR, _LOOK, _APPS, _CAFF = ("org.tuna.shell.dock", "org.tuna.shell.blur", "org.tuna.shell.blur-my-shell",
                                     "org.tuna.shell.blur-my-shell.applications", "org.tuna.shell.caffeine")


def _choices(*pairs):
    return {"choices": list(pairs)}


BUILTINS = [
    Builtin("dock", "Dock", "Keep the dash on screen outside the overview, like Dash to Dock", _DOCK, "enabled",
            _rows(_DOCK, "Position and Size",
                  ("dock-position", "Position", "", _choices(("BOTTOM", "Bottom"), ("LEFT", "Left"),
                                                             ("RIGHT", "Right"), ("TOP", "Top"))),
                  ("dash-max-icon-size", "Icon Size", "The largest size, in pixels",
                   {"min": 16, "max": 128, "step": 2}),
                  ("extend-height", "Panel Mode", "Extend the dock along its whole edge"),
                  ("multi-monitor", "Show on All Displays"))
            + _rows(_DOCK, "Visibility",
                    ("dock-fixed", "Always Show", "Keep the dock shown and keep windows clear of it"),
                    ("intellihide", "Hide for Windows", "Hide the dock while windows overlap it"),
                    ("intellihide-mode", "Windows to Avoid", "",
                     _choices(("FOCUS_APPLICATION_WINDOWS", "Focused App’s Windows"),
                              ("MAXIMIZED_WINDOWS", "Maximized Windows"), ("ALL_WINDOWS", "All Windows"))),
                    ("autohide", "Show at Screen Edge", "Reveal a hidden dock when the pointer reaches its edge"),
                    ("autohide-in-fullscreen", "Show Over Fullscreen Windows"))
            + _rows(_DOCK, "Contents", ("show-favorites", "Favorites"), ("show-running", "Running Apps"),
                    ("show-show-apps-button", "Show Apps Button"), ("show-apps-at-top", "Show Apps Button First"),
                    ("show-trash", "Trash"), ("show-mounts", "Mounted Volumes"))
            + _rows(_DOCK, "Behavior",
                    ("click-action", "Click Action", "",
                     _choices(("skip", "Raise"), ("minimize", "Minimize"), ("launch", "Open New Window"),
                              ("cycle-windows", "Cycle Windows"),
                              ("minimize-or-overview", "Minimize or Show Overview"),
                              ("focus-or-appspread", "Focus or Show Overview"),
                              ("focus-minimize-or-appspread", "Focus, Minimize or Show Overview"),
                              ("quit", "Quit"))),
                    ("scroll-action", "Scroll Action", "",
                     _choices(("do-nothing", "Do Nothing"), ("cycle-windows", "Cycle Windows"),
                              ("switch-workspace", "Switch Workspace"))),
                    ("running-indicator-style", "Running Indicator", "",
                     _choices(("DEFAULT", "Dot"), ("DOTS", "Dots"), ("SQUARES", "Squares"), ("DASHES", "Dashes"),
                              ("SEGMENTED", "Segmented"), ("SOLID", "Solid"))))),
    Builtin("blur", "Blur", "Blur behind the top bar, the dash and Quick Settings, like Blur my Shell", _BLUR,
            "enabled",
            _rows(_BLUR, "Shell", ("panel", "Top Bar"),
                  ("panel-opaque-near-windows", "Opaque Next to Windows",
                   "Turn the top bar opaque while a window touches it"),
                  ("dash", "Dash and Dock"), ("quick-settings", "Quick Settings"))
            + _rows(_LOOK, "Look", ("sigma", "Blur Strength", "The blur radius is twice this",
                                    {"min": 0, "max": 200, "step": 1}),
                    ("brightness", "Brightness", "How bright the blurred backdrop stays",
                     {"min": 0, "max": 1, "step": 0.05}))
            + _rows(_APPS, "Apps", ("blur", "Blur Behind App Windows", "For translucent windows of the apps listed below"),
                    ("enable-all", "All Apps"),
                    ("whitelist", "Blurred Apps", "App ids, or their last part such as Ghostty",
                     {"widget": "string-list"}),
                    ("blacklist", "Never Blurred", "", {"widget": "string-list"}))),
    Builtin("caffeine", "Caffeine", "A Quick Settings toggle that keeps the computer awake", _CAFF, "show-toggle",
            _rows(_CAFF, "",
                  ("show-indicator", "Top Bar Icon", "",
                   _choices(("only-active", "While On"), ("always", "Always"), ("never", "Never"))),
                  ("show-notifications", "Announce Changes", "Show a notice when Caffeine turns on or off"),
                  ("show-timer", "Show Time Left", "In the toggle while a timer runs"),
                  ("restore-state", "Restore at Login",
                   "Turn Caffeine back on if it was on when the session ended"))),
    Builtin("tray", "App Indicators", "Show apps’ status icons in the top bar, like AppIndicator Support",
            "org.tuna.shell.tray", "enabled"),
    Builtin("fuzzy-search", "Fuzzy App Search", "Also find apps whose names contain the typed letters in order",
            "org.tuna.shell.search", "fuzzy-app-search"),
    Builtin("gradia", "Gradia Screenshots", "Offer Open in Gradia and Extract Text for saved screenshots",
            "org.tuna.shell.screenshot", "gradia-integration"),
    Builtin("store-pages", "Store Pages", "App Details and Uninstall in the app grid’s menu, through Bazaar",
            "org.tuna.shell.app-menu", "flatpak-store-pages"),
    Builtin("brightness", "Screen Brightness", "How dark the brightness slider may go",
            "org.tuna.shell.brightness", None,
            _rows("org.tuna.shell.brightness", "",
                  ("floor", "Lowest Brightness",
                   "Off turns the backlight fully off at 0 % on most panels, which can leave the screen black",
                   _choices(("gnome", "GNOME Default"), ("minimum", "Dimmest Lit Level"), ("off", "Off"))))),
    Builtin("audio-devices", "Sound Outputs", "Hide or rename outputs in the sound menu",
            "org.tuna.shell.audio-devices", None, audio_devices=True),
]


def available_builtins(schemas: Schemas) -> list[tuple[Builtin, Gio.Settings, bool]]:
    """(built-in, its switch's settings, has a settings page) for those installed."""
    out = []
    for b in BUILTINS:
        s = schemas.settings(b.schema)
        if s is None or (b.toggle and not s.props.settings_schema.has_key(b.toggle)):
            continue
        has_page = b.audio_devices or bool(resolve(schemas, b.rows))
        if b.toggle or has_page:
            out.append((b, s, has_page))
    return out


# --- Custom Command Menu -----------------------------------------------

def read_commands(s: Gio.Settings) -> list[list]:
    """[name, command, icon, shown] in menu order, blank slots left out."""
    order = [n for n in s.get_value("command-order").unpack() if 1 <= n <= COMMAND_SLOTS]
    slots = list(dict.fromkeys(order + list(range(1, COMMAND_SLOTS + 1))))
    schema = s.props.settings_schema
    values = [list(s.get_value(f"command{n}").unpack()) for n in slots if schema.has_key(f"command{n}")]
    return [v for v in values if any(v[:3])]


def write_commands(s: Gio.Settings, commands: list[list]) -> None:
    """Store them in the first slots; a slot left at its default is reset."""
    schema = s.props.settings_schema
    batch = Gio.Settings.new_full(schema, None, None)
    batch.delay()

    def put(key, value):
        if schema.get_key(key).get_default_value().equal(value):
            batch.reset(key)
        else:
            batch.set_value(key, value)

    for i in range(COMMAND_SLOTS):
        if schema.has_key(f"command{i + 1}"):
            c = commands[i] if i < len(commands) else ["", "", "", True]
            put(f"command{i + 1}", GLib.Variant("(sssb)", tuple(c)))
    put("command-order", GLib.Variant("ai", list(range(1, COMMAND_SLOTS + 1))))
    batch.apply()
