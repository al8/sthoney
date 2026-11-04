# sthoney: SmartThings to Honeycomb poller.
# Build on the machine that runs it (e.g. `docker compose build` on Windows),
# so the image matches its CPU.
FROM python:3.12-slim

# uv, pinned to the version the lock file was made with.
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY transform_config.yml ./
RUN uv sync --frozen --no-dev

# Run as a non-root user. /data holds the OAuth token file (a named volume).
RUN useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin sthoney \
    && mkdir /data && chown sthoney /data
USER sthoney

ENV PATH=/app/.venv/bin:$PATH
CMD ["python", "-m", "sthoney"]
