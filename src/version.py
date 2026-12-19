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
import re
from importlib import metadata
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
DISTRIBUTION = "OpenFPL-Scout-AI"
ENV_VAR = "OPENFPL_VERSION"
FALLBACK = "0.0.0"


def pyproject_version(path: Path = PYPROJECT) -> Optional[str]:
    """Read ``version`` from the ``[project]`` table of a pyproject.toml.

    Python 3.9 has no tomllib, and this one key needs no TOML parser: the
    table runs from its header to the next ``[...]`` header.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    table = re.search(r"^\[project\][ \t]*$(.*?)(?=^\[|\Z)", text, re.M | re.S)
    if not table:
        return None
    match = re.search(
        r"""^version[ \t]*=[ \t]*["']([^"']+)["']""", table.group(1), re.M
    )
    return match.group(1).strip() if match else None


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
