# SPDX-License-Identifier: GPL-3.0-or-later
"""A stand-in for Tuna Desktop's org.tuna.Shell.Extensions service, for tests
and screenshots on machines without Tuna. It lists the manifests under
$XDG_DATA_DIRS/tuna/extensions in the JSON shape Tuna's shell returns and
reports each as running. Run:  dbus-run-session -- python3 tests/fake_tuna_shell.py &
"""

import json
import os
import sys
from pathlib import Path

from gi.repository import Gio, GLib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from extstore import tuna  # noqa: E402

XML = """
<node>
 <interface name="org.tuna.Shell.Extensions">
  <method name="List"><arg type="s" direction="out"/></method>
  <method name="Restart"><arg type="s" direction="in"/></method>
  <method name="Reload"/>
  <signal name="Changed"/>
 </interface>
</node>
"""


def listing():
    enabled = set(json.loads(os.environ.get("FAKE_TUNA_ENABLED", "[]")))
    out = []
    for man, origin, path in tuna.scan_installed():
        out.append({
            "id": man.id, "name": man.name, "description": man.description, "license": man.license,
            "url": man.url, "path": str(path), "origin": origin, "enabled": man.id in enabled,
            "state": "running" if man.id in enabled else "off", "error": None,
            "capabilities": [{"name": c, "description": tuna.CAPABILITIES[c], "revoked": False}
                             for c in man.capabilities],
            "granted": man.capabilities if man.id in enabled else [],
        })
    return json.dumps(out)


def main():
    node = Gio.DBusNodeInfo.new_for_xml(XML)

    def call(conn, sender, path, iface, method, params, inv):
        inv.return_value(GLib.Variant("(s)", (listing(),)) if method == "List" else None)

    def on_bus(conn, name):
        conn.register_object("/org/tuna/Shell/Extensions", node.interfaces[0], call, None, None)

    Gio.bus_own_name(Gio.BusType.SESSION, "org.tuna.Shell.Extensions", Gio.BusNameOwnerFlags.NONE,
                     on_bus, lambda *a: print("fake tuna shell ready", flush=True), lambda *a: sys.exit(1))
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
