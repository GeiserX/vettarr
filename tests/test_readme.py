"""What the README and the compose files tell a new user to run does what they say."""

import json
import queue
import re
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vettarr import demo, events
from vettarr.checker.policy import APPROVE, REJECT, REVIEW, evaluate
from vettarr.config import runtime
from vettarr.config.loader import load_text
from vettarr.web import cli, passwords

ROOT = Path(__file__).resolve().parents[1]
KID, ADULT = 17, 1


class SeerrRulesTests(unittest.TestCase):
    """The config under "Rules for Seerr requests"."""

    @classmethod
    def setUpClass(cls) -> None:
        block = re.search(r"```yaml\n(sources:.*?)```", (ROOT / "README.md").read_text(), re.S)
        env = dict.fromkeys(("SEERR_API_KEY", "TMDB_API_KEY", "JELLYFIN_API_KEY"), "k" * 16)
        cls.config = load_text(block[1], env={**env, "WEB_PASSWORD_HASH": passwords.hash_password("long enough")})

    def outcome(self, media_type: str, rating: str | None, sender: int) -> str:
        certification = {"US": rating} if rating else {}  # {} is what a title TMDB has no rating for gives
        signals = {"source": ["requests"], "sender": [str(sender)], "certification": certification}
        item = SimpleNamespace(media_type=media_type, title="A title")
        return evaluate(item, signals, self.config.policy).outcome

    def test_a_kid_s_request_is_approved_asked_about_or_declined_by_its_rating(self) -> None:
        for media_type, rating, expected in (
            ("movie", "PG", APPROVE), ("movie", "PG-13", REVIEW), ("movie", "R", REJECT), ("movie", None, REVIEW),
            ("series", "TV-PG", APPROVE), ("series", "TV-14", REVIEW), ("series", "TV-MA", REJECT),
        ):
            with self.subTest(media_type=media_type, rating=rating):
                self.assertEqual(self.outcome(media_type, rating, KID), expected)

    def test_everybody_else_has_only_the_rule_for_everybody(self) -> None:
        self.assertEqual(self.outcome("movie", "R", ADULT), APPROVE)
        self.assertEqual(self.outcome("movie", "NC-17", ADULT), REJECT)
        # Nobody rated it, so nothing says it is not NC-17: a person is asked, as for the kids.
        self.assertEqual(self.outcome("movie", None, ADULT), REVIEW)
        self.assertEqual(self.outcome("series", None, ADULT), REVIEW)

    def test_the_library_check_it_shows_has_its_scope(self) -> None:
        self.assertIn("library-check --scope kids", (ROOT / "README.md").read_text())
        self.assertEqual([scope.id for scope in self.config.policy.scopes], ["kids"])


class ImageTests(unittest.TestCase):
    def test_both_compose_files_run_the_version_of_this_checkout(self) -> None:
        """A release starts the image it built by this name: another version would start an older image."""
        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        for name in ("docker-compose.yml", "docker-compose.demo.yml"):
            with self.subTest(file=name):
                found = re.findall(r"image: drumsergio/vettarr:(\S+)", (ROOT / name).read_text())
                self.assertEqual(found, [version])


class DemoTests(unittest.TestCase):
    def test_serve_shows_the_seeded_rows_and_writes_to_nothing_outside(self) -> None:
        served = []

        async def serve(cfg) -> None:
            served.append((cfg, runtime.get_config()))

        self.addCleanup(runtime.reset)
        self.addCleanup(events.mark_all)
        with (
            mock.patch.dict("os.environ"), mock.patch.object(demo, "_run", mock.AsyncMock(return_value=(60, 109))),
            mock.patch.object(cli, "_serve_web", serve), mock.patch("builtins.print"),
        ):
            self.assertEqual(demo.main(["--serve"]), 0)
        ((cfg, everywhere),) = served
        self.assertIs(cfg, everywhere)
        self.assertTrue(cfg.dry_run)
        # No password, so without --bind only this machine reaches it.
        self.assertEqual((cfg.web.bind, cfg.web.port, cfg.web.auth), ("127.0.0.1", 4850, None))
        # What a visitor does is demo data too, or the next start refuses the database.
        with mock.patch.object(events, "_pending", queue.Queue()) as pending:
            events.emit(events.WOULD_HAVE, 7, dry_run=True)
            self.assertEqual(pending.get_nowait()[2:], (7, {"dry_run": True, "demo": True}))
        self.assertEqual({source.key for source in cfg.sources}, {"demo-group", "demo-bot"})

    def test_the_demo_is_published_on_this_machine_only(self) -> None:
        compose = (ROOT / "docker-compose.demo.yml").read_text()
        self.assertEqual(re.findall(r'- "([^"]*):4850"', compose), ["127.0.0.1:4850"])
        self.assertIn('command: ["vettarr", "demo-seed", "--serve", "--bind", "0.0.0.0"]', compose)

    def test_the_demo_leaves_no_volume_behind(self) -> None:
        """`down` keeps the anonymous volume of every path the image declares and the file does not cover."""
        (declared,) = re.findall(r"^VOLUME (\[.*\])$", (ROOT / "Dockerfile").read_text(), re.M)
        compose = (ROOT / "docker-compose.demo.yml").read_text()
        for folder in json.loads(declared):
            self.assertIn(f"      - {folder}\n", compose)


if __name__ == "__main__":
    unittest.main()
