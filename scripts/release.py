"""Cut a GitHub release from what is on main. See docs/RELEASING.md.

  python scripts/release.py            check the local version and notes, print the release
  python scripts/release.py --publish  tag the tip of origin/main and publish the release

Nothing is committed or pushed to main, so a release never triggers a deploy.
"""

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED_HEADING = "## What's Changed"


class ReleaseError(Exception):
    """The release must not be published."""


def run(*command: str, stdin: str | None = None) -> str:
    """Run a command in the repo and return its output."""
    result = subprocess.run(command, cwd=ROOT, input=stdin, capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise ReleaseError(f"{' '.join(command[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def section(notes: str, lang: str) -> str | None:
    """Return the text under `## <lang>: title`, or None without such a heading.

    Must match section() in the landing page's bot/src/news.js, which turns the notes into news.
    """
    lines = re.split(r"\r?\n", notes)
    heading = re.compile(rf"^##\s+(?:{lang})\s*:\s*\S.*$", re.IGNORECASE)
    start = next((i for i, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return None
    rest = lines[start + 1 :]
    end = next((i for i, line in enumerate(rest) if re.match(r"##?\s", line)), len(rest))
    return "\n".join(rest[:end]).strip()


def check(version: str, notes: str) -> list[str]:
    """Raise ReleaseError if this must not be published; return warnings otherwise."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ReleaseError(f"version {version!r} is not X.Y.Z")
    if not re.fullmatch(r"[1-9]\d*\.0\.0", version):
        return []
    if not section(notes, "EN"):
        raise ReleaseError(f"v{version} is a major release: its notes need a `## EN: title` section with text")
    if not section(notes, "UK|UA"):
        return ["no `## UK: title` section with text: everyone will see the English news"]
    return []


def with_changes(notes: str, generated: str) -> str:
    """Add GitHub's change list under `## Changes`, unless the notes have their own."""
    if re.search(r"^##\s+Changes\s*$", notes, re.MULTILINE):
        return notes.strip()
    # Always under a heading, or the list would become part of the news section above it.
    changes = generated.strip().removeprefix(GENERATED_HEADING).strip()
    return f"{notes.strip()}\n\n## Changes\n\n{changes}".strip()


def read(path: str, commit: str | None) -> str | None:
    """Read a file from a commit, or from disk without one; None if it does not exist."""
    if commit is None:
        file = ROOT / path
        return file.read_text(encoding="utf-8") if file.exists() else None
    if not run("git", "ls-tree", "--name-only", "--full-tree", commit, path).strip():
        return None
    return run("git", "show", f"{commit}:{path}")


def release(publish: bool) -> None:
    """Check the release and print it, or publish it."""
    commit = None
    if publish:
        run("git", "fetch", "--quiet", "origin", "main")
        commit = run("git", "rev-parse", "FETCH_HEAD").strip()

    version = tomllib.loads(read("pyproject.toml", commit) or "")["project"]["version"]
    tag = f"v{version}"
    notes_path = f"docs/releases/{tag}.md"
    notes = read(notes_path, commit) or ""
    for warning in check(version, notes):
        print(f"WARNING: {notes_path}: {warning}", file=sys.stderr)

    refs = run("gh", "api", f"repos/{{owner}}/{{repo}}/git/matching-refs/tags/{tag}", "--jq", ".[].ref").split()
    if f"refs/tags/{tag}" in refs:
        raise ReleaseError(f"{tag} already exists: bump the version first (just bump major|minor|patch)")

    generate = ["gh", "api", "-X", "POST", "repos/{owner}/{repo}/releases/generate-notes", "--jq", ".body"]
    generated = run(*generate, "-f", f"tag_name={tag}", "-f", f"target_commitish={commit or 'main'}")
    body = with_changes(notes, generated)

    if commit is None:
        print(f"{tag} (not published)\n\n{body}")
        return
    print(run("gh", "release", "create", tag, "--target", commit, "--title", tag, "--notes-file", "-", stdin=body))


def main() -> int:
    parser = argparse.ArgumentParser(description="Check or publish a release (docs/RELEASING.md)")
    parser.add_argument("--publish", action="store_true", help="tag origin/main and publish the GitHub release")
    try:
        release(parser.parse_args().publish)
    except ReleaseError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
