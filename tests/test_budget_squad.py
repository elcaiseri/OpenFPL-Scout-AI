"""Budget squad selection: the squad a manager can actually buy."""

import itertools
import random
import unittest

import pandas as pd

from src.budget_squad import Candidate, select_budget_squad
from src.scout import FPLScout
from tests.test_scout import ConstantModel, scout_config


def make_scout(config=None):
    return FPLScout(config or scout_config(),
                    model_loader=lambda path: ConstantModel())

QUOTAS = {1: 2, 2: 5, 3: 5, 4: 3}


def pool(rows):
    return [
        Candidate(index=i, position=pos, club=club, points=pts, price=price)
        for i, (pos, club, pts, price) in enumerate(rows)
    ]


def realistic_pool(seed=7, per_position=40):
    """Prices rise with points, with noise: premiums are not always value."""
    rng = random.Random(seed)
    rows = []
    for position in QUOTAS:
        for offset in range(per_position):
            points = 8.0 - offset * 0.12 + rng.uniform(-0.4, 0.4)
            price = round(4.0 + max(points - 3.0, 0) * 1.6 + rng.uniform(-0.7, 0.7), 1)
            rows.append((position, f"Club {offset % 20}", round(points, 2),
                         max(price, 3.9)))
    return pool(rows)


class BudgetSquadTests(unittest.TestCase):
    def test_squad_fits_budget_quotas_and_club_limit(self):
        squad = select_budget_squad(realistic_pool(), QUOTAS, budget=100.0)
        self.assertEqual(len(squad), 15)
        self.assertLessEqual(sum(p.price for p in squad), 100.0)
        for position, quota in QUOTAS.items():
            self.assertEqual(
                sum(p.position == position for p in squad), quota)
        clubs = {}
        for player in squad:
            clubs[player.club] = clubs.get(player.club, 0) + 1
        self.assertLessEqual(max(clubs.values()), 3)

    def test_matches_brute_force_optimum_on_small_pool(self):
        rng = random.Random(11)
        rows = []
        for position, count in {1: 4, 2: 7, 3: 7, 4: 5}.items():
            for offset in range(count):
                rows.append((position, f"Club {offset % 6}",
                             round(rng.uniform(2, 9), 2),
                             round(rng.uniform(3.9, 12.0), 1)))
        candidates = pool(rows)
        budget = 115.0
        best = None
        by_position = {pos: [p for p in candidates if p.position == pos]
                       for pos in QUOTAS}
        for combo in itertools.product(
                *(itertools.combinations(by_position[pos], QUOTAS[pos])
                  for pos in QUOTAS)):
            squad = [p for group in combo for p in group]
            if sum(p.price for p in squad) > budget:
                continue
            clubs = {}
            for player in squad:
                clubs[player.club] = clubs.get(player.club, 0) + 1
            if max(clubs.values()) > 3:
                continue
            score = sum(p.points for p in squad)
            if best is None or score > best:
                best = score
        squad = select_budget_squad(candidates, QUOTAS, budget=budget)
        self.assertAlmostEqual(sum(p.points for p in squad), best, places=6)

    def test_budget_moves_from_cheap_defender_to_premium_forward(self):
        rows = []
        # Fillers: cheap, low points, distinct clubs.
        for position, count in {1: 3, 2: 7, 3: 7, 4: 4}.items():
            for offset in range(count):
                rows.append((position, f"Filler {position}-{offset}", 3.0, 4.0))
        rows.append((4, "Premium FC", 11.0, 14.0))   # star forward
        rows.append((2, "Premium FC", 6.5, 7.5))    # pricey defender
        rows.append((2, "Value FC", 6.2, 4.5))      # near-equal, cheap
        squad = select_budget_squad(pool(rows), QUOTAS, budget=75.0)
        clubs = [p.club for p in squad]
        self.assertIn("Premium FC", clubs)  # the star is bought...
        star = [p for p in squad if p.points == 11.0]
        self.assertEqual(len(star), 1)
        self.assertLessEqual(sum(p.price for p in squad), 75.0)

    def test_infeasible_budget_raises_instead_of_returning_unbuyable_squad(self):
        with self.assertRaisesRegex(ValueError, "over the .* budget"):
            select_budget_squad(realistic_pool(), QUOTAS, budget=50.0)

    def test_missing_position_raises(self):
        rows = [(2, "Club A", 5.0, 5.0)] * 5
        with self.assertRaisesRegex(ValueError, "position-1"):
            select_budget_squad(pool(rows), QUOTAS, budget=100.0)


class ScoutBudgetIntegrationTests(unittest.TestCase):
    def predictions(self):
        rows = []
        player_id = 1
        for position, count in {1: 6, 2: 14, 3: 14, 4: 9}.items():
            for offset in range(count):
                rows.append({
                    "id": player_id,
                    "element_type": position,
                    "web_name": f"Player {player_id}",
                    "team_name": f"Club {offset % 10}",
                    "expected_points": 8.0 - offset * 0.25,
                    # Premiums cost premium prices: the budget-free fifteen
                    # costs well over 100, as in the real game.
                    "now_cost": round(13.0 - offset * 0.7, 1),
                    "availability_factor": 1.0,
                })
                player_id += 1
        frame = pd.DataFrame(rows)
        frame.attrs["inference"] = {"strategy": "model-ensemble"}
        return frame

    def test_default_stays_budget_free_benchmark(self):
        scout = make_scout()
        team = scout.select_optimal_team(self.predictions())
        self.assertGreater(team["now_cost"].sum(), 100.0)

    def test_budget_argument_returns_buyable_squad(self):
        scout = make_scout()
        team = scout.select_optimal_team(self.predictions(), budget=100.0)
        self.assertEqual(len(team), 15)
        self.assertLessEqual(team["now_cost"].sum(), 100.0)
        self.assertEqual(team.iloc[0]["role"], "captain")
        self.assertLessEqual(team["team_name"].value_counts().max(), 3)

    def test_config_budget_applies_without_argument(self):
        config = scout_config()
        config["inference"]["squad_budget_millions"] = 100.0
        scout = make_scout(config)
        team = scout.select_optimal_team(self.predictions())
        self.assertLessEqual(team["now_cost"].sum(), 100.0)

    def test_budget_without_prices_raises_clearly(self):
        scout = make_scout()
        frame = self.predictions().drop(columns=["now_cost"])
        with self.assertRaisesRegex(ValueError, "needs player prices"):
            scout.select_optimal_team(frame, budget=100.0)

    def test_prices_in_tenths_are_read_as_millions(self):
        scout = make_scout()
        frame = self.predictions()
        frame["now_cost"] = frame["now_cost"] * 10
        team = scout.select_optimal_team(frame, budget=100.0)
        self.assertLessEqual(team["now_cost"].sum(), 1000.0)
        self.assertEqual(len(team), 15)


if __name__ == "__main__":
    unittest.main()
