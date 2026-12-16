# ---------- Stage 1: Builder ----------
FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim AS builder
WORKDIR /app

# Сначала манифест + исходники — без src/ сборка wheel не соберётся.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

# FIX(S10): зависимости ставятся строго по uv.lock (с хешами) — воспроизводимая
# сборка без «плавающих» версий; dev-зависимости в образ не попадают.
RUN uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt \
    && uv pip install --system --no-cache-dir --require-hashes -r /tmp/requirements.txt \
    && uv pip install --system --no-cache-dir --no-deps .

# ---------- Stage 2: Runtime ----------
# Чистый python:3.11-slim: ни apt-get, ни curl — в production-образе не
# остаётся ни одного сетевого/apt-слоя (меньшая поверхность атаки).
FROM python:3.11-slim AS runtime
WORKDIR /app

# Создаём non-root пользователя
RUN useradd -m -u 1000 appuser

# Копируем установленные пакеты из builder
COPY --from=builder /usr/local/lib/python3.11/site-packages \
    /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

USER appuser
EXPOSE 8080

# HEALTHCHECK на stdlib: urllib.request вместо curl (exec-форма; при
# не-2xx urlopen бросает HTTPError → ненулевой exit code сам собой).
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5); sys.exit(0 if r.status == 200 else 1)"]

CMD ["python", "-m", "mcp_gateway.server"]