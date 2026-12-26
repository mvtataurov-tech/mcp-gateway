# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# Build stage: install dependencies into a self-contained venv
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY core/ core/
COPY api/ api/
COPY models/ models/
COPY services/ services/
COPY main.py ./

RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir .

# ---------------------------------------------------------------------------
# Runtime stage: minimal image, non-root user (uid/gid 10001)
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

ENV PATH="/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --home-dir /app --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder /venv /venv
COPY main.py ./
COPY core/ core/
COPY api/ api/
COPY models/ models/
COPY services/ services/

USER 10001:10001

EXPOSE 8080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
