# syntax=docker/dockerfile:1.7
# Pinned base images. Keep in sync with the uv image used by the central script.
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS base
COPY --from=ghcr.io/astral-sh/uv:0.9.7@sha256:ba4857bf2a068e9bc0e64eed8563b065908a4cd6bfb66b531a9c424c8e25e142 /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app

FROM base AS dependencies
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project \
    && apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && /opt/venv/bin/playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

FROM dependencies AS development
RUN uv sync --frozen --group dev --no-install-project
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /workspace
CMD ["python", "--version"]

FROM dependencies AS runtime
COPY src ./src
RUN uv sync --frozen --no-dev

ARG UID=1000
ARG GID=1000
RUN groupadd --gid "${GID}" app \
    && useradd --uid "${UID}" --gid "${GID}" --create-home --shell /usr/sbin/nologin app \
    && install -d -o "${UID}" -g "${GID}" -m 0700 /data /handoff

USER app
ENV PATH="/opt/venv/bin:${PATH}" \
    HOME=/home/app

ENTRYPOINT ["/opt/venv/bin/paperless-portal-fetcher"]
CMD ["serve"]
