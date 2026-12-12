# Integration Control Tower (Odoo 17)

Monitor, reconcile and recover every critical integration in Odoo.

| Addon | Purpose | Depends on |
|---|---|---|
| `vax_ict_core` | Registry, events, transactions, job queue, reconciliation, incidents, alerts, audit, dashboard, security | base, mail, web |
| `vax_ict_shopify` | Shopify orders and refunds (Admin GraphQL API, signed webhooks) | vax_ict_core, sale_management, product |
| `vax_ict_stripe` | Stripe payments, refunds, disputes, payouts (REST API, signed webhooks) | vax_ict_core, account, payment |

The core installs alone on Community and Enterprise and has no Enterprise dependency.

## Install

1. Python libraries: `cryptography` and `requests` (both ship with Odoo's requirements).
2. Generate an encryption key and put it in the Odoo configuration file (never in the database):

   ```
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   ```ini
   [options]
   ict_encryption_key = <the key>
   ```
   The environment variable `ODOO_ICT_ENCRYPTION_KEY` works too. Back the key up: without it stored credentials cannot be read.
3. Restart Odoo, then install **Integration Control Tower** and the connectors you need.
4. Run at least one cron worker (`max_cron_threads >= 1`); jobs, schedules, health and retention run from crons.
5. Set `web.base.url` to the public HTTPS address: webhook URLs are built from it.

## Upgrade

`odoo-bin -u vax_ict_core,vax_ict_shopify,vax_ict_stripe -d <db> --stop-after-init`

## Roles

| Capability | Viewer | Operator | Manager | Administrator |
|---|---|---|---|---|
| Dashboard, transactions, sanitized events | yes | yes | yes | yes |
| Retry eligible transaction | no | yes | yes | yes |
| Replay | no | needs manager approval | yes | yes |
| Resolve / ignore discrepancy | no | yes | yes | yes |
| Incidents | read | own or unassigned | all | all |
| Configure integrations, mappings, schedules, alerts | no | no | yes | yes |
| Credentials | no | no | test environment only | yes |
| Raw payloads, webhook URL rotation, settings | no | no | no | yes |
| Delete audit history | no | no | no | no |

Every company-owned record is isolated by company record rules.

## Shopify setup

1. Create a custom app on the store (or use your installed app) with scopes `read_orders`, `read_customers`, `read_products`.
2. Integrations > New > connector **Shopify**: shop domain `my-store.myshopify.com`.
3. Set credentials: Admin API access token (`shpat_…`) and the app's client secret (webhook signing).
4. Test connection, Activate, then **Register webhooks in Shopify** (needs an HTTPS `web.base.url`).
5. Products are matched by SKU = Odoo internal reference. Missing SKUs dead-letter with a clear message; create or map the product and retry.

API version is pinned per integration (default `2025-07`). Upgrade it deliberately after testing.

## Stripe setup

1. Create a restricted key with read access to PaymentIntents, Charges, Refunds, Disputes, Payouts, Balance and Events.
2. Integrations > New > connector **Stripe**; environment must match the key (test keys for Test).
3. In Stripe > Developers > Webhooks add the integration's webhook URL and the events listed on the Webhooks tab; paste the signing secret (`whsec_…`).
4. On the Stripe tab choose the Odoo payment providers to reconcile against.

Nothing is posted to accounting. Gross, fee, net and payouts stay separate (Operations > Stripe records).

## How processing works

Webhook → size check → signature check (raw body) → event stored (duplicates counted, not re-queued) → 200.
The job worker (cron, `SELECT … FOR UPDATE SKIP LOCKED`) then runs the connector. Retryable errors back off exponentially with jitter up to the attempt limit; authentication, authorization, validation and business-conflict errors dead-letter at once and raise an incident. Jobs stuck more than 15 minutes on a killed worker are put back.

## Tests

```
odoo-bin -c <conf> -d <db> -u vax_ict_core,vax_ict_shopify,vax_ict_stripe \
  --test-tags /vax_ict_core,/vax_ict_shopify,/vax_ict_stripe --stop-after-init
```
Provider APIs are mocked; no network is used. The dashboard tours need Chrome and the `websocket-client` package.

## Known limitations (v1)

- Shopify webhook registration uses `callbackUrl`, deprecated in recent Admin API versions; verify against your pinned version.
- Shopify lines are imported with Shopify's prices and without Odoo taxes; tax, shipping and order discounts become separate lines so totals match. Product and customer sync from Shopify is not included.
- Stripe reconciliation compares payment intents and refunds with Odoo payment transactions by creation date; payments near the period edges can show as missing on one side. Payout-to-bank reconciliation is not automated.
- Reconciliation reads at most 2,000 records per type and run; a run that hits the cap is marked Partial.
- Incident notifications: Odoo activities and email only.
- One webhook URL per integration; rotating it requires updating the provider.
- Screenshots and demo video for the App Store are not included.
