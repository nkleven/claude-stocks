# syntax=docker/dockerfile:1
# Backend image: the API and the trading worker. Runs as a non-root user.
FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN groupadd --system app && useradd --system --gid app --home-dir /app app

FROM base AS build
COPY pyproject.toml README.md ./
COPY backend ./backend
# Optional: behind a TLS-intercepting proxy, pass its CA bundle as a build secret:
#   docker build --secret id=pip_ca,src=/path/to/ca.crt -f docker/Dockerfile .
# Optional: a package mirror, e.g. --build-arg PIP_INDEX_URL=https://mirror.example/pypi/simple/
ARG PIP_INDEX_URL
RUN --mount=type=secret,id=pip_ca,required=false \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    pip wheel --wheel-dir /wheels .

FROM base AS runtime
COPY --from=build /wheels /wheels
# Offline install from the wheels built above: no network access at this stage.
RUN pip install --no-index --find-links /wheels ai-trading-system && rm -rf /wheels
COPY config ./config
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
# /data: writable state (the simulated broker's account file) on a volume.
RUN chmod 0755 /usr/local/bin/entrypoint.sh && chown -R app:app /app \
    && mkdir -p /data && chown app:app /data
USER app
ENV TRADING_CONFIG_PATH=/app/config/trading.yaml \
    ENVIRONMENT=production
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
ENTRYPOINT ["entrypoint.sh"]
CMD ["api"]
