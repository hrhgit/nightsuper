FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.21 /uv /bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --locked
COPY src src
COPY config config
COPY scenarios scenarios
COPY tests tests
COPY containers containers
