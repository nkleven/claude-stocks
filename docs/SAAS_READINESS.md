# SaaS Readiness

**Verdict: not ready to offer to customers.** The platform is built for one
operator trading their own paper account, with a tested foundation for tenants.
The technical, operational, legal and regulatory work below must be done before
any commercial offering. This document is not legal advice. Qualified securities
counsel must review the business model before any customer touches it.

## 1. What exists (verified by tests)

| Requirement | Status | Evidence |
|---|---|---|
| User accounts, RBAC | done | `users`, roles viewer/trader/admin, Argon2id, lockout, throttling |
| MFA, token revocation | done | TOTP, `token_version`, admin-MFA requirement in production |
| Organizations and memberships | done (foundation) | `organizations`, `memberships` (owner/admin/trader/viewer); `/api/v1/orgs` |
| Individual brokerage connections | done (storage) | `broker_connections`: encrypted per org; paper and live separated; write-only API |
| Per-organization risk settings | done (storage + validation) | `org_risk_settings`: overrides can only tighten platform limits |
| Usage tracking | done (recording) | `usage_events`, per-org totals |
| Subscription architecture | placeholder | `organizations.plan`, `subscription_status`, `billing_customer_ref` (for a future Stripe customer id). **No billing is built**, as requested |
| Tenant isolation | partial | service-level filtering + PostgreSQL RLS on the tenant tables (tested as a non-superuser role) |
| Audit history | done (global) | `audit_events` records every change, but is not yet partitioned by org |
| Administrative controls | done (platform level) | kill switch, halts, live gate, user admin, org admin |

## 2. What does not exist yet

The trading engine, worker, risk state, journal and reports run **one account
per deployment**. These are not tenant-scoped:
- `orders`, `trades`, `risk_decisions`, `signals`, `account_snapshots`,
  `risk_state`, `reconciliations`, `worker_runs`, `audit_events`,
  `scanner_runs`, `backtests`, `ml_models`, `notifications`;
- the single global leader lock and cycle lock.

The per-org broker connection is stored but **not yet used** to build a broker
adapter per tenant. Per-org risk overrides are validated but **not yet applied**
by the trading loop.

## 3. Technical work before a second customer

1. **Tenant-scope the trading data.** Add `org_id` (NOT NULL, FK) to every table
   in §2. Backfill the existing operator as organization 1. Add composite
   indexes `(org_id, …)` and RLS policies like those in migration 0011.
2. **Per-tenant execution.** Build one `TradingService` per org, with that org's
   broker adapter (from `OrganizationService.broker_credentials`) and its
   effective `RiskConfig` (`validate_overrides`). Use per-org leader and cycle
   locks and a per-org worker scheduler (queue partitioned by org). Keep the
   risk engine itself unchanged: it is pure.
3. **Database role separation.** The production compose overlay and the Azure
   plan already run the app as `trading_app` (no superuser, no BYPASSRLS;
   SECURITY_REVIEW S1). Still to do: set `scope()` on every session through a
   session factory, not ad hoc, and add a test that fails when a query runs
   without a tenant context.
4. **Per-tenant live gate.** Live authorization, track record and paper
   validation must be evaluated per organization. One tenant's authorization
   must never enable another's.
5. **Per-tenant notifications.** Recipients per org; no cross-tenant
   de-duplication keys.
6. **Data licensing.** Market-data redistribution to customers usually needs a
   different license from personal use (Alpaca, Polygon and exchange fees for
   non-professional versus professional subscribers). Each customer may need
   their own data entitlement.
7. **Quotas and abuse controls.** API rate limits per org (SECURITY_REVIEW S4),
   job quotas from `usage_events`, and limits on backtest and training
   compute.
8. **Billing (when requested).** Stripe Customer per org
   (`billing_customer_ref`), webhook-driven `subscription_status`, and
   entitlements by `plan`. Never block risk-reducing actions (exits, kill
   switch) for billing reasons.
9. **Data lifecycle.** Per-tenant export and deletion, retention policies,
   backups with per-tenant restore, encryption key per tenant (optional).
10. **Frontend.** An organization switcher, per-org pages, and a broker-connection
    form that never echoes secrets.

## 4. Operational requirements
- 24/7 on-call for market hours, with incident response for stuck orders and
  data outages. The emergency procedure (RISK_POLICY §6) must notify the
  customer, not only the operator.
- Status page and customer communication.
- SOC 2 Type II (or equivalent) is likely expected by customers handling
  brokerage access.
- An external penetration test and a threat model.
- Disaster recovery targets (RPO/RTO) tested by restore drills.

## 5. Regulatory and legal (to be determined by counsel)

Offering automated trading software that places orders in customers' accounts
is **not assumed to be exempt** from securities regulation. Questions to resolve
before launch include:
- **Investment adviser status** (US: Investment Advisers Act of 1940 and state
  rules). Software that selects trades for customers and executes them may
  constitute investment advice for compensation. The publisher's exclusion
  generally does not cover personalized, automated execution. Registration
  with the SEC or states, or an exemption, must be analysed.
- **Broker-dealer status.** Handling customer orders, routing, or being paid per
  transaction can implicate broker-dealer registration (Exchange Act §15).
  Integration through the customer's own broker API with the customer's own
  credentials is one model; its regulatory treatment needs counsel's view.
- **Commodity/futures**: not applicable today (equities only). Adding futures or
  crypto changes the analysis (CFTC/NFA, state money-transmission).
- **Marketing rules.** Performance advertising rules (SEC Marketing Rule)
  restrict hypothetical and backtested performance claims. This repository
  makes no performance claims. Backtested, simulated, paper and live results
  must stay separated and labelled in any customer material.
- **Broker terms of service.** Alpaca's and other brokers' API terms govern
  third-party platforms acting for customers. Partner or OAuth programs may be
  required instead of customer-supplied keys.
- **Privacy and data protection.** GLBA (US financial data), CCPA/CPRA, and GDPR
  for EU users; a data-processing agreement; breach notification.
- **Consumer protection and suitability.** Disclosures that automated trading can
  lose money and that past or paper results do not predict future results;
  suitability or appropriateness checks where required.
- **Recordkeeping.** If registration applies, books-and-records rules (e.g. SEC
  Rule 204-2) require retention periods for communications and trade records.
  The audit log is a starting point, not a compliant archive.
- **Licensing of the software itself.** Dependency licenses (all permissive in
  `pyproject.toml` and `package.json` at review time; re-check before
  distribution) and the market-data licenses above.

## 6. Recommendation
Keep the platform single-operator until the paper-validation program
(`PAPER_TRADING_VALIDATION.md`) passes and §3 items 1–5 are complete, and until
counsel has decided the regulatory model.
