"""The version comes from pyproject.toml and is visible in the running bot."""

import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from modules import version
from modules.handlers.basic_commands import help_command

ROOT = Path(__file__).resolve().parents[2]


def test_lockfile_has_the_same_version():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = next(p["version"] for p in lock["package"] if p["name"] == "psychochauffeur-bot")
    assert locked == version.VERSION, "run `just bump` or `uv lock` instead of editing pyproject.toml by hand"


def test_docker_image_includes_pyproject():
    assert "pyproject.toml" not in (ROOT / ".dockerignore").read_text(encoding="utf-8")


@pytest.mark.parametrize(("sha", "suffix"), [("abc1234def", " (abc1234)"), ("unknown", ""), (None, "")])
def test_build_label(monkeypatch, sha, suffix):
    monkeypatch.delenv("GIT_SHA", raising=False)
    if sha is not None:
        monkeypatch.setenv("GIT_SHA", sha)
    assert version.build_label() == version.VERSION + suffix


@pytest.mark.asyncio
async def test_help_shows_version_and_fits_one_message():
    update = Mock()
    update.message.reply_text = AsyncMock()
    await help_command(update, Mock())
    text = update.message.reply_text.await_args.args[0]
    assert f"Версія: `{version.VERSION}`" in text
    assert len(text) <= 4096
