import copy
import unittest

from src.lineup import lineup_as_picked, optimize_lineup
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

    def test_a_gain_is_counted_as_shown(self):
        # 2.8135 shows as 2.81 and 2.8184 as 2.82: a swap that reads +0.01.
        low = {f"p{index}": xpts(1.0) for index in (12, 14, 15)}
        players = squad(p13=xpts(2.8184), p5=xpts(2.8135), **low)

        result = optimize_lineup(players, BENCHMARK)

        self.assertEqual(
            result["changes"]["starts"], [{"in": "Player 13", "out": "Player 5"}]
        )
        self.assertEqual(result["gain"], 0.01)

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


def picks(captain=10, vice=6):
    """The picks a manager made, as (element, position, multiplier, roles)."""
    return [
        {
            "element": slot,
            "position": slot,
            "multiplier": 0 if slot > 11 else 2 if slot == captain else 1,
            "is_captain": slot == captain,
            "is_vice_captain": slot == vice,
        }
        for slot in range(1, 16)
    ]


def published(made, automatic_subs, multipliers=None):
    """The same picks once FPL has made its substitutions, in slot order."""
    after = {pick["element"]: dict(pick) for pick in made}
    for sub in automatic_subs:
        incoming, outgoing = after[sub["element_in"]], after[sub["element_out"]]
        for field in ("position", "multiplier"):
            incoming[field], outgoing[field] = outgoing[field], incoming[field]
    for element, multiplier in (multipliers or {}).items():
        after[element]["multiplier"] = multiplier
    return sorted(after.values(), key=lambda pick: pick["position"])


def sub(element_in, element_out):
    return {
        "entry": 1,
        "event": 15,
        "element_in": element_in,
        "element_out": element_out,
    }


class LineupAsPickedTests(unittest.TestCase):
    def test_a_substitution_is_undone(self):
        subs = [sub(13, 5)]
        after = published(picks(), subs)
        self.assertEqual((after[4]["element"], after[4]["multiplier"]), (13, 1))

        self.assertEqual(lineup_as_picked(after, subs), picks())

    def test_substitutions_that_share_a_slot_are_undone_last_first(self):
        subs = [sub(13, 5), sub(14, 13)]
        after = published(picks(), subs)
        self.assertEqual([after[i]["element"] for i in (4, 12, 13)], [14, 5, 13])

        self.assertEqual(lineup_as_picked(after, subs), picks())

    def test_a_substituted_captain_gets_the_armband_back(self):
        subs = [sub(14, 10)]
        after = published(picks(), subs, multipliers={14: 1, 6: 2})

        self.assertEqual(lineup_as_picked(after, subs), picks())

    def test_a_captain_nobody_could_replace_gets_the_armband_back(self):
        after = published(picks(), [], multipliers={10: 0, 6: 2})

        self.assertEqual(lineup_as_picked(after, []), picks())

    def test_bench_boost_counts_the_bench(self):
        after = published(picks(), [], multipliers={i: 1 for i in range(12, 16)})

        self.assertEqual(lineup_as_picked(after, [], "bboost"), after)

    def test_triple_captain_returns_to_the_captain(self):
        subs = [sub(14, 10)]
        after = published(picks(), subs, multipliers={14: 1, 6: 3})

        restored = lineup_as_picked(after, subs, "3xc")

        self.assertEqual(restored, published(picks(), [], multipliers={10: 3}))

    def test_picks_without_substitutions_stay_equal(self):
        self.assertEqual(lineup_as_picked(picks(), []), picks())

    def test_the_published_picks_are_not_edited(self):
        subs = [sub(14, 10)]
        after = published(picks(), subs, multipliers={14: 1, 6: 2})
        before = copy.deepcopy(after)

        lineup_as_picked(after, subs)

        self.assertEqual(after, before)

    def test_a_substitution_with_an_unknown_player_is_skipped(self):
        subs = [sub(13, 5)]
        after = published(picks(), subs)

        self.assertEqual(
            lineup_as_picked(after, [sub(99, 4), *subs, sub(12, 99)]), picks()
        )


if __name__ == "__main__":
    unittest.main()
