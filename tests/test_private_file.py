"""Files that hold a session: the owner's alone from the first byte, and replaced whole."""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_unit3d_client  # noqa: F401  (sets the environment the client's imports read)

from vettarr import private_file
from vettarr.searcher.unit3d_client import Unit3dClient


class PrivateFileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "cookies.txt"

    def write(self, text: str = "new") -> None:
        private_file.write(self.path, lambda target: Path(target).write_text(text))

    def mode(self, path: Path | None = None) -> int:
        return (path or self.path).stat().st_mode & 0o777

    def test_it_is_private_before_it_holds_anything(self) -> None:
        seen = []

        def fill(target: str) -> None:
            seen.append((Path(target).parent.resolve(), self.mode(Path(target)), Path(target).read_text()))
            Path(target).write_text("new")

        old = os.umask(0)
        self.addCleanup(os.umask, old)
        private_file.write(self.path, fill)
        self.assertEqual(seen, [(self.dir.resolve(), 0o600, "")])
        self.assertEqual((self.path.read_text(), self.mode()), ("new", 0o600))

    def test_an_open_file_is_tightened_and_replaced_whole(self) -> None:
        self.path.write_text("old")
        self.path.chmod(0o644)
        with self.path.open() as reader:
            self.write()
            self.assertEqual(reader.read(), "old")
        self.assertEqual((self.path.read_text(), self.mode()), ("new", 0o600))

    def test_a_write_that_fails_leaves_the_old_file_and_nothing_else(self) -> None:
        self.path.write_text("old")

        def fill(target: str) -> None:
            Path(target).write_text("ha")
            raise OSError(errno.ENOSPC, "full")

        with self.assertRaises(OSError):
            private_file.write(self.path, fill)
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(os.listdir(self.dir), ["cookies.txt"])

    def test_a_symlink_stays_one_and_its_target_is_replaced(self) -> None:
        (self.dir / "real").mkdir()
        target = self.dir / "real" / "kept.txt"
        target.write_text("old")
        target.chmod(0o644)
        self.path.symlink_to(target)
        self.write()
        self.assertTrue(self.path.is_symlink())
        self.assertEqual((target.read_text(), self.mode(target)), ("new", 0o600))

    def test_a_file_that_cannot_be_renamed_over_is_written_in_place(self) -> None:
        for name, code in (("replace", errno.EBUSY), ("replace", errno.EXDEV)):
            with self.subTest(code=code):
                self.path.write_text("old")
                self.path.chmod(0o644)
                inode = self.path.stat().st_ino
                with mock.patch.object(private_file.os, name, side_effect=OSError(code, "no")):
                    self.write()
                self.assertEqual((self.path.read_text(), self.mode(), self.path.stat().st_ino), ("new", 0o600, inode))
                self.assertEqual(os.listdir(self.dir), ["cookies.txt"])

    def test_a_directory_that_takes_no_new_file_is_written_in_place(self) -> None:
        self.path.write_text("old")
        self.path.chmod(0o644)
        for code in (errno.EROFS, errno.EACCES):
            with self.subTest(code=code), \
                    mock.patch.object(private_file.tempfile, "mkstemp", side_effect=OSError(code, "no")):
                self.write()
                self.assertEqual((self.path.read_text(), self.mode()), ("new", 0o600))

    def test_a_new_file_where_none_can_be_made_is_an_error(self) -> None:
        with mock.patch.object(private_file.tempfile, "mkstemp", side_effect=OSError(errno.EACCES, "no")):
            with self.assertRaises(OSError):
                self.write()
        self.assertFalse(self.path.exists())

    def test_the_client_s_own_save_is_private(self) -> None:
        self.path.write_text("# Netscape HTTP Cookie File\n")
        self.path.chmod(0o644)
        client = Unit3dClient("https://tracker-a.example", str(self.path))
        client.session.cookies.set("sid", "invented", domain="tracker-a.example")
        client._save_cookies()
        self.assertIn("sid\tinvented", self.path.read_text())
        self.assertEqual(self.mode(), 0o600)


if __name__ == "__main__":
    unittest.main()
