"""Shared feature preparation for model training and live predictions."""

from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd


# The upstream data changed to descriptive column names in 2025-26.  Keep one
# canonical schema so a model trained on older seasons also works on new data.
COLUMN_ALIASES = {
    "shots": "total_shots",
    "SoT": "shots_on_target",
    "SiB": "shots_in_box",
    "xG": "expected_goals",
    "npxG": "non_penalty_expected_goals",
    "G": "goals",
    "npG": "non_penalty_goals",
    "key_passes": "chances_created",
    "xA": "expected_assists",
    "A": "assists",
    "xGC": "expected_goals_conceded",
    "GC": "goals_conceded",
    "xCS": "expected_clean_sheet",
    "CS": "clean_sheet",
    "xGI": "expected_goal_involvements",
    "npxGI": "non_penalty_expected_goal_involvements",
    "xP": "expected_points",
    "Att Pen": "touches_opp_box",
    "penalty_area_touches": "touches_opp_box",
}

TEAM_NAME_ALIASES = {
    "Man Utd": "Manchester United",
    "Spurs": "Tottenham",
    "Newcastle": "Newcastle United",
    "Wolves": "Wolverhampton Wanderers",
    "Nott'm Forest": "Nottingham Forest",
    "Man City": "Manchester City",
    # Official FPL uses these full names; FPL Data, and so every training
    # season, uses the short ones. Map to the training labels so inference
    # matches FPL Data rows and sends categories the models have seen.
    "Coventry City": "Coventry",
    "Hull City": "Hull",
    "Ipswich Town": "Ipswich",
}

CATEGORICAL_FEATURES = [
    "element_type",
    "web_name",
    "team_name",
    "opponent_team_name",
    "was_home",
]

# These values are averaged over the last few matches before the one being
# predicted (inference.history_window in config/config.yaml). Missing
# season-specific statistics remain NaN and are imputed in each CV fold,
# preventing information from the validation season leaking in.
HISTORY_FEATURES = [
    "now_cost",
    "selected_by_percent",
    "minutes",
    "total_shots",
    "shots_on_target",
    "shots_in_box",
    "expected_goals",
    "non_penalty_expected_goals",
    "goals",
    "non_penalty_goals",
    "chances_created",
    "expected_assists",
    "assists",
    "expected_goals_conceded",
    "goals_conceded",
    "expected_clean_sheet",
    "clean_sheet",
    "clearances",
    "shot_blocks",
    "interceptions",
    "recoveries",
    "tackles",
    "clearances_blocks_interceptions",
    "defensive_contribution",
    "expected_goal_involvements",
    "non_penalty_expected_goal_involvements",
    "expected_points",
    "PvsxP",
    "touches",
    "touches_opp_box",
    "carries_final_third",
    "carries_penalty_area",
]

NUMERICAL_FEATURES = ["gameweek", *HISTORY_FEATURES]
MODEL_FEATURES = [*CATEGORICAL_FEATURES, *NUMERICAL_FEATURES]
INFERENCE_REQUIRED_COLUMNS = [
    "id",
    "element_type",
    "web_name",
    "team_name",
    "gameweek",
]


def normalize_fpl_columns(data: pd.DataFrame) -> pd.DataFrame:
    """Return FPL data using the current canonical names and team labels."""
    normalized = data.copy()
    for old_name, canonical_name in COLUMN_ALIASES.items():
        if old_name not in normalized.columns:
            continue
        if canonical_name in normalized.columns:
            normalized[canonical_name] = normalized[canonical_name].combine_first(
                normalized[old_name]
            )
            normalized = normalized.drop(columns=old_name)
        else:
            normalized = normalized.rename(columns={old_name: canonical_name})

    for column in ("team_name", "opponent_team_name"):
        if column in normalized.columns:
            normalized[column] = normalized[column].replace(TEAM_NAME_ALIASES)
    return normalized


def ensure_feature_columns(
    data: pd.DataFrame, feature_columns: Iterable[str] = MODEL_FEATURES
) -> pd.DataFrame:
    """Add absent model inputs as NaN and return them in training order."""
    prepared = data.copy()
    for column in feature_columns:
        if column not in prepared.columns:
            prepared[column] = np.nan
    return prepared[list(feature_columns)]


def prepare_recent_player_features(
    data: pd.DataFrame, gameweek: int, history_window: int = 5
) -> pd.DataFrame:
    """Build one inference row per player from matches before ``gameweek``."""
    if history_window < 1:
        raise ValueError("history_window must be at least 1")

    prepared = normalize_fpl_columns(data)
    missing = sorted(set(INFERENCE_REQUIRED_COLUMNS).difference(prepared.columns))
    if missing:
        raise ValueError(f"Inference data is missing required columns: {missing}")
    if prepared.empty:
        raise ValueError("Inference data is empty")

    prepared["gameweek"] = pd.to_numeric(prepared["gameweek"], errors="coerce")
    prepared = prepared.loc[prepared["gameweek"] < gameweek].copy()
    if prepared.empty:
        raise ValueError(f"No player history is available before gameweek {gameweek}")

    for column in HISTORY_FEATURES:
        if column not in prepared.columns:
            prepared[column] = np.nan
        prepared[column] = pd.to_numeric(prepared[column], errors="coerce")

    prepared = prepared.sort_values(
        ["id", "gameweek"], ascending=[True, False], kind="stable"
    )
    recent = prepared.groupby("id", sort=False, group_keys=False).head(history_window)
    latest = recent.drop_duplicates("id", keep="first").set_index("id")
    history = recent.groupby("id", sort=False)[HISTORY_FEATURES].mean()

    identity_columns = [
        "web_name",
        "element_type",
        "team_name",
        "opponent_team_name",
        "was_home",
    ]
    for column in identity_columns:
        if column not in latest.columns:
            latest[column] = np.nan

    players = latest[identity_columns].join(history, how="left").reset_index()
    players["gameweek"] = int(gameweek)
    return players


def add_rolling_history(
    data: pd.DataFrame, window: int = 5, shift: int = 1
) -> pd.DataFrame:
    """Replace match statistics with each player's prior-match rolling means."""
    player_key = "id" if "id" in data.columns else "web_name"
    prepared = data.sort_values(["_season", player_key, "gameweek"]).copy()
    for column in HISTORY_FEATURES:
        if column not in prepared.columns:
            prepared[column] = np.nan

    group_keys = [prepared["_season"], prepared[player_key]]
    history = prepared[HISTORY_FEATURES].apply(pd.to_numeric, errors="coerce")
    prepared[HISTORY_FEATURES] = history.astype(float)
    shifted = history.groupby(group_keys, sort=False).shift(shift)
    rolling = (
        shifted.groupby(group_keys, sort=False).rolling(window, min_periods=1).mean()
    )
    rolling.index = rolling.index.droplevel([0, 1])
    # groupby(sort=False) orders multi-key groups by each key's first appearance
    # across the whole frame, not by row position: a player ID that is new in a
    # later season comes after every ID seen earlier. Realign by row label
    # before the positional lookup below.
    rolling = rolling.reindex(prepared.index)

    # A double gameweek has two target rows but both forecasts are made before
    # the gameweek begins. Give both fixtures the history available at the
    # start of that gameweek instead of leaking fixture one into fixture two.
    keys = prepared[["_season", player_key, "gameweek"]]
    first_positions = np.flatnonzero(keys.ne(keys.shift()).any(axis=1).to_numpy())
    group_lengths = np.diff(np.append(first_positions, len(prepared)))
    rolling_values = np.repeat(
        rolling.iloc[first_positions].to_numpy(), group_lengths, axis=0
    )
    prepared[HISTORY_FEATURES] = rolling_values
    return prepared
