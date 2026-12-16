# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings pages for Tuna extensions and built-in features. Each row writes
its key as soon as it changes."""

from __future__ import annotations

from gi.repository import Adw, Gio, GLib, Gtk

from .. import tuna_settings as ts


def page_for(title: str, rows, audio: Gio.Settings | None = None) -> Adw.NavigationPage:
    """rows: what tuna_settings.resolve returned."""
    page = Adw.PreferencesPage()
    groups: dict[str, Adw.PreferencesGroup] = {}
    for s, row, control in rows:
        if control.kind == "command-list":
            page.add(_command_list(s, row.title))
            continue
        g = groups.get(row.group)
        if g is None:
            g = groups[row.group] = Adw.PreferencesGroup(title=GLib.markup_escape_text(row.group))
            page.add(g)
        g.add(_row(s, row, control))
    if audio is not None:
        page.add(_audio_outputs(audio))
    view = Adw.ToolbarView(content=page)
    view.add_top_bar(Adw.HeaderBar())
    return Adw.NavigationPage(title=title, child=view)


def _row(s: Gio.Settings, row: ts.Row, control: ts.Control) -> Gtk.Widget:
    title = GLib.markup_escape_text(row.title)
    subtitle = GLib.markup_escape_text(row.subtitle)
    key = row.key
    if control.kind == "switch":
        w = Adw.SwitchRow(title=title, subtitle=subtitle)
        s.bind(key, w, "active", Gio.SettingsBindFlags.DEFAULT)
    elif control.kind == "combo":
        w = Adw.ComboRow(title=title, subtitle=subtitle)
        w.set_model(Gtk.StringList.new([label for _, label in control.choices]))
        vtype = s.props.settings_schema.get_key(key).get_value_type().dup_string()
        current = str(s.get_value(key).unpack())
        values = [v for v, _ in control.choices]
        w.set_selected(values.index(current) if current in values else Gtk.INVALID_LIST_POSITION)

        def chosen(c, _p):
            if c.get_selected() < len(values):
                value = values[c.get_selected()]
                s.set_value(key, GLib.Variant(vtype, value if vtype == "s" else int(value)))

        w.connect("notify::selected", chosen)
    elif control.kind == "spin":
        vtype = s.props.settings_schema.get_key(key).get_value_type().dup_string()
        digits = 0 if vtype != "d" or control.step >= 1 else 1 if control.step >= 0.1 else 2
        adj = Gtk.Adjustment(lower=control.min, upper=control.max, step_increment=control.step,
                             value=s.get_value(key).unpack())
        w = Adw.SpinRow(title=title, subtitle=subtitle, adjustment=adj, digits=digits)
        w.connect("notify::value", lambda r, _p: s.set_value(
            key, GLib.Variant(vtype, r.get_value() if vtype == "d" else int(round(r.get_value())))))
    elif control.kind == "entry":
        w = Adw.EntryRow(title=title, show_apply_button=True, tooltip_text=row.subtitle or None)
        w.set_text(s.get_string(key))
        w.connect("apply", lambda r: s.set_string(key, r.get_text()))
    else:
        w = _string_list(s, key, title, subtitle)
    w.set_sensitive(s.is_writable(key))
    return w


def _string_list(s, key, title, subtitle) -> Adw.ExpanderRow:
    exp = Adw.ExpanderRow(title=title, subtitle=subtitle)
    shown: list[Gtk.Widget] = []

    def build():
        for w in shown:
            exp.remove(w)
        shown.clear()
        items = list(s.get_strv(key))
        for i, item in enumerate(items):
            r = Adw.ActionRow(title=GLib.markup_escape_text(item))
            b = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove")
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, i=i: (s.set_strv(key, items[:i] + items[i + 1:]), build()))
            r.add_suffix(b)
            exp.add_row(r)
            shown.append(r)
        add = Adw.EntryRow(title="Add", show_apply_button=True)
        add.connect("apply", lambda r: (s.set_strv(key, items + [r.get_text().strip()]), build())
                    if r.get_text().strip() else None)
        exp.add_row(add)
        shown.append(add)

    build()
    return exp


def _command_list(s: Gio.Settings, title: str) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title=GLib.markup_escape_text(title or "Commands"))
    shown: list[Gtk.Widget] = []
    commands = ts.read_commands(s)

    def save(rebuild=True):
        ts.write_commands(s, commands)
        if rebuild:
            build()

    def build():
        for w in shown:
            group.remove(w)
        shown.clear()
        for i, c in enumerate(commands):
            exp = Adw.ExpanderRow(title=GLib.markup_escape_text(c[0] or "New Command"),
                                  subtitle=GLib.markup_escape_text(c[1]))
            for field, label in enumerate(("Name", "Command", "Icon")):
                e = Adw.EntryRow(title=label, show_apply_button=True)
                e.set_text(c[field])
                e.connect("apply", lambda r, c=c, f=field: (c.__setitem__(f, r.get_text()), save()))
                exp.add_row(e)
            vis = Adw.SwitchRow(title="Show in Menu", active=c[3])
            vis.connect("notify::active", lambda r, _p, c=c: (c.__setitem__(3, r.get_active()), save(False)))
            exp.add_row(vis)
            actions = Adw.ActionRow()
            for label, delta in (("Move Up", -1), ("Move Down", 1)):
                b = Gtk.Button(label=label, valign=Gtk.Align.CENTER, sensitive=0 <= i + delta < len(commands))

                def move(_b, i=i, j=i + delta):
                    commands[i], commands[j] = commands[j], commands[i]
                    save()

                b.connect("clicked", move)
                actions.add_prefix(b) if delta < 0 else actions.add_suffix(b)
            rm = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
            rm.add_css_class("destructive-action")
            rm.connect("clicked", lambda _b, i=i: (commands.pop(i), save()))
            actions.add_suffix(rm)
            exp.add_row(actions)
            group.add(exp)
            shown.append(exp)

    add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add Command", valign=Gtk.Align.CENTER)
    add.add_css_class("flat")
    add.connect("clicked", lambda *_: (commands.append(["", "", "", True]), build())
                if len(commands) < ts.COMMAND_SLOTS else None)
    group.set_header_suffix(add)
    build()
    return group


def _audio_outputs(s: Gio.Settings) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(
        title="Sound Outputs",
        description="Hidden outputs are left out of the sound menu. A name replaces the output’s own name there.")
    available = list(s.get_strv("available-output-names"))
    if not available:
        group.add(Adw.ActionRow(title="No Outputs Seen Yet",
                                subtitle="Outputs appear here once the sound menu has listed them"))
    for name in available:
        entry = Adw.EntryRow(title=GLib.markup_escape_text(name), show_apply_button=True)
        entry.set_text(s.get_value("output-names-map").unpack().get(name, ""))

        def rename(r, name=name):
            names = dict(s.get_value("output-names-map").unpack())
            if r.get_text().strip():
                names[name] = r.get_text().strip()
            else:
                names.pop(name, None)
            s.set_value("output-names-map", GLib.Variant("a{ss}", names))

        entry.connect("apply", rename)
        sw = Gtk.Switch(active=name not in s.get_strv("excluded-output-names"), valign=Gtk.Align.CENTER,
                        tooltip_text="Show in the sound menu")

        def toggle(w, _p, name=name):
            hidden = [n for n in s.get_strv("excluded-output-names") if n != name]
            s.set_strv("excluded-output-names", hidden if w.get_active() else hidden + [name])

        sw.connect("notify::active", toggle)
        entry.add_suffix(sw)
        group.add(entry)
    return group
