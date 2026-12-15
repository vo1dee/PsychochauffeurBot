"""Export both production D1 databases into local SQL and SQLite snapshots."""

import argparse
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

DATABASES = ("psychochauffeur-data", "psychochauffeur-config")
SUFFIXES = ("sql", "sqlite3")
TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
BACKUP_FILE_PATTERN = re.compile(
    r"^(?P<database>"
    + "|".join(re.escape(name) for name in DATABASES)
    + r")-(?P<timestamp>\d{8}T\d{6}Z)\.(?P<suffix>sql|sqlite3)$"
)
EXPECTED_FILES = frozenset((database, suffix) for database in DATABASES for suffix in SUFFIXES)


@dataclass
class RetentionPlan:
    """Backup sets grouped by UTC timestamp, newest first."""

    keep: list[str] = field(default_factory=list)
    prune: list[str] = field(default_factory=list)
    incomplete: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, list[Path]] = field(default_factory=dict)


def positive_int(value: str) -> int:
    """Argparse type accepting only integers greater than zero."""
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value}")
    return number


def plan_retention(backup_dir: Path, keep: int) -> RetentionPlan:
    """Group recognized backup files by timestamp and decide which complete sets to keep.

    Only files named ``<database>-<YYYYMMDDTHHMMSSZ>.<sql|sqlite3>`` for a known database
    are considered; anything else is ignored. A set is complete when all four files exist.
    Incomplete sets are reported but never scheduled for deletion.
    """
    if keep <= 0:
        raise ValueError("keep must be a positive integer")
    present: dict[str, set[tuple[str, str]]] = {}
    plan = RetentionPlan()
    for path in backup_dir.iterdir():
        match = BACKUP_FILE_PATTERN.match(path.name)
        if not match or not path.is_file():
            continue
        try:
            datetime.strptime(match["timestamp"], TIMESTAMP_FORMAT)
        except ValueError:
            continue
        timestamp = match["timestamp"]
        present.setdefault(timestamp, set()).add((match["database"], match["suffix"]))
        plan.files.setdefault(timestamp, []).append(path)

    complete = []
    for timestamp in sorted(present, reverse=True):
        missing = EXPECTED_FILES - present[timestamp]
        if missing:
            plan.incomplete[timestamp] = sorted(f"{db}-{timestamp}.{sfx}" for db, sfx in missing)
        else:
            complete.append(timestamp)
    plan.keep = complete[:keep]
    plan.prune = complete[keep:]
    return plan


def prune_backups(backup_dir: Path, keep: int) -> RetentionPlan:
    """Delete complete backup sets older than the newest ``keep`` complete sets."""
    plan = plan_retention(backup_dir, keep)
    for timestamp in plan.prune:
        for path in plan.files[timestamp]:
            path.unlink()
    for timestamp, missing in plan.incomplete.items():
        print(f"Incomplete backup set {timestamp} left untouched; missing: {', '.join(missing)}")
    return plan


def print_inventory(backup_dir: Path, keep: int) -> None:
    """Print every recognized backup timestamp and what retention would do. Read-only."""
    plan = plan_retention(backup_dir, keep)
    status = {ts: "keep" for ts in plan.keep}
    status.update({ts: "would-prune" for ts in plan.prune})
    status.update({ts: "incomplete" for ts in plan.incomplete})
    for timestamp in sorted(status, reverse=True):
        count = len(plan.files[timestamp])
        line = f"{timestamp}  {status[timestamp]:<11}  {count}/{len(EXPECTED_FILES)} files"
        if timestamp in plan.incomplete:
            line += f"  (missing: {', '.join(plan.incomplete[timestamp])})"
        print(line)
    print(
        f"complete={len(plan.keep) + len(plan.prune)} keep={len(plan.keep)} "
        f"would-prune={len(plan.prune)} incomplete={len(plan.incomplete)}"
    )


def export_database(name: str, backup_dir: Path, timestamp: str) -> None:
    """Export one remote D1 database and create a locally queryable snapshot."""
    sql_file = backup_dir / f"{name}-{timestamp}.sql"
    sqlite_file = backup_dir / f"{name}-{timestamp}.sqlite3"
    temporary_sqlite_file = sqlite_file.with_suffix(".sqlite3.tmp")
    command = [
        "npx",
        "wrangler",
        "d1",
        "export",
        name,
        "--remote",
        "--output",
        str(sql_file.resolve()),
        "--skip-confirmation",
    ]
    subprocess.run(command, check=True, cwd="worker")
    print(f"Building local SQLite snapshot {sqlite_file.name}...")
    try:
        with sqlite3.connect(temporary_sqlite_file) as connection:
            connection.executescript(sql_file.read_text(encoding="utf-8"))
        temporary_sqlite_file.replace(sqlite_file)
    except BaseException:
        temporary_sqlite_file.unlink(missing_ok=True)
        raise
    print(f"Created {sqlite_file}")


def main(argv: list[str] | None = None) -> None:
    """Create dated backups, retaining a bounded number of complete backup sets."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("data/d1-backups"))
    parser.add_argument("--keep", type=positive_int, default=30)
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="list backups by timestamp and what retention would do; exports and deletes nothing",
    )
    args = parser.parse_args(argv)
    if args.inventory:
        if not args.output_dir.is_dir():
            parser.error(f"{args.output_dir} does not exist")
        print_inventory(args.output_dir, args.keep)
        return
    args.output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime(TIMESTAMP_FORMAT)
    for database in DATABASES:
        export_database(database, args.output_dir, timestamp)
    prune_backups(args.output_dir, args.keep)


if __name__ == "__main__":
    main()
