import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest.mock import patch

import pandas as pd

from src.data_archive import DataArchive

# GW1 is final, GW2 is in progress, and GW3 is open until its deadline.
BEFORE_GW3_DEADLINE = datetime(2026, 8, 27, 12, tzinfo=timezone.utc)
AFTER_GW3_DEADLINE = datetime(2026, 8, 29, 10, 1, tzinfo=timezone.utc)
# What a GW3 prediction saves once match history is in the archive.
FORECAST_FILES = [
    "enriched/history/before_gw_03.csv",
    "metadata/gw_03.json",
    "official/snapshots/gw_03/bootstrap.json",
    "official/snapshots/gw_03/fixtures.json",
    "predictions/gw_03.csv",
]


def fixed_clock(moment=BEFORE_GW3_DEADLINE):
    return lambda: moment


class FakeOfficialClient:
    def __init__(self):
        self.live_calls = []
        self.history_calls = []

    def bootstrap(self):
        return {
            "events": [
                {
                    "id": 1,
                    "deadline_time": "2026-08-15T10:00:00Z",
                    "finished": True,
                    "data_checked": True,
                    "is_current": False,
                },
                {
                    "id": 2,
                    "deadline_time": "2026-08-22T10:00:00Z",
                    "finished": False,
                    "is_current": True,
                },
                {
                    "id": 3,
                    "deadline_time": "2026-08-29T10:00:00Z",
                    "finished": False,
                    "is_next": True,
                },
            ],
            "elements": [{"id": 10, "web_name": "Player"}],
            "teams": [{"id": 1, "name": "Arsenal"}],
            "total_players": 1000,
        }

    def fixtures(self):
        return [{"id": 100, "event": 3}]

    def event_live(self, gameweek):
        self.live_calls.append(gameweek)
        return {
            "elements": [
                {"id": 10, "stats": {"minutes": 90, "total_points": gameweek}}
            ]
        }

    def player_history(self, gameweek, selectable_only=True):
        self.history_calls.append((gameweek, selectable_only))
        return pd.DataFrame(
            [
                {
                    "id": 10,
                    "web_name": "Player",
                    "gameweek": 1,
                    "minutes": 90,
                    "total_points": 6,
                    "official_bps": 24,
                    "official_selected": 120,
                    "selected_by_percent": 45.0,
                }
            ]
        )


class MidSeasonClient(FakeOfficialClient):
    """Later gameweeks follow, so GW3 is not the season's last deadline."""

    def __init__(self, last_gameweek=4):
        super().__init__()
        self.last_gameweek = last_gameweek
        self.ownership = 45.0
        self.finished_gameweeks = [1]
        # Players whose history requests fail, as the real client reports them.
        self.skipped_players = []

    def finish_gameweek_2(self):
        self.finished_gameweeks = [1, 2]

    def bootstrap(self):
        payload = super().bootstrap()
        payload["events"].extend(
            {"id": number, "deadline_time": deadline}
            for number, deadline in (
                (4, "2026-09-05T10:00:00Z"),
                (5, "2026-09-12T10:00:00Z"),
            )
            if number <= self.last_gameweek
        )
        for event in payload["events"]:
            event["finished"] = event["id"] in self.finished_gameweeks
            event["data_checked"] = event["finished"]
        payload["elements"][0]["selected_by_percent"] = self.ownership
        return payload

    def player_history(self, gameweek, selectable_only=True):
        history = super().player_history(gameweek, selectable_only)
        result = pd.concat(
            [
                history.assign(
                    id=player, gameweek=number, selected_by_percent=self.ownership
                )
                for number in self.finished_gameweeks
                if number < gameweek
                for player in (10, 11)
                if player not in self.skipped_players
            ],
            ignore_index=True,
        )
        result.attrs["skipped_players"] = list(self.skipped_players)
        return result


class SlowDownloadClient(MidSeasonClient):
    """Its archive download lasts until the test lets it finish."""

    def __init__(self, skipped_players):
        super().__init__()
        self.skipped_players = skipped_players
        self.downloading = Event()
        self.finish_download = Event()
        self.timed_out = False

    def player_history(self, gameweek, selectable_only=True):
        history = super().player_history(gameweek, selectable_only)
        if not selectable_only:
            self.downloading.set()
            self.timed_out = not self.finish_download.wait(timeout=5)
        return history


def prediction_frame(gameweek=3):
    frame = pd.DataFrame(
        [
            {
                "id": 10,
                "web_name": "Player",
                "gameweek": gameweek,
                "expected_points": 5.5,
            }
        ]
    )
    frame.attrs["gameweek"] = gameweek
    frame.attrs["source"] = "official-fpl+fpl-data"
    frame.attrs["inference"] = {
        "strategy": "model-ensemble",
        "successful_models": ["ridge"],
    }
    return frame


class DataArchiveTests(unittest.TestCase):
    def test_data_root_environment_moves_archive_to_mounted_directory(self):
        with patch.dict("os.environ", {"OPENFPL_DATA_ROOT": "/data"}, clear=False):
            archive = DataArchive.from_config(
                {"data_archive": {"enabled": True, "root_path": "data/archive"}}
            )

        self.assertEqual(archive.root_path, Path("/data/archive"))

    def test_writes_season_gameweek_training_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            official = client.player_history(3)
            enriched = official.assign(total_shots=3)
            predictions = prediction_frame()

            result = archive.capture_inference(
                official_client=client,
                prediction_gameweek=3,
                official_history=official,
                enriched_history=enriched,
                predictions=predictions,
                source="official-fpl+fpl-data",
                enrichment={"provider": "fpl-data", "status": "applied"},
                model_versions={"ridge": {"version": "v1"}},
            )
            predictions.attrs["archive"] = result
            squad_result = archive.capture_squad(predictions, predictions)

            season = Path(directory) / "2026-2027"
            expected = [
                season / "official/snapshots/gw_03/bootstrap.json",
                season / "official/snapshots/gw_03/fixtures.json",
                season / "official/history/before_gw_02.csv",
                season / "official/player-stats/gw_01.csv",
                season / "official/live/gw_01.json",
                season / "official/live/gw_02.json",
                season / "enriched/history/before_gw_03.csv",
                season / "enriched/player-stats/gw_01.csv",
                season / "predictions/gw_03.csv",
                season / "metadata/gw_03.json",
                season / "squads/gw_03.json",
            ]
            self.assertEqual(result["status"], "saved")
            self.assertTrue(result["prediction_archived"])
            self.assertEqual(squad_result["status"], "saved")
            self.assertTrue(all(path.is_file() for path in expected))
            self.assertIn(
                "official_bps",
                pd.read_csv(season / "official/player-stats/gw_01.csv").columns,
            )
            self.assertIn(
                "total_shots",
                pd.read_csv(season / "enriched/player-stats/gw_01.csv").columns,
            )
            metadata = json.loads(
                (season / "metadata/gw_03.json").read_text(encoding="utf-8")
            )
            self.assertEqual(metadata["prediction_gameweek"], 3)
            self.assertEqual(metadata["official_history_before_gameweek"], 2)
            self.assertEqual(metadata["official_total_players"], 1000)
            self.assertEqual(metadata["live_gameweeks"], [1, 2])
            self.assertEqual(client.live_calls, [1, 2])

    def test_does_not_refetch_finalized_live_gameweek(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [BEFORE_GW3_DEADLINE]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            history = client.player_history(3)
            predictions = prediction_frame()
            arguments = {
                "official_client": client,
                "prediction_gameweek": 3,
                "official_history": history,
                "enriched_history": history,
                "predictions": predictions,
                "source": "official-fpl",
                "enrichment": {"status": "disabled"},
                "model_versions": {},
            }

            archive.capture_inference(**arguments)
            # GW1 settled 30 minutes after its data check was first seen.
            moment[0] += timedelta(minutes=31)
            archive.capture_inference(**arguments)

            self.assertEqual(client.live_calls, [1, 2, 2])

    def test_refetches_finished_live_gameweek_until_it_settles_after_data_check(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            moment = [BEFORE_GW3_DEADLINE]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            payload = client.bootstrap()
            payload["events"][0]["data_checked"] = False
            client.bootstrap = lambda: payload
            history = client.player_history(3)
            arguments = {
                "official_client": client,
                "prediction_gameweek": 3,
                "official_history": history,
                "enriched_history": history,
                "predictions": prediction_frame(),
                "source": "official-fpl",
                "enrichment": {"status": "disabled"},
                "model_versions": {},
            }

            archive.capture_inference(**arguments)
            archive.capture_inference(**arguments)
            payload["events"][0]["data_checked"] = True
            archive.capture_inference(**arguments)
            moment[0] += timedelta(minutes=10)
            archive.capture_inference(**arguments)
            moment[0] += timedelta(minutes=21)
            archive.capture_inference(**arguments)

            # Fetched on both captures before the data check and until 30
            # minutes after it was first seen, then frozen.
            self.assertEqual(client.live_calls.count(1), 4)

    def test_requests_for_closed_gameweeks_never_replace_archived_forecasts(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            season = Path(directory) / "2026-2027"
            earlier_forecast = season / "predictions/gw_02.csv"
            earlier_forecast.parent.mkdir(parents=True)
            earlier_forecast.write_text("id,expected_points\n10,4.0\n")
            history = client.player_history(2)

            for gameweek in (1, 2, 5):
                with self.subTest(gameweek=gameweek):
                    predictions = prediction_frame(gameweek)
                    result = archive.capture_inference(
                        official_client=client,
                        prediction_gameweek=gameweek,
                        official_history=history,
                        enriched_history=history,
                        predictions=predictions,
                        source="official-fpl",
                        enrichment={"status": "disabled"},
                        model_versions={},
                    )
                    predictions.attrs["archive"] = result
                    squad_result = archive.capture_squad(predictions, predictions)

                    self.assertEqual(result["status"], "saved")
                    self.assertFalse(result["prediction_archived"])
                    self.assertIn("open: 3", result["prediction_skipped_reason"])
                    self.assertEqual(squad_result["status"], "skipped")
                    for folder in ("metadata", "squads"):
                        target = season / folder / f"gw_{gameweek:02d}.json"
                        self.assertFalse(target.exists())

            self.assertEqual(
                earlier_forecast.read_text(), "id,expected_points\n10,4.0\n"
            )
            self.assertTrue((season / "official/history/before_gw_02.csv").is_file())

    def test_archived_history_does_not_present_capture_ownership_as_historical(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            history = client.player_history(3)

            archive.capture_inference(
                official_client=client,
                prediction_gameweek=3,
                official_history=history,
                enriched_history=history,
                predictions=prediction_frame(),
                source="official-fpl+fpl-data",
                enrichment={"status": "applied"},
                model_versions={},
            )

            season = Path(directory) / "2026-2027"
            for relative in (
                "official/history/before_gw_02.csv",
                "official/player-stats/gw_01.csv",
                "enriched/history/before_gw_03.csv",
            ):
                with self.subTest(file=relative):
                    frame = pd.read_csv(season / relative)
                    self.assertTrue(frame["selected_by_percent"].isna().all())
                    self.assertEqual(
                        frame["selected_by_percent_at_capture"].tolist(), [45.0]
                    )
                    self.assertEqual(frame["official_selected"].tolist(), [120])

    def test_enriched_stats_skip_gameweeks_fpl_data_has_not_published(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            history = pd.concat(
                [client.player_history(3), client.player_history(3).assign(gameweek=2)],
                ignore_index=True,
            )

            archive.capture_inference(
                official_client=client,
                prediction_gameweek=3,
                official_history=history,
                enriched_history=history,
                predictions=prediction_frame(),
                source="official-fpl+fpl-data",
                enrichment={"status": "applied", "unenriched_gameweeks": [2]},
                model_versions={},
            )

            stats = Path(directory) / "2026-2027/enriched/player-stats"
            self.assertTrue((stats / "gw_01.csv").is_file())
            self.assertFalse((stats / "gw_02.csv").exists())

    def test_unchanged_squad_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            history = client.player_history(3)
            predictions = prediction_frame()
            predictions.attrs["archive"] = archive.capture_inference(
                official_client=client,
                prediction_gameweek=3,
                official_history=history,
                enriched_history=history,
                predictions=predictions,
                source="official-fpl",
                enrichment={"status": "disabled"},
                model_versions={},
            )

            first = archive.capture_squad(predictions, predictions)
            second = archive.capture_squad(predictions, predictions)

            self.assertEqual(first["status"], "saved")
            self.assertEqual(second["status"], "unchanged")

    def test_cached_predictions_never_write_a_squad_after_the_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 29, 9, 58, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            history = client.player_history(3)
            predictions = prediction_frame()
            predictions.attrs["archive"] = archive.capture_inference(
                official_client=client,
                prediction_gameweek=3,
                official_history=history,
                enriched_history=history,
                predictions=predictions,
                source="official-fpl",
                enrichment={"status": "disabled"},
                model_versions={},
            )

            # The same cached predictions are served two minutes after the
            # GW3 deadline (10:00 UTC).
            moment[0] = datetime(2026, 8, 29, 10, 2, tzinfo=timezone.utc)
            result = archive.capture_squad(predictions, predictions)

            self.assertEqual(
                predictions.attrs["archive"]["open_until_utc"],
                "2026-08-29T10:00:00+00:00",
            )
            self.assertEqual(result, {"status": "skipped", "reason": "gameweek-closed"})
            self.assertFalse((Path(directory) / "2026-2027/squads/gw_03.json").exists())

    def test_archive_failure_does_not_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root_file = Path(directory) / "not-a-directory"
            root_file.write_text("occupied", encoding="utf-8")
            archive = DataArchive(root_file, enabled=True, clock=fixed_clock())
            history = FakeOfficialClient().player_history(3)

            result = archive.capture_inference(
                official_client=FakeOfficialClient(),
                prediction_gameweek=3,
                official_history=history,
                enriched_history=history,
                predictions=prediction_frame(),
                source="official-fpl",
                enrichment={"status": "disabled"},
                model_versions={},
            )

            self.assertEqual(result["status"], "failed")
            self.assertIn("Not a directory", result["error"])

    def test_final_gameweek_uses_history_cutoff_39(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            client = FakeOfficialClient()
            payload = client.bootstrap()
            payload["events"] = [
                {
                    "id": gameweek,
                    "deadline_time": f"2026-08-{min(gameweek, 28):02d}T10:00:00Z",
                    "finished": True,
                    "is_current": gameweek == 38,
                }
                for gameweek in range(1, 39)
            ]
            client.bootstrap = lambda: payload
            history = client.player_history(38)

            archive.capture_inference(
                official_client=client,
                prediction_gameweek=38,
                official_history=history,
                enriched_history=history,
                predictions=prediction_frame(),
                source="official-fpl",
                enrichment={"status": "disabled"},
                model_versions={},
            )

            self.assertIn((39, False), client.history_calls)
            self.assertTrue(
                (
                    Path(directory)
                    / "2026-2027/official/history/before_gw_39.csv"
                ).is_file()
            )

    def test_a_capture_that_crosses_the_deadline_never_replaces_the_forecast(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 29, 9, 0, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            self.capture(archive, client, prediction_frame())
            later = prediction_frame()
            later["expected_points"] = 9.5
            fetch_fixtures = client.fixtures

            def fixtures_while_the_deadline_passes():
                moment[0] = datetime(2026, 8, 29, 10, 1, tzinfo=timezone.utc)
                return fetch_fixtures()

            client.fixtures = fixtures_while_the_deadline_passes
            moment[0] = datetime(2026, 8, 29, 9, 30, tzinfo=timezone.utc)
            result = self.capture(archive, client, later)
            frozen = archive.frozen_forecast(client, 3)

            self.assertFalse(result["prediction_archived"])
            self.assertEqual(result["prediction_skipped_reason"], "gameweek-closed")
            self.assertEqual(frozen["expected_points"].tolist(), [5.5])
            self.assertEqual(list(Path(directory).rglob("*.tmp")), [])

    def test_live_results_are_refetched_until_well_after_the_data_check(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 20, 12, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            payload = client.bootstrap()
            payload["events"][0]["data_checked"] = False
            client.bootstrap = lambda: payload
            points = [3]
            client.event_live = lambda gameweek: {
                "elements": [{"id": 10, "stats": {"total_points": points[0]}}]
            }
            live = Path(directory) / "2026-2027/official/live/gw_01.json"
            read = lambda: json.loads(live.read_text(encoding="utf-8"))  # noqa: E731

            archive.collect_results(client)
            # Bonus points are corrected, then FPL marks GW1 data_checked.
            points[0] = 4
            payload["events"][0]["data_checked"] = True
            moment[0] += timedelta(minutes=10)
            archive.collect_results(client)
            corrected = read()["elements"][0]["stats"]["total_points"]
            # Long after the check, the file is final and no longer fetched.
            points[0] = 99
            moment[0] += timedelta(hours=1)
            archive.collect_results(client)

            self.assertEqual(corrected, 4)
            self.assertEqual(read()["elements"][0]["stats"]["total_points"], 4)

    def test_frozen_forecast_requires_proof_it_was_captured_before_the_deadline(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 28, 12, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            self.capture(archive, client, prediction_frame())
            moment[0] = datetime(2026, 9, 25, 12, tzinfo=timezone.utc)
            root = Path(directory) / "2026-2027"
            metadata_path = root / "metadata/gw_03.json"
            captured = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertIsNotNone(archive.frozen_forecast(client, 3))

            cases = {
                # The previous version archived requests after the deadline.
                "legacy, after the deadline": {
                    "archive_schema_version": 1,
                    "captured_at_utc": "2026-09-25T11:00:00+00:00",
                    "prediction_gameweek": 3,
                },
                "legacy, no stored forecast": {
                    **{key: value for key, value in captured.items() if key != "forecast"},
                    "archive_schema_version": 1,
                },
                "captured after the deadline": {
                    **captured,
                    "captured_at_utc": "2026-08-29T10:00:00+00:00",
                },
                "another gameweek": {**captured, "prediction_gameweek": 4},
            }
            for name, metadata in cases.items():
                with self.subTest(name):
                    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
                    self.assertIsNone(archive.frozen_forecast(client, 3))

    def test_a_capture_that_fails_midway_never_tears_the_frozen_forecast(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 29, 9, 0, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory), enabled=True, clock=lambda: moment[0]
            )
            client = FakeOfficialClient()
            self.capture(archive, client, prediction_frame())
            later = prediction_frame()
            later["expected_points"] = 9.5
            write = archive._write_bytes

            def metadata_write_fails(path, content):
                if path.parent.name == "metadata":
                    raise OSError("volume unavailable")
                return write(path, content)

            # The new predictions file lands, then the metadata write fails.
            moment[0] = datetime(2026, 8, 29, 9, 30, tzinfo=timezone.utc)
            with patch.object(archive, "_write_bytes", metadata_write_fails):
                failed = self.capture(archive, client, later)
            moment[0] = datetime(2026, 8, 29, 10, 0, tzinfo=timezone.utc)
            frozen = archive.frozen_forecast(client, 3)

            self.assertEqual(failed["status"], "failed")
            self.assertIsNotNone(frozen)
            self.assertEqual(frozen["expected_points"].tolist(), [5.5])

    def test_results_are_collected_without_a_prediction_at_most_once_per_interval(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 8, 30, 12, tzinfo=timezone.utc)]
            archive = DataArchive(
                Path(directory),
                enabled=True,
                clock=lambda: moment[0],
                results_interval_seconds=300,
            )
            client = FakeOfficialClient()
            stats = Path(directory) / "2026-2027/official/player-stats/gw_01.csv"

            first = archive.collect_results(client)
            stats.unlink()
            throttled = archive.collect_results(client)
            moment[0] = datetime(2026, 8, 30, 12, 5, tzinfo=timezone.utc)
            archive._digests.clear()
            again = archive.collect_results(client)

            self.assertEqual(first["status"], "saved")
            self.assertIn("official/history/before_gw_02.csv", first["files_updated"])
            self.assertIn("official/live/gw_02.json", first["files_updated"])
            self.assertEqual(throttled["status"], "throttled")
            self.assertEqual(again["status"], "saved")
            self.assertTrue(stats.is_file())
            self.assertFalse((Path(directory) / "2026-2027/predictions").exists())

    def test_independent_files_are_written_at_the_same_time(self):
        # Each write to the mounted bucket is a slow round trip, so a capture
        # that writes its files one by one holds up the prediction request.
        cases = {
            "official history and stats": "official/player-stats",
            "enriched stats": "enriched/player-stats",
            "forecast inputs": "official/snapshots/gw_03",
        }
        for name, directory_name in cases.items():
            with (
                self.subTest(name),
                tempfile.TemporaryDirectory() as directory,
            ):
                archive = DataArchive(
                    Path(directory), enabled=True, clock=fixed_clock()
                )
                client = FakeOfficialClient()
                first = client.player_history(3)
                history = pd.concat(
                    [first, first.assign(gameweek=2)], ignore_index=True
                )
                client.player_history = lambda *args, **kwargs: history
                target = Path(directory) / "2026-2027" / directory_name
                together = Barrier(2)
                write = archive._write_bytes

                def write_with_another(path, content):
                    if path.parent == target:
                        # Breaks unless a second write is running as well.
                        together.wait(timeout=5)
                    return write(path, content)

                with patch.object(archive, "_write_bytes", write_with_another):
                    result = archive.capture_inference(
                        official_client=client,
                        prediction_gameweek=3,
                        official_history=history,
                        enriched_history=history,
                        predictions=prediction_frame(),
                        source="official-fpl+fpl-data",
                        enrichment={"status": "applied"},
                        model_versions={},
                    )

                self.assertEqual(result["status"], "saved")
                self.assertEqual(len(list(target.iterdir())), 2)

    def test_forecast_metadata_is_written_after_every_other_file(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            write = archive._write_bytes
            finished = []
            finished_before_metadata = []
            guard = Lock()

            def record(path, content):
                if path.parent.name == "metadata":
                    with guard:
                        finished_before_metadata.extend(finished)
                updated = write(path, content)
                with guard:
                    finished.append(path)
                return updated

            with patch.object(archive, "_write_bytes", record):
                result = self.capture(archive, FakeOfficialClient(), prediction_frame())

            self.assertTrue(result["prediction_archived"])
            self.assertEqual(finished[-1].parent.name, "metadata")
            self.assertEqual(finished_before_metadata, finished[:-1])
            self.assertEqual(
                {
                    f"{path.parent.name}/{path.name}"
                    for path in finished_before_metadata
                }
                & {
                    "gw_03/bootstrap.json",
                    "gw_03/fixtures.json",
                    "history/before_gw_03.csv",
                    "predictions/gw_03.csv",
                },
                {
                    "gw_03/bootstrap.json",
                    "gw_03/fixtures.json",
                    "history/before_gw_03.csv",
                    "predictions/gw_03.csv",
                },
            )

    def test_overlapping_writes_to_one_file_keep_its_digest_right(self):
        # A wrong digest would make a later capture skip a needed write.
        with tempfile.TemporaryDirectory() as directory:
            archive = DataArchive(Path(directory), enabled=True, clock=fixed_clock())
            path = Path(directory) / "stats.csv"
            first_replaced = Event()
            second_finished = Event()
            replace = os.replace

            def pause_after_the_first_replace(source, target):
                replace(source, target)
                if not first_replaced.is_set():
                    first_replaced.set()
                    # Time for the second write to overtake this one, which
                    # it can only do if nothing makes it wait.
                    second_finished.wait(timeout=0.5)

            def second_write():
                first_replaced.wait(timeout=5)
                archive._write_bytes(path, b"second")
                second_finished.set()

            with (
                patch("src.data_archive.os.replace", pause_after_the_first_replace),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                writes = [
                    pool.submit(archive._write_bytes, path, b"first"),
                    pool.submit(second_write),
                ]
            for write in writes:
                write.result()

            self.assertEqual(path.read_bytes(), b"second")
            self.assertEqual(
                archive._digests[path], hashlib.sha256(b"second").hexdigest()
            )
            self.assertEqual(list(Path(directory).rglob("*.tmp")), [])

    def test_history_is_saved_once_per_gameweek_even_after_a_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            season = Path(directory) / "2026-2027"
            stats = season / "official/player-stats/gw_01.csv"
            self.save_settled_history(directory, client)
            saved = json.loads((season / "metadata/gw_03.json").read_text())
            saved_stats = stats.read_bytes()
            client.live_calls.clear()
            client.history_calls.clear()

            # A new instance remembers nothing, and ownership has moved on.
            client.ownership = 51.0
            later = prediction_frame()
            later["expected_points"] = 9.5
            result = self.capture(self.archive(directory), client, later)

            self.assertEqual(sorted(result["files_updated"]), FORECAST_FILES)
            self.assertEqual(stats.read_bytes(), saved_stats)
            self.assertEqual(client.live_calls, [])
            self.assertNotIn((2, False), client.history_calls)
            metadata = json.loads((season / "metadata/gw_03.json").read_text())
            self.assertEqual(metadata["forecast"]["data"][0][-1], 9.5)
            # It still describes the history files that are in the archive.
            self.assertEqual(metadata["history_archive"], saved["history_archive"])

    def test_the_first_capture_after_a_deadline_saves_the_history_again(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            moment = [self.settle_live_files(directory, client)()]
            archive = self.archive(directory, clock=lambda: moment[0])
            season = Path(directory) / "2026-2027"
            self.capture(archive, client, prediction_frame())
            client.finish_gameweek_2()
            self.capture(archive, client, prediction_frame())
            before_deadline = (season / "official/player-stats/gw_02.csv").exists()

            moment[0] = datetime(2026, 8, 29, 10, 1, tzinfo=timezone.utc)
            self.capture(archive, client, prediction_frame(4), gameweek=4)

            self.assertFalse(before_deadline)
            for relative in (
                "official/player-stats/gw_02.csv",
                "enriched/player-stats/gw_02.csv",
                "official/history/before_gw_03.csv",
                "official/live/gw_02.checked",
            ):
                with self.subTest(file=relative):
                    self.assertTrue((season / relative).is_file())

    def test_history_that_could_not_be_saved_is_saved_by_the_next_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            archive = self.archive(directory)
            stats = Path(directory) / "2026-2027/official/player-stats/gw_01.csv"
            write = archive._write_bytes

            def stats_write_fails(path, content):
                if path == stats:
                    raise OSError("volume unavailable")
                return write(path, content)

            with patch.object(archive, "_write_bytes", stats_write_fails):
                failed = self.capture(archive, client, prediction_frame())
            self.capture(archive, client, prediction_frame())

            self.assertEqual(failed["status"], "failed")
            self.assertTrue(stats.is_file())

    def test_unreadable_metadata_does_not_stop_the_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "2026-2027/metadata/gw_03.json"
            metadata.parent.mkdir(parents=True)
            for content in ("{", "[]", "{}"):
                with self.subTest(content=content):
                    metadata.write_text(content, encoding="utf-8")

                    result = self.capture(
                        self.archive(directory), MidSeasonClient(), prediction_frame()
                    )

                    self.assertTrue(result.get("prediction_archived"), result)
                    self.assertIn(
                        "official/player-stats/gw_01.csv", result["files_updated"]
                    )

    def test_the_last_gameweek_keeps_saving_history_without_a_later_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [datetime(2026, 9, 1, 12, tzinfo=timezone.utc)]
            client = MidSeasonClient()
            archive = self.archive(directory, clock=lambda: moment[0])
            self.capture(archive, client, prediction_frame(4), gameweek=4)
            client.finish_gameweek_2()

            self.capture(archive, client, prediction_frame(4), gameweek=4)

            stats = Path(directory) / "2026-2027/enriched/player-stats/gw_02.csv"
            self.assertTrue(stats.is_file())

    def test_serving_a_frozen_forecast_does_not_save_the_history_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            first = self.archive(directory).collect_results(client)
            self.save_settled_history(directory, client)
            client.live_calls.clear()

            again = self.archive(directory).collect_results(client)

            self.assertEqual(first["status"], "saved")
            self.assertEqual(again, {"status": "unchanged"})
            self.assertEqual(client.live_calls, [])

    def test_history_without_every_player_is_saved_again(self):
        # The official client skips players whose requests fail; the archive
        # must not keep the gap for the rest of the gameweek.
        cases = (
            ("both downloads", [11], [11]),
            ("the forecast's download", [11], []),
            # It alone asks for players who can no longer be selected.
            ("the archive's download", [], [11]),
        )
        for name, forecast_skips, archive_skips in cases:
            with (
                self.subTest(skipped_by=name),
                tempfile.TemporaryDirectory() as directory,
            ):
                client = MidSeasonClient()
                season = Path(directory) / "2026-2027"
                settled = self.settle_live_files(directory, client)
                client.skipped_players = forecast_skips
                history = client.player_history(3)
                client.skipped_players = archive_skips
                self.capture(
                    self.archive(directory, settled),
                    client,
                    prediction_frame(),
                    history=history,
                )
                client.skipped_players = []

                self.capture(
                    self.archive(directory, settled), client, prediction_frame()
                )
                again = self.capture(
                    self.archive(directory, settled), client, prediction_frame()
                )

                for relative in (
                    "official/player-stats/gw_01.csv",
                    "official/history/before_gw_02.csv",
                    "enriched/player-stats/gw_01.csv",
                ):
                    with self.subTest(file=relative):
                        players = pd.read_csv(season / relative)["id"].tolist()
                        self.assertEqual(players, [10, 11])
                self.assertEqual(sorted(again["files_updated"]), FORECAST_FILES)

    def test_enriched_stats_missed_by_a_failed_enrichment_are_saved_later(self):
        cases = (
            {"status": "unavailable"},
            {"status": "stale"},
            {"status": "applied", "unenriched_gameweeks": [1]},
        )
        for enrichment in cases:
            with (
                self.subTest(enrichment=enrichment),
                tempfile.TemporaryDirectory() as directory,
            ):
                client = MidSeasonClient()
                settled = self.settle_live_files(directory, client)
                stats = Path(directory) / "2026-2027/enriched/player-stats/gw_01.csv"
                self.capture(
                    self.archive(directory, settled),
                    client,
                    prediction_frame(),
                    enrichment=enrichment,
                )
                missed = not stats.exists()

                self.capture(
                    self.archive(directory, settled), client, prediction_frame()
                )

                self.assertTrue(missed)
                self.assertTrue(stats.is_file())

    def test_enrichment_with_nothing_left_to_save_does_not_save_history_again(self):
        cases = (
            {"status": "disabled"},
            {"status": "before-start-gameweek"},
            {"status": "season-mismatch"},
            {"status": "no-played-history"},
            # GW2 is under way; the first request after GW3's deadline saves it.
            {"status": "applied", "unenriched_gameweeks": [2]},
        )
        for enrichment in cases:
            with (
                self.subTest(enrichment=enrichment),
                tempfile.TemporaryDirectory() as directory,
            ):
                client = MidSeasonClient()
                settled = self.settle_live_files(directory, client)
                self.capture(
                    self.archive(directory, settled),
                    client,
                    prediction_frame(),
                    enrichment=enrichment,
                )

                again = self.capture(
                    self.archive(directory, settled),
                    client,
                    prediction_frame(),
                    enrichment=enrichment,
                )

                self.assertEqual(sorted(again["files_updated"]), FORECAST_FILES)

    def test_live_files_are_refreshed_until_they_settle(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            points = [3]
            client.event_live = lambda gameweek: {"points": points[0]}
            moment = [BEFORE_GW3_DEADLINE]
            archive = self.archive(directory, clock=lambda: moment[0])
            self.capture(archive, client, prediction_frame())

            # The first payload predates the final data check.
            points[0] = 4
            moment[0] += timedelta(minutes=10)
            self.capture(archive, client, prediction_frame())

            live = Path(directory) / "2026-2027/official/live/gw_01.json"
            self.assertEqual(json.loads(live.read_text()), {"points": 4})

    def test_history_waits_for_a_gameweek_that_finishes_after_the_next_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient(last_gameweek=5)
            settled = self.settle_live_files(directory, client)
            self.capture(self.archive(directory, settled), client, prediction_frame())
            after_deadline = fixed_clock(AFTER_GW3_DEADLINE)
            history = Path(directory) / "2026-2027/official/history/before_gw_03.csv"

            # GW2 is still being played when GW3's deadline passes.
            self.capture(
                self.archive(directory, after_deadline),
                client,
                prediction_frame(4),
                gameweek=4,
            )
            unfinished = not history.exists()
            client.finish_gameweek_2()
            self.capture(
                self.archive(directory, after_deadline),
                client,
                prediction_frame(4),
                gameweek=4,
            )

            self.assertTrue(unfinished)
            self.assertTrue(history.is_file())

    def test_metadata_describes_the_forecasts_own_input(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient()
            settled = self.settle_live_files(directory, client)
            self.capture(self.archive(directory, settled), client, prediction_frame())
            client.finish_gameweek_2()

            self.capture(self.archive(directory, settled), client, prediction_frame())

            metadata = json.loads(
                (Path(directory) / "2026-2027/metadata/gw_03.json").read_text()
            )
            # Made with GW2's results, while the saved history ends at GW1.
            self.assertEqual(metadata["official_history_before_gameweek"], 3)
            self.assertEqual(metadata["live_gameweeks"], [1, 2])
            self.assertEqual(metadata["rows"]["enriched_history"], 4)
            self.assertEqual(metadata["history_archive"]["before_gameweek"], 2)
            self.assertEqual(metadata["history_archive"]["rows"], 2)
            self.assertEqual(metadata["history_archive"]["pending"], [])

    def test_a_deadline_passing_mid_capture_does_not_mark_history_as_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            client = MidSeasonClient(last_gameweek=5)
            settled = self.settle_live_files(directory, client)
            self.capture(self.archive(directory, settled), client, prediction_frame())
            client.finish_gameweek_2()
            moment = [AFTER_GW3_DEADLINE - timedelta(minutes=2)]
            archive = self.archive(directory, clock=lambda: moment[0])
            read_metadata = archive._read_metadata

            def read_while_the_deadline_passes(path):
                moment[0] = AFTER_GW3_DEADLINE
                return read_metadata(path)

            with patch.object(archive, "_read_metadata", read_while_the_deadline_passes):
                self.capture(archive, client, prediction_frame(4), gameweek=4)
            self.capture(archive, client, prediction_frame(4), gameweek=4)

            stats = Path(directory) / "2026-2027/official/player-stats/gw_02.csv"
            self.assertTrue(stats.is_file())

    def test_an_incomplete_download_never_replaces_complete_history(self):
        # Results collection and predictions of different gameweeks can overlap.
        cases = {
            "results collection": lambda archive, client: (
                archive.collect_results(client)
            ),
            "a later gameweek's prediction": lambda archive, client: (
                self.capture(archive, client, prediction_frame(4), gameweek=4)
            ),
        }
        for name, save_history in cases.items():
            with (
                self.subTest(overlapping=name),
                tempfile.TemporaryDirectory() as directory,
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                settled = self.settle_live_files(directory, MidSeasonClient())
                archive = self.archive(directory, settled)
                incomplete = SlowDownloadClient(skipped_players=[11])
                slow_save = pool.submit(save_history, archive, incomplete)
                self.assertTrue(incomplete.downloading.wait(timeout=5))

                self.capture(archive, MidSeasonClient(), prediction_frame())
                incomplete.finish_download.set()
                result = slow_save.result(timeout=5)

                self.assertFalse(incomplete.timed_out)
                self.assertNotEqual(result["status"], "failed")
                self.assert_history_is_complete(directory)

    def test_history_is_not_replaced_before_it_is_marked_complete(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            settled = self.settle_live_files(directory, MidSeasonClient())
            archive = self.archive(directory, settled)
            incomplete = SlowDownloadClient(skipped_players=[11])
            collection = pool.submit(archive.collect_results, incomplete)
            self.assertTrue(incomplete.downloading.wait(timeout=5))
            commit = archive._commit_forecast

            def commit_after_the_collection_had_time_to_write(*args):
                incomplete.finish_download.set()
                # Times out if the collection has to wait for this capture.
                wait([collection], timeout=0.5)
                return commit(*args)

            with patch.object(
                archive,
                "_commit_forecast",
                commit_after_the_collection_had_time_to_write,
            ):
                self.capture(archive, MidSeasonClient(), prediction_frame())
            result = collection.result(timeout=5)

            self.assertEqual(result, {"status": "unchanged"})
            self.assert_history_is_complete(directory)

    def assert_history_is_complete(self, directory):
        for relative in (
            "official/history/before_gw_02.csv",
            "official/player-stats/gw_01.csv",
            "enriched/player-stats/gw_01.csv",
        ):
            with self.subTest(file=relative):
                saved = pd.read_csv(Path(directory) / "2026-2027" / relative)
                self.assertEqual(saved["id"].tolist(), [10, 11])

    def settle_live_files(self, directory, client):
        """See GW1's data check, and return a clock at which it has settled."""
        self.archive(directory).collect_results(client)
        return fixed_clock(BEFORE_GW3_DEADLINE + timedelta(minutes=31))

    def save_settled_history(self, directory, client):
        settled = self.settle_live_files(directory, client)
        self.capture(self.archive(directory, settled), client, prediction_frame())

    @staticmethod
    def archive(directory, clock=None):
        """An archive as a newly started instance has it."""
        return DataArchive(Path(directory), enabled=True, clock=clock or fixed_clock())

    @staticmethod
    def capture(
        archive, client, predictions, gameweek=3, *, history=None, enrichment=None
    ):
        if history is None:
            history = client.player_history(gameweek)
        return archive.capture_inference(
            official_client=client,
            prediction_gameweek=gameweek,
            official_history=history,
            enriched_history=history,
            predictions=predictions,
            source="official-fpl+fpl-data",
            enrichment=enrichment or {"status": "applied"},
            model_versions={},
        )


if __name__ == "__main__":
    unittest.main()
