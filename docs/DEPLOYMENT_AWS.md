# AWS Deployment Design

**Status: design and templates only.** This has **not** been deployed to AWS.
The ECS task definitions (`deploy/aws/ecs/*.taskdef.json`) and environment
templates (`config/environments/*.env.example`) are checked by
`tests/unit/test_deploy_configs.py`: settings are valid, live trading is off,
and secrets come from Secrets Manager. They have not been applied to a real
account. No infrastructure-as-code (Terraform/CDK) exists yet. The resources
below are created by hand or by IaC you add.

The cloud is optional. Local development (`docker/docker-compose.yml`, SQLite or
local PostgreSQL) and the single-host production overlay
(`docker/docker-compose.prod.yml`) keep working unchanged.

**Deploying never enables live trading.** Every template pins `TRADING_MODE=paper`
and `LIVE_TRADING_ENABLED=false`. Staging refuses live mode in code
(`ENVIRONMENT=staging`). No template contains live keys or the confirmation
phrase. Going live is a separate, deliberate procedure (`RUNBOOK.md`, "Live
trading").

## 1. Topology

```
Internet ─▶ ALB (HTTPS, ACM cert, WAF) ─▶ ECS service "frontend" (Next.js, :3000)
                                               │  /api/* rewrite (Service Connect "api:8000")
                                               ▼
                                     ECS service "api" (FastAPI, :8000) ── private only
                                     ECS service "worker" (1 task)       ── private only
                                     ECS task  "migrate" (one-off, before each deploy)
                     private subnets ─▶ RDS PostgreSQL 16 (Multi-AZ, encrypted)
                                     ─▶ ElastiCache Redis 7 (TLS + AUTH)
                                     ─▶ S3 (backups, reports; SSE-KMS, versioned)
         NAT gateway / VPC endpoints ─▶ Alpaca, data providers, SES/SMTP, Secrets Manager, ECR, Logs
```

| Concern | AWS service | Notes |
|---|---|---|
| Containers | ECS on Fargate | Images from `docker/Dockerfile` and `docker/frontend.Dockerfile` in ECR (scan on push) |
| Database | RDS for PostgreSQL 16 | Multi-AZ in production; storage encryption (KMS); `rds.force_ssl=1`; automated backups 14–35 days; deletion protection |
| Cache / locks | ElastiCache for Redis 7 | In-transit TLS (`rediss://`) and AUTH token; `maxmemory-policy noeviction` (the leader lock must never be evicted) |
| Object storage | S3 | Encrypted backups (`scripts/backup.sh` output) and archived reports; Block Public Access; lifecycle to Glacier |
| Secrets | Secrets Manager | Names `ats/<env>/<setting>`; injected by ECS `secrets`; KMS key per environment |
| Logs | CloudWatch Logs | `/ats/<env>`, JSON logs (`LOG_JSON=true`); retention 90 days+ |
| Metrics / alerts | CloudWatch + Amazon Managed Prometheus (optional) | Scrape `/metrics` with `METRICS_TOKEN`; reuse `docker/monitoring` alert rules; SNS for paging |
| Errors | Sentry (optional) | `SENTRY_DSN` secret |
| E-mail | SES (SMTP interface) | `SMTP_*` settings; `SMTP_PASSWORD` secret |
| Edge | ALB + ACM + AWS WAF | Only the frontend is behind the ALB. The API has no public listener |
| CI/CD | GitHub Actions → ECR → ECS | OIDC role, no long-lived AWS keys in GitHub |

## 2. Database roles (closes SECURITY_REVIEW S1 in AWS)

The RDS master user is **not** used by the application.
1. The master user creates the schema owner `trading` (no superuser) and the database `trading`.
2. The `migrate` task connects as `trading` (`ats/<env>/owner_database_url`), runs
   `trading init-db`, then `trading grant-app-role` (because `APP_DATABASE_PASSWORD`
   is set). This creates `trading_app`: LOGIN, NOSUPERUSER, NOBYPASSRLS, row DML
   only, read-only `alembic_version`.
3. `api` and `worker` connect as `trading_app` (`ats/<env>/app_database_url`).
   Row-level security applies to it (`tests/integration/test_app_role.py`).

Use `?sslmode=require` at minimum. `sslmode=verify-full` with the RDS CA bundle
is better, but the bundle is not yet included in the image.

## 3. Secrets (Secrets Manager, `ats/<env>/…`)

| Secret | Used by |
|---|---|
| `owner_database_url` | migrate |
| `app_database_url`, `app_database_password` | api, worker / migrate |
| `redis_url` (contains the AUTH token) | api, worker |
| `jwt_secret`, `model_signing_key`, `credential_encryption_keys` | api, worker |
| `alpaca_paper_api_key_id`, `alpaca_paper_api_secret_key` | api, worker |
| `metrics_token`, `sentry_dsn`, `smtp_password` | api / worker |
| backup passphrase | backup job |

Live broker keys are **not** in this list. If an administrator later authorizes
live trading, the live keys are added as new secrets in that procedure, never as
part of a routine deploy. The ECS execution role may read only `ats/<env>/*`.
Task roles get no Secrets Manager access at all (secrets are injected at start).

## 4. Services

| Service | Desired | Deployment | Notes |
|---|---|---|---|
| `frontend` | 2+ | rolling | Built with `BACKEND_URL=http://api:8000` (Service Connect alias) |
| `api` | 2+ | rolling, health check `/ready` | Behind Service Connect only; `FORWARDED_ALLOW_IPS=*` because only the frontend reaches it |
| `worker` | **1** | `minimumHealthyPercent=0`, `maximumPercent=100` | Never two at once. The Redis leader lock also guards against overlap. Stop it to pause trading activity (positions keep their broker-side stops) |
| `migrate` | one-off | run before updating services; deploy aborts if it fails | Owner role |
| backup | scheduled task (EventBridge) | daily | `scripts/backup.sh` → S3; restore drill monthly (`scripts/restore.sh`) |

Containers run as non-root with read-only root filesystems, all capabilities
dropped, and a task-local `/tmp` volume.

## 5. Deployment pipeline

1. CI (`.github/workflows/ci.yml`) passes: lint, tests on SQLite and PostgreSQL,
   frontend build.
2. Build and push images tagged with the git SHA. ECR scan must show no critical
   findings.
3. **Staging:** register task definitions (substitute `<ENV>=staging`,
   `<IMAGE_TAG>`, `<ACCOUNT_ID>`, `<REGION>`), run `migrate`, update `api`,
   `frontend`, then `worker`. Smoke-test `/ready`, login with MFA, dashboard,
   `trading live validation`.
4. **Production:** a manual approval in the pipeline, then the same steps. The
   deploy does not touch trading mode, live authorization, kill switch or halts.
5. Rollback: redeploy the previous task definition revision. Migrations must be
   backward compatible for one release. A schema rollback is a restore
   (`RUNBOOK.md`, "Restore").

## 6. Network and access
- Private subnets for all tasks, RDS and Redis. Security groups allow ALB →
  frontend:3000, frontend → api:8000, api/worker → RDS:5432 and Redis:6379.
- Egress through NAT to Alpaca and data providers. VPC endpoints for ECR, Logs,
  Secrets Manager, S3.
- Operators administer through the dashboard (admin MFA required) and ECS Exec
  (`trading` CLI) with IAM, audited by CloudTrail. No SSH, no bastion with keys.
- AWS WAF managed rules plus a rate-based rule on the ALB. This partly addresses
  SECURITY_REVIEW S4; per-user limits in the app are still open.

## 7. Monitoring and alerting
- CloudWatch alarms: ALB 5xx, target health, RDS CPU/storage/connections,
  Redis memory, ECS task restarts, `worker` running count ≠ 1.
- Application alerts come from the app's own notifications (e-mail) and the
  Prometheus rules in `docker/monitoring/`: worker job failures, reconciliation
  discrepancies, kill switch, halts, model drift, stale data.
- Log metric filters on `level=ERROR` and on the audit event names
  `risk.emergency_procedure` and `live.authorized`.

## 8. Backups and recovery
- RDS automated backups and snapshots (point-in-time recovery), plus the
  application's encrypted logical backup to S3, which is portable off AWS.
- Targets to validate with drills (not yet measured): RPO ≤ 24 h for the logical
  backup and ≤ 5 min with RDS PITR; RTO ≤ 4 h.
- Secrets Manager values are versioned. `CREDENTIAL_ENCRYPTION_KEYS` loss makes
  stored per-organization broker keys and MFA seeds unreadable. Keep an offline,
  access-controlled copy.

## 9. Not done
- No IaC module, no applied deployment, no load test on AWS (only
  `scripts/loadtest.py` locally).
- No RDS CA bundle in the image (`verify-full`).
- No Amazon Managed Prometheus wiring; Alertmanager rules exist for compose only.
- Cost estimate not prepared.
