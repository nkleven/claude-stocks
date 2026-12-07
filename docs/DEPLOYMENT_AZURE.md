# Azure Deployment Plan

**Status: plan and validated templates. Not deployed yet.** The Container Apps
templates (`deploy/azure/containerapps/*.yaml`) and environment templates
(`config/environments/*.env.example`) are checked by
`tests/unit/test_deploy_configs.py`. The checks: every setting is valid, live
trading is off, secrets come only from Key Vault, only the frontend is public,
and the worker runs exactly one replica with a liveness probe. The templates
have not been applied to a subscription. There is no Bicep yet (phase 8).

The cloud is optional. Local development (`docker/docker-compose.yml`) and the
single-host production overlay (`docker/docker-compose.prod.yml`) keep working
unchanged.

**Deploying never enables live trading.** Every template sets `TRADING_MODE=paper`
and `LIVE_TRADING_ENABLED=false`. Staging refuses live mode in code
(`ENVIRONMENT=staging`). No template holds live keys or the confirmation phrase.
Going live is a separate, deliberate procedure (`RUNBOOK.md`, "Live trading").

## 1. Topology

```
Internet ─▶ Container Apps ingress (HTTPS, managed cert) ─▶ app "frontend" (Next.js :3000)
                                         │ /api/* rewrite to http://ats-<env>-api (internal ingress)
                                         ▼
               Container Apps environment "ats-<env>" (VNet-integrated, workload profiles)
                 app "api"     (FastAPI :8000, internal ingress only, 2+ replicas)
                 app "worker"  (1 replica, no ingress, liveness probe :8081)
                 job "migrate" (manual, run before each deploy)
                 job "backup"  (scheduled, daily, Azure Files share)
   private endpoints ─▶ Azure Database for PostgreSQL flexible server 16 (zone-redundant HA)
                     ─▶ Azure Managed Redis (Enterprise clustering policy, TLS)
                     ─▶ Key Vault, Azure Container Registry, Storage (Files)
   NAT gateway egress ─▶ Alpaca, market-data providers, SMTP
```

| Concern | Azure service | Notes |
|---|---|---|
| Containers | Azure Container Apps (Consumption workload profile) | Images from `docker/Dockerfile`, `docker/frontend.Dockerfile`, `docker/backup.Dockerfile` |
| Registry | Azure Container Registry (Standard or Premium) | Pulled with each app's managed identity (`AcrPull`); no admin user, no registry password |
| Database | Azure Database for PostgreSQL flexible server, PostgreSQL 16 | Zone-redundant HA in production; TLS required (default); automated backups 14–35 days, geo-redundant backup in production; private access (VNet) |
| Cache / locks | Azure Managed Redis | **Enterprise** (or Non-clustered) clustering policy: the app uses a single-endpoint client. **Eviction policy `NoEviction`**: the worker's leader lock must never be evicted. Access-key authentication enabled. TLS on port 10000 |
| Secrets | Azure Key Vault (RBAC mode), one vault per environment | Referenced by the Container Apps secrets (`keyVaultUrl`) through user-assigned managed identities. Purge protection on |
| Backups (logical) | Azure Storage, Azure Files share `backups` | Mounted into the backup job; soft delete on; geo-redundant storage in production |
| Logs | Log Analytics workspace (Container Apps environment logs) | JSON logs (`LOG_JSON=true`); retention 90 days or more |
| Metrics / alerts | Azure Monitor (platform metrics and log search alerts); Azure Monitor managed Prometheus (optional) | Reuse `docker/monitoring/alerts.yml` rules; action group for e-mail/SMS paging |
| Errors | Sentry (optional) | `SENTRY_DSN` secret |
| E-mail | Azure Communication Services Email (SMTP) or another SMTP relay | `SMTP_*` settings; `SMTP_PASSWORD` secret |
| Edge | Container Apps ingress with a managed certificate and custom domain; optionally Azure Front Door Premium with WAF | Only the frontend has external ingress |
| CI/CD | GitHub Actions → ACR → Container Apps | Workload identity federation (OIDC): no long-lived Azure credentials in GitHub |

## 2. The worker on Container Apps

The worker (`trading worker run`) is ready for Container Apps:

* **Exactly one replica** (`minReplicas: 1`, `maxReplicas: 1`), no ingress, single
  revision mode. When a new revision rolls out, Container Apps starts it before
  stopping the old one. The two overlap briefly, and the Redis leader lock makes
  the new worker wait. The old worker releases the lock when it stops. If it is
  killed instead, the lock expires within 60 s. Orders are sent only while a
  process holds the lock.
* **Graceful stop:** SIGTERM ends the loop between passes. With
  `terminationGracePeriodSeconds: 120`, an in-flight trading cycle can finish.
* **Liveness:** Container Apps ignores the image's Docker `HEALTHCHECK` and
  probes over HTTP. With `WORKER_HEALTH_PORT=8081`, the worker serves
  `GET /health`. It returns 200 while its schedule loop is making progress; a
  standby worker without the leader lock is also healthy. It returns 503 when
  no pass has started or finished within `WORKER_HEALTH_MAX_STALL_SECONDS`
  (default 3600). The probe then restarts the container. The response holds no
  secrets or account data.
* **No local state:** with `BROKER=alpaca`, the worker writes nothing that has
  to survive a restart. Models, runs and records are in PostgreSQL. Job records
  make a restarted worker resume where the last one stopped.
* **Fails closed:** in staging and production, the worker refuses to start
  without `REDIS_URL`. If Redis becomes unreachable, the lock is lost and no
  orders are sent.
* Sizing: 2 vCPU / 4 GiB (model training and the scanner run in the worker).

## 3. Database roles

The flexible server's administrator is **not** used by the application.

1. The administrator creates the schema owner and the database:
   `CREATE ROLE trading LOGIN CREATEROLE PASSWORD '…'; CREATE DATABASE trading OWNER trading;`
   (`CREATEROLE` lets the owner create the app role; it is not a superuser.)
2. The `migrate` job connects as `trading` (`owner-database-url`). It runs
   `trading init-db`, then `trading grant-app-role` (because `APP_DATABASE_PASSWORD`
   is set). This creates `trading_app`: LOGIN, NOSUPERUSER, NOBYPASSRLS, row DML
   only, read-only `alembic_version`.
3. `api` and `worker` connect as `trading_app` (`app-database-url`). Row-level
   security applies to it (`tests/integration/test_app_role.py`).
4. The `backup` job connects as the owner, because `pg_dump` must read every row.

Use `?sslmode=require` at minimum. `sslmode=verify-full` with
`sslrootcert=system` is better (libpq 16+ and the image's CA bundle). Verify it
in staging before relying on it.

## 4. Secrets (Key Vault `kv-ats-<env>`)

Key Vault secret names allow only letters, digits and dashes. The templates use
the same name for the Key Vault secret and the Container Apps secret.

| Key Vault secret | Setting | Used by |
|---|---|---|
| `owner-database-url` | `DATABASE_URL` | migrate, backup |
| `app-database-url` | `DATABASE_URL` | api, worker |
| `app-database-password` | `APP_DATABASE_PASSWORD` | migrate |
| `redis-url` | `REDIS_URL` (`rediss://:<access-key>@<cache>.<region>.redis.azure.net:10000/0`) | api, worker |
| `jwt-secret`, `model-signing-key`, `credential-encryption-keys` | same names, upper case | api, worker |
| `alpaca-paper-api-key-id`, `alpaca-paper-api-secret-key` | `ALPACA_PAPER_API_*` | api, worker |
| `metrics-token` | `METRICS_TOKEN` | api |
| `smtp-password` | `SMTP_PASSWORD` | worker |
| `backup-passphrase` | mounted as `/run/secrets/backup-passphrase` | backup |

`SENTRY_DSN` is optional and not in the templates. If you use it, add a
`sentry-dsn` secret and the reference. A revision fails to start when a
referenced Key Vault secret does not exist.

Each app has its own user-assigned identity, `ats-<env>-<app>`. Each identity
gets **Key Vault Secrets User** on only the secrets in its template (role
assignments scoped to the individual secrets), plus `AcrPull` on the registry.
The frontend identity gets `AcrPull` only. Only `migrate` and `backup` can read
`owner-database-url`. Live broker keys are **not** in this list. If an
administrator later authorizes live trading, the live keys are added as new
secrets in that procedure, never in a routine deploy.

## 5. The plan, step by step

Names: resource group `rg-ats-<env>`, environment `ats-<env>`, apps and jobs
`ats-<env>-<api|worker|frontend|migrate|backup>`. Do staging end to end first;
production repeats it with HA options and a manual approval.

### Phase 1: Foundation (once per environment)
1. Choose subscription and region. Register the `Microsoft.App`,
   `Microsoft.OperationalInsights`, `Microsoft.DBforPostgreSQL`, `Microsoft.Cache`,
   `Microsoft.KeyVault`, `Microsoft.ContainerRegistry` and `Microsoft.Storage`
   resource providers.
2. Create the resource group, the Log Analytics workspace and a VNet. The VNet
   needs subnets for the Container Apps environment (delegated to
   `Microsoft.App/environments`, /27 or larger), the PostgreSQL flexible server
   (delegated) and private endpoints. Add a NAT gateway on the apps subnet for
   stable egress IPs.
3. Create the registry (`az acr create`, admin user disabled) and Key Vault
   (RBAC, purge protection, private endpoint).
4. Create the PostgreSQL flexible server: version 16, private access in the
   VNet, HA in production. Then create the database owner and database
   (section 3).
5. Create Azure Managed Redis: **Enterprise clustering policy**, **NoEviction**,
   access keys enabled, private endpoint.
6. Create the storage account and the `backups` file share. Register the share
   on the Container Apps environment as storage `backups`
   (`az containerapp env storage set`).
7. Create the Container Apps environment `ats-<env>`: workload profiles, the
   VNet subnet, the Log Analytics workspace.
8. Create the five user-assigned identities and their role assignments
   (section 4).

### Phase 2: Secrets
Put every secret in section 4 into Key Vault. Generate `JWT_SECRET`,
`MODEL_SIGNING_KEY` and `CREDENTIAL_ENCRYPTION_KEYS` freshly per environment
(as `SETUP.md` describes, e.g.
`python -c "import secrets; print(secrets.token_urlsafe(48))"`). Keep an offline,
access-controlled copy of `CREDENTIAL_ENCRYPTION_KEYS` and the backup
passphrase. Without them, stored broker keys, MFA seeds and backups are
unreadable.

### Phase 3: Images
Build and push, tagged with the git SHA:
`az acr build -r <acr> -t ats-backend:<sha> -f docker/Dockerfile .`,
`az acr build -r <acr> -t ats-frontend:<sha> --build-arg BACKEND_URL=http://ats-<env>-api -f docker/frontend.Dockerfile .`,
`az acr build -r <acr> -t ats-backup:<sha> -f docker/backup.Dockerfile .`.
Enable Microsoft Defender for Containers scanning; no critical findings before
release.

### Phase 4: Deploy
1. Fill the template placeholders (`<ENV>`, `<SUBSCRIPTION_ID>`,
   `<RESOURCE_GROUP>`, `<LOCATION>`, `<ACR_NAME>`, `<KEY_VAULT_NAME>`,
   `<IMAGE_TAG>`). For example, use `sed` into a temporary directory, never
   committed.
2. `az containerapp job create --yaml migrate.job.yaml`, then
   `az containerapp job start -n ats-<env>-migrate` and wait until it
   **Succeeded**. Stop the deploy if it fails.
3. `az containerapp create --yaml api.containerapp.yaml`, then the frontend,
   then the worker. On later deploys, use `az containerapp update --yaml` in
   the same order.
4. `az containerapp job create --yaml backup.job.yaml`. Start it once by hand
   and check that an archive appears on the share.
5. Add the custom domain and managed certificate to the frontend.

### Phase 5: Smoke tests (staging)
`/ready` through the frontend; login with MFA; the dashboard; the worker's log
shows `worker leadership acquired` and job runs; `trading trade runs` and
`trading live validation` (with `az containerapp exec -n ats-<env>-worker --command "trading …"`);
the scanner page after the first post-close analysis; a test notification
e-mail. Then run the paper-trading validation program
(`PAPER_TRADING_VALIDATION.md`) in staging.

### Phase 6: Monitoring and alerting
* Azure Monitor alerts: the worker's replica count ≠ 1 and its restart count;
  frontend/API 5xx and restarts; PostgreSQL CPU, storage and connections; Redis
  memory and server load; failed `migrate` or `backup` executions.
* Log search alerts in Log Analytics: `level == "ERROR"`, and the audit events
  `risk.emergency_procedure` and `live.authorized`.
* Application alerts still come from the app's own e-mail notifications, plus,
  optionally, the Prometheus rules in `docker/monitoring/` through Azure Monitor
  managed Prometheus (scrape `/metrics` with `METRICS_TOKEN`).

### Phase 7: CI/CD
A GitHub Actions workflow, `deploy-azure.yml`, runs after `ci.yml` passes:
`azure/login` with workload identity federation (a federated credential on a
deployment identity, scoped to this repository's branch and environments).
Then it builds the images in ACR, runs `migrate`, and updates
api → frontend → worker. Staging deploys on merge to `main`. Production uses a
GitHub environment with required reviewers. Deploys never touch trading mode,
live authorization, the kill switch or halts.

Rollback: reactivate the previous revision
(`az containerapp revision activate`), or redeploy the previous image tag.
Migrations must stay backward compatible for one release. A schema rollback is a
restore (`RUNBOOK.md`, "Restore").

### Phase 8: Infrastructure as code
Capture phases 1, 2 (vault and role assignments; not secret values) and 4 as
Bicep (Azure Verified Modules), with parameter files per environment. CI then
runs `az deployment group what-if` on pull requests.

## 6. Network and access
* Everything except the frontend's ingress is private: PostgreSQL in the VNet;
  Redis, Key Vault, the registry (Premium) and storage through private
  endpoints. The API has internal ingress only. The worker has none.
* Operators administer through the dashboard (admin MFA required) and
  `az containerapp exec` (the `trading` CLI), authorized by Azure RBAC and
  recorded in the activity log. No SSH, no jump box with keys.
* Optional: Azure Front Door Premium with WAF managed rules and a rate limit in
  front of the frontend. This partly addresses SECURITY_REVIEW S4; per-user
  limits in the app are still open.

## 7. Backups and recovery
* PostgreSQL automated backups with point-in-time restore, plus the
  application's encrypted logical backup (`scripts/backup.sh`) on the Azure
  Files share. The logical backup restores to any PostgreSQL 16
  (`scripts/restore.sh`); run a restore drill monthly.
* Targets to validate with drills (not yet measured): RPO ≤ 24 h for the logical
  backup and ≤ 5 min with point-in-time restore; RTO ≤ 4 h.
* Key Vault keeps secret versions, and soft delete and purge protection are on.

## 8. Not done
* Nothing applied to a subscription; no Bicep; no deploy workflow; no load test
  on Azure (only `scripts/loadtest.py` locally).
* `sslmode=verify-full` not yet verified against the flexible server.
* No cost estimate.
