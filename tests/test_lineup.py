import copy
import unittest

from src.lineup import optimize_lineup
from src.team_rating import rate_manager_team

POSITIONS = [1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 1, 2, 3, 4]


def squad(captain=10, vice=6, **changes):
    """A published 4-4-2; every player projects 4 xPts unless changed."""
    players = [
        {
            "id": index,
            "web_name": f"Player {index}",
            "element_type": position,
            "expected_points": 4.0,
            "availability_factor": 1.0,
            "pick_position": index,
            "multiplier": 0 if index > 11 else 2 if index == captain else 1,
            "is_captain": index == captain,
            "is_vice_captain": index == vice,
        }
        for index, position in enumerate(POSITIONS, start=1)
    ]
    for player_id, values in changes.items():
        players[int(player_id.lstrip("p")) - 1].update(values)
    return players


def xpts(value):
    return {"expected_points": value}


BENCHMARK = squad(**{f"p{index}": xpts(6.0) for index in range(1, 16)})
UNCHANGED = {"starts": [], "captain": None, "vice": None, "bench": None}


class OptimizeLineupTests(unittest.TestCase):
    def assert_unchanged(self, players):
        result = optimize_lineup(players, BENCHMARK)
        self.assertFalse(result["changed"])
        self.assertEqual(result["gain"], 0.0)
        self.assertEqual(result["changes"], UNCHANGED)

    def test_a_better_bench_player_starts_and_takes_the_armband(self):
        players = squad(p13=xpts(6.0), p5=xpts(2.0), p10=xpts(5.0))
        published = copy.deepcopy(players)

        result = optimize_lineup(players, BENCHMARK)

        self.assertTrue(result["changed"])
        self.assertEqual(result["gain"], 5.0)
        self.assertEqual(rate_manager_team(players, BENCHMARK)["rating"], 70)
        self.assertEqual(result["rating"], 77)
        self.assertEqual(
            result["changes"],
            {
                "starts": [{"in": "Player 13", "out": "Player 5"}],
                "captain": {"from": "Player 10", "to": "Player 13"},
                "vice": {"from": "Player 6", "to": "Player 10"},
                "bench": ["Player 14", "Player 15", "Player 5"],
            },
        )
        picks = {pick["id"]: pick for pick in result["picks"]}
        self.assertEqual(
            [pick["pick_position"] for pick in result["picks"]], list(range(1, 16))
        )
        self.assertEqual((picks[13]["role"], picks[13]["multiplier"]), ("captain", 2))
        self.assertEqual((picks[10]["role"], picks[10]["multiplier"]), ("vice", 1))
        self.assertEqual((picks[5]["pick_position"], picks[5]["multiplier"]), (15, 0))
        self.assertEqual(players, published)

    def test_equal_projections_keep_the_published_lineup(self):
        self.assert_unchanged(squad())

    def test_a_gain_too_small_to_show_changes_nothing(self):
        self.assert_unchanged(squad(p13=xpts(4.004)))

    def test_the_formation_can_change(self):
        result = optimize_lineup(squad(p14=xpts(7.0), p11=xpts(1.0)), BENCHMARK)

        self.assertEqual(
            result["changes"]["starts"], [{"in": "Player 14", "out": "Player 11"}]
        )
        self.assertEqual(result["gain"], 9.0)

    def test_two_swaps_pair_players_of_the_same_position(self):
        players = squad(
            p13=xpts(6.0), p14=xpts(7.0), p5=xpts(1.0), p9=xpts(2.0)
        )

        result = optimize_lineup(players, BENCHMARK)

        self.assertEqual(
            result["changes"]["starts"],
            [
                {"in": "Player 14", "out": "Player 9"},
                {"in": "Player 13", "out": "Player 5"},
            ],
        )

    def test_the_spare_goalkeeper_keeps_slot_12(self):
        low = {f"p{index}": xpts(1.0) for index in (13, 14, 15)}
        self.assert_unchanged(squad(**low))

        swapped = optimize_lineup(squad(p12=xpts(6.0)), BENCHMARK)
        self.assertEqual(swapped["picks"][11]["id"], 1)
        self.assertIsNone(swapped["changes"]["bench"])

    def test_the_bench_is_ordered_by_projection(self):
        result = optimize_lineup(
            squad(p13=xpts(1.0), p14=xpts(2.0), p15=xpts(3.0)), BENCHMARK
        )

        self.assertTrue(result["changed"])
        self.assertEqual(result["gain"], 0.0)
        self.assertEqual(
            result["changes"],
            {**UNCHANGED, "bench": ["Player 15", "Player 14", "Player 13"]},
        )

    def test_a_played_chip_is_not_counted_as_a_gain_or_loss(self):
        self.assert_unchanged(squad(p10={"multiplier": 3}))

    def test_a_captain_on_the_bench_hands_over_the_armband_without_a_gain(self):
        result = optimize_lineup(squad(captain=13, vice=2), BENCHMARK)

        self.assertEqual(
            result["changes"]["captain"], {"from": "Player 13", "to": "Player 2"}
        )
        self.assertEqual(result["gain"], 0.0)

    def test_a_player_without_a_position_goes_to_the_bench(self):
        result = optimize_lineup(
            squad(p3={"element_type": None, "expected_points": 0.0}), BENCHMARK
        )

        self.assertEqual(
            result["changes"]["starts"], [{"in": "Player 15", "out": "Player 3"}]
        )

    def test_a_doubtful_starter_can_lower_the_rating(self):
        players = squad(p13={"expected_points": 4.01, "availability_factor": 0.25})

        result = optimize_lineup(players, BENCHMARK)

        self.assertEqual(result["gain"], 0.02)
        self.assertEqual(result["rating"], 69)

    def test_a_squad_without_a_legal_lineup_returns_nothing(self):
        players = squad(p1={"element_type": None}, p12={"element_type": None})

        self.assertIsNone(optimize_lineup(players, BENCHMARK))


if __name__ == "__main__":
    unittest.main()
