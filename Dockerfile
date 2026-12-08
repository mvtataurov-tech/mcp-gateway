# ---------- Stage 1: Builder ----------
FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim AS builder
WORKDIR /app

# Сначала манифест + исходники — без src/ сборка wheel не соберётся.
COPY pyproject.toml README.md ./
COPY src ./src

# В runtime-образе dev-зависимости не нужны, поэтому ставим только проект.
RUN uv pip install --system --no-cache-dir .

# ---------- Stage 2: Runtime ----------
FROM python:3.11-slim AS runtime
WORKDIR /app

# Устанавливаем curl для HEALTHCHECK и очищаем кэш
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Создаём non-root пользователя
RUN useradd -m -u 1000 appuser

# Копируем установленные пакеты из builder
COPY --from=builder /usr/local/lib/python3.11/site-packages \
    /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

USER appuser
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

CMD ["python", "-m", "mcp_gateway.server"]
