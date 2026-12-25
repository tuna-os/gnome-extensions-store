# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic checks for extension code, modelled on the extensions.gnome.org
review guidelines (https://gjs.guide/extensions/review-guidelines/).

The same checks run in three places: before installing anything that
hasn't been reviewed, in the app's Submit flow so authors see problems
first, and in the catalog's CI on every submission. They catch common
mistakes and red flags. They are not a substitute for a person reading
the code, which is why catalog entries also need a maintainer's approval.

Run from the command line:  python3 -m extstore.review PATH [--json]
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ERROR, WARNING, INFO = "error", "warning", "info"

SHELL_ONLY = ("gi://Clutter", "gi://Meta", "gi://St", "gi://Shell", "resource:///org/gnome/shell/ui",
              "imports.ui.")
PREFS_ONLY = ("gi://Gtk", "gi://Adw", "gi://Gdk", "imports.gi.Gtk", "imports.gi.Adw", "imports.gi.Gdk")
LEGACY = (r"\bimports\.(gi|ui|misc|lang|mainloop|byteArray)\b", r"\bExtensionUtils\.getCurrentExtension\b")
DEPRECATED = (r"\bimports\.lang\b", r"\bimports\.mainloop\b", r"\bimports\.byteArray\b", r"\bLang\.Class\b")
BINARY_EXT = {".so", ".dll", ".exe", ".bin", ".node", ".AppImage", ".jar", ".pyc"}
# Real metadata is a few levels deep. Far deeper values make the indented JSON
# report, which grows with the square of the depth, use up all memory.
MAX_DEPTH = 32
TEXT_EXT = {".js", ".mjs", ".json", ".css", ".xml", ".po", ".md", ".txt", ".ui", ".svg", ".sh", ".py"}


@dataclass
class Finding:
    level: str
    code: str
    message: str
    file: str = ""
    line: int = 0

    def where(self) -> str:
        return f"{self.file}:{self.line}" if self.line else self.file


@dataclass
class Report:
    findings: list[Finding]
    metadata: dict

    @property
    def errors(self):
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self):
        return [f for f in self.findings if f.level == WARNING]

    @property
    def passed(self) -> bool:
        return not self.errors

    def to_json(self) -> str:
        return json.dumps({"passed": self.passed, "metadata": self.metadata,
                           "findings": [asdict(f) for f in self.findings]}, indent=2)

    def to_markdown(self) -> str:
        if not self.findings:
            return "All automatic checks passed."
        icon = {ERROR: "❌", WARNING: "⚠️", INFO: "ℹ️"}
        lines = []
        for f in sorted(self.findings, key=lambda f: [ERROR, WARNING, INFO].index(f.level)):
            loc = f" (`{f.where()}`)" if f.file else ""
            lines.append(f"- {icon[f.level]} **{f.code}**: {f.message}{loc}")
        return "\n".join(lines)


def _strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    return re.sub(r"(^|[^:\\])//[^\n]*", r"\1", src)


def _lines_matching(src: str, pattern: str):
    rx = re.compile(pattern)
    for i, line in enumerate(src.splitlines(), 1):
        if rx.search(line):
            yield i


def _major(v: str) -> int:
    try:
        return int(str(v).split(".")[0]) if not str(v).startswith("3.") else 3
    except ValueError:
        return 0


def _too_deep(value) -> bool:
    todo = [(value, 1)]
    while todo:
        cur, depth = todo.pop()
        if isinstance(cur, (dict, list)):
            if depth > MAX_DEPTH:
                return True
            todo.extend((v, depth + 1) for v in (cur.values() if isinstance(cur, dict) else cur))
    return False


def check_tree(root: Path) -> Report:
    root = Path(root)
    out: list[Finding] = []
    add = lambda *a, **k: out.append(Finding(*a, **k))  # noqa: E731

    meta = {}
    mp = root / "metadata.json"
    if not mp.exists():
        add(ERROR, "no-metadata", "There's no metadata.json.")
        return Report(out, meta)
    try:
        meta = json.loads(mp.read_text())
    except (ValueError, RecursionError):
        add(ERROR, "bad-metadata", "metadata.json isn't valid JSON.", "metadata.json")
        return Report(out, {})
    if not isinstance(meta, dict):
        add(ERROR, "bad-metadata", "metadata.json must be a JSON object.", "metadata.json")
        return Report(out, {})
    if _too_deep(meta):
        add(ERROR, "bad-metadata", "metadata.json is nested too deeply.", "metadata.json")
        return Report(out, {})

    # --- metadata -----------------------------------------------------------
    for key in ("uuid", "name", "description", "shell-version"):
        if not meta.get(key):
            add(ERROR, "metadata-missing", f"metadata.json needs a \"{key}\".", "metadata.json")
    uuid = str(meta.get("uuid", ""))
    if uuid and not re.fullmatch(r"[A-Za-z0-9._+-]+@[A-Za-z0-9._-]+", uuid):
        add(ERROR, "uuid-format", "The uuid should look like name@your-domain, using letters, numbers, dots, "
            "dashes and underscores.", "metadata.json")
    if uuid.endswith("gnome.org") or "@gnome" in uuid:
        add(ERROR, "uuid-gnome", "The uuid can't use gnome.org or a gnome namespace.", "metadata.json")
    sv = meta.get("shell-version") or []
    if not isinstance(sv, list):
        add(ERROR, "shell-version-type", "shell-version must be a list of versions.", "metadata.json")
        sv = []
    majors = {_major(v) for v in sv}
    if any(not re.fullmatch(r"\d+(\.\d+)?|3\.\d+", str(v)) for v in sv):
        add(WARNING, "shell-version-format", "shell-version should list released versions like \"48\" "
            "(no beta or wildcard entries).", "metadata.json")
    if not meta.get("url"):
        add(WARNING, "metadata-url", "Add a \"url\" pointing to the source repository.", "metadata.json")
    if "version" in meta and not isinstance(meta["version"], int):
        add(INFO, "metadata-version", "\"version\" is managed by stores; use \"version-name\" for your own "
            "version label.", "metadata.json")
    modern = bool(majors) and min(majors) >= 45
    mixed = bool(majors) and min(majors) < 45 <= max(majors)
    if mixed:
        add(ERROR, "esm-mix", "GNOME 45 changed extensions to ES modules, so one release can't support both "
            "45+ and older versions.", "metadata.json")

    # --- files ----------------------------------------------------------------
    if not (root / "extension.js").exists():
        add(ERROR, "no-extension-js", "There's no extension.js.")
    total = 0
    files = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in (".git", "node_modules") for part in rel.parts):
            if "node_modules" in rel.parts and rel.parts[0] == "node_modules" and len(rel.parts) == 1:
                add(ERROR, "node-modules", "node_modules shouldn't be shipped; bundle only what runs.")
            continue
        if p.is_symlink():
            add(ERROR, "symlink", "Extensions can't contain symbolic links.", str(rel))
            continue
        if not p.is_file():
            continue
        files.append(rel)
        size = p.stat().st_size
        total += size
        with p.open("rb") as fh:
            head = fh.read(4)
        if p.suffix in BINARY_EXT or head == b"\x7fELF" or head[:2] == b"MZ":
            add(ERROR, "binary", "Compiled programs and libraries aren't allowed; reviewers can't read them.",
                str(rel))
        elif p.suffix in (".sh", ".py") or head[:2] == b"#!":
            add(WARNING, "script", "Ships a script that may be run outside GNOME Shell; reviewers will read "
                "it closely.", str(rel))
        if p.name == "gschemas.compiled" and modern:
            add(INFO, "compiled-schemas", "GNOME 44 and later compile schemas on install; you don't need to "
                "ship gschemas.compiled.", str(rel))
    if total > 10 * 1024 * 1024:
        add(WARNING, "size", f"The extension is {total // (1024 * 1024)} MB; most are well under 1 MB.")

    js_files = [f for f in files if f.suffix in (".js", ".mjs")]
    sdir = root / "schemas"
    if sdir.is_dir():
        for x in sdir.glob("*.gschema.xml"):
            txt = x.read_text(errors="replace")
            m = re.search(r'<schema[^>]*id="([^"]+)"', txt)
            if m and not m.group(1).startswith("org.gnome.shell.extensions"):
                add(WARNING, "schema-id", f"Schema id {m.group(1)} should start with org.gnome.shell.extensions.",
                    str(x.relative_to(root)))
            if m and 'path="' in txt and "/org/gnome/shell/extensions/" not in txt:
                add(WARNING, "schema-path", "Schema path should be under /org/gnome/shell/extensions/.",
                    str(x.relative_to(root)))

    # --- code ---------------------------------------------------------------
    # Which side each file runs on: inside GNOME Shell (reached from
    # extension.js), in the preferences window (reached only from prefs.js),
    # or in a separate gjs program (a "#!...gjs" script the extension starts
    # as its own process, like a video renderer or a dialog). Only the first
    # may not load GTK; only the second may not load Shell modules.
    def _imports(rel: Path) -> set[Path]:
        txt = (root / rel).read_text(errors="replace")
        out = set()
        for m in re.finditer(r"""(?:from\s+|import\s*\(\s*)['"](\.{1,2}/[^'"]+)['"]""", txt):
            target = (rel.parent / m.group(1))
            parts = []
            for part in target.parts:
                if part == "..":
                    if parts:
                        parts.pop()
                elif part != ".":
                    parts.append(part)
            out.add(Path(*parts) if parts else Path("."))
        return out

    def _reach(starts) -> set[Path]:
        seen, todo = set(), [s for s in starts if (root / s).is_file()]
        while todo:
            cur = todo.pop()
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(t for t in _imports(cur) if (root / t).is_file() and t not in seen)
        return seen

    all_js = [p.relative_to(root) for p in sorted(root.rglob("*.js")) if p.is_file()
              and not any(x in (".git", "node_modules") for x in p.relative_to(root).parts)]
    standalone_mains = []
    for rel in all_js:
        with (root / rel).open("rb") as fh:
            first = fh.readline(200)
        if first.startswith(b"#!") and b"gjs" in first:
            standalone_mains.append(rel)
    shell_side = _reach([Path("extension.js")])
    prefs_side = _reach([Path("prefs.js")]) - shell_side
    standalone = _reach(standalone_mains) - shell_side
    ext_src = (root / "extension.js").read_text(errors="replace") if (root / "extension.js").exists() else ""

    connects = disconnects = timeouts = removes = 0
    total_log = 0
    for rel in js_files:
        raw = (root / rel).read_text(errors="replace")
        src = _strip_comments(raw)
        name = str(rel)
        is_prefs = rel in prefs_side
        is_standalone = rel in standalone

        lines = raw.splitlines() or [""]
        long_lines = sum(1 for l in lines if len(l) > 500)
        if long_lines and (long_lines > 3 or len(raw) / max(len(lines), 1) > 300):
            add(ERROR, "minified", "Code looks minified or obfuscated; reviewers need readable source.", name)

        # eval(...) itself, not a method called or defined as "eval".
        for pat, msg in ((r"(?<![.\w$])eval\s*\((?!\s*\)\s*\{)", "eval() runs arbitrary strings as code."),
                         (r"\bnew\s+Function\s*\(", "new Function() runs arbitrary strings as code.")):
            for ln in _lines_matching(src, pat):
                add(ERROR, "eval", msg, name, ln)

        if is_standalone:
            pass  # its own gjs process: GTK is fine there, Shell modules aren't loaded
        elif not is_prefs:
            for mod in PREFS_ONLY:
                for ln in _lines_matching(src, re.escape(mod) + r"(['\"/?]|\b)"):
                    add(ERROR, "gtk-in-shell", f"{mod} can't be loaded inside GNOME Shell; use it only in "
                        "prefs.js.", name, ln)
        else:
            for mod in SHELL_ONLY:
                for ln in _lines_matching(src, re.escape(mod)):
                    add(ERROR, "shell-in-prefs", f"{mod} isn't available in the preferences window.", name, ln)

        # A separate gjs program may be a classic script, where imports is the
        # only way in; the rule is GNOME Shell's loader's, not gjs's.
        if modern and not is_standalone:
            for pat in LEGACY:
                for ln in _lines_matching(src, pat):
                    add(ERROR, "legacy-imports", "GNOME 45+ extensions must use ES module imports, not the "
                        "old imports object.", name, ln)
                    break
        for pat in DEPRECATED:
            for ln in _lines_matching(src, pat):
                add(WARNING, "deprecated", "Uses a deprecated module (Lang, Mainloop or ByteArray).", name, ln)

        if not is_prefs:
            for pat, msg in (
                (r"\bspawn_(command_line_)?sync\b|\bSubprocess\b.*\bcommunicate(_utf8)?\s*\(",
                 "Runs a program synchronously, which freezes the desktop until it finishes."),
                (r"\.load_contents\s*\(|\.replace_contents\s*\(|GLib\.file_get_contents\s*\(",
                 "Reads or writes files synchronously in the shell; use the _async variants."),
            ):
                for ln in _lines_matching(src, pat):
                    add(WARNING, "sync-io", msg, name, ln)
        for pat, msg in ((r"\bpkexec\b|\bsudo\b", "Asks for administrator rights."),
                         (r"rm\s+-rf\b", "Deletes files recursively.")):
            for ln in _lines_matching(src, pat):
                add(WARNING, "privileged", msg + " Reviewers will need to know why.", name, ln)
        for ln in _lines_matching(src, r"\bSoup\b|\bfetch\s*\(|https?://"):
            add(INFO, "network", "Talks to the network. Say what it sends and where in your description.", name, ln)
            break

        connects += len(re.findall(r"\.connect(Object)?\s*\(", src))
        disconnects += len(re.findall(r"\.disconnect(Object)?\s*\(|\bdisconnectObject\b|\.destroy\s*\(", src))
        timeouts += len(re.findall(r"\b(timeout_add|timeout_add_seconds|idle_add)\s*\(", src))
        removes += len(re.findall(r"\b(source_remove|Source\.remove|\.destroy\s*\()", src))
        total_log += len(re.findall(r"\b(console\.(log|debug)|log)\s*\(", src))

    if ext_src:
        src = _strip_comments(ext_src)
        if modern:
            if not re.search(r"export\s+default\s+class\b", src):
                add(ERROR, "no-default-export", "extension.js must export a default class extending Extension.",
                    "extension.js")
        if not re.search(r"\bdisable\s*\(", src):
            add(ERROR, "no-disable", "There's no disable() method; extensions must undo everything when "
                "turned off or the screen locks.", "extension.js")
        if not re.search(r"\benable\s*\(", src):
            add(ERROR, "no-enable", "There's no enable() method.", "extension.js")
        # Objects made at import or construction time instead of in enable().
        top = re.split(r"export\s+default\s+class|class\s+\w+\s+extends\s+Extension", src)[0]
        for ln in _lines_matching(top, r"^\s*(const|let|var)\s+\w+\s*=\s*new\s+(St|Clutter|Meta|Gio\.Settings)\."):
            add(WARNING, "init-objects", "Creates objects when the file loads; do it in enable() and clean up "
                "in disable().", "extension.js", ln)
        m = re.search(r"constructor\s*\([^)]*\)\s*\{(.*?)\n\s{4}\}", src, re.S)
        if m and re.search(r"\bnew\s+(St|Clutter)\.|\.connect\s*\(", m.group(1)):
            add(WARNING, "init-objects", "The constructor creates widgets or connects signals; do that in "
                "enable() instead.", "extension.js")

    if connects > disconnects + 1:
        add(WARNING, "signals", f"Connects {connects} signals but disconnects about {disconnects}; make sure "
            "disable() disconnects everything.")
    if timeouts > removes:
        add(WARNING, "timeouts", f"Adds {timeouts} timeouts or idle callbacks but removes about {removes}; "
            "remove them in disable().")
    if total_log > 25:
        add(INFO, "logging", f"Logs {total_log} times; keep logging to errors so journals stay readable.")
    return Report(out, meta)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    md = "--markdown" in argv
    argv = [a for a in argv if not a.startswith("--")]
    if not argv:
        print("usage: python3 -m extstore.review PATH [--json|--markdown]", file=sys.stderr)
        return 2
    target = Path(argv[0])
    if target.suffix == ".zip":
        import tempfile
        import zipfile

        from . import installer
        insp = installer.inspect_zip(target)
        tmp = Path(tempfile.mkdtemp())
        with zipfile.ZipFile(target) as zf:
            zf.extractall(tmp)
        target = tmp / insp.prefix if insp.prefix else tmp
    elif not (target / "metadata.json").exists():
        from . import installer
        target = installer.find_extension_root(target)
    rep = check_tree(target)
    if as_json:
        print(rep.to_json())
    elif md:
        print(rep.to_markdown())
    else:
        for f in rep.findings:
            print(f"{f.level.upper():8} {f.code:20} {f.message} {f.where()}")
        print("PASSED" if rep.passed else "FAILED")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
