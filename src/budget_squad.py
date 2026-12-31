"""Budget-constrained FPL squad selection.

The Scout squad is intentionally budget-free: it is a benchmark of the best
projected fifteen regardless of price. A manager, however, cannot buy that
squad -- FPL gives every manager GBP 100m. This module closes that gap: given
the same projections and each player's price, it picks the fifteen that
maximise total expected points subject to the real constraints a manager
faces:

* positional quotas (2 goalkeepers, 5 defenders, 5 midfielders, 3 forwards),
* at most ``max_per_club`` players from any one club, and
* total price at or under ``budget``.

Method: several deterministic greedy starts (by points, by points per
million, and cheapest-first) are each improved by best-improvement local
search over one-for-one swaps within a position and two-for-two swaps across
positions, which is what lets budget move from a cheap defender to a premium
forward. The best feasible squad found is returned. On pools small enough to
check by brute force this matches the optimum (see the tests); it is a
heuristic on a full player pool, not a proof of optimality, and it never
returns an infeasible squad.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Dict, List, Mapping, Sequence


@dataclass(frozen=True)
class Candidate:
    """One selectable player: identity, position, club, points, price."""

    index: int
    position: int
    club: str
    points: float
    price: float


def _feasible(
    squad: Sequence[Candidate],
    quotas: Mapping[int, int],
    max_per_club: int,
    budget: float,
) -> bool:
    if sum(player.price for player in squad) > budget + 1e-9:
        return False
    counts: Dict[int, int] = {}
    clubs: Dict[str, int] = {}
    for player in squad:
        counts[player.position] = counts.get(player.position, 0) + 1
        clubs[player.club] = clubs.get(player.club, 0) + 1
        if clubs[player.club] > max_per_club:
            return False
    return all(counts.get(position, 0) == count for position, count in quotas.items())


def _score(squad: Sequence[Candidate]) -> float:
    return sum(player.points for player in squad)


def _cheapest_fill_cost(
    by_position: Mapping[int, List[Candidate]],
    quotas: Mapping[int, int],
    chosen: Sequence[Candidate],
) -> float:
    """Cheapest price to complete the quotas around ``chosen`` (club-blind).

    Used as a reserve while building greedily, so an early premium pick can
    never make the remaining quotas unaffordable.
    """
    chosen_index = {player.index for player in chosen}
    counts: Dict[int, int] = {}
    for player in chosen:
        counts[player.position] = counts.get(player.position, 0) + 1
    total = 0.0
    for position, quota in quotas.items():
        missing = quota - counts.get(position, 0)
        if missing <= 0:
            continue
        cheapest = sorted(
            (p.price for p in by_position[position] if p.index not in chosen_index)
        )
        if len(cheapest) < missing:
            return float("inf")
        total += sum(cheapest[:missing])
    return total


def _greedy(
    candidates: List[Candidate],
    by_position: Mapping[int, List[Candidate]],
    quotas: Mapping[int, int],
    max_per_club: int,
    budget: float,
    key,
) -> List[Candidate]:
    squad: List[Candidate] = []
    counts: Dict[int, int] = {}
    clubs: Dict[str, int] = {}
    spent = 0.0
    for player in sorted(candidates, key=key, reverse=True):
        if counts.get(player.position, 0) >= quotas[player.position]:
            continue
        if clubs.get(player.club, 0) >= max_per_club:
            continue
        reserve = _cheapest_fill_cost(by_position, quotas, [*squad, player])
        if spent + player.price + reserve > budget + 1e-9:
            continue
        squad.append(player)
        counts[player.position] = counts.get(player.position, 0) + 1
        clubs[player.club] = clubs.get(player.club, 0) + 1
        spent += player.price
    if len(squad) != sum(quotas.values()):
        # Fall back to the cheapest quota-filling squad that respects the
        # club limit; local search upgrades it from there.
        squad = []
        clubs = {}
        for position, quota in quotas.items():
            picked = 0
            for player in sorted(by_position[position], key=lambda p: p.price):
                if picked == quota:
                    break
                if clubs.get(player.club, 0) >= max_per_club:
                    continue
                squad.append(player)
                clubs[player.club] = clubs.get(player.club, 0) + 1
                picked += 1
    return squad


def _improve(
    squad: List[Candidate],
    candidates: List[Candidate],
    quotas: Mapping[int, int],
    max_per_club: int,
    budget: float,
) -> List[Candidate]:
    """Best-improvement local search: 1-for-1 and 2-for-2 swaps."""
    # Only the strongest outsiders can ever enter through a swap; capping the
    # pool keeps the pair search fast on a full FPL player list.
    outsiders_cap = 60
    current = list(squad)
    while True:
        chosen = {player.index for player in current}
        outsiders = [p for p in candidates if p.index not in chosen]
        outsiders.sort(key=lambda p: p.points, reverse=True)
        outsiders = outsiders[:outsiders_cap]
        best_gain = 1e-9
        best_squad: List[Candidate] | None = None

        def consider(replacement: List[Candidate]) -> None:
            nonlocal best_gain, best_squad
            gain = _score(replacement) - _score(current)
            if gain > best_gain and _feasible(
                replacement, quotas, max_per_club, budget
            ):
                best_gain = gain
                best_squad = replacement

        for slot, leaving in enumerate(current):
            for entering in outsiders:
                if entering.position != leaving.position:
                    continue
                trial = list(current)
                trial[slot] = entering
                consider(trial)
        for first, second in combinations(range(len(current)), 2):
            leaving_positions = sorted(
                (current[first].position, current[second].position)
            )
            for entering_pair in combinations(outsiders, 2):
                if sorted(p.position for p in entering_pair) != leaving_positions:
                    continue
                trial = list(current)
                trial[first], trial[second] = entering_pair
                consider(trial)
        if best_squad is None:
            return current
        current = best_squad


def select_budget_squad(
    candidates: Sequence[Candidate],
    quotas: Mapping[int, int],
    max_per_club: int = 3,
    budget: float = 100.0,
) -> List[Candidate]:
    """Return the highest-projected feasible squad under ``budget``.

    Raises ``ValueError`` when no feasible squad exists, naming the binding
    constraint, instead of returning a squad a manager cannot buy.
    """
    pool = [p for p in candidates if p.position in quotas and p.price > 0]
    by_position: Dict[int, List[Candidate]] = {position: [] for position in quotas}
    for player in pool:
        by_position[player.position].append(player)
    for position, quota in quotas.items():
        if len(by_position[position]) < quota:
            raise ValueError(
                f"Need {quota} position-{position} players, "
                f"found {len(by_position[position])}"
            )
    cheapest = _cheapest_fill_cost(by_position, quotas, [])
    if cheapest > budget + 1e-9:
        raise ValueError(
            f"Cheapest quota-filling squad costs {cheapest:.1f}, "
            f"over the {budget:.1f} budget"
        )

    starts = [
        _greedy(pool, by_position, quotas, max_per_club, budget,
                key=lambda p: p.points),
        _greedy(pool, by_position, quotas, max_per_club, budget,
                key=lambda p: p.points / p.price),
        _greedy(pool, by_position, quotas, max_per_club, budget,
                key=lambda p: -p.price),
    ]
    best: List[Candidate] | None = None
    for start in starts:
        if len(start) != sum(quotas.values()):
            continue
        improved = _improve(start, pool, quotas, max_per_club, budget)
        if _feasible(improved, quotas, max_per_club, budget) and (
            best is None or _score(improved) > _score(best)
        ):
            best = improved
    if best is None:
        raise ValueError(
            "Could not construct a squad within the budget and per-club limit"
        )
    return sorted(best, key=lambda p: p.points, reverse=True)
