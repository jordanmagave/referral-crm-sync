FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY src/ ./src/

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PORT=8080

EXPOSE 8080

# --no-access-log: the platform webhook path carries its secret.
CMD exec uv run --no-sync uvicorn referral_sync.api.main:build_app \
    --factory --host 0.0.0.0 --port "$PORT" --proxy-headers --forwarded-allow-ips='*' \
    --no-access-log
