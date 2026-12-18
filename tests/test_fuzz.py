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
from pathlib import PurePosixPath

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from extstore import links
from extstore.installer import InstallError, Inspected, _safe_member, inspect_zip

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
                return
            self.assertIsInstance(r, Inspected, data)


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


if __name__ == "__main__":
    unittest.main()
