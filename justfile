set windows-shell := ["powershell.exe", "-NoLogo", "-Command"]

# List available recipes
default:
    @just --list

# Sync dev environment from uv.lock
sync:
    uv sync --frozen

# Run ruff lint checks
lint:
    uv run ruff check main.py modules config_v2 scripts tests

# Auto-fix lint issues and format code
fmt:
    uv run ruff check --fix main.py modules config_v2 scripts tests
    uv run ruff format main.py modules config_v2 scripts tests

# Verify formatting without modifying files
fmt-check:
    uv run ruff format --check main.py modules config_v2 scripts tests

# Run ty type checker
typecheck:
    uv run ty check

# Run test suite in parallel
test *args:
    uv run pytest -q {{args}}

# Run test suite with coverage report
test-cov:
    uv run pytest -q --cov=modules --cov=config_v2 --cov-report=term-missing --cov-fail-under=40

# Run full CI verification gate
check:
    uv run python -m compileall -q main.py modules config_v2 scripts
    uv run ruff check main.py modules config_v2 scripts tests
    uv run ruff format --check main.py modules config_v2 scripts tests
    uv run ty check
    uv run python -c "import main"
    uv run pytest -q

# Profile a Python target with pyinstrument (e.g. just profile -m pytest tests/unit/test_database.py)
profile *args:
    uv run pyinstrument {{args}}

# Raise the version in pyproject.toml and uv.lock (major, minor or patch)
bump part:
    uv version --bump {{part}}

# Check the local version and release notes, and print the release without publishing
release-check:
    uv run python scripts/release.py

# Tag main and publish the GitHub release (docs/RELEASING.md)
release:
    uv run python scripts/release.py --publish

# Run the bot locally
run:
    uv run python main.py
