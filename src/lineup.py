"""Arrange a manager's own 15 players into their best lineup."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.team_rating import (
    _best_benchmark_lineup,
    _expected_points,
    _number,
    _position,
    rate_manager_team,
)

# Added to a current starter so that equal projections keep him in the XI.
# Eleven of these stay far below the 0.01 that separates two projections.
KEEP_STARTER_BONUS = 1e-6


def _shown_points(player: Mapping[str, Any]) -> float:
    """xPts as the manager sees them, so an invisible difference is a tie."""
    return round(_expected_points(player), 2)


def _slot(player: Mapping[str, Any]) -> int:
    return int(_number(player.get("pick_position"), 99))


def _name(player: Mapping[str, Any]) -> str:
    return str(player.get("web_name") or "Unknown")


def _starting_points(
    starters: Sequence[Mapping[str, Any]],
    captain: Optional[Mapping[str, Any]],
    vice: Optional[Mapping[str, Any]],
) -> float:
    """Points the XI projects as shown, with one armband and no chip.

    The vice-captain only counts when the captain does not start.
    """
    armband = next((player for player in (captain, vice) if player in starters), None)
    total = sum(_shown_points(player) for player in starters)
    return total + (_shown_points(armband) if armband else 0.0)


def _pair_swaps(
    incoming: Sequence[Mapping[str, Any]], outgoing: Sequence[Mapping[str, Any]]
) -> List[Dict[str, str]]:
    """Match each new starter with the player he replaces, like for like first."""
    remaining = list(outgoing)
    replaced: Dict[int, Mapping[str, Any]] = {}
    for index, player in enumerate(incoming):
        for other in remaining:
            if _position(other) == _position(player):
                replaced[index] = other
                remaining.remove(other)
                break
    return [
        {
            "in": _name(player),
            "out": _name(replaced[index] if index in replaced else remaining.pop(0)),
        }
        for index, player in enumerate(incoming)
    ]


def _armband_change(
    before: Optional[Mapping[str, Any]], after: Mapping[str, Any]
) -> Optional[Dict[str, Optional[str]]]:
    if before is after:
        return None
    return {"from": _name(before) if before else None, "to": _name(after)}


def lineup_as_picked(
    picks: Sequence[Mapping[str, Any]],
    automatic_subs: Sequence[Mapping[str, Any]],
    active_chip: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return copies of the picks as they were before FPL's substitutions.

    FPL writes its automatic substitutions, and an armband that passed to the
    vice-captain, into the published picks. Neither carries over: the manager's
    own lineup returns for the next Gameweek.
    """
    restored = [dict(pick) for pick in picks]
    by_element = {pick.get("element"): pick for pick in restored}
    # Last first, as a later substitution can move a player an earlier one did.
    for substitution in reversed(automatic_subs):
        incoming = by_element.get(substitution.get("element_in"))
        outgoing = by_element.get(substitution.get("element_out"))
        if incoming is None or outgoing is None:
            continue
        incoming["position"], outgoing["position"] = (
            outgoing["position"],
            incoming["position"],
        )

    for pick in restored:
        if pick.get("is_captain"):
            pick["multiplier"] = 3 if active_chip == "3xc" else 2
        elif pick["position"] <= 11 or active_chip == "bboost":
            pick["multiplier"] = 1
        else:
            pick["multiplier"] = 0
    return sorted(restored, key=lambda pick: pick["position"])


def optimize_lineup(
    squad: Sequence[Mapping[str, Any]], benchmark: Sequence[Mapping[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Return the squad's best XI, armband and bench order, and what changed.

    Only differences the manager can see move a player, so ties keep the
    published choice. Returns ``None`` when the squad cannot field a legal XI.
    """
    current = sorted(squad, key=_slot)
    started = [player for player in current if _slot(player) <= 11]
    try:
        eleven, _ = _best_benchmark_lineup(
            current,
            key=lambda player: _shown_points(player)
            + (KEEP_STARTER_BONUS if player in started else 0.0),
        )
    except ValueError:
        return None

    old_captain = next((p for p in current if p.get("is_captain")), None)
    old_vice = next((p for p in current if p.get("is_vice_captain")), None)
    captain = max(
        eleven,
        key=lambda p: (
            _shown_points(p),
            bool(p.get("is_captain")),
            bool(p.get("is_vice_captain")),
            -_slot(p),
        ),
    )
    vice = max(
        (player for player in eleven if player is not captain),
        key=lambda p: (
            _shown_points(p),
            bool(p.get("is_vice_captain")),
            bool(p.get("is_captain")),
            -_slot(p),
        ),
    )

    starters = sorted(eleven, key=lambda p: (_position(p), _slot(p)))
    bench = sorted(
        (player for player in current if player not in eleven),
        key=lambda p: (_position(p) != 1, -_shown_points(p), _slot(p)),
    )

    arranged = [
        {
            **player,
            "pick_position": slot,
            "multiplier": 0 if slot > 11 else 2 if player is captain else 1,
            "is_captain": player is captain,
            "is_vice_captain": player is vice,
        }
        for slot, player in enumerate(starters + bench, start=1)
    ]

    incoming = sorted(
        (player for player in eleven if player not in started),
        key=_expected_points,
        reverse=True,
    )
    outgoing = [player for player in started if player not in eleven]
    # Slot 12 is the spare goalkeeper, so only slots 13-15 have an order.
    old_bench = [player for player in current if _slot(player) > 12]
    new_bench = bench[1:]
    changes = {
        "starts": _pair_swaps(incoming, outgoing),
        "captain": _armband_change(old_captain, captain),
        "vice": _armband_change(old_vice, vice),
        "bench": [_name(p) for p in new_bench] if new_bench != old_bench else None,
    }
    gain = _starting_points(eleven, captain, vice) - _starting_points(
        started, old_captain, old_vice
    )

    return {
        "changed": any(changes.values()),
        "gain": round(max(0.0, gain), 2),
        "rating": rate_manager_team(arranged, benchmark)["rating"],
        "picks": [
            {
                "id": int(player["id"]),
                "pick_position": player["pick_position"],
                "role": "captain"
                if player["is_captain"]
                else "vice"
                if player["is_vice_captain"]
                else "",
                "multiplier": player["multiplier"],
            }
            for player in arranged
        ],
        "changes": changes,
    }
