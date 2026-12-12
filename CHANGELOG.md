# Changelog

## 20.0.1.0.0 (2026-12-12)

Port to Odoo 20. Same features as 19.0.1.0.0.

- Access rights and record rules merged into `ir.access` (`security/ir.access.csv`).
- Dashboard moved to Owl 3 (`proxy`, signal refs, `this.` in templates).
- System parameters read with the typed `get_str` / `get_int` API.

## 19.0.1.0.0 (2026-12-11)

First release.

- Core: integration registry, encrypted credentials, signed webhook ingestion, transactions and attempts, database job queue with backoff, stale-lock recovery and dead-letter, manual retry and replay with approval, reconciliation engine, incidents with deduplication, alert rules, append-only audit, retention, dashboard, four roles and company isolation.
- Shopify: order and refund import, cancellation and conflict policies, backfill, reconciliation.
- Stripe: payment, refund, dispute and payout records with fees and net, matching to Odoo payment transactions, backfill from events, reconciliation.
