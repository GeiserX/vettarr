"""Migration 0006 adds the retry columns and the named title, and changes nothing else."""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path
from unittest import mock

from vettarr.models import ContentCheck, MediaItem

_FILE = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0006_retries_and_named_title.py"


def _run(step: str) -> tuple[list[str], object]:
    spec = importlib.util.spec_from_file_location("_revision_0006", _FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out: list = []
    with mock.patch.object(module.op, "execute", out.append):
        getattr(module, step)()
    return [" ".join(str(s).split()) for s in out], module


class MigrationTests(unittest.TestCase):
    def test_it_only_adds_columns(self) -> None:
        sql, module = _run("upgrade")
        self.assertEqual(module.down_revision, "0005_delivery_targets")
        self.assertLessEqual(len(module.revision), 32)  # alembic_version is VARCHAR(32)
        for statement in sql:
            for forbidden in ("UPDATE ", "DELETE ", "DROP ", "NOT NULL", "RENAME", "DEFAULT", "ALTER TYPE"):
                self.assertNotIn(forbidden, statement.upper())
            self.assertEqual(statement.count("ADD COLUMN"), statement.count("ADD COLUMN IF NOT EXISTS"))

    def test_the_models_name_the_same_columns(self) -> None:
        added = re.findall(r"(?:ADD COLUMN IF NOT EXISTS) (\w+)", " ".join(_run("upgrade")[0]))
        dropped = re.findall(r"(?:DROP COLUMN IF EXISTS) (\w+)", " ".join(_run("downgrade")[0]))
        self.assertEqual(sorted(added), sorted(dropped))
        self.assertEqual(sorted(added), ["named_tmdb_id", "retry_after", "retry_count", "tmdb_original_title"])
        for name in added:
            table = ContentCheck if name == "tmdb_original_title" else MediaItem
            self.assertTrue(table.__table__.columns[name].nullable, name)


if __name__ == "__main__":
    unittest.main()
