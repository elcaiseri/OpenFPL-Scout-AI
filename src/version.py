"""The app's version, kept in one place: ``[project] version`` in pyproject.toml.

To release a new version, run one command from the repository root::

    uv version --bump minor      # 6.6.0 -> 6.7.0 (or --bump patch / major)
    uv version 6.7.0             # or set it outright

uv rewrites pyproject.toml and uv.lock together, and everything else (the API
catalog, the OpenAPI document and the ``version`` of each response) reads it
from here.

A deployment can override it with the ``OPENFPL_VERSION`` environment
variable, for example to label a preview build ``6.7.0-rc1``.
"""

import os
import tomllib
from datetime import datetime
from importlib import metadata
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
DISTRIBUTION = "OpenFPL-Scout-AI"
ENV_VAR = "OPENFPL_VERSION"
FALLBACK = "0.0.0"

# When each version went live, for forecasts archived before they recorded the
# version that made them. Complete as it is: later forecasts record their own.
RELEASES = (
    ("2026-08-16T14:04:38+00:00", "6.0.0"),
    ("2026-10-08T19:18:04+00:00", "6.1.0"),
    ("2026-11-11T23:01:10+00:00", "6.2.0"),
    ("2026-11-12T03:11:42+00:00", "6.3.0"),
    ("2026-11-13T22:56:50+00:00", "6.4.0"),
    ("2026-11-29T17:29:45+00:00", "6.5.0"),
    ("2026-12-22T00:08:27+00:00", "6.6.0"),
)


def pyproject_version(path: Path = PYPROJECT) -> Optional[str]:
    """Read ``version`` from the ``[project]`` table of a pyproject.toml."""
    try:
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return project.get("version")


def installed_version() -> Optional[str]:
    """The installed distribution's version, when the project is installed."""
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None


def resolve_version() -> str:
    """OPENFPL_VERSION when set, else pyproject.toml, else the install."""
    # .env may set OPENFPL_VERSION locally; it never overrides the process's.
    load_dotenv()
    override = os.environ.get(ENV_VAR, "").strip()
    return override or pyproject_version() or installed_version() or FALLBACK


APP_VERSION = resolve_version()


def version_live_at(moment: datetime) -> Optional[str]:
    """The version that was live at an aware ``moment``, by RELEASES."""
    live = None
    for released_at, version in RELEASES:
        if moment >= datetime.fromisoformat(released_at):
            live = version
    return live
