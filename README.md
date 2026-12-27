# LedgerGuard

**Your app's idea of who is paying drifts away from Stripe's. LedgerGuard finds the drift, prices it in MRR, and repairs it safely.**

Most SaaS apps keep entitlements in sync with Stripe by applying each webhook's payload as it arrives. That approach fails silently in three common ways:

| # | Failure | What happens | Cost |
|---|---|---|---|
| 1 | **Out-of-order delivery** | A customer subscribes to Pro, then downgrades to Basic. Stripe delivers `subscription.updated → basic` *before* `subscription.created → pro`. The naive handler ends on Pro. | Pro features for a Basic price: **$70/mo per customer** |
| 2 | **Endpoint outage** | Your webhook endpoint is down (deploy, expired cert, crash). Customers cancel, and the `subscription.deleted` events never land. | **Ghost access**: paid features with nothing billed, forever. $99/mo per Pro customer |
| 3 | **Expired idempotency key** | Checkout times out, the client retries `create subscription` after the idempotency key expired, and Stripe bills **two** subscriptions. | Double billing → refunds, chargebacks, churn. $99/mo per duplicate |

None of these raise an error. You find out from a customer complaint or a finance audit, months later.

```
$ python3 scripts/demo.py
...
  Scenario                           Naive handler                                LedgerGuard
  Out-of-order downgrade             $70.00/mo (Pro granted, Basic billed)        $0: converged on webhook
  Endpoint outage (ghost access)     $198.00/mo (access with nothing billed)      $0: detected, priced, revoked on approval
  Duplicate subscription             $99.00/mo (double-billed, chargeback risk)   flagged before the next invoice
```

## How it works: two independent loops

```
 LOOP 1: real time. Each webhook is a hint, never the truth.
 ─────────────────────────────────────────────────────────────────────────────────────────
  Stripe ──webhook──▶ POST /webhooks/stripe
                          │ 1. verify Stripe-Signature (HMAC-SHA256)            → 401 if bad
                          │ 2. insert into webhook_inbox, dedup on event_id
                          │    AND object:type:created:payload (Stripe's twins) → duplicate_ignored
                          │    (unless the earlier projection failed: then it is retried)
                          ▼
                    per-customer lock ──▶ retrieve_subscription() from the Stripe API
                          │                (the payload snapshot is ignored, so order no longer matters)
                          ▼
                    local_entitlements  (plan, status, mrr_cents)

 LOOP 2: reconciliation. Catches whatever Loop 1 never saw.
 ─────────────────────────────────────────────────────────────────────────────────────────
  POST /reconcile ──▶ list_subscriptions() snapshot ──▶ diff against local_entitlements
                          │  each candidate is re-read from Stripe under the SAME per-customer lock
                          ▼
                    repair_queue ──▶ MRR drift report (Markdown + JSON)
                          │
          locked_out_payer ─────────────▶ auto_applied   (safe: restores access a customer pays for)
          ghost_access / plan_mismatch ─▶ pending_approval
          duplicate_subscription ───────▶ pending_approval
                          │
  POST /repairs/{id}/approve ──▶ re-check Stripe ──▶ approved_applied
                                                └──▶ aborted_stale  (customer changed since detection)
```

Loop 1 fixes failure 1 as it happens. Loop 2 catches failures 2 and 3, along with anything else Loop 1 missed: dropped events, bugs, manual edits in the Stripe dashboard.

### Safety rules

- **Revocations never auto-apply.** Removing access from someone who is actually paying is the worst mistake a billing system can make. `ghost_access` repairs wait in `repair_queue` as `pending_approval`. Only `locked_out_payer` restores, which give access to a confirmed payer, are applied automatically.
- **Approval re-checks Stripe first.** If the customer reactivated or resubscribed between detection and approval, the repair becomes `aborted_stale` and changes nothing.
- **Reconciliation shares the webhook lock.** Detection, queueing and applying all hold the same per-customer `threading.Lock` as webhook projection. For this reason reconciliation runs **inside the API process** (`POST /reconcile`), not as a separate cron job.
- **Fail fast, never guess.** A Stripe 429, 5xx or network error aborts the request with `502`. If reconciliation dies partway, the `502` body's `partial` lists the restores and resolved repairs it had already committed, and the same list is logged. A price that can't be mapped to a plan is an error too, with one exception: a subscription in a final status (`canceled`, `incomplete_expired`) on a retired price is kept with `plan: None` and counted under "Skipped subscriptions" in the drift report, because it grants no access. LedgerGuard never books $0 MRR silently or skips records after a partial API failure.
- **One pending repair per (customer, drift type).** Re-running reconciliation updates the existing pending row instead of adding duplicates. If the drift goes away on its own, the row is closed as `resolved`.

## Quickstart (zero dependencies)

Requires Python 3.10+ and nothing else: stdlib `sqlite3`, `http.server` and `urllib`. It runs in well under 100 MB of RAM. The only extra package is `pytest`, for running the tests.

```bash
python3 -m pytest -q          # 164 tests
python3 scripts/demo.py       # side-by-side demo, simulated Stripe, no network or API key
```

### Read-only audit (one command, nothing installed)

Runs one reconciliation against a live Stripe account and prints the Markdown MRR drift report: ghost-access leak, locked-out payers, plan mismatches, duplicate subscriptions. It only sends `GET` requests to Stripe, keeps its working database in a temporary directory that is deleted afterwards, and auto-applies nothing. A restricted key (`rk_...`) with **`Subscriptions: Read` only** is all it needs; prefer the env var over `--stripe-key`.

**30-second check for duplicate subscriptions** (zero prep, no CSV):

```bash
STRIPE_API_KEY=rk_live_... python3 scripts/audit.py
```

*(If your Stripe prices don't set `lookup_key` or `metadata.plan` to `free`/`basic`/`pro`, add `--price-map price_...=pro`.)*

**Full entitlement drift** (ghost access, locked-out payers, plan mismatches, duplicates), using your app's entitlements CSV:

```bash
export STRIPE_API_KEY=rk_live_...

python3 scripts/audit.py --local-csv entitlements.csv --plan-price basic=19 --plan-price pro=79 --out-dir audit/
```

`entitlements.csv` is an export of who your app thinks is paying:

```csv
customer_id,subscription_id,plan,status
cus_P1x2,sub_1Qa9,pro,active
cus_P1x3,,free,canceled
```

- **List every customer with a Stripe subscription, past or present.** A paying Stripe customer missing from the CSV shows up as `locked_out_payer`. A customer with paid access in the CSV but no live Stripe subscription (comped or internal accounts included) shows up as `ghost_access`.
- `customer_id` and `subscription_id` are Stripe's ids (`cus_…`, `sub_…`), not your app's internal ids. `subscription_id` may be empty.
- `plan` is `free`, `basic` or `pro`. `status` must be one of Stripe's subscription statuses: `active`, `trialing` and `past_due` mean the customer has access; `canceled`, `unpaid`, `incomplete`, `incomplete_expired` and `paused` mean they don't.
- Prices whose lookup key or `metadata.plan` isn't a plan name need a mapping: `--price-map price_1Qa9xYz=pro`, repeatable.
- Without `--local-csv` the audit is **Stripe-only**: it seeds local state from Stripe and reports only duplicate subscriptions and skipped prices.
- **Set your real plan prices with `--plan-price PLAN=DOLLARS`** (monthly, repeatable, e.g. `--plan-price pro=79`; defaults are Basic $29, Pro $99). The CSV has no prices, so this is what prices your app-side rows, and therefore the ghost-access leak. Leave out the `$` (in bash, an unquoted `pro=$79` reaches the audit as `pro=9`); the prices in use are printed to stderr before the report.
- Stripe subscriptions are priced at what they actually bill: the price's USD `unit_amount` × quantity, converted to a month (yearly ÷ 12, `interval_count` respected). Tiered or metered prices, other currencies and one-time prices fall back to the plan price.
- Exit status: `0` report printed, `1` Stripe API error, `2` bad flags, CSV or missing key. `--out-dir` also writes `drift-report-YYYY-MM-DD.{md,json}`.

### Run the HTTP server

```bash
export STRIPE_API_KEY=sk_live_...            # a restricted key with Subscriptions: Read only is enough
export STRIPE_WEBHOOK_SECRET=whsec_...       # from the Stripe webhook endpoint settings
export LEDGERGUARD_ADMIN_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")

python3 -m src.api --db ledger.db --host 127.0.0.1 --port 8080 --report-dir reports/
```

In Stripe, point a webhook endpoint at `https://<your-host>/webhooks/stripe` and subscribe it to the `customer.subscription.*` events. Other event types are acknowledged with `200` and ignored.

| Route | Auth | Returns |
|---|---|---|
| `GET /health` | none | `{"status": "ok"}` |
| `POST /webhooks/stripe` | `Stripe-Signature` | `200 {"result": "projected" \| "duplicate_ignored" \| "ignored_event_type"}`, `401` bad signature, `400` malformed event, `502` Stripe API failure |
| `POST /reconcile` | admin | `{"report": {...}, "markdown": "..."}`. Optional body: `{"auto_restore_payers": false}`. `502 {"error", "partial"}` if Stripe fails mid-run |
| `POST /repairs/{repair_id}/approve` | admin | the updated `repair_queue` row (`approved_applied`, `aborted_stale`, …), `404` if unknown |
| `GET /entitlements/{customer_id}` | admin | the `local_entitlements` row, `404` if none |

Admin routes require `Authorization: Bearer $LEDGERGUARD_ADMIN_TOKEN`. If no token is set they are open, so bind to `127.0.0.1` only.

```bash
# Daily reconciliation (from cron or any scheduler). The report is also written to reports/drift-report-YYYY-MM-DD.{md,json}
curl -s -X POST -H "Authorization: Bearer $LEDGERGUARD_ADMIN_TOKEN" localhost:8080/reconcile | python3 -m json.tool

# Approve a revocation after reviewing it
curl -s -X POST -H "Authorization: Bearer $LEDGERGUARD_ADMIN_TOKEN" localhost:8080/repairs/1/approve

# Check what a customer is entitled to
curl -s -H "Authorization: Bearer $LEDGERGUARD_ADMIN_TOKEN" localhost:8080/entitlements/cus_123
```

### Mapping Stripe prices to plans

Plans are `free`, `basic` and `pro` (`PLAN_MRR` in `src/ledger_engine.py`). Each subscription's first price is mapped to a plan by checking, in order: an explicit `price_to_plan={"price_123": "pro"}` passed to `StripeHTTPClient`, then the price's **lookup key**, then `metadata.plan`. A price that matches none of these raises an error.

Monthly amounts come from Stripe where possible: a USD `unit_amount` on a recurring price, times the item's quantity, normalized to a month. Everything else is priced from the plan price table, which defaults to `PLAN_MRR` and can be overridden with `LedgerGuardEngine(..., plan_mrr_cents={"basic": 1900, "pro": 7900})`. The reconciler reads the same table from the engine.

## Repair lifecycle

| Status | Meaning |
|---|---|
| `pending_approval` | Detected and priced; waiting for a human |
| `auto_applied` | Safe payer restore, applied during reconciliation |
| `approved_applied` | Approved, re-checked against Stripe, applied |
| `aborted_stale` | Approved, but Stripe changed since detection, so nothing was applied |
| `resolved` | The drift disappeared before anyone approved it |

## Project layout

```
src/naive_handler.py      the naive baseline that reproduces all three failures
src/ledger_engine.py      Loop 1: signed inbox, dedup, fetch-on-receipt projection
src/reconciler.py         Loop 2: drift detection, pricing, gated repair queue
src/report.py             daily MRR drift report (Markdown + JSON)
src/stripe_adapter.py     stdlib Stripe client with pagination
src/api.py                stdlib HTTP server
scripts/demo.py           one-command terminal demo
scripts/audit.py          read-only drift audit against a live Stripe account
tests/                    failure reproductions + both loops + report, adapter, API
```

## Known limits

- Locks are per process, so run **one** API process per ledger database.
- `past_due` (Stripe is still retrying payment) counts as still entitled: webhooks keep access and the reconciler does not flag it. If Stripe later cancels and that webhook is lost, the customer shows up as `ghost_access` and the revocation waits for approval.
- One plan per subscription. Additional subscription items (add-ons) are not priced.

## Working with us: Silent Failure Audit

**$149 one-time Silent Failure Audit.** Offer details: https://sahil-portfolio-14d.pages.dev/#silent-failure-audit

Pay: https://wise.com/pay/r/13sEZQwK3deKoxU

After paying, email your read-only GitHub repo link and Stripe read-only access (plus optional scrubbed non-PII status CSV) to `swainsahil079@gmail.com` to start the 48-hour clock.

You can also run the read-only check locally yourself, or share `Subscriptions: Read` access (plus a scrubbed, non-PII status CSV for ghost-access/locked-out checks). We deliver the report within 48 hours and walk through it async or in a 15-minute review call. We can also quote a fixed-price fix PR.

## Working with us: retainers

| | **Watch**: $250/mo | **Guard**: $500/mo |
|---|---|---|
| LedgerGuard installed against your Stripe account | ✓ | ✓ |
| Daily reconciliation + MRR drift report | ✓ | ✓ |
| We read every daily report and notify you when drift or a ghost-access leak appears | ✓ | ✓ |
| Your team reviews and approves repairs | ✓ | |
| We review every pending repair and approve or escalate it within one business day | | ✓ |
| Duplicate subscriptions handled in Stripe before the next invoice | | ✓ |
| Price-to-plan mapping kept current as you launch plans | | ✓ |
| Monthly leak-recovered summary for finance | | ✓ |

**Watch** gives you visibility: you see every dollar of drift, and your team decides what to do. **Guard** is done-for-you: we own the repair queue, so revenue leaks are closed and nothing destructive happens without a human checking Stripe first.
