"""Durable, fail-open archives for future OpenFPL model training."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Callable, Mapping, Optional

import numpy as np
import pandas as pd

from src.logger import get_logger
from src.version import APP_VERSION, version_live_at

logger = get_logger(__name__)


def _environment_bool(name: str) -> Optional[bool]:
    value = os.environ.get(name)
    if value is None:
        return None
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _json_safe(value: Any) -> Any:
    """Convert pandas/numpy values into strict JSON-compatible values."""
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if value is pd.NA:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _parse_deadline(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _forecast_version(metadata: Mapping[str, Any]) -> Optional[str]:
    """The app version that made an archived forecast, when it can be told."""
    recorded = metadata.get("app_version")
    if recorded:
        return str(recorded)
    captured_at = _parse_deadline(metadata.get("captured_at_utc"))
    return version_live_at(captured_at) if captured_at else None


def training_safe_history(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep capture-time ownership out of historical match rows.

    Official history rows carry the player's ownership *when the archive was
    captured*, not when the match was played. Training on it would leak
    future information, so played rows leave ``selected_by_percent`` empty and
    the capture-time value moves to ``selected_by_percent_at_capture``. The
    point-in-time manager count remains available as ``official_selected``.
    """
    if "selected_by_percent" not in frame.columns:
        return frame
    result = frame.copy()
    result["selected_by_percent_at_capture"] = result["selected_by_percent"]
    if "gameweek" in result.columns:
        played = pd.to_numeric(result["gameweek"], errors="coerce").ge(1)
    else:
        played = pd.Series(True, index=result.index)
    result["selected_by_percent"] = result["selected_by_percent"].mask(played)
    return result


class DataArchive:
    """Write reproducible gameweek artifacts to a mounted data directory.

    Writes are deliberately fail-open: prediction requests continue if an
    archive bucket is temporarily unavailable. Per-gameweek prediction
    artifacts are written only while that gameweek is still open (before its
    deadline), so the archive keeps the last pre-deadline forecast and never
    changes one that is already being served as frozen. Match history is saved
    after each deadline, by every capture until it is complete and then not
    again before the next one, and live event files become immutable shortly
    after Official FPL marks them ``data_checked``.

    Written for one service instance: one lock orders forecast writes and
    frozen reads, and another lets one request at a time save match history.
    """

    SCHEMA_VERSION = 2
    # The official client caches responses for minutes, so a live payload
    # fetched just after ``data_checked`` may predate the final data. Live
    # files keep being refreshed for this long after the check is first seen.
    LIVE_SETTLE = timedelta(minutes=30)
    # Enrichment statuses that leave no enriched player stats to save: it is
    # switched off for this gameweek or season, or nothing has been played.
    NOTHING_TO_ENRICH = frozenset(
        {"disabled", "before-start-gameweek", "season-mismatch", "no-played-history"}
    )
    # Every write to the mounted bucket is a round trip of about 0.2 s, and a
    # capture can write some 40 files while the prediction request waits.
    WRITE_WORKERS = 8

    def __init__(
        self,
        root_path: Path,
        *,
        enabled: bool = True,
        configured_season: str = "auto",
        clock: Optional[Callable[[], datetime]] = None,
        results_interval_seconds: float = 300.0,
    ) -> None:
        self.root_path = Path(root_path)
        self.enabled = bool(enabled)
        self.configured_season = configured_season.strip() or "auto"
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.results_interval = timedelta(seconds=float(results_interval_seconds))
        self._lock = RLock()
        # Held while match history is written and until it is marked complete.
        # Taken before ``_lock``, never while holding it.
        self._history_lock = Lock()
        self._digests: dict[Path, str] = {}
        self._write_locks: dict[Path, Lock] = {}
        self._write_locks_guard = Lock()
        self._squad_digests: dict[Path, str] = {}
        self._results_due_at: Optional[datetime] = None
        self.last_result: dict[str, Any] = {"status": "not-attempted"}

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "DataArchive":
        archive_config = config.get("data_archive", {})
        configured_enabled = bool(archive_config.get("enabled", False))
        environment_enabled = _environment_bool("OPENFPL_DATA_ARCHIVE_ENABLED")
        enabled = (
            configured_enabled
            if environment_enabled is None
            else environment_enabled
        )
        root = os.environ.get("OPENFPL_DATA_ARCHIVE_ROOT")
        if root is None:
            data_root = os.environ.get("OPENFPL_DATA_ROOT")
            root = (
                str(Path(data_root) / "archive")
                if data_root
                else str(archive_config.get("root_path", "data/archive"))
            )
        return cls(
            Path(root),
            enabled=enabled,
            configured_season=str(archive_config.get("season", "auto")),
            results_interval_seconds=float(
                archive_config.get("results_interval_seconds", 300)
            ),
        )

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "root_path": str(self.root_path),
            "last_result": dict(self.last_result),
        }

    def capture_inference(
        self,
        *,
        official_client: Any,
        prediction_gameweek: int,
        official_history: pd.DataFrame,
        enriched_history: pd.DataFrame,
        predictions: pd.DataFrame,
        source: str,
        enrichment: Mapping[str, Any],
        model_versions: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Persist official inputs, enriched inputs, and model predictions.

        The forecast and its inputs are saved every time, as they must be in
        the archive before the deadline. Match history is saved until it is
        complete for the open gameweek (see ``_saved_history``).
        """
        if not self.enabled:
            return {"status": "disabled"}

        try:
            result = self._capture_inference(
                official_client=official_client,
                prediction_gameweek=int(prediction_gameweek),
                official_history=official_history,
                enriched_history=enriched_history,
                predictions=predictions,
                source=source,
                enrichment=enrichment,
                model_versions=model_versions,
            )
        except Exception as error:  # Archive availability must not break inference.
            logger.exception("Could not persist the gameweek data archive")
            result = {"status": "failed", "error": str(error)}
        else:
            with self._lock:
                self._results_due_at = self.clock() + self.results_interval
        self.last_result = result
        return result

    def collect_results(self, official_client: Any) -> dict[str, Any]:
        """Archive official results without a prediction, once per interval.

        Serving a frozen forecast skips inference, which is what normally
        collects results. This keeps the training archive complete, including
        after the final deadline, when every request is served frozen. Returns
        "unchanged" when the open gameweek's history is already complete.
        """
        if not self.enabled:
            return {"status": "disabled"}
        with self._lock:
            now = self.clock()
            if self._results_due_at is not None and now < self._results_due_at:
                return {"status": "throttled"}
            self._results_due_at = now + self.results_interval
        try:
            bootstrap = official_client.bootstrap()
            season = self._season_name(bootstrap)
            season_root = self.root_path / season
            open_gameweek = self._open_gameweek(bootstrap)
            if self._saved_history(bootstrap, season_root, open_gameweek) is not None:
                return {"status": "unchanged"}
            written: list[str] = []
            history_cutoff_gameweek = self._history_cutoff(bootstrap)
            history = self._download_official_history(official_client, bootstrap)
            with self._history_lock:
                # A prediction may have completed it during the download.
                if (
                    self._saved_history(bootstrap, season_root, open_gameweek)
                    is not None
                ):
                    return {"status": "unchanged"}
                self._write_official_history(bootstrap, season_root, written, history)
                live_gameweeks, _ = self._archive_live_gameweeks(
                    official_client, bootstrap, season_root, written
                )
            result = {
                "status": "saved",
                "season": season,
                "results_only": True,
                "official_history_before_gameweek": history_cutoff_gameweek,
                "live_gameweeks": live_gameweeks,
                "files_updated": written,
            }
            logger.info(
                "Archived official results under %s (%d files updated)",
                season_root,
                len(written),
            )
        except Exception as error:  # Archive availability must not break the API.
            logger.exception("Could not archive official results")
            result = {"status": "failed", "error": str(error)}
        self.last_result = result
        return result

    def _capture_inference(
        self,
        *,
        official_client: Any,
        prediction_gameweek: int,
        official_history: pd.DataFrame,
        enriched_history: pd.DataFrame,
        predictions: pd.DataFrame,
        source: str,
        enrichment: Mapping[str, Any],
        model_versions: Mapping[str, Any],
    ) -> dict[str, Any]:
        bootstrap = official_client.bootstrap()
        season = self._season_name(bootstrap)
        season_root = self.root_path / season
        gameweek_name = f"gw_{prediction_gameweek:02d}"
        enriched_history = training_safe_history(enriched_history)

        written: list[str] = []
        # Worked out once: a deadline that passes during the capture must not
        # pair one gameweek's saved history with another's metadata.
        open_gameweek = self._open_gameweek(bootstrap)
        history_archive = self._saved_history(bootstrap, season_root, open_gameweek)
        downloaded_history = (
            self._download_official_history(
                official_client, bootstrap, official_history
            )
            if history_archive is None
            else None
        )
        # Another request may save history at the same time. One that skipped
        # players must not replace complete files, so completeness is checked
        # again before writing, and nobody else writes until this capture's
        # metadata has recorded what it saved.
        with self._history_lock if downloaded_history is not None else nullcontext():
            if downloaded_history is not None:
                history_archive = self._saved_history(
                    bootstrap, season_root, open_gameweek
                )
            if history_archive is None:
                self._write_official_history(
                    bootstrap, season_root, written, downloaded_history
                )
                if enrichment.get("status") == "applied":
                    # A failed or skipped enrichment must not replace enriched
                    # files with official-only rows, nor may gameweeks FPL Data
                    # has not published yet.
                    self._record_writes(
                        written,
                        season_root,
                        self._gameweek_files(
                            season_root / "enriched" / "player-stats",
                            enriched_history,
                            skip_gameweeks=set(
                                map(int, enrichment.get("unenriched_gameweeks", []))
                            ),
                        ),
                    )
                _, settled_gameweeks = self._archive_live_gameweeks(
                    official_client, bootstrap, season_root, written
                )
                history_archive = {
                    "before_gameweek": self._history_cutoff(bootstrap),
                    "rows": len(downloaded_history),
                    "saved_at_utc": self.clock().isoformat(),
                    "pending": self._history_pending(
                        bootstrap,
                        open_gameweek,
                        settled_gameweeks,
                        skipped_players={
                            *official_history.attrs.get("skipped_players", []),
                            *downloaded_history.attrs.get("skipped_players", []),
                        },
                        enrichment=enrichment,
                    ),
                }
                if history_archive["pending"]:
                    logger.info(
                        "Match history is not complete yet, so the next prediction "
                        "saves it again: %s",
                        "; ".join(history_archive["pending"]),
                    )

            deadline = self._gameweek_deadline(bootstrap, prediction_gameweek)
            skipped_reason = None
            if prediction_gameweek != open_gameweek:
                skipped_reason = (
                    "no-open-gameweek"
                    if open_gameweek is None
                    else f"gameweek-not-open (open: {open_gameweek})"
                )
            else:
                snapshot_root = season_root / "official" / "snapshots" / gameweek_name
                enriched_path = (
                    season_root / "enriched" / "history" / f"before_{gameweek_name}.csv"
                )
                predictions_path = season_root / "predictions" / f"{gameweek_name}.csv"
                predictions_csv = predictions.to_csv(index=False).encode("utf-8")
                # Staged and committed together once the deadline is re-checked.
                inputs = {
                    snapshot_root / "bootstrap.json": self._json_bytes(bootstrap),
                    snapshot_root / "fixtures.json": self._json_bytes(
                        official_client.fixtures()
                    ),
                    enriched_path: enriched_history.to_csv(index=False).encode("utf-8"),
                }
                metadata = {
                    "archive_schema_version": self.SCHEMA_VERSION,
                    "predictions_sha256": hashlib.sha256(predictions_csv).hexdigest(),
                    # The forecast served once the deadline passes. Kept in this
                    # file so it is replaced in one atomic write with its capture
                    # time; the predictions CSV is the training record.
                    "forecast": self._forecast_payload(predictions),
                    "season": season,
                    "prediction_gameweek": prediction_gameweek,
                    "official_history_before_gameweek": self._history_cutoff(bootstrap),
                    "official_total_players": bootstrap.get("total_players"),
                    "ownership_note": (
                        "Played history rows leave selected_by_percent empty; "
                        "selected_by_percent_at_capture is ownership at capture "
                        "time and official_selected is the point-in-time count."
                    ),
                    "source": source,
                    "rows": {
                        "enriched_history": len(enriched_history),
                        "predictions": len(predictions),
                    },
                    "live_gameweeks": self._live_gameweeks(bootstrap),
                    # The match history files, which can be older than the
                    # forecast. They are complete once nothing is pending.
                    "history_archive": history_archive,
                    "enrichment": enrichment,
                    "inference": predictions.attrs.get("inference", {}),
                    "models": model_versions,
                    "app_version": APP_VERSION,
                }
                if not self._commit_forecast(
                    written,
                    season_root,
                    inputs,
                    predictions_path,
                    predictions_csv,
                    season_root / "metadata" / f"{gameweek_name}.json",
                    metadata,
                    deadline,
                ):
                    skipped_reason = "gameweek-closed"

        prediction_archived = skipped_reason is None
        result = {
            "status": "saved",
            "season": season,
            "prediction_gameweek": prediction_gameweek,
            "prediction_archived": prediction_archived,
            "files_updated": written,
        }
        if prediction_archived:
            # Cached predictions outlive this decision; squad capture re-checks.
            result["open_until_utc"] = deadline.isoformat() if deadline else None
        if skipped_reason:
            result["prediction_skipped_reason"] = skipped_reason
        logger.info(
            "Archived official data under %s (%d files updated); prediction "
            "GW%d %s",
            season_root,
            len(written),
            prediction_gameweek,
            "archived" if prediction_archived else f"not archived: {skipped_reason}",
        )
        return result

    def capture_squad(
        self,
        predictions: pd.DataFrame,
        squad: pd.DataFrame,
    ) -> dict[str, Any]:
        """Persist the selected squad when its predictions were archived.

        The season and archive decision come from the predictions' own
        ``attrs["archive"]`` result, never from another request's state.
        """
        if not self.enabled:
            return {"status": "disabled"}
        try:
            archive = predictions.attrs.get("archive") or {}
            if archive.get("status") != "saved" or not archive.get(
                "prediction_archived"
            ):
                return {
                    "status": "skipped",
                    "reason": archive.get("prediction_skipped_reason")
                    or "prediction-not-archived",
                }
            open_until = _parse_deadline(archive.get("open_until_utc"))
            prediction_gameweek = int(predictions.attrs["gameweek"])
            season = str(archive["season"])
            target = (
                self.root_path
                / season
                / "squads"
                / f"gw_{prediction_gameweek:02d}.json"
            )
            payload = {
                "archive_schema_version": self.SCHEMA_VERSION,
                "season": season,
                "prediction_gameweek": prediction_gameweek,
                "strategy": predictions.attrs.get("inference", {}).get("strategy"),
                "source": predictions.attrs.get("source", "official-fpl"),
                "players": squad.to_dict(orient="records"),
            }
            content_digest = hashlib.sha256(self._json_bytes(payload)).hexdigest()
            with self._lock:
                # Predictions can be served from cache after the deadline
                # passes; the squad file must hold only a pre-deadline pick.
                if not self._accepts_forecasts(open_until):
                    return {"status": "skipped", "reason": "gameweek-closed"}
                if self._squad_digests.get(target) == content_digest:
                    return {"status": "unchanged", "path": str(target)}
                payload["captured_at_utc"] = self.clock().isoformat()
                updated = self._write_bytes(target, self._json_bytes(payload))
                self._squad_digests[target] = content_digest
            return {
                "status": "saved",
                "path": str(target),
                "updated": updated,
            }
        except Exception as error:  # Archive availability must not break the API.
            logger.exception("Could not persist the selected squad")
            return {"status": "failed", "error": str(error)}

    def frozen_forecast(
        self, official_client: Any, gameweek: int
    ) -> Optional[pd.DataFrame]:
        """Return a closed gameweek's archived pre-deadline forecast.

        Once a gameweek's deadline has passed, its prediction must never
        change, so the archived predictions are returned exactly as captured;
        the squad is re-selected from them, which gives the same squad.
        Returns None while the gameweek is still open, when the archive is
        disabled, or when the archive cannot prove it holds a pre-deadline
        forecast (for example, files written by an older version); callers
        then predict live and mark the result as not frozen.
        """
        if not self.enabled:
            return None
        try:
            bootstrap = official_client.bootstrap()
            deadline = self._gameweek_deadline(bootstrap, gameweek)
            if deadline is None or self.clock() < deadline:
                return None
            season_root = self.root_path / self._season_name(bootstrap)
            metadata_path = season_root / "metadata" / f"gw_{gameweek:02d}.json"
            # Forecast writes hold the same lock and replace this file in one
            # step, so it is always a complete forecast.
            with self._lock:
                if not metadata_path.is_file():
                    logger.warning(
                        "GW%d is closed but no pre-deadline forecast was "
                        "archived; predicting live",
                        gameweek,
                    )
                    return None
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            problem = self._forecast_problem(metadata, gameweek, deadline)
            if problem:
                logger.warning(
                    "GW%d is closed but its archived forecast %s; predicting live",
                    gameweek,
                    problem,
                )
                return None
            return self._served_forecast(metadata, gameweek)
        except Exception:  # Fail open: a live prediction beats an error.
            logger.exception("Could not read the archived GW%d forecast", gameweek)
            return None

    def gameweek_is_open(self, official_client: Any, gameweek: int) -> bool:
        """Whether the gameweek's deadline is known and has not yet passed.

        False when the season cannot be read, so callers fall back to their
        uncached path. Works whether or not archiving is enabled.
        """
        try:
            deadline = self._gameweek_deadline(official_client.bootstrap(), gameweek)
        except Exception:
            return False
        return deadline is not None and self.clock() < deadline

    def recent_open_forecast(
        self,
        official_client: Any,
        gameweek: int,
        max_age: timedelta,
        *,
        model_versions: Optional[Mapping[str, Any]] = None,
    ) -> Optional[pd.DataFrame]:
        """Return an open gameweek's last archived live forecast, if recent.

        Every live prediction of the open gameweek replaces its metadata file,
        so after a cold start this is the forecast the previous instance last
        served. It lets a new instance answer at once while it predicts again.
        Returns None once the deadline has passed (the frozen forecast applies
        then), when the archive is disabled or unreadable, when the forecast
        is older than ``max_age``, or when ``model_versions`` differ from the
        models that made it (a deploy changed them). The returned forecast is
        never archived again.
        """
        if not self.enabled or max_age <= timedelta(0):
            return None
        try:
            bootstrap = official_client.bootstrap()
            deadline = self._gameweek_deadline(bootstrap, gameweek)
            now = self.clock()
            if deadline is not None and now >= deadline:
                return None
            metadata_path = (
                self.root_path
                / self._season_name(bootstrap)
                / "metadata"
                / f"gw_{gameweek:02d}.json"
            )
            with self._lock:
                metadata = self._read_metadata(metadata_path)
            forecast = metadata.get("forecast")
            captured_at = _parse_deadline(metadata.get("captured_at_utc"))
            if (
                metadata.get("prediction_gameweek") != gameweek
                or metadata.get("freeze")
                or not isinstance(forecast, Mapping)
                or not {"columns", "data"} <= set(forecast)
                or captured_at is None
                or not timedelta(0) <= now - captured_at <= max_age
                or (
                    model_versions is not None
                    and metadata.get("models")
                    != json.loads(self._json_bytes(model_versions))
                )
            ):
                return None
        except Exception:  # Fail open: predicting live is always possible.
            logger.exception("Could not read the archived GW%d forecast", gameweek)
            return None
        predictions = pd.DataFrame(forecast["data"], columns=forecast["columns"])
        predictions.attrs.update(
            gameweek=gameweek,
            inference=metadata.get("inference", {}),
            source=metadata.get("source", "official-fpl"),
            frozen=False,
            forecast_captured_at=None,
            freeze_method=None,
            app_version=_forecast_version(metadata),
            archive={
                "status": "restored",
                "prediction_archived": False,
                "prediction_skipped_reason": "restored-from-archive",
            },
        )
        logger.info(
            "Restored the GW%d forecast archived at %s",
            gameweek,
            captured_at.isoformat(),
        )
        return predictions

    @staticmethod
    def _served_forecast(metadata: Mapping[str, Any], gameweek: int) -> pd.DataFrame:
        """A frozen forecast exactly as requests receive it."""
        forecast = metadata["forecast"]
        predictions = pd.DataFrame(forecast["data"], columns=forecast["columns"])
        predictions.attrs.update(
            gameweek=gameweek,
            inference=metadata.get("inference", {}),
            source=metadata.get("source", "official-fpl"),
            frozen=True,
            forecast_captured_at=metadata.get("captured_at_utc"),
            freeze_method=(metadata.get("freeze") or {}).get("method", "deadline"),
            app_version=_forecast_version(metadata),
            archive={
                "status": "frozen",
                "prediction_archived": False,
                "prediction_skipped_reason": "gameweek-closed",
            },
        )
        return predictions

    @staticmethod
    def _forecast_problem(
        metadata: Mapping[str, Any], gameweek: int, deadline: datetime
    ) -> Optional[str]:
        """Explain why archived metadata is not a provable pre-deadline forecast."""
        if metadata.get("prediction_gameweek") != gameweek:
            return "belongs to another gameweek"
        forecast = metadata.get("forecast")
        if not isinstance(forecast, Mapping) or not {"columns", "data"} <= set(
            forecast
        ):
            return "has no stored forecast (written by an older version)"
        if (metadata.get("freeze") or {}).get("method") == "after-deadline":
            # Frozen on its first recall after the deadline.
            return None
        captured_at = _parse_deadline(metadata.get("captured_at_utc"))
        if captured_at is None or captured_at >= deadline:
            return "was not captured before the deadline"
        return None

    def freeze_after_deadline(
        self,
        official_client: Any,
        gameweek: int,
        predictions: pd.DataFrame,
        *,
        validate: Optional[Callable[[pd.DataFrame], Any]] = None,
    ) -> Optional[pd.DataFrame]:
        """Freeze a closed gameweek that was never frozen, on its first recall.

        A gameweek that closed without a forecast captured before its deadline
        (for example, before frozen forecasts shipped) is frozen the first time
        it is requested, so every later request returns the same forecast.
        When an older version's archive proves it holds the forecast made
        before the deadline (its capture time is earlier), that forecast is
        frozen, as it is what users saw; otherwise ``predictions``, the live
        prediction just made, is. The metadata records the freeze and keeps
        the forecast's real capture time; the predictions CSV, the training
        record, is not touched.

        ``validate`` receives the forecast as it will be served before it is
        written. Returns the frozen forecast, or None while the gameweek is
        open, when the archive is disabled, or when it cannot be frozen;
        callers then serve the live prediction.
        """
        if not self.enabled:
            return None
        try:
            bootstrap = official_client.bootstrap()
            deadline = self._gameweek_deadline(bootstrap, gameweek)
            if deadline is None or self.clock() < deadline:
                return None
            season_root = self.root_path / self._season_name(bootstrap)
            metadata_path = season_root / "metadata" / f"gw_{gameweek:02d}.json"
            predictions_path = season_root / "predictions" / f"gw_{gameweek:02d}.csv"
            with self._lock:
                archived = self._read_metadata(metadata_path)
                if archived and not self._forecast_problem(
                    archived, gameweek, deadline
                ):
                    # Another request froze it first.
                    return self._served_forecast(archived, gameweek)
                archived_at = _parse_deadline(archived.get("captured_at_utc"))
                if (
                    archived.get("prediction_gameweek") == gameweek
                    and archived_at is not None
                    and archived_at < deadline
                    and predictions_path.is_file()
                ):
                    # Older versions rewrote these files on every request,
                    # even after the deadline, so a capture time before it
                    # proves nothing later replaced them.
                    forecast = pd.read_csv(predictions_path)
                    origin = "pre-deadline-archive"
                    metadata = dict(archived)
                else:
                    forecast = predictions
                    origin = "post-deadline-prediction"
                    metadata = {
                        "captured_at_utc": self.clock().isoformat(),
                        "inference": predictions.attrs.get("inference", {}),
                        "source": predictions.attrs.get("source", "official-fpl"),
                        "app_version": APP_VERSION,
                    }
                metadata.update(
                    archive_schema_version=self.SCHEMA_VERSION,
                    season=season_root.name,
                    prediction_gameweek=gameweek,
                    forecast=self._forecast_payload(forecast),
                    freeze={
                        "method": "after-deadline",
                        "origin": origin,
                        "frozen_at_utc": self.clock().isoformat(),
                        "replaced_capture_at_utc": archived.get("captured_at_utc"),
                    },
                )
                content = self._json_bytes(metadata)
                # Exactly what later requests will read back.
                frozen = self._served_forecast(json.loads(content), gameweek)
                if validate is not None:
                    validate(frozen)
                self._write_bytes(metadata_path, content)
        except Exception:  # Fail open: serve the live prediction unfrozen.
            logger.exception("Could not freeze the closed GW%d forecast", gameweek)
            return None
        logger.info(
            "Froze closed GW%d on its first recall (%s, captured at %s)",
            gameweek,
            origin,
            metadata["captured_at_utc"],
        )
        return frozen

    @staticmethod
    def _read_metadata(metadata_path: Path) -> dict[str, Any]:
        if not metadata_path.is_file():
            return {}
        return json.loads(metadata_path.read_text(encoding="utf-8"))

    @staticmethod
    def _forecast_payload(predictions: pd.DataFrame) -> dict[str, Any]:
        """Predictions as exact JSON: column order, then one list per row."""
        return {
            "columns": [str(column) for column in predictions.columns],
            "data": _json_safe(predictions.to_numpy(dtype=object).tolist()),
        }

    def _saved_history(
        self,
        bootstrap: Mapping[str, Any],
        season_root: Path,
        open_gameweek: Optional[int],
    ) -> Optional[dict[str, Any]]:
        """What the archive holds of match history, if that is complete.

        Match history hardly changes between deadlines, so it is saved after
        each one until nothing is missing, rather than by every prediction.
        The open gameweek's metadata records what was still pending; it is
        written after everything else, so it also proves that the history
        files were written, whichever instance wrote them.

        Returns None when history must be saved: it is incomplete, there is no
        usable metadata, or no later deadline would save what is still to come
        (the last gameweek, and after the season).
        """
        if open_gameweek is None:
            return None
        deadline = self._gameweek_deadline(bootstrap, open_gameweek)
        later_deadlines = (
            _parse_deadline(event.get("deadline_time"))
            for event in bootstrap.get("events", [])
        )
        if deadline is None or not any(
            later is not None and later > deadline for later in later_deadlines
        ):
            return None
        metadata_path = season_root / "metadata" / f"gw_{open_gameweek:02d}.json"
        try:
            with self._lock:
                metadata = self._read_metadata(metadata_path)
            history_archive = metadata["history_archive"]
            complete = (
                metadata["prediction_gameweek"] == open_gameweek
                and history_archive["pending"] == []
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return history_archive if complete else None

    def _history_pending(
        self,
        bootstrap: Mapping[str, Any],
        open_gameweek: Optional[int],
        settled_gameweeks: set[int],
        *,
        skipped_players: set[int],
        enrichment: Mapping[str, Any],
    ) -> list[str]:
        """Why the history just saved is incomplete; empty when it is not.

        Covers the gameweeks due by now: all but the open one and the one
        before it, which is usually still being played and is saved after the
        next deadline.
        """
        due = {
            int(event["id"])
            for event in bootstrap.get("events", [])
            if open_gameweek is not None and int(event["id"]) < open_gameweek - 1
        }
        pending = []
        if skipped_players:
            pending.append(f"{len(skipped_players)} players could not be fetched")
        unsettled = sorted(due - settled_gameweeks)
        if unsettled:
            pending.append(f"results of gameweeks {unsettled} are not final")
        status = enrichment.get("status")
        if status == "applied":
            unenriched = sorted(
                due.intersection(map(int, enrichment.get("unenriched_gameweeks", [])))
            )
            if unenriched:
                pending.append(f"gameweeks {unenriched} are not enriched")
        elif status not in self.NOTHING_TO_ENRICH:
            pending.append(f"enrichment was not applied ({status})")
        return pending

    @staticmethod
    def _history_cutoff(bootstrap: Mapping[str, Any]) -> int:
        """The gameweek that official history runs up to, but does not include.

        Only finished gameweeks enter the cumulative history, so a live or
        far-future request never archives partial match data. The cutoff
        reaches 39 after GW38 so the final event is not omitted.
        """
        finished_gameweeks = [
            int(event["id"])
            for event in bootstrap.get("events", [])
            if event.get("finished")
        ]
        return max(finished_gameweeks, default=0) + 1

    @staticmethod
    def _live_gameweeks(bootstrap: Mapping[str, Any]) -> list[int]:
        """Gameweeks with live results: finished, or under way."""
        return [
            int(event["id"])
            for event in bootstrap.get("events", [])
            if event.get("finished") or event.get("is_current")
        ]

    def _download_official_history(
        self,
        official_client: Any,
        bootstrap: Mapping[str, Any],
        fallback_history: Optional[pd.DataFrame] = None,
    ) -> pd.DataFrame:
        """Every player's official history of the finished gameweeks."""
        history_cutoff_gameweek = self._history_cutoff(bootstrap)
        # Archive removed/unavailable players too. Existing official HTTP cache
        # makes this inexpensive for the selectable players already fetched.
        try:
            history = official_client.player_history(
                history_cutoff_gameweek, selectable_only=False
            )
        except TypeError:
            history = (
                fallback_history
                if fallback_history is not None
                else official_client.player_history(history_cutoff_gameweek)
            )
        return training_safe_history(history)

    def _write_official_history(
        self,
        bootstrap: Mapping[str, Any],
        season_root: Path,
        written: list[str],
        history: pd.DataFrame,
    ) -> None:
        """Archive cumulative official history and per-gameweek player stats."""
        history_path = (
            season_root
            / "official"
            / "history"
            / f"before_gw_{self._history_cutoff(bootstrap):02d}.csv"
        )
        self._record_writes(
            written,
            season_root,
            {
                history_path: self._csv_bytes(history),
                **self._gameweek_files(
                    season_root / "official" / "player-stats", history
                ),
            },
        )

    def _accepts_forecasts(self, deadline: Optional[datetime]) -> bool:
        """Whether a forecast for a gameweek with this deadline may be written."""
        return deadline is None or self.clock() < deadline

    def _commit_forecast(
        self,
        written: list[str],
        season_root: Path,
        inputs: Mapping[Path, bytes],
        predictions_path: Path,
        predictions_csv: bytes,
        metadata_path: Path,
        metadata: Mapping[str, Any],
        deadline: Optional[datetime],
    ) -> bool:
        """Write a forecast's files while its gameweek is still open.

        The deadline is checked after the inputs were fetched, under the lock
        frozen reads take, so a capture that runs past the deadline writes
        nothing and a forecast already served as frozen never changes. The
        metadata, which holds the forecast served once the gameweek closes,
        is written after every other file, in a single atomic replace, so a
        failure part-way leaves the previous forecast intact. Returns False
        once the deadline has passed.
        """
        with self._lock:
            if not self._accepts_forecasts(deadline):
                return False
            metadata = {**metadata, "captured_at_utc": self.clock().isoformat()}
            self._record_writes(
                written, season_root, {**inputs, predictions_path: predictions_csv}
            )
            self._record_write(
                written, season_root, metadata_path, self._json_bytes(metadata)
            )
        return True

    def _archive_live_gameweeks(
        self,
        official_client: Any,
        bootstrap: Mapping[str, Any],
        season_root: Path,
        written: list[str],
    ) -> tuple[list[int], set[int]]:
        """Archive live results; returns the gameweeks saved, and those final."""
        archived = self._live_gameweeks(bootstrap)
        settled: set[int] = set()
        for event in bootstrap.get("events", []):
            gameweek = int(event["id"])
            if gameweek not in archived:
                continue
            target = season_root / "official" / "live" / f"gw_{gameweek:02d}.json"
            marker = target.with_suffix(".checked")
            checked = bool(event.get("data_checked"))
            # Points can still be corrected after "finished"; only a payload
            # fetched well after the final data check is immutable.
            if checked and target.is_file() and self._live_settled(marker):
                settled.add(gameweek)
                continue
            try:
                payload = official_client.event_live(gameweek)
            except AttributeError:
                payload = official_client.mapped_event_live(gameweek)
            self._record_write(
                written, season_root, target, self._json_bytes(payload)
            )
            if checked and not marker.is_file():
                self._write_bytes(
                    marker,
                    self._json_bytes(
                        {"data_checked_seen_at_utc": self.clock().isoformat()}
                    ),
                )
        return archived, settled

    def _live_settled(self, marker: Path) -> bool:
        """Whether ``data_checked`` was first seen at least LIVE_SETTLE ago."""
        try:
            seen = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        seen_at = _parse_deadline(seen.get("data_checked_seen_at_utc"))
        return seen_at is not None and self.clock() >= seen_at + self.LIVE_SETTLE

    def _gameweek_files(
        self,
        directory: Path,
        frame: pd.DataFrame,
        skip_gameweeks: Optional[set[int]] = None,
    ) -> dict[Path, bytes]:
        """One CSV per played gameweek of ``frame``, by its path."""
        files: dict[Path, bytes] = {}
        if "gameweek" not in frame.columns or frame.empty:
            return files
        gameweeks = pd.to_numeric(frame["gameweek"], errors="coerce")
        for gameweek in sorted(int(value) for value in gameweeks.dropna().unique()):
            if gameweek < 1 or gameweek in (skip_gameweeks or set()):
                continue
            files[directory / f"gw_{gameweek:02d}.csv"] = self._csv_bytes(
                frame.loc[gameweeks == gameweek]
            )
        return files

    @staticmethod
    def _csv_bytes(frame: pd.DataFrame) -> bytes:
        return frame.to_csv(index=False).encode("utf-8")

    def _record_writes(
        self,
        written: list[str],
        season_root: Path,
        files: Mapping[Path, bytes],
    ) -> None:
        """Write files that do not depend on each other at the same time.

        Returns once every write has ended, so files written afterwards can
        rely on these. Raises the first error, if any write failed.
        """
        if not files:
            return
        with ThreadPoolExecutor(
            max_workers=min(self.WRITE_WORKERS, len(files))
        ) as executor:
            writes = [
                (path, executor.submit(self._write_bytes, path, content))
                for path, content in files.items()
            ]
        for path, write in writes:
            if write.result():
                written.append(str(path.relative_to(season_root)))

    def _record_write(
        self,
        written: list[str],
        season_root: Path,
        path: Path,
        content: bytes,
    ) -> None:
        if self._write_bytes(path, content):
            written.append(str(path.relative_to(season_root)))

    def _write_lock(self, path: Path) -> Lock:
        with self._write_locks_guard:
            return self._write_locks.setdefault(path, Lock())

    def _write_bytes(self, path: Path, content: bytes) -> bool:
        """Replace a file in one step, unless it already holds ``content``.

        Runs in worker threads while the caller may hold ``_lock``, so it must
        never take that lock; one lock per file keeps its digest in step.
        """
        digest = hashlib.sha256(content).hexdigest()
        with self._write_lock(path):
            if self._digests.get(path) == digest:
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
            )
            temporary_path = Path(temporary_name)
            try:
                with os.fdopen(descriptor, "wb") as temporary_file:
                    temporary_file.write(content)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())
                os.replace(temporary_path, path)
            finally:
                temporary_path.unlink(missing_ok=True)
            self._digests[path] = digest
        return True

    @staticmethod
    def _gameweek_deadline(
        bootstrap: Mapping[str, Any], gameweek: int
    ) -> Optional[datetime]:
        event = next(
            (
                event
                for event in bootstrap.get("events", [])
                if int(event["id"]) == gameweek
            ),
            None,
        )
        return _parse_deadline(event.get("deadline_time")) if event else None

    def _open_gameweek(self, bootstrap: Mapping[str, Any]) -> Optional[int]:
        """Return the next gameweek whose deadline has not yet passed."""
        events = bootstrap.get("events", [])
        now = self.clock()
        deadlines = [
            (_parse_deadline(event.get("deadline_time")), int(event["id"]))
            for event in events
        ]
        upcoming = [
            (deadline, gameweek)
            for deadline, gameweek in deadlines
            if deadline is not None and deadline > now
        ]
        if upcoming:
            return min(upcoming)[1]
        if any(deadline is not None for deadline, _ in deadlines):
            return None
        next_event = next((event for event in events if event.get("is_next")), None)
        return int(next_event["id"]) if next_event else None

    def _season_name(self, bootstrap: Mapping[str, Any]) -> str:
        if self.configured_season.casefold() != "auto":
            return self.configured_season
        deadlines = [
            str(event.get("deadline_time"))
            for event in bootstrap.get("events", [])
            if event.get("deadline_time")
        ]
        if deadlines:
            start_year = int(min(deadlines)[:4])
            return f"{start_year}-{start_year + 1}"
        raise ValueError(
            "Cannot infer archive season from Official FPL; configure data_archive.season"
        )

    @staticmethod
    def _json_bytes(payload: Any) -> bytes:
        return (
            json.dumps(
                _json_safe(payload),
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
