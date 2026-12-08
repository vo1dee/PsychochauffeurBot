# Dockerfile for PsychochauffeurBot
# Pinned to bookworm: wkhtmltopdf (wkhtmltoimage for /flares) is not packaged in trixie.
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Runtime tools the bot shells out to: ffmpeg (video processing),
# wkhtmltoimage (screenshots).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    wkhtmltopdf \
    fontconfig \
    fonts-dejavu-core \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno: yt-dlp needs a JavaScript runtime to solve YouTube's player challenges;
# without it YouTube returns no usable formats and every download fails.
COPY --from=denoland/deno:bin-2.9.7 /deno /usr/local/bin/deno

# uv: fast, deterministic Python package manager.
COPY --from=ghcr.io/astral-sh/uv:0.9.4 /uv /usr/local/bin/uv

# Copy lockfile first for better caching; install compilers only for wheel
# builds and purge them in the same layer so they do not bloat the final image.
COPY pyproject.toml uv.lock ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc g++ \
    && uv sync --frozen --no-dev --no-install-project --no-cache \
    && apt-get purge -y --auto-remove gcc g++ \
    && rm -rf /var/lib/apt/lists/*

# Headless Chromium for /flares (Playwright widget capture). Installed to a
# shared path so the unprivileged runtime user can launch it.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps --only-shell chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

# Run as an unprivileged user whose UID matches the host owner of mounted volumes
ARG APP_UID=1000
RUN useradd --uid ${APP_UID} --create-home --shell /usr/sbin/nologin bot

COPY --chown=bot:bot . .

RUN mkdir -p logs downloads data \
    && chown -R bot:bot /app

USER bot

ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}

CMD ["python", "main.py"]
