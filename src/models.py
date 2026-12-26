from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from src.version import APP_VERSION


class ResponseModel(BaseModel):
    scout_team: List[Dict[str, Any]]
    player_points: List[Dict[str, Any]] = Field(default_factory=list)
    gameweek: int
    strategy: str = "model-ensemble"
    version: str = APP_VERSION
    source: str = "official-fpl"
    # True once the deadline has passed: the archived pre-deadline forecast.
    frozen: bool = False
    forecast_captured_at: Optional[str] = None
    # How a frozen forecast was frozen: "deadline" (captured before it) or
    # "after-deadline" (frozen on the gameweek's first recall after it).
    freeze_method: Optional[str] = None
    # True when an older forecast was served so the page did not wait; the
    # page then calls POST /api/scout/refresh, where the prediction runs.
    refresh_due: bool = False
    credits: str = "OpenFPL Scout AI Team | Official FPL + FPL Data when available | Islam Kassem (kassem.dev), 2026"


class TeamRatingModel(BaseModel):
    entry_id: int
    manager_name: str
    team_name: str
    gameweek: int
    picks_gameweek: int
    rating: int = Field(..., ge=0, le=100)
    grade: str
    projected_points: float
    ai_projected_points: float
    projected_gap: float
    components: Dict[str, float]
    captain: str
    differentials: int
    strengths: List[str] = Field(default_factory=list)
    risks: List[str] = Field(default_factory=list)
    squad: List[Dict[str, Any]] = Field(default_factory=list)
    strategy: str = "model-ensemble"
    version: str = APP_VERSION
    source: str = "official-fpl"
    frozen: bool = False
    # The manager's bank at the last deadline, in £m, when FPL publishes it.
    bank: Optional[float] = None
    # Whether transfers can still be made: the gameweek's official deadline
    # is ahead (independent of forecast freezing).
    transfers_open: bool = False
    # Single transfers that raise the squad's projection within the bank, best
    # first; empty unless transfers_open (see src/transfers.py).
    transfers: List[Dict[str, Any]] = Field(default_factory=list)
    # The same 15 players in their best XI, armband and bench order, with
    # what changed; null unless transfers_open and the squad can field a
    # legal XI (see src/lineup.py).
    optimized_lineup: Optional[Dict[str, Any]] = None
    # Clubs with more than three of the squad's players, e.g. after a
    # real-life transfer; FPL's next transfer out must come from one.
    clubs_over_limit: Dict[str, int] = Field(default_factory=dict)
    # The chip played with the picks ("bboost", "3xc", "freehit",
    # "wildcard"), if any, and the points the Gameweek's transfers cost.
    # Both describe picks_gameweek, for scoring the squad live.
    active_chip: Optional[str] = None
    transfer_cost: int = 0


class OfficialFPLCollectionModel(BaseModel):
    """A normalized collection sourced from one official FPL endpoint."""

    source: str = "official-fpl"
    official_endpoint: str
    count: int
    total: Optional[int] = None
    results: List[Dict[str, Any]] = Field(default_factory=list)


class OfficialFPLItemModel(BaseModel):
    """A normalized resource sourced from one official FPL endpoint."""

    source: str = "official-fpl"
    official_endpoint: str
    data: Dict[str, Any]


class APIEndpointModel(BaseModel):
    methods: List[str]
    path: str
    summary: str
    authentication: str
    source: str


class APITagModel(BaseModel):
    name: str
    description: str
    endpoints: List[APIEndpointModel]


class APICatalogModel(BaseModel):
    message: str
    version: str
    source: str
    documentation: Dict[str, str]
    tags: List[APITagModel]


class PlayerPointsModel(BaseModel):
    """
    PlayerPointsModel represents the points data for a player in a specific gameweek.

    Attributes:
        gameweek (int): Gameweek number (1-38).
        element_type (Optional[int]): Player position type (1-4).
        web_name (Optional[str]): Player web name.
        team_name (Optional[str]): Team name.
        was_home (Optional[bool]): Whether the match was at home.
    """

    gameweek: int = Field(..., ge=1, le=38, description="Gameweek number (1-38)")
    element_type: Optional[int] = Field(
        None, ge=1, le=4, description="Player position type GK=1, DEF=2, MID=3, FWD=4"
    )
    web_name: Optional[str] = Field(None, description="Player name")
    team_name: Optional[str] = Field(None, description="Team name")
    was_home: Optional[bool] = Field(
        None,
        description=(
            "Whether every fixture is at home (true) or away (false); players "
            "with no fixture or with both venues match neither"
        ),
    )
