# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeded, deterministic fuzzing of the parsers that take untrusted input."""

import io
import json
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
from extstore.installer import InstallError, Inspected, _safe_member, inspect_zip, install_zip

ITERATIONS = 2000
ALPHABET = (
    "abcxyz019 ./\\:?&=%#@[]{}\x00\n\t-_~é"
    "gnome-extensions-store://install?git=zip=https://http:file:///.zip"
)
FRAGMENTS = [
    "gnome-extensions-store:", "//", "install", "extension", "catalog", "?git=", "&zip=",
    "&sha256=", "&ref=", "&subdir=", "https://", "http://[", "git@", "ssh://", "file://",
    "..", "/", "\\", "C:", ".zip", "%00", "%2e%2e", "[", "]", "#", "\x00",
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


if __name__ == "__main__":
    unittest.main()
