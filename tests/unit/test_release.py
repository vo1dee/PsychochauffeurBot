"""Tests for scripts/release.py; git and gh are never called."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

EN = "## EN: Title\nText.\n"
UK = "## UK: Назва\nТекст.\n"
GENERATED = "## What's Changed\n* a PR\n\n**Full Changelog**: https://example.com\n"


@pytest.fixture
def commands(monkeypatch):
    """Fake git and gh for a main at version 2.0.0, recording the calls."""
    calls = []
    files = {"pyproject.toml": '[project]\nversion = "2.0.0"\n', "docs/releases/v2.0.0.md": EN + UK}

    def run(*command, stdin=None):
        calls.append((command, stdin))
        if command[:2] == ("git", "rev-parse"):
            return "c0ffee\n"
        if command[:2] == ("git", "ls-tree"):
            return command[-1] if command[-1] in files else ""
        if command[:2] == ("git", "show"):
            return files[command[2].removeprefix("c0ffee:")]
        if "repos/{owner}/{repo}/releases/generate-notes" in command:
            return GENERATED
        return run.tags if "--jq" in command else ""

    run.tags = "refs/tags/v2.0.01\n"
    monkeypatch.setattr(release, "run", run)
    return SimpleNamespace(calls=calls, files=files, run=run)


def created(commands) -> list:
    return [(command, stdin) for command, stdin in commands.calls if command[:3] == ("gh", "release", "create")]


def test_section_ends_at_next_top_heading_only():
    notes = "# v2\n\n## en:  Title \r\nOne.\r\n\r\n### Sub\n- two\n\n## Changes\n- hidden"
    assert release.section(notes, "EN") == "One.\n\n### Sub\n- two"


@pytest.mark.parametrize(
    "notes", ["", "## EN:\nText.", "### EN: Title\nText.", "EN: Title\nText.", "## EN: Title\n" + UK]
)
def test_major_without_english_is_refused(notes):
    with pytest.raises(release.ReleaseError, match="EN: title"):
        release.check("2.0.0", notes)


def test_major_without_ukrainian_warns():
    assert len(release.check("2.0.0", EN)) == 1
    assert release.check("2.0.0", EN + UK) == []
    assert release.check("2.0.0", EN + "## UA: Назва\nТекст.") == []


@pytest.mark.parametrize("version", ["2.1.0", "2.0.1", "0.1.0", "10.0.10"])
def test_other_releases_need_no_notes(version):
    assert release.check(version, "") == []


@pytest.mark.parametrize("version", ["2.0", "2.0.0rc1", "v2.0.0"])
def test_unusual_versions_are_refused(version):
    with pytest.raises(release.ReleaseError, match="X.Y.Z"):
        release.check(version, EN + UK)


def test_generated_changes_never_join_the_news():
    # GitHub sends only the changelog link, without a heading, when no PRs were merged.
    for generated in (GENERATED, "**Full Changelog**: https://example.com"):
        body = release.with_changes(EN + UK, generated)
        assert release.section(body, "UK") == "Текст."
        assert "Full Changelog" in body
        assert "What's Changed" not in body


def test_own_changes_are_kept():
    notes = EN + "\n## Changes\n- mine"
    assert release.with_changes(notes, GENERATED) == notes


def test_publish_releases_the_tip_of_main(commands):
    release.release(publish=True)
    [(command, body)] = created(commands)
    assert command[3] == "v2.0.0"
    assert command[command.index("--target") + 1] == "c0ffee"
    assert body.startswith("## EN: Title")
    assert "## Changes\n\n* a PR" in body


def test_publish_refuses_missing_notes(commands):
    del commands.files["docs/releases/v2.0.0.md"]
    with pytest.raises(release.ReleaseError, match="EN: title"):
        release.release(publish=True)
    assert created(commands) == []


def test_publish_refuses_existing_tag(commands):
    commands.run.tags = "refs/tags/v2.0.0\n"
    with pytest.raises(release.ReleaseError, match="already exists"):
        release.release(publish=True)
    assert created(commands) == []


def test_check_publishes_nothing(commands, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(release, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "2.1.0"\n')
    release.release(publish=False)
    assert "v2.1.0 (not published)" in capsys.readouterr().out
    assert created(commands) == []


@pytest.mark.parametrize("path", sorted((ROOT / "docs" / "releases").glob("v*.md")), ids=lambda p: p.stem)
def test_notes_in_the_repo_are_publishable(path):
    assert release.check(path.stem.removeprefix("v"), path.read_text(encoding="utf-8")) == []
