"""What a .torrent says, read the same way everywhere, and never past a limit."""
from __future__ import annotations

import ast
import hashlib
import pathlib
import unittest
from unittest import mock

from vettarr import bencode, ingest, release_name
from vettarr.checker import gather
from vettarr.searcher.qbittorrent_client import torrent_info_hash

_TESTS = pathlib.Path(__file__).parent


def encode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(map(encode, value)) + b"e"
    pairs = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in value.items())
    return b"d" + b"".join(encode(k) + encode(v) for k, v in pairs) + b"e"


def torrent(**info) -> bytes:
    info = {key.replace("_", " ") if key != "name_utf8" else "name.utf-8": v for key, v in info.items()}
    return encode({
        "announce": "http://tracker.invalid/announce", "creation date": 1700000000,
        "info": {"piece length": 16384, **info}, "url-list": ["http://seed.invalid/"],
    })


def files_of(data: bytes) -> list[str] | None:
    return ingest.torrent_name(data)[1] or None


def leaf(length: int = 1) -> dict:
    return {"": {"length": length, "pieces root": b"\x07" * 32}}


GENERATED = {
    "single file": torrent(name="Book.epub", length=5, pieces=b"\0" * 20),
    "multi file": torrent(name="Pack", pieces=b"\xff" * 40, files=[
        {"length": 1, "path": ["a.mkv"]}, {"length": 2, "path": ["Sample", "b.mkv"]},
    ]),
    "v2": torrent(name="Pack", meta_version=2, file_tree={"a.mkv": leaf(), "Extras": {"b.mkv": leaf()}}),
    "hybrid": torrent(
        name="Pack", meta_version=2, pieces=b"\1" * 20,
        files=[{"length": 1, "path": ["a.mkv"]}, {"length": 1, "path": ["Extras", "b.mkv"]}],
        file_tree={"a.mkv": leaf(), "Extras": {"b.mkv": leaf()}},
    ),
    "a comment that contains 4:info": encode({
        "comment": "4:infod4:name1:xe", "info": {"name": "x", "length": 1}, "zz": 1,
    }),
    "cut short after info": encode({"info": {"name": "x", "length": 1}})[:-1] + b"7:comment99:x",
}


# Not bencode: a dictionary keyed by a list. The reader before this one skipped
# over it and hashed it all the same.
KEYED_BY_A_LIST = b"d4:infodl1:ae1:b4:name1:xee"


def _in_the_tests() -> list[bytes]:
    """Every byte string written in the tests that opens like a torrent."""
    found = []
    for path in sorted(_TESTS.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, bytes) and node.value.startswith(b"d"):
                found.append(node.value)
    return found


def _recursive_hash(data: bytes) -> str | None:
    """The reader this app had before: it recursed, and hashed what it skipped over."""
    def skip(pos: int) -> int:
        token = data[pos:pos + 1]
        if token == b"i":
            end = data.index(b"e", pos + 1)
            int(data[pos + 1:end])
            return end + 1
        if token in (b"l", b"d"):
            pos += 1
            while data[pos:pos + 1] != b"e":
                pos = skip(pos)
                if token == b"d":
                    pos = skip(pos)
            return pos + 1
        if not token.isdigit():
            raise ValueError("invalid")
        colon = data.index(b":", pos)
        end = colon + 1 + int(data[pos:colon])
        if end > len(data):
            raise ValueError("truncated")
        return end

    try:
        pos = 1
        while data[pos:pos + 1] != b"e":
            start = skip(pos)
            key, pos = data[data.index(b":", pos) + 1:start], skip(start)
            if key == b"info":
                return hashlib.sha1(data[start:pos]).hexdigest()
    except (IndexError, ValueError, RecursionError):
        pass
    return None


class InfoHashTests(unittest.TestCase):
    def test_the_hash_is_of_the_original_bytes_as_before(self) -> None:
        samples = [*GENERATED.values(), *_in_the_tests()]
        self.assertGreater(sum(_recursive_hash(d) is not None for d in samples), 8)
        for data in samples:
            if data == KEYED_BY_A_LIST:
                self.assertIsNone(torrent_info_hash(data))
                continue
            with self.subTest(data=data[:80]):
                self.assertEqual(torrent_info_hash(data), _recursive_hash(data))

    def test_every_generated_torrent_has_one(self) -> None:
        for what, data in GENERATED.items():
            with self.subTest(what=what):
                self.assertRegex(torrent_info_hash(data) or "", r"^[0-9a-f]{40}$")

    def test_keys_out_of_order_and_odd_integers_are_hashed_as_written(self) -> None:
        info = b"d4:name1:x6:lengthi007ee"
        self.assertEqual(torrent_info_hash(b"d4:info" + info + b"e"), hashlib.sha1(info).hexdigest())

    def test_only_the_info_of_the_torrent_itself_counts(self) -> None:
        info = encode({"length": 1, "name": "film.mkv"})
        data = b"d1:ad4:info" + encode({"name": "other"}) + b"e4:info" + info + b"e"
        self.assertEqual(torrent_info_hash(data), hashlib.sha1(info).hexdigest())

    def test_the_name_of_a_torrent_too_large_to_decode(self) -> None:
        names = {what: "Pack" for what in GENERATED} | {
            "single file": "Book.epub", "a comment that contains 4:info": "x", "cut short after info": "x",
        }
        with mock.patch.object(bencode, "MAX_NODES", 2):
            for what, data in GENERATED.items():
                with self.subTest(what=what):
                    self.assertEqual(bencode.name_of(data, 4096), names[what])
        self.assertEqual(bencode.name_of(torrent(name="é" * 50, length=1), 10), "é" * 10)
        # A key that is only part of the one asked for is another key.
        self.assertEqual(bencode.name_of(b"d1:id4:name1:xe4:infod1:n1:x4:name1:yee", 10), "y")
        for data in (b"", b"<html>", b"de", b"d4:infoi1ee", b"d4:infod4:namei1eee", b"d4:infod4:name0:ee"):
            with self.subTest(data=data):
                self.assertIsNone(bencode.name_of(data, 10))

    def test_what_is_malformed_before_the_end_of_info_has_none(self) -> None:
        for data in (b"", b"i1e", b"d4:infoe", b"d4:infod4:nameee", KEYED_BY_A_LIST, b"d4:infol1:a", b"d4:info9:xe",
                     b"di1e4:infodee", b"<html>", b"d1:a1:be"):
            with self.subTest(data=data):
                self.assertIsNone(torrent_info_hash(data))

    def test_of_two_info_dictionaries_the_first_is_hashed_and_read(self) -> None:
        """The download client takes the first; reading the last would judge another torrent."""
        first, second = encode({"length": 1, "name": "setup.exe"}), encode({"length": 1, "name": "film.mkv"})
        data = b"d4:info" + first + b"4:info" + second + b"e"
        self.assertEqual(torrent_info_hash(data), hashlib.sha1(first).hexdigest())
        self.assertEqual(ingest.torrent_name(data)[0], "setup.exe")
        self.assertEqual(files_of(data), ["setup.exe"])


class NulTests(unittest.TestCase):
    """Postgres stores no NUL: one in a name lost the whole post."""

    def test_no_name_that_is_read_has_one(self) -> None:
        data = torrent(name="Har\0bour.mkv", length=1)
        self.assertEqual(ingest.torrent_name(data), ("Har\ufffdbour.mkv", ["Har\ufffdbour.mkv"]))
        self.assertEqual(bencode.names_and_size(data)[0], ["Har\ufffdbour.mkv"])
        self.assertEqual(release_name.magnet_name("magnet:?xt=urn:btih:1&dn=Harbour%00Light"), "Harbour Light")

    def test_a_failed_statement_does_not_log_what_the_post_says(self) -> None:
        from vettarr.database import engine

        self.assertTrue(engine.sync_engine.hide_parameters)


class LimitTests(unittest.TestCase):
    def test_a_flood_of_tiny_values_is_refused_as_too_large(self) -> None:
        for what, unit in {"empty lists": b"le", "empty strings": b"0:", "numbers": b"i0e"}.items():
            with self.subTest(what=what):
                size = ingest.MAX_TORRENT_BYTES // len(unit)
                with self.assertRaises(bencode.TooLarge):
                    bencode.decode(b"l" + unit * size + b"e")

    def test_nesting_is_bounded_without_recursion(self) -> None:
        deep = bencode.MAX_DEPTH
        self.assertIsInstance(bencode.decode(b"l" * deep + b"e" * deep), list)
        with self.assertRaises(ValueError):
            bencode.decode(b"l" * (deep + 1) + b"e" * (deep + 1))

    def test_numbers_and_lengths_have_bounded_digits(self) -> None:
        self.assertEqual(bencode.decode(b"i-18446744073709551615e"), -18446744073709551615)
        for data in (b"i" + b"9" * 21 + b"e", b"0" * 11 + b":", b"9" * 100_000 + b":", b"i" + b"9" * 100_000):
            with self.subTest(data=data[:20]), self.assertRaises(ValueError):
                bencode.decode(data)

    def test_malformed_bencode_is_a_value_error(self) -> None:
        for data in (b"", b"l", b"d", b"d1:ae", b"d1:a", b"di1ei2ee", b"dl1:ae1:be", b"i e", b"i--1e", b"ie",
                     b"5:ab", b"5", b"x", b"e", b"l1:a", b"d4:infod4:name5:xe"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                bencode.decode(data)

    def test_an_honest_torrent_of_fifty_thousand_files_is_read(self) -> None:
        """The costliest honest shape: hybrid, with a padding file after each file."""
        count = 50_000
        files, tree = [], {}
        for n in range(count):
            name = f"IMG_{n:06d}.jpg"
            files.append({"length": 100, "path": [name]})
            files.append({"attr": "p", "length": 16284, "path": [".pad", "16284"]})
            tree[name] = leaf(100)
        data = torrent(name="Photos", meta_version=2, pieces=b"\0" * 20 * count, files=files, file_tree=tree)
        self.assertLess(len(data), ingest.MAX_TORRENT_BYTES)
        self.assertIsNotNone(torrent_info_hash(data))
        self.assertEqual(ingest.torrent_name(data)[0], "Photos")
        self.assertEqual(gather.file_signals(files_of(data)), {
            "file_count": 2 * count, "file_extensions": ["jpg"],
        })

    def test_a_torrent_over_the_limit_has_no_name_or_files_but_its_hash(self) -> None:
        with mock.patch.object(bencode, "MAX_NODES", 10):
            data = GENERATED["multi file"]
            self.assertEqual(ingest.torrent_name(data), (None, []))
            self.assertIsNone(files_of(data))
            self.assertEqual(torrent_info_hash(data), _recursive_hash(data))


class FileListTests(unittest.TestCase):
    """A file rule reads every file any client could see."""

    def assert_files(self, expected: list[str], data: bytes) -> None:
        self.assertEqual(ingest.torrent_name(data)[1], expected)

    def test_the_generated_ones(self) -> None:
        self.assert_files(["Book.epub"], GENERATED["single file"])
        for what in ("multi file", "v2", "hybrid"):
            with self.subTest(what=what):
                names = files_of(GENERATED[what])
                self.assertEqual(sorted(names), ["a.mkv", "b.mkv"])

    def test_a_setup_only_the_utf8_path_names_is_seen(self) -> None:
        data = torrent(name="Pack", files=[{"length": 1, "path": ["a.mkv"], "path.utf-8": ["setup.exe"]}])
        self.assert_files(["setup.exe", "a.mkv"], data)

    def test_a_setup_only_the_file_tree_names_is_seen(self) -> None:
        data = torrent(
            name="Pack", files=[{"length": 1, "path": ["a.mkv"]}],
            file_tree={"a.mkv": leaf(), "Extras": {"setup.exe": leaf()}},
        )
        self.assert_files(["a.mkv", "setup.exe"], data)
        single = torrent(name="film.mkv", length=1, file_tree={"setup.exe": leaf()})
        self.assert_files(["film.mkv", "setup.exe"], single)

    def test_a_setup_only_one_of_the_two_names_names_is_seen(self) -> None:
        data = torrent(name="setup.exe", name_utf8="film.mkv", length=1)
        self.assert_files(["film.mkv", "setup.exe"], data)
        self.assertEqual(ingest.torrent_name(data)[0], "film.mkv")

    def test_an_old_encoding_beside_its_utf8_name_is_one_file(self) -> None:
        name = "Película.mkv"
        data = torrent(name=name.encode("latin-1"), name_utf8=name, length=1)
        self.assertEqual(ingest.torrent_name(data), (name, [name]))
        packed = torrent(name="Pack", files=[
            {"length": 1, "path": [name.encode("latin-1")], "path.utf-8": [name]},
            {"length": 1, "path": ["same.srt"], "path.utf-8": ["same.srt"]},
        ])
        self.assert_files([name, "same.srt"], packed)

    def test_an_old_encoding_that_says_something_else_is_a_second_name(self) -> None:
        """"exe" has no extension and "x.exe" has: compared by their last part alone they were one."""
        for plain, utf8 in ((b"\xff.exe", b"exe"), (b"\xffexe", b"x.exe"), (b"\xff.exe", b"film.mkv")):
            both = [utf8.decode(), plain.decode("utf-8", "replace")]
            with self.subTest(plain=plain, utf8=utf8):
                self.assert_files(both, torrent(name="Pack", files=[
                    {"length": 1, "path": [plain], "path.utf-8": [utf8]},
                ]))
                self.assert_files(both, torrent(name=plain, name_utf8=utf8, length=1))
                self.assertIn("exe", gather.file_signals(both)["file_extensions"])

    def test_an_old_encoding_that_names_another_title_is_a_second_name(self) -> None:
        """Both end in "mkv", and only one of them is the title that was checked."""
        utf8, plain = "Dune.2021.1080p.BluRay.mkv", b"Completely.Different.Film.2024.\xe9.mkv"
        both = [utf8, plain.decode("utf-8", "replace")]
        self.assert_files(both, torrent(name=plain, name_utf8=utf8, length=1))
        self.assertEqual(sorted(bencode.names_and_size(torrent(name=plain, name_utf8=utf8, length=1))[0]), sorted(both))

    def test_a_name_that_is_all_extension_does_not_hide_one_that_has_it(self) -> None:
        """".exe" has no extension to a rule, "\\xff.exe" has."""
        for data in (
            torrent(name="Pack", files=[{"length": 1, "path": [b"\xff.exe"], "path.utf-8": [b".exe"]}]),
            torrent(**{"name": b"\xff.exe", "name.utf-8": b".exe", "length": 1}),
        ):
            with self.subTest(data=data[:40]):
                self.assertEqual(gather.file_signals(files_of(data))["file_extensions"], ["exe"])

    def test_the_same_name_in_two_folders_is_two_files(self) -> None:
        files = [{"length": 1, "path": [d, "cover.jpg"]} for d in ("A", "B")]
        tree = {d: {"cover.jpg": leaf()} for d in ("A", "B")}
        self.assert_files(["cover.jpg"] * 2, torrent(name="Pack", files=files))
        self.assert_files(["cover.jpg"] * 2, torrent(name="Pack", file_tree=tree))
        self.assert_files(["cover.jpg"] * 2, torrent(name="Pack", files=files, file_tree=tree))

    def test_a_folder_that_is_also_a_file_hides_nothing(self) -> None:
        data = torrent(name="Pack", file_tree={"a": {**leaf(), "setup.exe": leaf()}, "junk": 5})
        self.assert_files(["a", "setup.exe"], data)

    def test_a_deep_file_tree_is_walked_without_recursion(self) -> None:
        tree: bytes = encode({"setup.exe": leaf()})
        for _ in range(900):
            tree = b"d1:d" + tree + b"e"
        self.assert_files(["setup.exe"], b"d4:infod9:file tree" + tree + b"4:name1:xee")


if __name__ == "__main__":
    unittest.main()
