# syntax=docker/dockerfile:1
FROM node:24-bookworm-slim AS node

FROM node AS admin-build
WORKDIR /build
COPY admin/package.json admin/package-lock.json ./
RUN npm ci
COPY admin/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.11.19 AS uv
FROM python:3.12-slim-bookworm AS runtime
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AGENT_BROWSER_EXECUTABLE_PATH=/usr/bin/chromium \
    AGENT_BROWSER_SESSION=yume

RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium fonts-noto-core fonts-noto-cjk \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 yume \
    && useradd --uid 10001 --gid 10001 --create-home yume \
    && install -d -o yume -g yume -m 0700 /data

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
ARG AGENT_BROWSER_VERSION=0.34.0
RUN node /usr/local/lib/node_modules/npm/bin/npm-cli.js install -g --no-audit --no-fund "agent-browser@${AGENT_BROWSER_VERSION}" \
    && node /usr/local/lib/node_modules/npm/bin/npm-cli.js cache clean --force

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy uv sync --locked --no-dev --no-install-project

COPY main.py config.yaml.example SYSTEM.md SOUL.md ./
COPY bot/ ./bot/
COPY web/dash.html web/dash.js web/dash.css ./web/
COPY skills/ ./skills/
COPY plugins/hello/ ./plugins/hello/
COPY docker/bootstrap.py ./docker/bootstrap.py
COPY --from=admin-build /build/dist ./admin/dist/

USER yume
EXPOSE 8321
CMD ["python", "/app/docker/bootstrap.py"]
