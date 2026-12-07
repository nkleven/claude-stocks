# syntax=docker/dockerfile:1
# The dashboard (Next.js, standalone output). Build from the repository root:
#   docker build -f docker/frontend.Dockerfile --build-arg BACKEND_URL=http://api:8000 .
# BACKEND_URL is fixed at build time (Next.js rewrites); the browser only ever
# talks to this server, which forwards /api/* to the backend.
FROM node:22-alpine AS deps
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
# Optional: behind a TLS-intercepting proxy, pass its CA bundle as a build secret:
#   --secret id=npm_ca,src=/path/to/ca.crt
# Optional: a package mirror, e.g. --build-arg NPM_CONFIG_REGISTRY=https://mirror.example/npm/
ARG NPM_CONFIG_REGISTRY
RUN --mount=type=secret,id=npm_ca,required=false \
    if [ -f /run/secrets/npm_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/npm_ca; fi; \
    npm ci --no-audit --no-fund

FROM node:22-alpine AS build
WORKDIR /app
ARG BACKEND_URL=http://api:8000
ENV BACKEND_URL=$BACKEND_URL NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY frontend/ ./
RUN npm run build

FROM node:22-alpine AS runtime
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
COPY --from=build --chown=node:node /app/.next/standalone ./
COPY --from=build --chown=node:node /app/.next/static ./.next/static
USER node
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD wget -qO /dev/null http://127.0.0.1:3000/login || exit 1
CMD ["node", "server.js"]
