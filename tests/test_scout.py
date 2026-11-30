import os
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.features import MODEL_FEATURES
from src.scout import FPLScout, InferenceError, _mounted_data_path
from src.utils import load_config


class ConstantModel:
    feature_names_in_ = np.asarray(MODEL_FEATURES)

    def __init__(self, value=1.0, error=None):
        self.value = value
        self.error = error

    def predict(self, features):
        if self.error:
            raise RuntimeError(self.error)
        return np.full(len(features), self.value)


class WrongContractModel(ConstantModel):
    feature_names_in_ = np.asarray(["wrong_feature"])


class RecordingModel(ConstantModel):
    def predict(self, features):
        self.features = features.copy()
        return super().predict(features)


class GoalsModel(ConstantModel):
    """Predict one point plus recent goals, so form drives the ranking."""

    def predict(self, features):
        return 1.0 + features["goals"].fillna(0).to_numpy()


class VenueModel(ConstantModel):
    """Predict three points at home and one away."""

    def predict(self, features):
        self.features = features.copy()
        return np.where(features["was_home"].astype(bool), 3.0, 1.0)


def every_club_plays_once(gameweek, mapping):
    return {
        f"Club {club}": {"opponent_team_name": "Chelsea", "was_home": True}
        for club in range(7)
    }


class FakeOfficialClient:
    def next_gameweek(self):
        return 2

    def bootstrap(self):
        return {"events": [{"id": 1, "deadline_time": "2026-08-15T10:00:00Z"}]}

    def player_history(self, gameweek):
        history = player_history()
        if gameweek == 1:
            history = history.drop_duplicates("id").copy()
            history["gameweek"] = 0
            history["goals"] = np.nan
            history["now_cost"] = 4.0 + history["id"] / 10
            history["selected_by_percent"] = history["id"].astype(float)
            history["status"] = "a"
            history["can_select"] = True
            history["chance_of_playing_next_round"] = np.nan
            return history
        return history.loc[history["gameweek"] < gameweek].copy()


class FakeFPLDataProvider:
    def __init__(self):
        self.calls = []

    def enrich(self, history, gameweek):
        self.calls.append(gameweek)
        enriched = history.copy()
        enriched["total_shots"] = 7.0
        return enriched, {
            "provider": "fpl-data",
            "status": "applied",
            "matched_rows": len(enriched),
        }


def player_history():
    rows = []
    for player_id in range(1, 21):
        if player_id <= 2:
            position = 1
        elif player_id <= 7:
            position = 2
        elif player_id <= 12:
            position = 3
        else:
            position = 4
        for gameweek in (1, 2):
            rows.append(
                {
                    "id": player_id,
                    "element_type": position,
                    "web_name": f"Player {player_id}",
                    "team_name": "Arsenal",
                    "opponent_team_name": "Chelsea",
                    "was_home": True,
                    "gameweek": gameweek,
                    "goals": player_id / 10,
                }
            )
    return pd.DataFrame(rows)


class NextSeasonOfficialClient(FakeOfficialClient):
    """Official FPL has rolled over to 2027-28."""

    def bootstrap(self):
        return {"events": [{"id": 1, "deadline_time": "2027-08-14T10:00:00Z"}]}


class UnreachableSeasonOfficialClient(FakeOfficialClient):
    """History loads (from cache), but the season lookup fails."""

    def bootstrap(self):
        raise ConnectionError("bootstrap-static timed out")


class SeasonlessOfficialClient(FakeOfficialClient):
    """A client that cannot report the official season at all."""

    bootstrap = None



def league_history():
    """Two played gameweeks for seven full clubs (15 players each)."""
    rows = []
    player_id = 1
    for club in range(7):
        for position, count in {1: 2, 2: 5, 3: 5, 4: 3}.items():
            for _ in range(count):
                for gameweek in (1, 2):
                    rows.append(
                        {
                            "id": player_id,
                            "element_type": position,
                            "web_name": f"Player {player_id}",
                            "team_name": f"Club {club}",
                            "opponent_team_name": "Chelsea",
                            "was_home": True,
                            "gameweek": gameweek,
                            "goals": 1.0,
                        }
                    )
                player_id += 1
    return pd.DataFrame(rows)


def scout_config(minimum=3):
    return {
        "categorical_columns": [
            "id",
            "element_type",
            "web_name",
            "team_name",
            "opponent_team_name",
            "was_home",
            "gameweek",
        ],
        "team_name_mapping": {},
        "gw_team_name_mapping": {},
        "inference": {
            "ensemble_method": "mean_minus_std_over_n",
            "ensemble_weighting": "model",
            "history_window": 5,
            "minimum_successful_models": minimum,
            "clip_min": 0.0,
            "cache_fixtures": True,
        },
        "models": {
            "one": {"path": "one.pkl", "weight": 1},
            "two": {"path": "two.pkl", "weight": 1},
            "three": {"path": "three.pkl", "weight": 2},
            "four": {"path": "four.pkl", "weight": 1},
        },
    }


def enable_fpl_data(config):
    config["fpl_data_inference"] = {
        "enabled": True,
        "start_gameweek": 2,
        "season": "2026_27",
        "permission_status": "pending",
    }
    return config


class ScoutInferenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture_calls = 0

        def fixtures(gameweek, mapping):
            self.fixture_calls += 1
            return {
                "Arsenal": {
                    "opponent_team_name": "Chelsea",
                    "was_home": True,
                }
            }

        self.fixtures = fixtures

    def test_data_root_environment_relocates_relative_data_paths(self):
        with patch.dict("os.environ", {"OPENFPL_DATA_ROOT": "/data"}, clear=False):
            result = _mounted_data_path("data/external/source.csv")

        self.assertEqual(result, Path("/data/external/source.csv"))

    def test_shipped_and_omitted_ensemble_settings(self):
        shipped = load_config(Path(__file__).resolve().parents[1] / "config/config.yaml")
        # The model predicting 8 has one of four equal votes in both cases.
        cases = (
            ("shipped", shipped["inference"], "equal", 2.0),
            ("omitted", {}, "equal", 2.0),
        )
        for source, inference, weighting, expected_points in cases:
            with self.subTest(source=source):
                config = scout_config()
                config["inference"] = inference
                scout = FPLScout(
                    config,
                    model_loader=lambda path: ConstantModel(8 if path == "three.pkl" else 0),
                )
                points, diagnostics = scout._predict_ensemble(pd.DataFrame(index=[0]))
                np.testing.assert_allclose(points, [expected_points])
                self.assertEqual(diagnostics["ensemble_method"], "mean")
                self.assertEqual(diagnostics["ensemble_weighting"], weighting)

    def test_weighted_ensemble_preserves_output_contract_and_caches_fixtures(self):
        models = {
            "one.pkl": ConstantModel(1),
            "two.pkl": ConstantModel(2),
            "three.pkl": ConstantModel(3),
            "four.pkl": ConstantModel(4),
        }
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=models.__getitem__,
        )

        first = scout.predict_players(player_history(), gameweek=3)
        second = scout.predict_players(player_history(), gameweek=3)

        self.assertEqual(len(first), 20)
        spread = np.std([1, 2, 3, 3, 4])
        self.assertTrue(np.allclose(first.expected_points, 2.6 - spread / 4))
        self.assertAlmostEqual(first.attrs["inference"]["mean_model_spread"], spread)
        self.assertEqual(first.attrs["gameweek"], 3)
        self.assertEqual(first.attrs["inference"]["failed_models"], {})
        expected_columns = scout_config()["categorical_columns"] + [
            "expected_points",
            "fixture_count",
            "availability_factor",
        ]
        self.assertEqual(list(first.columns), expected_columns)
        self.assertEqual(self.fixture_calls, 1)
        self.assertTrue(first.equals(second))

    def test_disagreement_only_discounts_the_fixture_where_models_differ(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: (
                VenueModel() if path in {"one.pkl", "two.pkl"} else ConstantModel(1)
            ),
        )

        points, _ = scout._predict_ensemble(pd.DataFrame({"was_home": [True, False]}))

        spread = np.std([3, 3, 1, 1, 1])
        np.testing.assert_allclose(points, [1.8 - spread / 4, 1.0])

    def test_all_ensemble_methods_with_model_and_equal_weights(self):
        models = {
            "one.pkl": ConstantModel(6),
            "two.pkl": ConstantModel(0),
            "three.pkl": VenueModel(),
            "four.pkl": ConstantModel(2),
        }
        fixtures = pd.DataFrame({"was_home": [True, False]})
        # Model three has twice the weight. Repeating its row gives an
        # independent reference for the weighted statistics.
        for weighting, venue_votes in (("model", 2), ("equal", 1)):
            votes = np.array([[6, 6], [0, 0], [2, 2]] + [[3, 1]] * venue_votes)
            mean = votes.mean(axis=0)
            expected = {
                "mean": mean,
                "median": np.median(votes, axis=0),
                "mean_minus_std_over_n": mean - votes.std(axis=0) / len(models),
            }
            for method, points in expected.items():
                with self.subTest(weighting=weighting, method=method):
                    config = scout_config()
                    config["inference"].update(
                        ensemble_method=method, ensemble_weighting=weighting
                    )
                    scout = FPLScout(config, model_loader=models.__getitem__)
                    actual, diagnostics = scout._predict_ensemble(fixtures)
                    np.testing.assert_allclose(actual, points)
                    self.assertEqual(diagnostics["ensemble_method"], method)
                    self.assertEqual(diagnostics["ensemble_weighting"], weighting)
                    self.assertEqual(diagnostics["weights"]["three"], venue_votes)

    def test_weighted_median_splits_exactly_half_the_surviving_weight(self):
        config = scout_config()
        config["inference"]["ensemble_method"] = "median"
        models = {
            "one.pkl": ConstantModel(1),
            "two.pkl": ConstantModel(3),
            "three.pkl": ConstantModel(9),
            "four.pkl": ConstantModel(error="broken"),
        }
        scout = FPLScout(config, model_loader=models.__getitem__)
        points, _ = scout._predict_ensemble(pd.DataFrame(index=[0]))
        np.testing.assert_allclose(points, [6])

    def test_invalid_ensemble_config_is_rejected(self):
        for key in ("ensemble_method", "ensemble_weighting"):
            with self.subTest(key=key):
                config = scout_config()
                config["inference"][key] = "unknown"
                with self.assertRaisesRegex(ValueError, key):
                    FPLScout(config)

    def test_logs_model_feature_names_and_live_coverage(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(),
        )

        with self.assertLogs("src.scout", level="INFO") as captured:
            scout.predict_players(player_history(), gameweek=3)

        log_output = "\n".join(captured.output)
        self.assertIn(
            f"Scout inference model features ({len(MODEL_FEATURES)}): "
            f"{', '.join(MODEL_FEATURES)}",
            log_output,
        )
        self.assertIn("Scout inference feature coverage for gameweek 3:", log_output)
        self.assertIn("populated (", log_output)
        self.assertIn("goals", log_output)
        self.assertIn("entirely missing (", log_output)
        self.assertIn("total_shots", log_output)

    def test_one_failed_model_can_degrade_without_failing_request(self):
        models = {
            "one.pkl": ConstantModel(1),
            "two.pkl": ConstantModel(2),
            "three.pkl": ConstantModel(error="broken"),
            "four.pkl": ConstantModel(4),
        }
        scout = FPLScout(
            scout_config(minimum=3),
            fixture_provider=self.fixtures,
            model_loader=models.__getitem__,
        )

        result = scout.predict_players(player_history(), gameweek=3)

        expected = 7 / 3 - np.std([1, 2, 4]) / 3
        self.assertTrue(np.allclose(result.expected_points, expected))
        self.assertEqual(
            result.attrs["inference"]["failed_models"], {"three": "broken"}
        )

    def test_fails_when_too_few_models_succeed(self):
        models = {
            "one.pkl": ConstantModel(1),
            "two.pkl": ConstantModel(error="broken two"),
            "three.pkl": ConstantModel(error="broken three"),
            "four.pkl": ConstantModel(4),
        }
        scout = FPLScout(
            scout_config(minimum=3),
            fixture_provider=self.fixtures,
            model_loader=models.__getitem__,
        )

        with self.assertRaisesRegex(InferenceError, "Only 2 of 4 models succeeded"):
            scout.predict_players(player_history(), gameweek=3)

    def test_team_selection_validates_position_depth(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(),
        )
        insufficient = pd.DataFrame(
            {
                "id": [1],
                "element_type": [1],
                "web_name": ["Only keeper"],
                "team_name": ["Arsenal"],
                "expected_points": [4.0],
            }
        )

        with self.assertRaisesRegex(ValueError, "Need 2 position-1 players"):
            scout.select_optimal_team(insufficient)

    def test_rejects_model_with_stale_feature_contract(self):
        with self.assertRaisesRegex(InferenceError, "different feature contract"):
            FPLScout(
                scout_config(),
                fixture_provider=self.fixtures,
                model_loader=lambda path: WrongContractModel(),
            )

    def test_clips_after_the_spread_discount(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(-3.75 if path == "four.pkl" else 1),
        )

        result = scout.predict_players(player_history(), gameweek=3)

        # The weighted mean is 0.05 before the discount takes it below zero.
        self.assertTrue((result.expected_points == 0).all())

    def test_gameweek_one_uses_ownership_when_no_preseason_history_exists(self):
        model = RecordingModel(9)
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: model,
            official_client=FakeOfficialClient(),
        )

        with self.assertLogs("src.scout", level="INFO") as captured:
            result = scout.get_official_predictions(gameweek=1)

        self.assertEqual(result.attrs["inference"]["strategy"], "ownership-cold-start")
        self.assertEqual(result.attrs["inference"]["successful_models"], [])
        self.assertFalse(hasattr(model, "features"))
        highest_owned = result.loc[result["id"] == 20].iloc[0]
        self.assertAlmostEqual(highest_owned["expected_points"], np.log1p(20))
        self.assertIn("models skipped", "\n".join(captured.output))

    def test_gameweek_one_uses_models_when_real_preseason_evidence_exists(self):
        history = player_history().drop_duplicates("id").copy()
        history["gameweek"] = 0
        history["selected_by_percent"] = history["id"].astype(float)
        model = RecordingModel(4)
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: model,
        )

        result = scout.predict_players(history, gameweek=1)

        self.assertEqual(result.attrs["inference"]["strategy"], "model-ensemble")
        self.assertTrue(hasattr(model, "features"))
        self.assertTrue((result["expected_points"] == 4).all())

    def test_all_squad_strategies_are_budget_free_with_club_limit(self):
        rows = []
        player_id = 1
        for position, candidate_count in {1: 5, 2: 12, 3: 12, 4: 8}.items():
            for offset in range(candidate_count):
                rows.append(
                    {
                        "id": player_id,
                        "element_type": position,
                        "web_name": f"Player {player_id}",
                        "team_name": f"Club {offset % 8}",
                        "expected_points": 5.0 - offset / 10,
                        "cold_start_score": 5.0 - offset / 10,
                        "now_cost": 50.0,
                        "selected_by_percent": 100 - offset,
                        "availability_factor": 1.0,
                    }
                )
                player_id += 1
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(),
        )

        for strategy in ("ownership-cold-start", "model-ensemble"):
            with self.subTest(strategy=strategy):
                predictions = pd.DataFrame(rows)
                predictions.attrs["inference"] = {"strategy": strategy}

                team = scout.select_optimal_team(predictions)

                self.assertEqual(len(team), 15)
                self.assertEqual(
                    team["element_type"].value_counts().to_dict(),
                    {
                        "Midfielder": 5,
                        "Defender": 5,
                        "Forward": 3,
                        "Goalkeeper": 2,
                    },
                )
                self.assertGreater(team["now_cost"].sum(), 100.0)
                self.assertLessEqual(team["team_name"].value_counts().max(), 3)

    def test_squad_benches_the_four_picks_outside_the_best_xi(self):
        points = {
            1: [9.0, 8.5, 1.0],
            2: [7.0, 6.0, 5.0, 4.0, 3.0, 0.5],
            3: [6.5, 6.4, 2.0, 1.5, 1.2, 0.5],
            4: [5.5, 0.8, 0.7, 0.3],
        }
        rows = [
            {
                "id": position * 100 + offset,
                "element_type": position,
                "web_name": f"P{position}-{offset}",
                "team_name": f"Club {position}-{offset}",
                "expected_points": value,
            }
            for position, values in points.items()
            for offset, value in enumerate(values)
        ]
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(),
        )

        team = scout.select_optimal_team(pd.DataFrame(rows))
        roles = team.set_index("web_name")["role"]

        # 5-4-1 is the highest-projected legal XI; the other four are "bench".
        starters = team.loc[team["role"].ne("bench")]
        self.assertEqual(
            starters["element_type"].value_counts().to_dict(),
            {"Goalkeeper": 1, "Defender": 5, "Midfielder": 4, "Forward": 1},
        )
        self.assertEqual(
            sorted(roles[roles.eq("bench")].index), ["P1-1", "P3-4", "P4-1", "P4-2"]
        )
        self.assertNotIn("pick_position", team.columns)
        # The armband stays in the XI, even though the benched goalkeeper
        # projects second best in the squad.
        self.assertEqual(roles["P1-0"], "captain")
        self.assertEqual(roles["P2-0"], "vice")
        self.assertEqual(roles["P1-1"], "bench")
        self.assertEqual(set(roles), {"captain", "vice", "bench", ""})
        # The XI comes first by projection, then the bench in substitution
        # order: goalkeeper, then outfield by projection.
        self.assertEqual(team["role"].tolist()[:2], ["captain", "vice"])
        self.assertTrue(team["expected_points"].iloc[:11].is_monotonic_decreasing)
        self.assertEqual(
            team["web_name"].tolist()[11:], ["P1-1", "P3-4", "P4-1", "P4-2"]
        )

    def test_unavailable_players_are_scaled_and_never_selected(self):
        history = league_history()
        # Players 11 and 12 are Club 0 midfielders with the best recent form.
        history.loc[history["id"] == 12, "goals"] = 5.0
        history.loc[history["id"] == 11, "goals"] = 4.0
        availability = pd.DataFrame(
            {
                "id": [11, 12],
                "status": ["d", "i"],
                "chance_of_playing_next_round": [50, 0],
                "can_select": [True, True],
            }
        )
        scout = FPLScout(
            scout_config(),
            fixture_provider=every_club_plays_once,
            model_loader=lambda path: GoalsModel(),
        )

        predictions = scout.predict_players(
            history, gameweek=3, availability=availability
        )
        team = scout.select_optimal_team(predictions)

        by_id = predictions.set_index("id")
        self.assertEqual(by_id.loc[12, "availability_factor"], 0.0)
        self.assertEqual(by_id.loc[12, "expected_points"], 0.0)
        self.assertEqual(by_id.loc[11, "availability_factor"], 0.5)
        self.assertAlmostEqual(by_id.loc[11, "expected_points"], (1 + 4.0) * 0.5)
        self.assertNotIn(12, team["id"].tolist())
        self.assertIn(11, team["id"].tolist())

    def test_blank_gameweek_players_project_zero_and_are_not_preferred(self):
        history = league_history()
        history.loc[history["team_name"] == "Club 0", "goals"] = 9.0
        scout = FPLScout(
            scout_config(),
            fixture_provider=lambda gameweek, mapping: {
                f"Club {club}": {"opponent_team_name": "Chelsea", "was_home": True}
                for club in range(1, 7)
            },
            model_loader=lambda path: GoalsModel(),
        )

        predictions = scout.predict_players(history, gameweek=3)
        team = scout.select_optimal_team(predictions)

        blank = predictions.loc[predictions["team_name"] == "Club 0"]
        self.assertTrue((blank["fixture_count"] == 0).all())
        self.assertTrue((blank["expected_points"] == 0).all())
        self.assertTrue(blank["opponent_team_name"].isna().all())
        self.assertNotIn("Club 0", team["team_name"].tolist())

    def test_double_gameweek_predicts_each_fixture_and_sums_points(self):
        model = VenueModel()
        scout = FPLScout(
            scout_config(),
            fixture_provider=lambda gameweek, mapping: {
                "Arsenal": {
                    "opponent_team_name": "Chelsea / Spurs",
                    "fixtures": [
                        {"opponent_team_name": "Chelsea", "was_home": True},
                        {"opponent_team_name": "Spurs", "was_home": False},
                    ],
                }
            },
            model_loader=lambda path: (
                model if path in {"one.pkl", "two.pkl"} else ConstantModel(2)
            ),
        )

        predictions = scout.predict_players(player_history(), gameweek=3)

        self.assertEqual(len(predictions), 20)
        self.assertTrue((predictions["fixture_count"] == 2).all())
        # All models total four points. The two fixtures have the same spread.
        spread = np.std([3, 3, 2, 2, 2])
        self.assertTrue(np.allclose(predictions["expected_points"], 4 - 2 * spread / 4))
        # One home and one away match: no single venue, so each opponent
        # carries its own.
        self.assertTrue(
            (predictions["opponent_team_name"] == "Chelsea (H) / Tottenham (A)").all()
        )
        self.assertTrue(predictions["was_home"].isna().all())
        self.assertEqual(
            sorted(model.features["opponent_team_name"].unique()),
            ["Chelsea", "Tottenham"],
        )
        self.assertEqual(len(model.features), 40)

    def test_double_gameweek_at_one_venue_keeps_that_venue(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=lambda gameweek, mapping: {
                "Arsenal": {
                    "fixtures": [
                        {"opponent_team_name": "Chelsea", "was_home": False},
                        {"opponent_team_name": "Spurs", "was_home": False},
                    ],
                }
            },
            model_loader=lambda path: VenueModel(),
        )

        predictions = scout.predict_players(player_history(), gameweek=3)

        self.assertTrue(
            (predictions["opponent_team_name"] == "Chelsea / Tottenham").all()
        )
        self.assertTrue(predictions["was_home"].eq(False).all())

    def test_fails_clearly_when_no_fixtures_are_published(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=lambda gameweek, mapping: {},
            model_loader=lambda path: ConstantModel(),
        )

        with self.assertRaisesRegex(ValueError, "No fixtures are published"):
            scout.predict_players(player_history(), gameweek=3)

    def test_fixture_cache_expires(self):
        scout = FPLScout(
            scout_config(),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(),
        )
        now = [0.0]
        scout.clock = lambda: now[0]

        scout.predict_players(player_history(), gameweek=3)
        now[0] = scout.fixture_cache_ttl + 1
        scout.predict_players(player_history(), gameweek=3)

        self.assertEqual(self.fixture_calls, 2)

    def test_official_predictions_use_fpl_data_after_gameweek_one(self):
        provider = FakeFPLDataProvider()
        model = RecordingModel(2)
        scout = FPLScout(
            enable_fpl_data(scout_config()),
            fixture_provider=self.fixtures,
            model_loader=lambda path: model,
            official_client=FakeOfficialClient(),
            fpl_data_provider=provider,
        )

        result = scout.get_official_predictions(gameweek=2)

        self.assertEqual(provider.calls, [2])
        self.assertTrue((model.features["total_shots"] == 7).all())
        self.assertEqual(result.attrs["source"], "official-fpl+fpl-data")
        self.assertEqual(
            result.attrs["inference"]["data_enrichment"]["status"], "applied"
        )

    def test_gameweek_one_does_not_contact_fpl_data(self):
        provider = FakeFPLDataProvider()
        scout = FPLScout(
            enable_fpl_data(scout_config()),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(2),
            official_client=FakeOfficialClient(),
            fpl_data_provider=provider,
        )

        result = scout.get_official_predictions(gameweek=1)

        self.assertEqual(provider.calls, [])
        self.assertEqual(result.attrs["source"], "official-fpl")
        self.assertEqual(
            result.attrs["inference"]["data_enrichment"]["status"],
            "before-start-gameweek",
        )

    def test_fpl_data_from_another_season_is_never_used(self):
        provider = FakeFPLDataProvider()
        scout = FPLScout(
            enable_fpl_data(scout_config()),
            fixture_provider=self.fixtures,
            model_loader=lambda path: ConstantModel(2),
            official_client=NextSeasonOfficialClient(),
            fpl_data_provider=provider,
        )

        result = scout.get_official_predictions(gameweek=2)

        self.assertEqual(provider.calls, [])
        self.assertEqual(result.attrs["source"], "official-fpl")
        enrichment = result.attrs["inference"]["data_enrichment"]
        self.assertEqual(enrichment["status"], "season-mismatch")
        self.assertIn("2027-2028", enrichment["error"])

    def test_fpl_data_is_not_used_when_the_official_season_is_unknown(self):
        for client in (UnreachableSeasonOfficialClient(), SeasonlessOfficialClient()):
            with self.subTest(client=type(client).__name__):
                provider = FakeFPLDataProvider()
                scout = FPLScout(
                    enable_fpl_data(scout_config()),
                    fixture_provider=self.fixtures,
                    model_loader=lambda path: ConstantModel(2),
                    official_client=client,
                    fpl_data_provider=provider,
                )

                result = scout.get_official_predictions(gameweek=2)

                self.assertEqual(provider.calls, [])
                enrichment = result.attrs["inference"]["data_enrichment"]
                self.assertEqual(enrichment["status"], "season-unverified")

    def test_explicit_environment_false_keeps_downloads_off_when_granted(self):
        config = enable_fpl_data(scout_config())
        config["fpl_data_inference"]["permission_status"] = "granted"
        allowed = {}
        for value in (None, "false"):
            with patch.dict("os.environ", {}, clear=False):
                os.environ.pop("FPL_DATA_ACKNOWLEDGE_PERMISSION_PENDING", None)
                if value is not None:
                    os.environ["FPL_DATA_ACKNOWLEDGE_PERMISSION_PENDING"] = value
                scout = FPLScout(
                    config,
                    fixture_provider=self.fixtures,
                    model_loader=lambda path: ConstantModel(2),
                    official_client=FakeOfficialClient(),
                )
            allowed[value] = scout.fpl_data_provider.remote_download_allowed

        self.assertEqual(allowed, {None: True, "false": False})

    def test_environment_kill_switch_disables_enrichment(self):
        provider = FakeFPLDataProvider()
        with patch.dict(
            "os.environ", {"FPL_DATA_INFERENCE_ENABLED": "false"}, clear=False
        ):
            scout = FPLScout(
                enable_fpl_data(scout_config()),
                fixture_provider=self.fixtures,
                model_loader=lambda path: ConstantModel(2),
                official_client=FakeOfficialClient(),
                fpl_data_provider=provider,
            )

        result = scout.get_official_predictions(gameweek=2)

        self.assertEqual(provider.calls, [])
        self.assertEqual(result.attrs["source"], "official-fpl")
        self.assertEqual(
            result.attrs["inference"]["data_enrichment"]["status"], "disabled"
        )


if __name__ == "__main__":
    unittest.main()
