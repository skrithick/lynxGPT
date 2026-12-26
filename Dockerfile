# One image for the server and the worker. Builds on x86-64 and on ARM64 (Oracle's free machines).
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PROJECT_ENVIRONMENT=/opt/venv \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra browser --extra monitoring --no-install-project \
 && apt-get update \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

# Not root: the worker runs scraper scripts that Claude wrote.
RUN useradd --create-home lynx && mkdir -p /app/data && chown lynx /app/data

COPY . .
RUN uv sync --frozen --no-dev --extra browser --extra monitoring
USER lynx
CMD ["lynx", "jobs", "--help"]
