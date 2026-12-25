# Production multi-stage image for the polymer-kb Unified Knowledge Gateway.
# Fails closed on 0.0.0.0 unless the caller explicitly configures
# GATEWAY_AUTH_MODE=api_key (recommended) or GATEWAY_ALLOW_INSECURE_PUBLIC_BIND=true.

FROM node:24-alpine AS web-builder

WORKDIR /build/web

COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    PROJECT_ROOT=/app \
    GATEWAY_WEB_DIST_DIR=/app/web/dist

WORKDIR /app

COPY pyproject.toml README.md requirements.lock ./
COPY src/ ./src/
COPY sql/ ./sql/
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps .

COPY --from=web-builder /build/web/dist /app/web/dist

RUN groupadd --system --gid 10001 polymer \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /sbin/nologin polymer \
    && mkdir -p /app/data/llm_cache /app/data/parsed_cache /app/data/logs \
    && chown -R polymer:polymer /app/web/dist /app/data

USER polymer

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["polymer-kb", "serve", "--host", "0.0.0.0", "--port", "8000"]
