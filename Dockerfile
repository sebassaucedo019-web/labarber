FROM python:3.11-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY README.md ./
COPY app ./app
COPY context/brief-empresa.md ./context/brief-empresa.md
RUN uv sync --frozen

ENV PATH="/app/.venv/bin:$PATH"

# red-level-web usa este CMD. red-level-worker ejecuta python -m app.queue.worker.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
