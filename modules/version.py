"""The bot's version, defined once in pyproject.toml (see docs/RELEASING.md)."""

import os
import tomllib
from pathlib import Path

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

VERSION: str = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]


def build_label() -> str:
    """Return the version for logs, with the image's short commit when known: "1.0.0 (abc1234)"."""
    sha = os.getenv("GIT_SHA", "unknown")
    return VERSION if sha == "unknown" else f"{VERSION} ({sha[:7]})"
