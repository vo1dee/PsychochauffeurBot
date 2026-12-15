"""Retention tests for scripts/export_d1_backups.py, using only temporary fixtures."""

import importlib.util
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_d1_backups.py"
_spec = importlib.util.spec_from_file_location("export_d1_backups", SCRIPT)
backups = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backups)

DATA = "psychochauffeur-data"
CONFIG = "psychochauffeur-config"


def timestamps(count: int) -> list[str]:
    """Return `count` distinct UTC timestamps, oldest first."""
    start = datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)
    return [(start + timedelta(days=i)).strftime(backups.TIMESTAMP_FORMAT) for i in range(count)]


def make_set(directory: Path, timestamp: str, skip: tuple[str, ...] = ()) -> None:
    for database in (DATA, CONFIG):
        for suffix in ("sql", "sqlite3"):
            name = f"{database}-{timestamp}.{suffix}"
            if name not in skip:
                (directory / name).write_text("x")


def names(directory: Path) -> set[str]:
    return {path.name for path in directory.iterdir()}


@pytest.fixture(autouse=True)
def no_subprocess(monkeypatch):
    """Guarantee no test can reach Wrangler or production D1."""

    def refuse(*args, **kwargs):
        raise AssertionError("subprocess must not run in retention tests")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(backups.subprocess, "run", refuse)


def test_keep_14_of_15_retains_newest_14_sets_for_both_databases(tmp_path):
    stamps = timestamps(15)
    for stamp in stamps:
        make_set(tmp_path, stamp)

    plan = backups.prune_backups(tmp_path, keep=14)

    assert plan.prune == [stamps[0]]
    assert plan.keep == sorted(stamps[1:], reverse=True)
    remaining = names(tmp_path)
    assert len(remaining) == 14 * 4
    for stamp in stamps[1:]:
        for database in (DATA, CONFIG):
            assert f"{database}-{stamp}.sql" in remaining
            assert f"{database}-{stamp}.sqlite3" in remaining
    assert not any(stamps[0] in name for name in remaining)


def test_old_logic_regression_config_not_crowded_out_by_data(tmp_path):
    """Lexical sort put every 'data' file ahead of 'config'; both must survive equally."""
    stamps = timestamps(15)
    for stamp in stamps:
        make_set(tmp_path, stamp)

    backups.prune_backups(tmp_path, keep=14)

    remaining = names(tmp_path)
    config = [n for n in remaining if n.startswith(CONFIG)]
    data = [n for n in remaining if n.startswith(DATA)]
    assert len(config) == len(data) == 28


def test_incomplete_sets_are_reported_and_never_deleted(tmp_path, capsys):
    stamps = timestamps(6)
    oldest_incomplete, newest_incomplete = stamps[0], stamps[5]
    make_set(tmp_path, oldest_incomplete, skip=(f"{CONFIG}-{oldest_incomplete}.sqlite3",))
    for stamp in stamps[1:5]:
        make_set(tmp_path, stamp)
    make_set(
        tmp_path,
        newest_incomplete,
        skip=(f"{DATA}-{newest_incomplete}.sql", f"{DATA}-{newest_incomplete}.sqlite3"),
    )

    plan = backups.prune_backups(tmp_path, keep=2)

    # Incomplete sets do not count toward --keep and are not pruned.
    assert plan.keep == [stamps[4], stamps[3]]
    assert plan.prune == [stamps[2], stamps[1]]
    assert set(plan.incomplete) == {oldest_incomplete, newest_incomplete}
    assert plan.incomplete[oldest_incomplete] == [f"{CONFIG}-{oldest_incomplete}.sqlite3"]

    remaining = names(tmp_path)
    assert sum(oldest_incomplete in n for n in remaining) == 3
    assert sum(newest_incomplete in n for n in remaining) == 2
    assert not any(stamps[1] in n or stamps[2] in n for n in remaining)

    out = capsys.readouterr().out
    assert f"Incomplete backup set {oldest_incomplete}" in out
    assert f"Incomplete backup set {newest_incomplete}" in out


def test_unrelated_files_are_untouched(tmp_path):
    stamps = timestamps(3)
    for stamp in stamps:
        make_set(tmp_path, stamp)
    old = stamps[0]
    unrelated = {
        "README.md",
        "notes.sqlite3",
        f"other-db-{old}.sql",
        f"other-db-{old}.sqlite3",
        f"{DATA}-{old}.sqlite3.tmp",
        f"{DATA}-{old}.sql.bak",
        f"{DATA}-latest.sqlite3",
        f"{CONFIG}-20260101.sql",
        f"{DATA}-20261399T000000Z.sql",  # invalid date
    }
    for name in unrelated:
        (tmp_path / name).write_text("keep me")
    (tmp_path / f"{CONFIG}-{old}.sql.d").mkdir()  # directory, not a file

    plan = backups.prune_backups(tmp_path, keep=1)

    assert plan.prune == [stamps[1], stamps[0]]
    assert plan.incomplete == {}
    remaining = names(tmp_path)
    assert unrelated <= remaining
    assert f"{CONFIG}-{old}.sql.d" in remaining
    assert remaining - unrelated - {f"{CONFIG}-{old}.sql.d"} == {
        f"{db}-{stamps[2]}.{sfx}" for db in (DATA, CONFIG) for sfx in ("sql", "sqlite3")
    }


def test_fewer_complete_sets_than_keep_deletes_nothing(tmp_path):
    for stamp in timestamps(3):
        make_set(tmp_path, stamp)
    before = names(tmp_path)

    plan = backups.prune_backups(tmp_path, keep=30)

    assert plan.prune == []
    assert names(tmp_path) == before


@pytest.mark.parametrize("value", ["0", "-1"])
def test_non_positive_keep_is_rejected_by_cli(tmp_path, value):
    with pytest.raises(SystemExit) as exc:
        backups.main(["--output-dir", str(tmp_path), "--keep", value])
    assert exc.value.code == 2


@pytest.mark.parametrize("value", [0, -3])
def test_non_positive_keep_is_rejected_by_functions(tmp_path, value):
    with pytest.raises(ValueError):
        backups.plan_retention(tmp_path, value)
    with pytest.raises(ValueError):
        backups.prune_backups(tmp_path, value)


def test_inventory_is_read_only(tmp_path, capsys):
    stamps = timestamps(4)
    for stamp in stamps[:3]:
        make_set(tmp_path, stamp)
    make_set(tmp_path, stamps[3], skip=(f"{CONFIG}-{stamps[3]}.sql",))
    (tmp_path / "unrelated.txt").write_text("x")
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}

    backups.main(["--output-dir", str(tmp_path), "--keep", "1", "--inventory"])

    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()} == before
    out = capsys.readouterr().out
    assert f"{stamps[3]}  incomplete" in out
    assert f"{stamps[2]}  keep" in out
    assert f"{stamps[1]}  would-prune" in out
    assert f"{stamps[0]}  would-prune" in out
    assert "complete=3 keep=1 would-prune=2 incomplete=1" in out
