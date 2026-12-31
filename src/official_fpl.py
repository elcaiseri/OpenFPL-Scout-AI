"""Client and schema adapters for the official Fantasy Premier League API."""

from __future__ import annotations

import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.features import TEAM_NAME_ALIASES
from src.logger import get_logger

logger = get_logger(__name__)

OFFICIAL_FPL_API = "https://fantasy.premierleague.com/api"


class OfficialFPLAPIError(RuntimeError):
    """Raised when official FPL data cannot be fetched or validated.

    ``str(error)`` is returned to API clients and shown in the web app.
    ``cause`` names what finally failed (a 429, a timeout, invalid JSON) for
    logs only, since it can repeat library internals.
    """

    def __init__(self, message: str, cause: Optional[str] = None):
        super().__init__(message)
        self.cause = cause

    @property
    def log_message(self) -> str:
        return f"{self} ({self.cause})" if self.cause else str(self)


class OfficialFPLNotFoundError(OfficialFPLAPIError):
    """Raised when an official FPL resource does not exist."""


def _failure_cause(error: Exception, limit: int = 240) -> str:
    """Name why a request failed, short enough for one log line."""
    detail = " ".join(str(error).split())
    if len(detail) > limit:
        detail = f"{detail[: limit - 3]}..."
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


def _team_name(name: Any) -> Any:
    if pd.isna(name):
        return np.nan
    return TEAM_NAME_ALIASES.get(str(name), str(name))


# The fixture stats the FPL site lists for a match, in its order: the
# identifier, its label, and how many players per side to show (None: all).
# Only the Bonus Points System ranks every player, so it shows its leaders.
FIXTURE_HIGHLIGHTS = (
    ("goals_scored", "Goals", None),
    ("assists", "Assists", None),
    ("own_goals", "Own goals", None),
    ("penalties_saved", "Penalties saved", None),
    ("penalties_missed", "Penalties missed", None),
    ("yellow_cards", "Yellow cards", None),
    ("red_cards", "Red cards", None),
    ("saves", "Saves", None),
    ("bonus", "Bonus", None),
    ("bps", "Bonus Points System", 3),
)


class OfficialFPLClient:
    """Read players, match history, gameweeks, and fixtures from FPL."""

    def __init__(
        self,
        base_url: str = OFFICIAL_FPL_API,
        timeout: float = 20.0,
        cache_ttl: int = 300,
        history_cache_ttl: int = 900,
        live_cache_ttl: int = 60,
        max_workers: int = 8,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.history_cache_ttl = history_cache_ttl
        # Live scoring moves every minute during matches, so it is kept for
        # less time than the slower-moving season data.
        self.live_cache_ttl = live_cache_ttl
        self.max_workers = max(1, max_workers)
        self.session = session or self._build_session()
        self._cache: Dict[str, _CacheEntry] = {}
        self._cache_lock = RLock()
        # Upstream call statistics for the owner dashboard (per instance).
        self._stats: Dict[str, Any] = {
            "requests": 0,
            "cache_hits": 0,
            "failures": 0,
            "not_found": 0,
            "last_success_at": None,
            "last_error": None,
            "last_error_at": None,
        }
        self._latencies: Deque[Tuple[str, float]] = deque(maxlen=200)

    @staticmethod
    def _build_session() -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=0.4,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
        )
        session.mount("https://", HTTPAdapter(max_retries=retry))
        session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "OpenFPL-Scout-AI/5.0 (+official FPL data)",
            }
        )
        return session

    def _get_json(self, path: str, ttl: Optional[int] = None) -> Any:
        cache_key = path.lstrip("/")
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None and cached.expires_at > now:
                self._stats["cache_hits"] += 1
                return cached.value

        url = f"{self.base_url}/{cache_key}"
        started = time.perf_counter()
        try:
            response = self.session.get(url, timeout=self.timeout)
            response.raise_for_status()
            value = response.json()
        except requests.HTTPError as error:
            status_code = getattr(error.response, "status_code", None)
            if status_code == 404:
                self._record_call(cache_key, started, not_found=True)
                raise OfficialFPLNotFoundError(
                    f"Official FPL resource was not found: /{cache_key}"
                ) from error
            failure = OfficialFPLAPIError(
                f"Official FPL returned HTTP {status_code or 'error'} for "
                f"/{cache_key}"
            )
            self._record_call(cache_key, started, error=str(failure))
            raise failure from error
        except (requests.RequestException, ValueError) as error:
            # Retries already ran; record what finally failed (429s, a timeout,
            # a reset connection, invalid JSON) so the warning is actionable.
            failure = OfficialFPLAPIError(
                f"Official FPL request failed: {url}", cause=_failure_cause(error)
            )
            self._record_call(cache_key, started, error=failure.log_message)
            raise failure from error

        self._record_call(cache_key, started)
        with self._cache_lock:
            self._cache[cache_key] = _CacheEntry(
                value=value,
                expires_at=now + (self.cache_ttl if ttl is None else ttl),
            )
        return value

    @staticmethod
    def _path_family(cache_key: str) -> str:
        """Group upstream paths so per-player summaries count as one family."""
        parts = [part for part in cache_key.split("?")[0].split("/") if part]
        if not parts:
            return "/"
        kept = [part if not part.isdigit() else "{id}" for part in parts]
        return "/" + "/".join(kept) + "/"

    def _record_call(
        self,
        cache_key: str,
        started: float,
        *,
        error: Optional[str] = None,
        not_found: bool = False,
    ) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        stamp = datetime.now(timezone.utc).isoformat()
        with self._cache_lock:
            self._stats["requests"] += 1
            self._latencies.append((self._path_family(cache_key), elapsed_ms))
            if not_found:
                self._stats["not_found"] += 1
            elif error is not None:
                self._stats["failures"] += 1
                self._stats["last_error"] = error
                self._stats["last_error_at"] = stamp
            else:
                self._stats["last_success_at"] = stamp

    def stats_snapshot(self) -> Dict[str, Any]:
        """Upstream request counts, cache hits, failures and latencies."""
        with self._cache_lock:
            stats = dict(self._stats)
            latencies = list(self._latencies)
        by_family: Dict[str, List[float]] = {}
        for family, elapsed in latencies:
            by_family.setdefault(family, []).append(elapsed)

        def summary(values: List[float]) -> Dict[str, Any]:
            ordered = sorted(values)
            return {
                "samples": len(ordered),
                "avg_ms": round(sum(ordered) / len(ordered), 1),
                "p95_ms": round(
                    ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 1
                ),
                "max_ms": round(ordered[-1], 1),
            }

        lookups = stats["requests"] + stats["cache_hits"]
        return {
            **stats,
            "cache_hit_rate": round(stats["cache_hits"] / lookups, 4)
            if lookups
            else None,
            "latency": summary([value for _, value in latencies])
            if latencies
            else None,
            "latency_by_endpoint": {
                family: summary(values)
                for family, values in sorted(
                    by_family.items(), key=lambda item: -len(item[1])
                )
            },
            "base_url": self.base_url,
            "timeout_seconds": self.timeout,
            "cache_ttl_seconds": self.cache_ttl,
            "history_cache_ttl_seconds": self.history_cache_ttl,
        }

    def cache_status(self) -> Dict[str, Any]:
        """What the response cache holds, grouped by upstream path family."""
        now = time.monotonic()
        with self._cache_lock:
            entries = [
                (key, entry.expires_at - now) for key, entry in self._cache.items()
            ]
        families: Dict[str, Dict[str, Any]] = {}
        for key, remaining in entries:
            family = families.setdefault(
                self._path_family(key),
                {"entries": 0, "live": 0, "expired": 0, "max_ttl_left_seconds": None},
            )
            family["entries"] += 1
            if remaining > 0:
                family["live"] += 1
                best = family["max_ttl_left_seconds"]
                family["max_ttl_left_seconds"] = round(
                    remaining if best is None else max(best, remaining), 1
                )
            else:
                family["expired"] += 1
        return {
            "entries": len(entries),
            "live": sum(1 for _, remaining in entries if remaining > 0),
            "families": dict(
                sorted(families.items(), key=lambda item: -item[1]["entries"])
            ),
        }

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def bootstrap(self) -> Mapping[str, Any]:
        payload = self._get_json("bootstrap-static/")
        required = {"elements", "teams", "events", "element_types"}
        if not isinstance(payload, Mapping) or not required.issubset(payload):
            raise OfficialFPLAPIError(
                "Official bootstrap response has an invalid schema"
            )
        return payload

    def fixtures(self) -> List[Mapping[str, Any]]:
        payload = self._get_json("fixtures/")
        if not isinstance(payload, list):
            raise OfficialFPLAPIError(
                "Official fixtures response has an invalid schema"
            )
        return payload

    def player_summary(self, player_id: int) -> Mapping[str, Any]:
        """Return one validated official element-summary response."""
        self.mapped_player(player_id)
        payload = self._get_json(
            f"element-summary/{player_id}/", ttl=self.history_cache_ttl
        )
        required = {"fixtures", "history", "history_past"}
        if not isinstance(payload, Mapping) or not required.issubset(payload):
            raise OfficialFPLAPIError(
                f"Official summary for player {player_id} has an invalid schema"
            )
        return payload

    def event_status(self) -> Mapping[str, Any]:
        """Return the official bonus-processing and league update state."""
        return self._mapping_resource("event-status/")

    def event_live(self, gameweek: int) -> Mapping[str, Any]:
        """Return the complete official live payload for one gameweek."""
        return self._mapping_resource(
            f"event/{gameweek}/live/", ttl=self.live_cache_ttl
        )

    def live_points(self, gameweek: int) -> Dict[str, Any]:
        """Return the live official points of each player who has played.

        A player with no minutes yet is left out rather than listed with 0
        points, so a page can tell "not played yet" from "played and scored
        0". The payload stays small: an id, points and minutes per player,
        and ``playing``: whether one of his matches is in play right now, so a
        page can tell a score still moving from one at full time.

        ``finished_teams`` lists the clubs whose Gameweek is over: every
        fixture finished, or none at all. Their players without minutes
        will not play, so a manager's bench can come on for them.
        """
        elements = self.event_live(gameweek).get("elements")
        if not isinstance(elements, list):
            raise OfficialFPLAPIError(
                f"Official live response for gameweek {gameweek} has an "
                "invalid schema"
            )
        in_play = self._fixtures_in_play(gameweek)
        players = []
        for element in elements:
            stats = element.get("stats") or {}
            minutes = self._number(stats.get("minutes"))
            points = self._number(stats.get("total_points"))
            if not np.isfinite(minutes) or minutes <= 0:
                continue
            players.append(
                {
                    "id": int(element["id"]),
                    "points": int(points) if np.isfinite(points) else 0,
                    "minutes": int(minutes),
                    "playing": any(
                        entry.get("fixture") in in_play
                        for entry in element.get("explain") or []
                        if isinstance(entry, Mapping)
                    ),
                }
            )
        return {
            "gameweek": gameweek,
            "players": players,
            "finished_teams": self._finished_teams(gameweek),
        }

    def _finished_teams(self, gameweek: int) -> List[int]:
        fixtures = self._list_resource(
            f"fixtures/?event={gameweek}", ttl=self.live_cache_ttl
        )
        pending = set()
        for fixture in fixtures:
            if not (fixture.get("finished") or fixture.get("finished_provisional")):
                pending.update({int(fixture["team_h"]), int(fixture["team_a"])})
        teams = {int(team["id"]) for team in self.bootstrap()["teams"]}
        return sorted(teams - pending)

    def _fixtures_in_play(self, gameweek: int) -> set:
        """Ids of the gameweek's fixtures kicked off and not yet over."""
        fixtures = self._list_resource(
            f"fixtures/?event={gameweek}", ttl=self.live_cache_ttl
        )
        return {
            fixture.get("id")
            for fixture in fixtures
            if fixture.get("started")
            and not (fixture.get("finished") or fixture.get("finished_provisional"))
        }

    def mapped_event_live(self, gameweek: int) -> Dict[str, Any]:
        """Map live official player scoring for a gameweek."""
        payload = self.event_live(gameweek)
        players = {player["id"]: player for player in self.mapped_players()}
        elements = []
        for element in payload.get("elements", []):
            element_id = int(element["id"])
            player = players.get(element_id, {})
            elements.append(
                {
                    "element_id": element_id,
                    "web_name": player.get("web_name"),
                    "team_id": player.get("team_id"),
                    "team_name": player.get("team_name"),
                    "position": player.get("position"),
                    "stats": element.get("stats", {}),
                    "explain": element.get("explain", []),
                    "modified": bool(element.get("modified")),
                }
            )
        return {"gameweek": gameweek, "elements": elements}

    def mapped_dream_team(self, gameweek: Optional[int] = None) -> Dict[str, Any]:
        """Map the overall or gameweek official dream team when available."""
        path = f"dream-team/{gameweek}/" if gameweek is not None else "dream-team/"
        payload = self._mapping_resource(path)
        return self._enrich_player_references(payload)

    def mapped_fixture_stats(self, fixture_id: int) -> Dict[str, Any]:
        """Map official per-player fixture statistics."""
        payload = self._mapping_resource(f"fixture/{fixture_id}/stats/")
        return {
            "fixture_id": fixture_id,
            **self._enrich_player_references(payload),
        }

    def mapped_manager(self, entry_id: int) -> Dict[str, Any]:
        """Map one public FPL manager entry."""
        payload = self._mapping_resource(f"entry/{entry_id}/")
        teams = {team["id"]: team for team in self.mapped_teams()}
        favourite_team_id = payload.get("favourite_team")
        return {
            **payload,
            "favourite_team_id": favourite_team_id,
            "favourite_team": teams.get(favourite_team_id),
            "last_deadline_value": self._api_cost(
                payload.get("last_deadline_value")
            ),
            "last_deadline_bank": self._api_cost(payload.get("last_deadline_bank")),
        }

    def manager_history(self, entry_id: int) -> Dict[str, Any]:
        """Return a manager's official current, chip, and past-season history."""
        payload = self._mapping_resource(f"entry/{entry_id}/history/")
        return {"entry_id": entry_id, **payload}

    def mapped_manager_transfers(self, entry_id: int) -> List[Dict[str, Any]]:
        """Map public transfers, subject to the official deadline visibility rules."""
        payload = self._list_resource(f"entry/{entry_id}/transfers/")
        players = {player["id"]: player for player in self.mapped_players()}
        return [
            {
                **transfer,
                "element_in_id": transfer.get("element_in"),
                "element_out_id": transfer.get("element_out"),
                "player_in": players.get(transfer.get("element_in")),
                "player_out": players.get(transfer.get("element_out")),
                "element_in_cost": self._api_cost(
                    transfer.get("element_in_cost")
                ),
                "element_out_cost": self._api_cost(
                    transfer.get("element_out_cost")
                ),
            }
            for transfer in payload
        ]

    def mapped_manager_picks(self, entry_id: int, gameweek: int) -> Dict[str, Any]:
        """Map a manager's official gameweek picks after they become public."""
        payload = self._mapping_resource(
            f"entry/{entry_id}/event/{gameweek}/picks/"
        )
        players = {player["id"]: player for player in self.mapped_players()}
        picks = [
            {
                **pick,
                "player": players.get(pick.get("element")),
            }
            for pick in payload.get("picks", [])
        ]
        return {
            "entry_id": entry_id,
            "gameweek": gameweek,
            **payload,
            "picks": picks,
        }

    def classic_league_standings(
        self,
        league_id: int,
        page_standings: int = 1,
        page_new_entries: int = 1,
        phase: int = 1,
    ) -> Dict[str, Any]:
        """Return paginated official classic-league standings."""
        path = (
            f"leagues-classic/{league_id}/standings/"
            f"?page_new_entries={page_new_entries}"
            f"&page_standings={page_standings}&phase={phase}"
        )
        return self._mapping_resource(path)

    def h2h_league_standings(
        self,
        league_id: int,
        page_standings: int = 1,
        page_new_entries: int = 1,
    ) -> Dict[str, Any]:
        """Return paginated official head-to-head standings."""
        path = (
            f"leagues-h2h/{league_id}/standings/"
            f"?page_new_entries={page_new_entries}"
            f"&page_standings={page_standings}"
        )
        return self._mapping_resource(path)

    def h2h_league_matches(
        self,
        league_id: int,
        page: int = 1,
        entry_id: Optional[int] = None,
        gameweek: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return official head-to-head matches with optional entry/event filters."""
        path = f"leagues-h2h-matches/league/{league_id}/?page={page}"
        if entry_id is not None:
            path += f"&entry={entry_id}"
        if gameweek is not None:
            path += f"&event={gameweek}"
        return self._mapping_resource(path)

    def league_cup_status(self, league_id: int) -> Dict[str, Any]:
        """Return official cup qualification state for a league."""
        return self._mapping_resource(f"league/{league_id}/cup-status/")

    def regions(self) -> List[Dict[str, Any]]:
        """Return official manager regions and ISO codes."""
        return self._list_resource("regions/")

    def mapped_set_piece_notes(self) -> Dict[str, Any]:
        """Map official set-piece notes to named teams."""
        payload = self._mapping_resource("team/set-piece-notes/")
        teams = {team["id"]: team for team in self.mapped_teams()}
        return {
            "last_updated": payload.get("last_updated"),
            "teams": [
                {
                    **team_notes,
                    "team": teams.get(team_notes.get("id")),
                }
                for team_notes in payload.get("teams", [])
            ],
        }

    def best_private_leagues(self) -> List[Dict[str, Any]]:
        """Return the official best classic private league table."""
        return self._list_resource("stats/best-classic-private-leagues/")

    def most_valuable_teams(self) -> List[Dict[str, Any]]:
        """Return the official most valuable manager teams table."""
        return self._list_resource("stats/most-valuable-teams/")

    def event_winners(self, gameweek: int) -> Any:
        """Return official gameweek winner data when published."""
        return {
            "gameweek": gameweek,
            "winners": self._get_json(f"winners/event/{gameweek}/"),
        }

    def phase_winners(self, phase_id: int) -> Any:
        """Return official phase winner data when published."""
        return {
            "phase_id": phase_id,
            "winners": self._get_json(f"winners/phase/{phase_id}/"),
        }

    def _mapping_resource(
        self, path: str, ttl: Optional[int] = None
    ) -> Mapping[str, Any]:
        payload = self._get_json(path, ttl=ttl)
        if not isinstance(payload, Mapping):
            raise OfficialFPLAPIError(
                f"Official FPL resource has an invalid object schema: /{path}"
            )
        return payload

    def _list_resource(
        self, path: str, ttl: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        payload = self._get_json(path, ttl=ttl)
        if not isinstance(payload, list):
            raise OfficialFPLAPIError(
                f"Official FPL resource has an invalid list schema: /{path}"
            )
        return payload

    def _enrich_player_references(self, payload: Any) -> Any:
        players = {player["id"]: player for player in self.mapped_players()}

        def enrich(value: Any) -> Any:
            if isinstance(value, list):
                return [enrich(item) for item in value]
            if not isinstance(value, Mapping):
                return value
            result = {key: enrich(item) for key, item in value.items()}
            for key in ("element", "element_in", "element_out"):
                player_id = value.get(key)
                if isinstance(player_id, int):
                    label = (
                        "player"
                        if key == "element"
                        else key.replace("element", "player")
                    )
                    result[label] = players.get(player_id)
            return result

        return enrich(payload)

    def mapped_gameweeks(self) -> List[Dict[str, Any]]:
        """Map official event state to a stable public API schema."""
        return [
            {
                "id": int(event["id"]),
                "name": event.get("name"),
                "deadline_time": event.get("deadline_time"),
                "release_time": event.get("release_time"),
                "finished": bool(event.get("finished")),
                "data_checked": bool(event.get("data_checked")),
                "is_previous": bool(event.get("is_previous")),
                "is_current": bool(event.get("is_current")),
                "is_next": bool(event.get("is_next")),
                "average_entry_score": event.get("average_entry_score"),
                "highest_score": event.get("highest_score"),
                "chip_plays": event.get("chip_plays", []),
            }
            for event in self.bootstrap()["events"]
        ]

    def mapped_teams(self) -> List[Dict[str, Any]]:
        """Map official teams and strength ratings."""
        fields = (
            "strength",
            "strength_overall_home",
            "strength_overall_away",
            "strength_attack_home",
            "strength_attack_away",
            "strength_defence_home",
            "strength_defence_away",
        )
        return [
            {
                "id": int(team["id"]),
                "code": team.get("code"),
                "name": _team_name(team.get("name")),
                "official_name": team.get("name"),
                "short_name": team.get("short_name"),
                "pulse_id": team.get("pulse_id"),
                **{field: team.get(field) for field in fields},
            }
            for team in self.bootstrap()["teams"]
        ]

    def mapped_players(
        self,
        team_id: Optional[int] = None,
        element_type: Optional[int] = None,
        selectable_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Map official player identities, availability, prices, and totals."""
        bootstrap = self.bootstrap()
        teams = {
            int(team["id"]): _team_name(team["name"]) for team in bootstrap["teams"]
        }
        positions = {
            int(position["id"]): position.get("singular_name")
            for position in bootstrap["element_types"]
        }
        players = []
        for player in bootstrap["elements"]:
            selectable = bool(
                player.get("can_select", not player.get("removed", False))
            )
            if team_id is not None and int(player["team"]) != team_id:
                continue
            if element_type is not None and int(player["element_type"]) != element_type:
                continue
            if selectable_only and not selectable:
                continue
            players.append(self._mapped_player(player, teams, positions, selectable))
        return players

    def mapped_player(self, player_id: int) -> Dict[str, Any]:
        """Map one official player or raise a typed not-found error."""
        players = self.mapped_players()
        player = next((item for item in players if item["id"] == player_id), None)
        if player is None:
            raise OfficialFPLNotFoundError(
                f"Official FPL player {player_id} was not found"
            )
        return player

    def mapped_fixtures(
        self,
        gameweek: Optional[int] = None,
        team_id: Optional[int] = None,
        future_only: bool = False,
        finished: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Map official fixtures with named home and away teams."""
        teams = {team["id"]: team for team in self.mapped_teams()}
        results = []
        for fixture in self.fixtures():
            home_id = int(fixture["team_h"])
            away_id = int(fixture["team_a"])
            if gameweek is not None and fixture.get("event") != gameweek:
                continue
            if team_id is not None and team_id not in {home_id, away_id}:
                continue
            if future_only and (fixture.get("started") or fixture.get("finished")):
                continue
            if finished is not None and bool(fixture.get("finished")) != finished:
                continue
            results.append(self._mapped_fixture(fixture, teams))
        return results

    def _mapped_fixture(
        self, fixture: Mapping[str, Any], teams: Mapping[Any, Mapping[str, Any]]
    ) -> Dict[str, Any]:
        """Map one official fixture with named home and away teams."""
        home_id = int(fixture["team_h"])
        away_id = int(fixture["team_a"])
        return {
            "id": int(fixture["id"]),
            "gameweek": fixture.get("event"),
            "kickoff_time": fixture.get("kickoff_time"),
            "started": bool(fixture.get("started")),
            "finished": bool(fixture.get("finished")),
            "finished_provisional": bool(fixture.get("finished_provisional")),
            "minutes": fixture.get("minutes"),
            "provisional_start_time": bool(
                fixture.get("provisional_start_time")
            ),
            "home_team": self._fixture_team(
                teams.get(home_id, {}),
                fixture.get("team_h_score"),
                fixture.get("team_h_difficulty"),
            ),
            "away_team": self._fixture_team(
                teams.get(away_id, {}),
                fixture.get("team_a_score"),
                fixture.get("team_a_difficulty"),
            ),
        }

    def fixture_highlights(self, fixture_id: int) -> Dict[str, Any]:
        """Summarise one fixture's official FPL stats, as the FPL site does.

        Goals, assists, cards, saves, bonus and the Bonus Points System
        leaders, by side and by player. The fixture is read again from its
        gameweek's list, cached for a minute, so a live match stays current.
        """
        fixture = next(
            (item for item in self.fixtures() if int(item["id"]) == fixture_id),
            None,
        )
        if fixture is None:
            raise OfficialFPLNotFoundError(
                f"Official FPL fixture {fixture_id} was not found"
            )
        if fixture.get("event") is not None:
            current = self._list_resource(
                f"fixtures/?event={int(fixture['event'])}", ttl=self.live_cache_ttl
            )
            fixture = next(
                (item for item in current if int(item["id"]) == fixture_id), fixture
            )

        teams = {team["id"]: team for team in self.mapped_teams()}
        players = {player["id"]: player for player in self.mapped_players()}
        stats = {
            stat.get("identifier"): stat
            for stat in fixture.get("stats") or []
            if isinstance(stat, Mapping)
        }

        def side(entries: Any, limit: Optional[int]) -> List[Dict[str, Any]]:
            rows = []
            for entry in entries or []:
                player_id = int(entry["element"])
                value = self._number(entry.get("value"))
                if not np.isfinite(value) or value == 0:
                    continue
                rows.append(
                    {
                        "player_id": player_id,
                        "web_name": players.get(player_id, {}).get("web_name"),
                        "value": int(value),
                    }
                )
            rows.sort(key=lambda row: (-row["value"], str(row["web_name"] or "")))
            return rows[:limit] if limit else rows

        highlights = []
        for identifier, label, limit in FIXTURE_HIGHLIGHTS:
            stat = stats.get(identifier) or {}
            home = side(stat.get("h"), limit)
            away = side(stat.get("a"), limit)
            if home or away:
                highlights.append(
                    {
                        "identifier": identifier,
                        "label": label,
                        "home": home,
                        "away": away,
                    }
                )
        return {
            "fixture": self._mapped_fixture(fixture, teams),
            "highlights": highlights,
        }

    def mapped_player_summary(self, player_id: int) -> Dict[str, Any]:
        """Map official current-season history and upcoming player fixtures."""
        bootstrap = self.bootstrap()
        teams = {
            int(team["id"]): _team_name(team["name"]) for team in bootstrap["teams"]
        }
        player = self.mapped_player(player_id)
        payload = self.player_summary(player_id)
        history = [
            {
                "gameweek": item.get("round"),
                "fixture_id": item.get("fixture"),
                "kickoff_time": item.get("kickoff_time"),
                "opponent_team_id": item.get("opponent_team"),
                "opponent_team_name": teams.get(item.get("opponent_team")),
                "was_home": item.get("was_home"),
                "price": self._api_cost(item.get("value")),
                "selected": item.get("selected"),
                "transfers_in": item.get("transfers_in"),
                "transfers_out": item.get("transfers_out"),
                "total_points": item.get("total_points"),
                **self._api_stats(item),
            }
            for item in payload["history"]
        ]
        upcoming = [
            {
                "fixture_id": item.get("id"),
                "gameweek": item.get("event"),
                "kickoff_time": item.get("kickoff_time"),
                "opponent_team_id": item.get("team_a")
                if item.get("is_home")
                else item.get("team_h"),
                "opponent_team_name": teams.get(
                    item.get("team_a") if item.get("is_home") else item.get("team_h")
                ),
                "was_home": item.get("is_home"),
                "difficulty": item.get("difficulty"),
            }
            for item in payload["fixtures"]
        ]
        past_seasons = [
            {
                "season_name": item.get("season_name"),
                "start_price": self._api_cost(item.get("start_cost")),
                "end_price": self._api_cost(item.get("end_cost")),
                "total_points": item.get("total_points"),
                "minutes": item.get("minutes"),
                "goals": item.get("goals_scored"),
                "assists": item.get("assists"),
                "clean_sheets": item.get("clean_sheets"),
            }
            for item in payload["history_past"]
        ]
        return {
            "player": player,
            "history": history,
            "upcoming_fixtures": upcoming,
            "past_seasons": past_seasons,
        }

    @staticmethod
    def _mapped_player(
        player: Mapping[str, Any],
        teams: Mapping[int, str],
        positions: Mapping[int, Any],
        selectable: bool,
    ) -> Dict[str, Any]:
        return {
            "id": int(player["id"]),
            "code": player.get("code"),
            "web_name": player.get("web_name"),
            "first_name": player.get("first_name"),
            "second_name": player.get("second_name"),
            "team_id": int(player["team"]),
            "team_name": teams.get(int(player["team"])),
            "element_type": int(player["element_type"]),
            "position": positions.get(int(player["element_type"])),
            "status": player.get("status"),
            "can_select": selectable,
            "removed": bool(player.get("removed")),
            "news": player.get("news"),
            "chance_of_playing_next_round": player.get("chance_of_playing_next_round"),
            "price": OfficialFPLClient._api_cost(player.get("now_cost")),
            "selected_by_percent": OfficialFPLClient._api_number(
                player.get("selected_by_percent")
            ),
            "total_points": player.get("total_points"),
            **OfficialFPLClient._api_stats(player),
        }

    @staticmethod
    def _fixture_team(
        team: Mapping[str, Any], score: Any, difficulty: Any
    ) -> Dict[str, Any]:
        return {
            "id": team.get("id"),
            "name": team.get("name"),
            "short_name": team.get("short_name"),
            "score": score,
            "difficulty": difficulty,
        }

    def available_gameweeks(self) -> Dict[str, Any]:
        """Return completed gameweeks plus the current/next playable event."""
        events = self.bootstrap()["events"]
        available = [
            int(event["id"])
            for event in events
            if event.get("finished") or event.get("is_current") or event.get("is_next")
        ]
        if not available and events:
            available = [int(events[0]["id"])]
        available = sorted(set(available))
        return {
            "gameweeks": available,
            "total": len(available),
            "latest": max(available) if available else None,
            "source": "official-fpl",
        }

    def next_gameweek(self) -> int:
        events = self.bootstrap()["events"]
        for state in ("is_next", "is_current"):
            match = next((event for event in events if event.get(state)), None)
            if match:
                return int(match["id"])
        finished = [int(event["id"]) for event in events if event.get("finished")]
        return min(max(finished, default=0) + 1, 38) or 1

    def fixtures_for_gameweek(
        self, gameweek: int, _unused_mapping: Optional[Mapping[str, str]] = None
    ) -> Dict[str, Dict[str, Any]]:
        """Map official team names to their event fixture context."""
        bootstrap = self.bootstrap()
        team_names = {
            int(team["id"]): _team_name(team["name"]) for team in bootstrap["teams"]
        }
        matches = sorted(
            (
                fixture
                for fixture in self.fixtures()
                if fixture.get("event") == gameweek
            ),
            key=lambda fixture: (
                fixture.get("kickoff_time") or "",
                fixture.get("id", 0),
            ),
        )

        by_team: Dict[str, List[Dict[str, Any]]] = {}
        for fixture in matches:
            home = team_names.get(int(fixture["team_h"]))
            away = team_names.get(int(fixture["team_a"]))
            if not home or not away:
                continue
            by_team.setdefault(home, []).append(
                self._fixture_record(fixture, away, was_home=True)
            )
            by_team.setdefault(away, []).append(
                self._fixture_record(fixture, home, was_home=False)
            )

        result: Dict[str, Dict[str, Any]] = {}
        for team, team_matches in by_team.items():
            primary = dict(team_matches[0])
            primary["fixture_count"] = len(team_matches)
            primary["fixtures"] = team_matches
            difficulties = [
                float(match["difficulty"])
                for match in team_matches
                if match.get("difficulty") is not None
            ]
            if difficulties:
                primary["difficulty"] = float(np.mean(difficulties))
            if len(team_matches) > 1:
                primary["opponent_team_name"] = " / ".join(
                    str(match["opponent_team_name"]) for match in team_matches
                )
            result[team] = primary
        return result

    @staticmethod
    def _fixture_record(
        fixture: Mapping[str, Any], opponent: str, was_home: bool
    ) -> Dict[str, Any]:
        return {
            "fixture_id": int(fixture["id"]),
            "opponent_team_name": opponent,
            "was_home": was_home,
            "kickoff_time": fixture.get("kickoff_time"),
            "finished": bool(fixture.get("finished")),
            "difficulty": fixture.get(
                "team_h_difficulty" if was_home else "team_a_difficulty"
            ),
        }

    def player_history(
        self, gameweek: Optional[int] = None, selectable_only: bool = True
    ) -> pd.DataFrame:
        """Build model-compatible history solely from official FPL responses."""
        bootstrap = self.bootstrap()
        target_gameweek = int(gameweek or self.next_gameweek())
        players = list(bootstrap["elements"])
        if selectable_only:
            players = [
                player
                for player in players
                if player.get("can_select", not player.get("removed", False))
            ]
        teams = {
            int(team["id"]): _team_name(team["name"]) for team in bootstrap["teams"]
        }

        has_prior_event = any(
            event.get("finished") and int(event["id"]) < target_gameweek
            for event in bootstrap["events"]
        )
        if not has_prior_event:
            return self._bootstrap_baseline(players, teams)

        summaries = self._fetch_player_summaries(players)
        rows: List[Dict[str, Any]] = []
        players_with_history = set()
        for player in players:
            summary = summaries.get(int(player["id"]), {})
            for history in summary.get("history", []):
                if int(history.get("round", 0)) >= target_gameweek:
                    continue
                rows.append(self._history_row(player, history, teams))
                players_with_history.add(int(player["id"]))

        if not rows:
            logger.warning(
                "Official per-player histories are empty; using bootstrap baseline"
            )
            return self._bootstrap_baseline(players, teams)

        missing_players = [
            player
            for player in players
            if int(player["id"]) not in players_with_history
        ]
        if missing_players:
            logger.info(
                "Using official bootstrap identity baselines for %d players without "
                "prior match history",
                len(missing_players),
            )
            baseline = self._bootstrap_baseline(missing_players, teams)
            rows.extend(baseline.to_dict(orient="records"))
        return pd.DataFrame(rows)

    def _fetch_player_summaries(
        self, players: List[Mapping[str, Any]]
    ) -> Dict[int, Mapping[str, Any]]:
        summaries: Dict[int, Mapping[str, Any]] = {}

        def fetch(player_id: int) -> Tuple[int, Mapping[str, Any]]:
            payload = self._get_json(
                f"element-summary/{player_id}/", ttl=self.history_cache_ttl
            )
            if not isinstance(payload, Mapping) or "history" not in payload:
                raise OfficialFPLAPIError(
                    f"Official summary for player {player_id} has an invalid schema"
                )
            return player_id, payload

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            pending = {
                executor.submit(fetch, int(player["id"])): int(player["id"])
                for player in players
            }
            for future in as_completed(pending):
                player_id = pending[future]
                try:
                    key, payload = future.result()
                    summaries[key] = payload
                except OfficialFPLAPIError as error:
                    logger.warning(
                        "Skipping official history for player %d: %s",
                        player_id,
                        error.log_message,
                    )

        if not summaries:
            raise OfficialFPLAPIError("No official player histories could be fetched")
        return summaries

    @staticmethod
    def _bootstrap_baseline(
        players: List[Mapping[str, Any]], teams: Mapping[int, str]
    ) -> pd.DataFrame:
        # Before GW1, bootstrap statistics are current-season zero totals—not a
        # played match. Keep match history unknown, but retain current roster
        # metadata for the explicit ownership-based cold-start strategy.
        rows = []
        for player in players:
            rows.append(
                OfficialFPLClient._common_player_values(player, teams)
                | {
                    "gameweek": 0,
                    "was_home": np.nan,
                    "opponent_team_name": np.nan,
                    "now_cost": OfficialFPLClient._cost(player.get("now_cost")),
                    "selected_by_percent": OfficialFPLClient._number(
                        player.get("selected_by_percent")
                    ),
                    "status": player.get("status"),
                    "can_select": player.get(
                        "can_select", not player.get("removed", False)
                    ),
                    "chance_of_playing_next_round": OfficialFPLClient._number(
                        player.get("chance_of_playing_next_round")
                    ),
                    "total_points": np.nan,
                }
            )
        return pd.DataFrame(rows)

    @staticmethod
    def _history_row(
        player: Mapping[str, Any],
        history: Mapping[str, Any],
        teams: Mapping[int, str],
    ) -> Dict[str, Any]:
        # Keep every upstream field for future feature engineering. Canonical
        # model fields remain unprefixed; the raw contract is namespaced so a
        # future Official FPL field cannot silently overwrite one of them.
        raw_official_values = {
            f"official_{key}": value for key, value in history.items()
        }
        return raw_official_values | OfficialFPLClient._common_player_values(
            player, teams
        ) | {
            "gameweek": int(history["round"]),
            "was_home": bool(history.get("was_home")),
            "opponent_team_name": teams.get(int(history["opponent_team"])),
            "now_cost": OfficialFPLClient._cost(history.get("value")),
            "selected_by_percent": OfficialFPLClient._number(
                player.get("selected_by_percent")
            ),
            "total_points": OfficialFPLClient._number(history.get("total_points")),
            **OfficialFPLClient._official_stats(history),
        }

    @staticmethod
    def _common_player_values(
        player: Mapping[str, Any], teams: Mapping[int, str]
    ) -> Dict[str, Any]:
        return {
            "id": int(player["id"]),
            "element_type": int(player["element_type"]),
            "web_name": player.get("web_name") or player.get("second_name"),
            "team_name": teams.get(int(player["team"])),
        }

    @staticmethod
    def _official_stats(values: Mapping[str, Any]) -> Dict[str, Any]:
        clean_sheets = OfficialFPLClient._number(values.get("clean_sheets"))
        return {
            "minutes": OfficialFPLClient._number(values.get("minutes")),
            "goals": OfficialFPLClient._number(values.get("goals_scored")),
            "assists": OfficialFPLClient._number(values.get("assists")),
            "expected_goals": OfficialFPLClient._number(values.get("expected_goals")),
            "expected_assists": OfficialFPLClient._number(
                values.get("expected_assists")
            ),
            "expected_goal_involvements": OfficialFPLClient._number(
                values.get("expected_goal_involvements")
            ),
            "expected_goals_conceded": OfficialFPLClient._number(
                values.get("expected_goals_conceded")
            ),
            "goals_conceded": OfficialFPLClient._number(values.get("goals_conceded")),
            "clean_sheet": clean_sheets,
            "clearances_blocks_interceptions": OfficialFPLClient._number(
                values.get("clearances_blocks_interceptions")
            ),
            "recoveries": OfficialFPLClient._number(values.get("recoveries")),
            "tackles": OfficialFPLClient._number(values.get("tackles")),
            "defensive_contribution": OfficialFPLClient._number(
                values.get("defensive_contribution")
            ),
        }

    @staticmethod
    def _api_stats(values: Mapping[str, Any]) -> Dict[str, Any]:
        """Return JSON-safe versions of the model's mapped official stats."""
        return {
            key: None if not np.isfinite(value) else value
            for key, value in OfficialFPLClient._official_stats(values).items()
        }

    @staticmethod
    def _api_number(value: Any) -> Optional[float]:
        numeric = OfficialFPLClient._number(value)
        return numeric if np.isfinite(numeric) else None

    @staticmethod
    def _api_cost(value: Any) -> Optional[float]:
        numeric = OfficialFPLClient._cost(value)
        return numeric if np.isfinite(numeric) else None

    @staticmethod
    def _number(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return np.nan

    @staticmethod
    def _cost(value: Any) -> float:
        numeric = OfficialFPLClient._number(value)
        return numeric / 10.0 if np.isfinite(numeric) else np.nan
