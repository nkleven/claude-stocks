# Security Review

Review date: 2026-12-07. Scope: the backend API, worker, database, secrets
handling, the Docker deployment and the new multi-tenant tables. Method: code
reading and automated tests. **No external penetration test has been done.**
Items marked *open* are known gaps, not oversights.

## 1. Controls in place (verified by tests)

| Area | Control | Where | Tests |
|---|---|---|---|
| Authentication | Argon2id password hashing; strength rules; constant-time unknown-user path; account lock after 10 failures; per-IP and per-user login throttling | `api/routers/auth.py`, `core/security.py`, `api/throttle.py` | `tests/api/test_api.py` |
| Tokens | Short-lived HS256 JWT (60 min default), issuer and required claims checked; role read from the DB on every request | `core/security.py`, `api/deps.py` | existing auth tests |
| Token revocation | Per-user `token_version` in every token: `POST /auth/logout-all`, enabling or disabling MFA, and an admin MFA reset revoke all of a user's tokens; `POST /auth/logout` revokes one token by id in the shared cache until it expires | `api/deps.py`, `api/routers/auth.py` | `tests/api/test_mfa_api.py` |
| MFA | TOTP (RFC 6238; tested against the RFC vectors); encrypted seed; used codes refused; ±1 step skew; unreadable seed fails closed; ten random 96-bit, user-bound hashed recovery codes, atomically consumed once; audited rotation and admin reset | `core/totp.py`, `core/recovery_codes.py`, `api/routers/auth.py` | `tests/unit/test_security_phase12.py`, `tests/api/test_mfa_api.py`, `tests/api/test_browser_security.py` |
| Admin MFA | `REQUIRE_ADMIN_MFA=true` (mandatory in production) makes every admin endpoint require an MFA session: halt reset, kill-switch release, model approval and promotion, live authorization, user administration | `api/deps.py` | `test_admin_actions_require_an_mfa_session_when_configured` |
| RBAC | viewer < trader < admin; per-organization roles owner/admin/trader/viewer | `core/enums.py`, `tenancy/service.py` | API role tests, `tests/integration/test_tenancy.py` |
| Secret storage | Fernet vault with key rotation (MultiFernet). Each ciphertext is bound to a purpose (org, broker, environment, field), so a value copied to another row or tenant does not decrypt | `core/vault.py` | `test_vault_round_trip_purpose_binding_and_rotation`, `test_credentials_are_encrypted_write_only_and_separated` |
| Broker credentials | Platform keys come only from environment variables or secret files. Per-org keys are write-only through the API (responses carry a fingerprint, never the key); paper and live keys are stored separately; live keys are unusable without the live gate | `core/config.py`, `tenancy/service.py`, `api/routers/orgs.py` | `tests/api/test_orgs_api.py` |
| Secrets in logs | Every configured secret is registered for redaction in logs and error messages | `core/logging.py` | existing tests |
| Secrets in the repository | Test scans tracked files for credential-shaped strings and tracked `.env`/key files | `tests/unit/test_no_secrets_in_repo.py` | itself |
| Tenant isolation | Service-level `org_id` filtering after a membership check. Another tenant's resources answer **404**, so they cannot be probed. PostgreSQL row-level security (FORCE) on all tenant tables, keyed on `app.org_id`/`app.user_id`/`app.platform_admin` | `tenancy/service.py`, migration 0011 | `test_tenants_cannot_see_or_touch_each_other`, `test_row_level_security_hides_other_tenants_in_the_database` (runs as a non-superuser role) |
| Trading safety | The risk engine is pure; the gateway accepts only HMAC-sealed approvals; architecture tests forbid strategy, AI, scanner and regime code from reaching brokers or risk controls; live trading needs environment gates plus an admin authorization voided by any config change | `risk/`, `execution/`, `tests/unit/test_architecture.py` | existing and new tests |
| Model artifacts | HMAC-signed; an unsigned or mismatching artifact is never deserialized; xgboost version pinned per artifact | `ai/artifacts.py` | existing tests |
| Audit | Every login, MFA change, control change, order, decision, organization and credential change is in `audit_events` | across services | existing and new tests |
| API protection | CORS allow-list; request IDs; error responses carry no stack traces; the dashboard sets a CSP (`frontend/next.config.ts`, `frontend/src/proxy.ts`) and Caddy adds HSTS; the API is not published in production (only via the dashboard proxy); `/metrics` needs a token | `api/app.py`, `frontend/next.config.ts`, `docker/Caddyfile`, `docker/docker-compose.prod.yml` | existing tests |
| Containers | Non-root, read-only root filesystem, `no-new-privileges`, all capabilities dropped, memory limits | `docker/docker-compose.prod.yml` | not automated |
| Backups | Encrypted (`backup_passphrase`) scheduled `pg_dump` with a restore check | `docker/backup.Dockerfile`, `scripts/backup.sh`, `scripts/restore.sh` | `tests/integration/test_backup.py` (PostgreSQL) |
| Error monitoring | Sentry hook (optional), Prometheus metrics, Alertmanager rules | `backend/monitoring.py`, `docker/monitoring` | not delivered end-to-end here |

## 2. Findings

| # | Severity | Finding | Status |
|---|---|---|---|
| S1 | High | The compose stack connected to PostgreSQL as the user the `postgres` image creates, which is a **superuser** and therefore **bypasses row-level security**. | **Fixed in configuration.** `trading grant-app-role` (`backend/database/roles.py`) creates a role without SUPERUSER or BYPASSRLS that has row access only. The `migrate` service runs it as the owner, and `docker-compose.prod.yml` connects api and worker as that role (`APP_DATABASE_PASSWORD` is required). `tests/integration/test_app_role.py` proves RLS applies and DDL is refused. The local development compose still uses the owner. Existing deployments must set `APP_DATABASE_PASSWORD` and rerun `migrate`. |
| S2 | Medium | Only the new tenant tables carry `org_id`. Trading tables (orders, trades, decisions, signals, snapshots, risk state) are still **single-account**. A multi-customer deployment would share them. | **Open.** Tracked in `SAAS_READINESS.md` §3. Do not onboard a second customer before this is done. |
| S3 | Medium | JWT in browser storage (dashboard) is exposed to XSS, although the CSP reduces the risk. | **Fixed in the browser client/API.** Host-only, Secure, httpOnly, SameSite=Strict session cookies; HMAC session-bound CSRF headers on mutations; same-origin login; JavaScript sees metadata only. Programmatic bearer clients remain supported. Migration 0020 revokes old tokens. Cookies do not make an XSS-compromised page safe. |
| S4 | Medium | Rate limiting covers login only; other endpoints rely on authentication and the small user base. | **Fixed.** Atomic shared fixed-window limits per client IP and authenticated user; 429/Retry-After; health/readiness/metrics excluded. Cache failure is logged and marked and uses stricter per-process aggregate budgets, not unlimited access. Kill-switch activation has separate bounded quotas. See SETUP.md for proxy trust and replica limitations. |
| S5 | Low | MFA recovery codes are not implemented; a lost authenticator needs an administrator reset (audited). | **Fixed.** Ten one-use codes shown once, only user-bound hashes stored; password required; concurrent use has one winner. Rotation, disable and admin reset invalidate previous codes; credential failures are audited and lock after ten. The setup wizard supports real enrollment, required-admin-MFA policy and recovery-code acknowledgement without browser storage. |
| S6 | Low | No dependency vulnerability scanning in CI (`pip-audit`, `npm audit`). | **Implemented.** CI runs pip-audit (excluding the local editable project) and npm audit at high severity; weekly Dependabot covers pip/npm/actions. Both scans ran clean locally. Hosted CI execution is not claimed. |
| S7 | Low | Development defaults (ephemeral JWT, model and vault keys) were refused only in production. | **Fixed.** `ENVIRONMENT=staging` applies the same key and admin-MFA checks and also refuses `TRADING_MODE=live` (`test_staging_is_hardened_like_production_and_paper_only`). |
| S8 | Info | No external penetration test or threat-model workshop. | Open; required before commercial use. |

Fixed in this review:
- No token revocation. Added `token_version`.
- No MFA. Added TOTP and an admin-MFA requirement in production.
- No encrypted credential store. Added the vault.
- Halts not cancelling resting entries. Fixed; see `RISK_POLICY.md`.
- Application connecting as a database superuser (S1). Fixed in the production configuration.
- Staging accepting development keys (S7).
- Browser credential exposure, API-wide throttling, MFA recovery and automated
  dependency checks (S3-S6), in the paper-autopilot security layer. Migration
  0020 deliberately preserves token revocation when downgraded.

## 3. Secret inventory

| Secret | Holder | Rotation |
|---|---|---|
| `JWT_SECRET` | env / secret manager | Rotate and restart. All sessions end. |
| `MODEL_SIGNING_KEY` | env / secret manager | Rotating it makes stored models unloadable. Retrain or re-sign. |
| `CREDENTIAL_ENCRYPTION_KEYS` | env / secret manager | Prepend a new key, re-encrypt (`Vault.rotate`), then drop the old key. |
| Broker keys (platform) | env / secret files | Rotate at the broker, then update the env. Paper and live keys are separate. |
| Broker keys (per org) | DB, encrypted | Re-enter through `PUT /orgs/{id}/broker-connections`; revoke with `DELETE`. |
| `POSTGRES_PASSWORD`, SMTP, metrics token, backup passphrase | env / secret files | Per the provider's process. Keep a copy of the backup passphrase off-host. |

## 4. Recovery procedures
See `RUNBOOK.md`:
- lost administrator MFA;
- key compromise;
- database restore;
- broker credential compromise;
- emergency stop.
