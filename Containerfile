FROM ghcr.io/astral-sh/uv:0.13.15@sha256:ab9d52c317b0d865ba3b5a267641157938b68aa057ac775dc952d40bd3ecd9d5 AS uv

FROM docker.io/library/python:3.12-slim@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217 AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM docker.io/library/python:3.12-slim@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217
# The base image lags Debian's security fixes, so apply them here.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY relance ./relance
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
# The container listens on all of its own interfaces; compose publishes to loopback only.
CMD ["uvicorn", "relance.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
