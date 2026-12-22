import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import src.version as version

ROOT = Path(__file__).resolve().parent.parent


class VersionTests(unittest.TestCase):
    def test_pyproject_is_the_one_place_the_version_is_set(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        declared = re.search(r'^version = "([^"]+)"', text, re.M).group(1)
        self.assertEqual(version.pyproject_version(), declared)
        # uv.lock carries the same version, so `uv sync --locked` passes.
        lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
        locked = re.search(
            r'^name = "openfpl-scout-ai"\nversion = "([^"]+)"', lock, re.M
        ).group(1)
        self.assertEqual(locked, declared)
        # No other file pins it.
        for path in ("config/config.yaml", "src/models.py", "main.py"):
            self.assertNotIn(declared, (ROOT / path).read_text(encoding="utf-8"), path)

    def test_reads_version_from_the_project_table_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pyproject.toml"
            path.write_text(
                '[tool.other]\nversion = "9.9.9"\n\n'
                '[project]\nname = "x"\nversion = "1.2.3"\n\n'
                '[dependency-groups]\nversion = "0.0.1"\n',
                encoding="utf-8",
            )
            self.assertEqual(version.pyproject_version(path), "1.2.3")
            path.write_text('[project]\nname = "x"\n', encoding="utf-8")
            self.assertIsNone(version.pyproject_version(path))
            self.assertIsNone(version.pyproject_version(Path(folder) / "missing"))

    def test_environment_variable_overrides_the_version(self):
        with mock.patch.dict(os.environ, {"OPENFPL_VERSION": " 6.7.0-rc1 "}):
            self.assertEqual(version.resolve_version(), "6.7.0-rc1")
        with mock.patch.dict(os.environ, {"OPENFPL_VERSION": ""}):
            self.assertEqual(version.resolve_version(), version.pyproject_version())

    def test_falls_back_when_pyproject_is_unreadable(self):
        with mock.patch.dict(os.environ, {"OPENFPL_VERSION": ""}), mock.patch.object(
            version, "pyproject_version", return_value=None
        ), mock.patch.object(version, "installed_version", return_value=None):
            self.assertEqual(version.resolve_version(), "0.0.0")

    def test_finds_the_version_that_was_live_at_a_moment(self):
        def live(moment):
            return version.version_live_at(datetime.fromisoformat(moment))

        # Gameweek 16's forecast, captured minutes before its deadline.
        self.assertEqual(live("2026-12-19T10:50:45+00:00"), "6.5.0")
        self.assertEqual(live("2026-12-22T00:08:26+00:00"), "6.5.0")
        self.assertEqual(live("2026-12-22T00:08:27+00:00"), "6.6.0")
        self.assertIsNone(live("2026-08-01T00:00:00+00:00"))

    def test_app_and_responses_report_the_version(self):
        import main
        from src.models import ResponseModel, TeamRatingModel

        self.assertEqual(main.app.version, version.APP_VERSION)
        self.assertEqual(
            ResponseModel(scout_team=[], gameweek=1).version, version.APP_VERSION
        )
        self.assertEqual(
            TeamRatingModel.model_fields["version"].default, version.APP_VERSION
        )


if __name__ == "__main__":
    unittest.main()
