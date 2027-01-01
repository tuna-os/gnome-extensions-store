# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeded, deterministic fuzzing of the parsers that take untrusted input."""

import io
import json
import math
import os
import random
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path, PurePosixPath
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from extstore import links, paths, review, tuna
from extstore.model import version_key
from extstore.sources import catalog, ego, gitsource
from extstore.installer import (
    InstallError, Inspected, _safe_member, find_extension_root, inspect_zip, install_zip,
)

ITERATIONS = 2000
ALPHABET = (
    "abcxyz019 ./\\:?&=%#@[]{}\x00\n\t-_~é"
    "gnome-extensions-store://install?git=zip=https://http:file:///.zip"
)
FRAGMENTS = [
    "gnome-extensions-store:", "//", "install", "extension", "catalog", "?git=", "&zip=", "git+",
    "&sha256=", "&ref=", "&subdir=", "https://", "http://[", "git@", "ssh://", "file://",
    "..", "/", "\\", "C:", ".zip", "%00", "%2e%2e", "[", "]", "#", "\x00", "/-/", "/tree/",
    "/src/branch/", "@",
]


def rand_text(rng, alphabet=ALPHABET, maxlen=60):
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, maxlen)))


def rand_link(rng):
    if rng.random() < 0.5:
        return rand_text(rng)
    return "".join(rng.choice(FRAGMENTS) if rng.random() < 0.6 else rand_text(rng, maxlen=6)
                   for _ in range(rng.randint(1, 8)))


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


META = json.dumps({"uuid": "a@b.c", "name": "A", "shell-version": ["46"]})
VALID = make_zip([("metadata.json", META), ("extension.js", "x")])

MANIFEST = {
    "id": '"org.example.Clock"', "name": '"Clock"', "exec": '"org.example.Clock/clock"', "api": "1",
    "capabilities": '["add-indicator"]', "description": '"A clock"',
    "supersedes-tray-item": '[{id = "x", title = "y"}]', "settings": '{schema = "org.example.clock", row = []}',
}
TOML_KEYS = sorted(tuna._TOP_KEYS | tuna._TRAY_KEYS) + ["schema", "row", "surprise", '""', '"a b"']
TOML_SCALARS = [
    "0", "1", "-1", "1.5", "nan", "inf", "true", "false", '""', '"x"', "'../x'", '"\\u0000"',
    '"org.example.Clock"', '"org.example.Clock/clock"', '"add-indicator"', "2020-01-01", "12:00:00",
    "2020-01-01T12:00:00Z", "2020-02-31", "9" * 5000, "0x" + "f" * 5000, "", "[", "}",
]


def rand_toml_value(rng, depth=0):
    kind = rng.random()
    if depth > 3 or kind < 0.6:
        return rng.choice(TOML_SCALARS)
    if kind < 0.8:
        return "[" + ", ".join(rand_toml_value(rng, depth + 1) for _ in range(rng.randint(0, 3))) + "]"
    return "{" + ", ".join(f"{rng.choice(TOML_KEYS)} = {rand_toml_value(rng, depth + 1)}"
                           for _ in range(rng.randint(0, 3))) + "}"


def deep_toml_value(kind, depth):
    if kind == "array":
        return "[" * depth + "]" * depth
    return "{a = " * depth + "1" + "}" * depth


def rand_manifest(rng):
    """A valid manifest with a few keys changed, so checks past the first are reached."""
    keys = dict(MANIFEST)
    for _ in range(rng.randint(0, 3)):
        key = rng.choice(TOML_KEYS)
        if rng.random() < 0.2:
            keys.pop(key, None)
        else:
            keys[key] = rand_toml_value(rng)
    lines = [f"{k} = {v}" for k, v in keys.items()]
    if rng.random() < 0.3:
        header = rng.choice(["[{}]", "[[{}]]", "[{}.a]"]).format(rng.choice(TOML_KEYS))
        lines += [header, f"{rng.choice(TOML_KEYS)} = {rand_toml_value(rng)}"]
    return "\n".join(lines)


CATALOG_URL = "https://x/index.json"
CATALOG_SCALARS = [
    None, True, False, 0, -1, 1.5, float("inf"), float("nan"), 10 ** 5000, "", "x", "1", "http://[",
    "https://x/a.zip", "ego", "tuna", "reviewed",
]
CATALOG_KEYS = [
    "uuid", "name", "summary", "description", "author", "homepage", "license", "icon", "origin",
    "platform", "bundled", "source", "git", "subdir", "review", "status", "by", "ego", "downloads",
    "releases", "version", "download", "sha256", "commit", "arch", "shell_versions",
    "ego_version_pk", "screenshots", "url", "caption", "categories", "capabilities",
]
RELEASE = {"version": "1", "download": "a.zip", "sha256": "ab", "shell_versions": ["48"], "ego_version_pk": 1}
ENTRY = {
    "uuid": "a@b.c", "name": "A", "icon": "i.png", "source": {"git": "https://x/a"},
    "review": {"status": "reviewed", "by": "r"}, "ego": {"downloads": 1}, "releases": [RELEASE],
    "screenshots": [{"url": "s.png", "caption": "c"}], "categories": ["Panel"],
}
SECTION = {"id": "s", "title": "S", "uuids": ["a@b.c"]}


def rand_json(rng, depth=0):
    kind = rng.random()
    if depth > 3 or kind < 0.6:
        return rng.choice(CATALOG_SCALARS)
    if kind < 0.8:
        return [rand_json(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {rng.choice(CATALOG_KEYS): rand_json(rng, depth + 1) for _ in range(rng.randint(0, 3))}


def mutate(rng, value):
    """A copy of a valid value with some parts, at any depth, replaced."""
    if rng.random() < 0.08:
        return rand_json(rng)
    if isinstance(value, dict):
        out = {k: mutate(rng, v) for k, v in value.items()}
        if rng.random() < 0.3:
            out[rng.choice(CATALOG_KEYS)] = rand_json(rng)
        return out
    if isinstance(value, list):
        return [mutate(rng, v) for v in value]
    return value


META_KEYS = ["uuid", "name", "description", "shell-version", "url", "version"]
JSON_SCALARS = [
    "null", "true", "false", "0", "1", "-1.5", "1e999", "NaN", '""', '"x"', '"a@b.c"', '"3.38"', '"45"',
    '"\\u0000"', '"\\ud800"', "9" * 5000,
]


def rand_json_value(rng, depth=0):
    kind = rng.random()
    if depth > 3 or kind < 0.6:
        return rng.choice(JSON_SCALARS)
    if kind < 0.8:
        return "[" + ", ".join(rand_json_value(rng, depth + 1) for _ in range(rng.randint(0, 3))) + "]"
    return "{" + ", ".join(f'"{rng.choice(META_KEYS)}": {rand_json_value(rng, depth + 1)}'
                           for _ in range(rng.randint(0, 3))) + "}"


def rand_metadata(rng):
    """Random bytes, any JSON value, or a valid object with a few keys changed."""
    kind = rng.random()
    if kind < 0.1:
        return bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 60)))
    if kind < 0.3:
        return rand_json_value(rng).encode()
    keys = {k: json.dumps(v) for k, v in json.loads(META).items()}
    for _ in range(rng.randint(0, 3)):
        keys[rng.choice(META_KEYS)] = rand_json_value(rng)
    return ("{" + ", ".join(f'"{k}": {v}' for k, v in keys.items()) + "}").encode()


warnings.simplefilter("ignore", UserWarning)  # duplicate member names are intended


class Base(unittest.TestCase):
    def inspect(self, data):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.zip")
            with open(p, "wb") as f:
                f.write(data)
            try:
                r = inspect_zip(p)
            except InstallError:
                r = None
            else:
                self.assertIsInstance(r, Inspected, data)
            env = {"XDG_DATA_HOME": os.path.join(d, "data"), "EXTSTORE_SHELL_DATA_HOME": os.path.join(d, "data")}
            with mock.patch.dict(os.environ, env):
                try:
                    install_zip(p)
                except InstallError:
                    pass
                except Exception as e:  # noqa: BLE001
                    self.fail(f"install_zip({data!r}) raised {type(e).__name__}: {e}")
                base = paths.user_extensions_dir()
                if base.is_dir():
                    self.assertEqual([x.name for x in base.glob(".extstore-*")], [], data)


class FuzzLinks(unittest.TestCase):
    def test_parse_only_raises_linkerror(self):
        rng = random.Random(1)
        for _ in range(ITERATIONS):
            s = rand_link(rng)
            try:
                r = links.parse(s)
            except links.LinkError:
                continue
            except Exception as e:  # noqa: BLE001
                self.fail(f"parse({s!r}) raised {type(e).__name__}: {e}")
            self.assertIsInstance(r, links.LinkAction)

    def test_query_url_only_raises_linkerror(self):
        rng = random.Random(6)
        for prefix in ("install?zip=", "catalog?url="):
            for tail in [""] + [rand_link(rng) for _ in range(ITERATIONS)]:
                s = f"{links.SCHEME}://{prefix}http://[{tail}"
                try:
                    links.parse(s)
                except links.LinkError:
                    continue
                except Exception as e:  # noqa: BLE001
                    self.fail(f"parse({s!r}) raised {type(e).__name__}: {e}")


class TestGitParseFuzz(unittest.TestCase):
    def test_parse_only_returns_gitref_or_raises_sourceerror(self):
        rng = random.Random(12)
        seeded_urls = [
            "http://[", "https://github.com/o/r/-/tree/main", "https://codeberg.org/o/r/src/branch/main/%2e%2e",
            "git+https://gitlab.com/o/r", "https://git.sr.ht/~o/r/tree/main", "https://example.org/o/r",
            "https://example.org/o/r/tree/main/]@", "https://example.org/a@b.zip", "file:///tmp/ext.zip",
        ]
        urls = seeded_urls + [rand_link(rng) for _ in range(ITERATIONS)]
        accepted = rejected = 0
        forges = set()
        for url in urls:
            ref, subdir = rand_text(rng), rand_text(rng)
            if url in seeded_urls:
                sha256 = "a" * 64 if url.endswith(".zip") else ""
            else:
                sha256 = "" if rng.random() < 0.8 else rand_text(rng, "0123456789abcdef", 64)
            try:
                parsed = gitsource.parse(url, ref=ref, subdir=subdir, sha256=sha256)
            except gitsource.SourceError:
                rejected += 1
                continue
            except Exception as e:  # noqa: BLE001
                self.fail(f"gitsource.parse({url!r}) raised {type(e).__name__}: {e}")
            self.assertIsInstance(parsed, gitsource.GitRef)
            accepted += 1
            forges.add(parsed.forge)
            self.assertIn(parsed.forge, {"github", "gitlab", "gitea", "sourcehut", "git", "zip"})
            if parsed.sha256:
                self.assertEqual(parsed.forge, "zip")
        self.assertGreater(accepted, 0)
        self.assertGreater(rejected, 0)
        self.assertEqual(forges, {"github", "gitlab", "gitea", "sourcehut", "git", "zip"})

    def test_find_extension_root_rejects_fuzzed_paths_outside_tree(self):
        rng = random.Random(13)
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            tree, outside = base / "tree", base / "outside"
            tree.mkdir()
            outside.mkdir()
            for root in (tree, outside):
                (root / "metadata.json").write_text(META)
                (root / "extension.js").write_text("x")
            subdirs = ["../x", "a/../../b", "", ".", "%2e%2e", "file://"] + [
                rand_text(rng) for _ in range(ITERATIONS)
            ]
            for subdir in subdirs:
                try:
                    found = find_extension_root(tree, subdir)
                except InstallError:
                    continue
                except Exception as e:  # noqa: BLE001
                    self.fail(f"find_extension_root({tree!r}, {subdir!r}) raised {type(e).__name__}: {e}")
                self.assertIn(tree.resolve(), (found.resolve(), *found.resolve().parents), subdir)


class FuzzReview(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)

    def check(self, data):
        (self.root / "metadata.json").write_bytes(data)
        try:
            rep = review.check_tree(self.root)
        except Exception as e:  # noqa: BLE001
            self.fail(f"check_tree({data[:200]!r}) raised {type(e).__name__}: {e}")
        self.assertIsInstance(rep.metadata, dict, data[:200])
        rep.to_json()
        rep.to_markdown()

    def test_random_metadata(self):
        rng = random.Random(5)
        for _ in range(ITERATIONS):
            self.check(rand_metadata(rng))

    def test_deep_nesting(self):
        for depth in (10, 1000, 100_000):
            for value in ("[" * depth + "]" * depth, '{"a": ' * depth + "1" + "}" * depth):
                for text in (value, *(f'{{"{k}": {value}}}' for k in META_KEYS)):
                    self.check(text.encode())


class FuzzZip(Base):
    def test_random_bytes(self):
        rng = random.Random(2)
        for _ in range(ITERATIONS // 4):
            self.inspect(bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 200))))

    def test_mutated_valid_zip(self):
        rng = random.Random(3)
        for _ in range(ITERATIONS // 4):
            b = bytearray(VALID)
            for _ in range(rng.randint(1, 8)):
                kind = rng.random()
                i = rng.randrange(len(b))
                if kind < 0.6:
                    b[i] = rng.getrandbits(8)
                elif kind < 0.8:
                    del b[i:i + rng.randint(1, 10)]
                else:
                    b[i:i] = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 10)))
            self.inspect(bytes(b))

    def test_random_member_names(self):
        rng = random.Random(4)
        parts = ["a", "..", ".", "", "C:", "x:y", "metadata.json", "extension.js", "\\", "é", "\x00"]
        for _ in range(ITERATIONS // 4):
            members = []
            for _ in range(rng.randint(1, 5)):
                name = rng.choice(["/", "", "\\"]) .join(rng.choice(parts) for _ in range(rng.randint(1, 4)))
                members.append((name or "q", rng.choice([META, "{}", "[]", "x", "extension.js"])))
            if rng.random() < 0.5:
                members += [("metadata.json", META), ("extension.js", "x")]
            try:
                data = make_zip(members)
            except (ValueError, zipfile.BadZipFile):
                continue
            self.inspect(data)


    def test_damaged_member_data(self):
        rng = random.Random(8)
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("metadata.json", META)
                zf.writestr("extension.js", "x" * 100, compress_type=method)
            valid = buf.getvalue()
            # Damage only extension.js, so inspect_zip still accepts the archive.
            start = valid.index(b"extension.js") + len("extension.js")
            end = valid.index(b"PK\x01\x02")
            for _ in range(ITERATIONS // 20):
                b = bytearray(valid)
                for _ in range(rng.randint(1, 4)):
                    b[rng.randrange(start, end)] = rng.getrandbits(8)
                self.inspect(bytes(b))


class FuzzSafeMember(unittest.TestCase):
    def test_accepted_names_are_safe(self):
        rng = random.Random(5)
        parts = ["a", "..", ".", "", "C:", "x:y", "\\", "é", "...", "a b"]
        for _ in range(ITERATIONS * 5):
            if rng.random() < 0.5:
                name = rand_text(rng, "a./\\:.. ", 12)
            else:
                name = rng.choice(["", "/", "\\"]).join(rng.choice(parts) for _ in range(rng.randint(0, 5)))
            if not _safe_member(name):
                continue
            self.assertNotIn("..", name.replace("\\", "/").split("/"), name)
            self.assertNotIn("..", PurePosixPath(name).parts, name)
            self.assertFalse(name.startswith(("/", "\\")), name)
            self.assertNotIn("\\", name)
            self.assertNotIn(":", PurePosixPath(name).parts[0], name)

    def test_known_bad(self):
        for n in ["../x", "a/../b", "/abs", "\\abs", "C:/x", "C:x", "a\\..\\b", ".."]:
            self.assertFalse(_safe_member(n), n)
        self.assertTrue(_safe_member("a/b.js"))


class FuzzManifest(unittest.TestCase):
    def check(self, text, user=True):
        try:
            r = tuna.parse_manifest(text, user=user)
        except InstallError:
            return None
        except Exception as e:  # noqa: BLE001
            self.fail(f"parse_manifest({text[:300]!r}) raised {type(e).__name__}: {e}")
        self.assertIsInstance(r, tuna.Manifest)
        return r

    def test_random_text(self):
        rng = random.Random(6)
        fragments = TOML_KEYS + TOML_SCALARS + [" = ", "\n", ".", "[[", "]]", "{", "]", ",", "#", '"""', "\\"]
        for _ in range(ITERATIONS):
            self.check("".join(rng.choice(fragments) if rng.random() < 0.8 else rand_text(rng, maxlen=6)
                               for _ in range(rng.randint(0, 12))), rng.random() < 0.5)

    def test_mutated_valid_manifest(self):
        rng = random.Random(7)
        accepted = sum(self.check(rand_manifest(rng), rng.random() < 0.5) is not None
                       for _ in range(ITERATIONS))
        # Both outcomes must occur, or the generator has stopped reaching the checks.
        self.assertGreater(accepted, 0)
        self.assertLess(accepted, ITERATIONS)

    def test_wrong_type_for_each_key(self):
        for key in sorted(tuna._TOP_KEYS):
            for value in TOML_SCALARS + ["[]", "[1]", "[[]]", "{}", "{a = 1}"]:
                with self.subTest(key=key, value=value[:20]):
                    self.check("\n".join(f"{k} = {v}" for k, v in {**MANIFEST, key: value}.items()))

    def test_deep_nesting(self):
        for key in sorted(tuna._TOP_KEYS):
            for kind in ("array", "table"):
                for depth in (10, 200, 5000):
                    with self.subTest(key=key, kind=kind, depth=depth):
                        keys = {**MANIFEST, key: deep_toml_value(kind, depth)}
                        self.check("\n".join(f"{k} = {v}" for k, v in keys.items()))
            with self.subTest(key=key, kind="dotted"):
                keys = {k: v for k, v in MANIFEST.items() if k != key}
                keys[key + ".a" * 5000] = "1"
                self.check("\n".join(f"{k} = {v}" for k, v in keys.items()))


class FuzzEgo(unittest.TestCase):
    """Records from extensions.gnome.org with values of the wrong type."""

    BAD = (None, True, False, 0, 5, -1, 10 ** 30, 10 ** 5000, 1.5, float("inf"), float("nan"), "", "x",
           "n/a", "12,000", "\u00b2", "http://[", "<![x", [], [1], ["a"], {}, {"a": 1}, {"47": {"version": []}},
           {"47": {"version": 10 ** 5000, "pk": "x"}})
    RECORD = {"uuid": "a@b.c", "name": "A", "description": "D", "creator": "me", "url": "https://x",
              "link": "/e/1/", "icon": "/i.png", "screenshot": "/s.png", "pk": 1, "downloads": 3,
              "shell_version_map": {"47": {"version": 2, "pk": 9}}}
    COMMENT = {"comment": "hi", "author": {"username": "bob"}, "date": {"standard": "d"}, "rating": 4}

    def check_listing(self, l):
        for value in (l.uuid, l.name, l.summary, l.description, l.author, l.homepage, l.icon, l.git_url,
                      *l.categories, *(s.url for s in l.screenshots), *(s.caption for s in l.screenshots)):
            self.assertIsInstance(value, str)
        self.assertIsInstance(l.popularity, int)
        str(l.popularity)
        for r in l.releases:
            version_key(r.version)
            for value in (r.version, *r.shell_versions):
                self.assertIsInstance(value, str)
        l.supported_shells()
        ego.newest_upload(l)

    def test_records(self):
        for key in self.RECORD:
            for bad in self.BAD:
                with self.subTest(key=key, bad=type(bad)):
                    d = {**self.RECORD, key: bad}
                    if key == "uuid" and not (isinstance(bad, str) and bad):
                        for parse in (ego.listing_from_json, ego.catalog_entry):
                            self.assertRaises(ValueError, parse, d)
                        continue
                    self.check_listing(ego.listing_from_json(d))
                    entry = ego.catalog_entry(d)
                    json.dumps(entry)
                    self.check_listing(ego.listing_from_entry(entry))

    def test_entries(self):
        entry = {**ego.catalog_entry(self.RECORD), "categories": ["Panel"]}
        for key in entry:
            for bad in self.BAD:
                with self.subTest(key=key, bad=type(bad)):
                    e = {**entry, key: bad}
                    if key == "uuid" and not (isinstance(bad, str) and bad):
                        self.assertRaises(ValueError, ego.listing_from_entry, e)
                    else:
                        self.check_listing(ego.listing_from_entry(e))
        for bad in self.BAD:
            for key in ("version", "shell_versions", "ego_version_pk"):
                e = {**entry, "releases": [{**entry["releases"][0], key: bad}]}
                self.check_listing(ego.listing_from_entry(e))
            self.check_listing(ego.listing_from_entry({**entry, "ego": {"downloads": bad}}))

    def test_not_a_record(self):
        for bad in (None, 5, "x", []):
            for parse in (ego.listing_from_json, ego.catalog_entry, ego.listing_from_entry):
                with self.subTest(bad=bad, parse=parse.__name__):
                    self.assertRaises(ValueError, parse, bad)

    def test_comments(self):
        for bad in self.BAD:
            ego.parse_comments(bad)
            self.assertIsInstance(ego.plain_text(bad), str)
            for key in self.COMMENT:
                with self.subTest(key=key, bad=type(bad)):
                    for c in ego.parse_comments([{**self.COMMENT, key: bad}, bad]):
                        self.assertIsInstance(c.author + c.text + c.date, str)
                        self.assertIn(c.stars, range(6))

    def test_oversized_character_reference(self):
        huge = "9" * 5000
        for bad in (f"&#{huge};", f'<a href="&#{huge};">x</a>'):
            with self.subTest(bad=bad[:12]):
                self.assertIsInstance(ego.plain_text(bad), str)
                got = ego.parse_comments([{"comment": "good"}, {"comment": bad}])
                self.assertEqual(got[0].text, "good")
        # Text parsed before the bad reference is kept.
        self.assertEqual(ego.plain_text(f"<p>kept</p><p>&#{huge};</p>"), "kept")

    def test_numbers_are_not_truncated(self):
        d = {**self.RECORD, "shell_version_map": {"45": {"version": 1.5, "pk": 1},
                                                  "46": {"version": 1.7, "pk": 2}}}
        got = [(r.version, r.shell_versions, r.ego_version_pk) for r in ego.listing_from_json(d).releases]
        self.assertEqual(got, [("1.5", ["45"], 1), ("1.7", ["46"], 2)])
        (rel,) = ego.listing_from_entry(
            {"uuid": "a@b", "releases": [{"version": 1.5, "shell_versions": [45.1, 3.38, 46]}]}).releases
        self.assertEqual((rel.version, rel.shell_versions), ("1.5", ["45.1", "3.38", "46"]))
        for bad in (float("inf"), float("nan")):
            (rel,) = ego.listing_from_entry(
                {"uuid": "a@b", "releases": [{"version": bad, "shell_versions": [bad]}]}).releases
            self.assertEqual((rel.version, rel.shell_versions), ("", []))
        # A fraction is not an id or a count.
        entry = ego.catalog_entry({**self.RECORD, "pk": 1.5, "downloads": 2.5,
                                   "shell_version_map": {"47": {"version": 2, "pk": 9.5}}})
        self.assertEqual((entry["ego"]["pk"], entry["ego"]["downloads"], entry["releases"][0]["ego_version_pk"]),
                         (None, 0, None))
        # A fractional rating still counts its whole stars.
        self.assertEqual(ego.parse_comments([{**self.COMMENT, "rating": 4.5}])[0].stars, 4)

    def test_random_markup(self):
        rng = random.Random(104)
        for _ in range(ITERATIONS):
            ego.plain_text("".join(rng.choice(("<", ">", "!", "[", "]", "-", "?", "/", "&", "#", ";",
                                               "p", "br", "CDATA", " ", "x", "\"", "="))
                                   for _ in range(rng.randint(0, 15))))

    def test_bad_record_is_skipped(self):
        records = [None, "x", {}, {"uuid": 5}, {"uuid": ["a"]}, self.RECORD]
        data = {"extensions": records, "numpages": "n/a"}
        with mock.patch.object(ego, "query_raw", return_value=data):
            items, pages = ego.query()
            self.assertEqual(([l.uuid for l in items], pages), (["a@b.c"], 1))
            items, pages, total = ego.browse()
            self.assertEqual(([l.uuid for l in items], pages, total), (["a@b.c"], 1, 1))
        for bad in self.BAD:
            for data in (bad, {"extensions": bad, "numpages": 1}):
                with mock.patch.object(ego, "query_raw", return_value=data):
                    self.assertEqual(ego.query()[0], [])
                    self.assertEqual(ego.browse()[0], [])
            with mock.patch.object(ego.net, "fetch_json", return_value=bad):
                self.assertIsNone(ego.info("a@b.c"))

    def test_reviews(self):
        for bad in (None, "x", [], {}, {"id": None}, {"id": "n/a"}, {"id": 1.5}, {"id": True}, {"id": 10 ** 5000}):
            with self.subTest(bad=bad), mock.patch.object(ego.net, "fetch_json", return_value=bad):
                self.assertRaises(ego.net.NetError, ego.reviews, "a@b.c")
        for bad in self.BAD:
            with self.subTest(bad=type(bad)), mock.patch.object(
                    ego.net, "fetch_json", side_effect=[{"id": 1, "rating": bad, "rated": bad}, []]):
                got = ego.reviews("a@b.c")
                self.assertTrue(math.isfinite(got.average))
                f"{got.average:.1f} {got.count}"


class FuzzCatalog(unittest.TestCase):
    def parse(self, **fields):
        return catalog.parse({"format": 1, **fields}, CATALOG_URL)

    def check_types(self, cat):
        """What the store and the UI rely on."""
        for l in cat.listings:
            for value in (l.uuid, l.name, l.summary, l.description, l.author, l.homepage, l.license,
                          l.icon, l.git_url, l.git_subdir, l.reviewed_by, *l.categories, *l.capabilities):
                self.assertIsInstance(value, str)
            self.assertIsInstance(l.popularity, int)
            for r in l.releases:
                version_key(r.version)
                for value in (r.download, r.sha256, r.commit, r.arch, *r.shell_versions):
                    self.assertIsInstance(value, str)
            l.release_for("48")
            l.supported_shells()
            ego.newest_upload(l)
        for sec in cat.sections:
            for value in (sec.id, sec.title, sec.style, sec.subtitle, *sec.uuids):
                self.assertIsInstance(value, str)

    def test_extensions_not_a_list(self):
        for bad in (None, 5, "x", {}):
            with self.subTest(bad=bad), self.assertRaises(catalog.CatalogError):
                self.parse(extensions=bad)

    def test_bad_nested_fields(self):
        for origin in ("", "ego"):
            for key, bad in [("releases", None), ("source", "x"), ("review", "yes"), ("ego", "x"),
                             ("screenshots", 5), ("categories", 5), ("icon", 5), ("icon", "http://[")]:
                with self.subTest(origin=origin, key=key, bad=bad):
                    cat = self.parse(extensions=[{**ENTRY, "origin": origin, key: bad}])
                    self.assertEqual([l.uuid for l in cat.listings], ["a@b.c"])
                    self.check_types(cat)

    def test_bad_release_is_skipped(self):
        for key, bad in [("download", 5), ("download", "http://["), ("sha256", [1])]:
            with self.subTest(key=key, bad=bad):
                rels = [{**RELEASE, key: bad}, {**RELEASE, "version": "2"}]
                cat = self.parse(extensions=[{**ENTRY, "releases": rels}])
                self.assertEqual([r.version for r in cat.listings[0].releases], ["2"])

    def test_bad_entry_is_skipped(self):
        for bad in (None, "x", {**ENTRY, "uuid": ["a"]}, {**ENTRY, "name": {}}):
            with self.subTest(bad=bad):
                self.assertEqual(len(self.parse(extensions=[bad, ENTRY]).listings), 1)

    def test_bad_sections(self):
        self.assertEqual(self.parse(sections=5).sections, [])
        cat = self.parse(sections=[5, {**SECTION, "title": []}, {**SECTION, "uuids": 5}])
        self.assertEqual([s.uuids for s in cat.sections], [[]])

    def test_falsy_or_bool_identity_is_missing(self):
        for bad in (False, True, 0):
            with self.subTest(bad=bad):
                cat = catalog.parse({"format": 1, "name": bad}, CATALOG_URL, "Configured")
                self.assertEqual(cat.name, "Configured")
                for key in ("uuid", "name"):
                    for origin in ("", "ego"):
                        entry = {**ENTRY, "origin": origin, key: bad}
                        self.assertEqual(self.parse(extensions=[entry]).listings, [], (key, origin))
                self.assertEqual(self.parse(sections=[{**SECTION, "title": bad}]).sections, [])
                rels = [{**RELEASE, "sha256": bad}]
                self.assertEqual(self.parse(extensions=[{**ENTRY, "releases": rels}]).listings[0].releases, [])

    def test_bool_is_not_text_or_number(self):
        rels = [{**RELEASE, "version": False, "shell_versions": [True, "48"], "ego_version_pk": True}]
        entry = {**ENTRY, "summary": False, "categories": [False, "Panel"], "releases": rels}
        listing = self.parse(extensions=[entry]).listings[0]
        self.assertEqual((listing.summary, listing.categories), ("", ["Panel"]))
        self.assertEqual((listing.releases[0].version, listing.releases[0].shell_versions), ("", ["48"]))
        listing = self.parse(extensions=[{**entry, "origin": "ego", "ego": {"downloads": True}}]).listings[0]
        self.assertEqual((listing.popularity, listing.releases[0].ego_version_pk), (0, None))

    def test_zero_version_is_kept(self):
        rels = [{**RELEASE, "version": 0}]
        self.assertEqual(self.parse(extensions=[{**ENTRY, "releases": rels}]).listings[0].releases[0].version, "0")

    def test_load_deeply_nested_json(self):
        with mock.patch.object(catalog.net, "fetch_cached", return_value=b"[" * 100000):
            with self.assertRaises(catalog.CatalogError):
                catalog.load(CATALOG_URL)

    def test_parse_only_raises_catalogerror(self):
        rng = random.Random(8)
        listings = rejected = 0
        for _ in range(ITERATIONS):
            entries = [{**ENTRY, "origin": rng.choice(["", "ego"]), "platform": rng.choice(["", "tuna"])}]
            data = mutate(rng, {"format": 1, "name": "c", "extensions": entries, "sections": [SECTION]})
            if isinstance(data, dict) and rng.random() < 0.9:
                data["format"] = 1
            try:
                cat = catalog.parse(data, CATALOG_URL)
            except catalog.CatalogError:
                rejected += 1
                continue
            except Exception as e:  # noqa: BLE001
                self.fail(f"parse() raised {type(e).__name__}: {e}")
            self.assertIsInstance(cat, catalog.Catalog)
            self.check_types(cat)
            listings += len(cat.listings)
        # Both outcomes must occur, or the generator has stopped reaching the checks.
        self.assertGreater(listings, 0)
        self.assertGreater(rejected, 0)


if __name__ == "__main__":
    unittest.main()
