# LedgerGuard Ultrareview Findings (Pre-Launch Patch)

**Status (2026-12-16): all items are applied.** #1–#6, #8 and #10 are in the pre-launch patch commit (tests: `tests/test_prelaunch_batch.py`). #7 and #9 are in v0.1.1 (tests: `tests/test_dedup_and_partial_runs.py`), which also adds the read-only audit CLI, `scripts/audit.py`.

## Launch-Blocking Fixes (#1–#6 + #10 — execute Sun, Dec 20 before Dec 21–22 GitHub release)
1. **ledger_engine.py (projection):** Decide entitlement across all of a customer's subscriptions (`active`/`trialing` beats `canceled`) so canceling an old subscription during a plan switch never overwrites the new active plan with `free`.
2. **ledger_engine.py (projection):** Treat `past_due` (Stripe still retrying card) as still entitled (`active` access) on webhook projection so revocations never auto-apply without human approval.
3. **reconciler.py (approve):** Approving a `duplicate_subscription` flag should only mark the repair row `approved_applied` / acknowledged—never rewrite `local_entitlements` to the duplicate subscription's plan.
4. **reconciler.py (stale check):** Add `list_subscriptions(customer=...)` to `StripeClientProtocol` / `StripeHTTPClient` so `approve_repair()` checks *all* subscriptions for that customer before revoking (preventing false revocations when a customer resubscribed under a new `sub_id` whose webhook hasn't arrived yet).
5. **ledger_engine.py (signature):** Check *all* `v1=` signatures in `Stripe-Signature` (not just the last one) so zero-downtime webhook secret rotation never returns `401`.
6. **api.py (socket timeout):** Set a socket timeout on incoming HTTP connections so slow/idle connections on `POST /webhooks/stripe` cannot exhaust server threads.
10. **Git hygiene:** Remove the two tracked `.pyc` files from the root commit (`git rm --cached src/__pycache__/naive_handler.cpython-312.pyc tests/__pycache__/test_naive_failures.cpython-312-pytest-7.4.4.pyc`).

## Deferred to v0.1.1 (#7–#9)
7. Same-second subscription updates (`dedup_fingerprint` merging two distinct updates in the same second).
8. Unmapped historical canceled prices failing `/reconcile` (keep fail-fast on active subscriptions; log/skip unmapped canceled historical subscriptions).
9. Partial reconciliation runs not surfacing already-committed auto-restores/resolved rows if a later Stripe call fails mid-run.

## Added to Dec 20 Pre-Launch Patch (#8)
8. **stripe_adapter.py / reconciler.py / report.py (unmapped final prices):** Skip unmapped prices *only* on final statuses (`canceled`, `incomplete_expired`) while failing fast on all non-final statuses (`active`, `trialing`, `past_due`, `unpaid`, `paused`, `incomplete`). Keep the record with `plan=None` (do not drop it), apply the same rule in both `list_subscriptions` and `retrieve_subscription`, and surface skipped counts per unmapped price in the daily drift report.
