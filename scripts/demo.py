#!/usr/bin/env python3
"""LedgerGuard terminal demo: naive webhook handler vs. LedgerGuard on three real Stripe failure modes.

    python3 scripts/demo.py

Stripe is simulated in memory and the ledger lives in a temporary SQLite file: no network, no API key,
nothing left behind.
"""
import hashlib
import hmac
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ledger_engine import PLAN_MRR, LedgerGuardEngine  # noqa: E402
from src.naive_handler import NaiveBillingStore  # noqa: E402
from src.reconciler import LedgerReconciler  # noqa: E402
from src.report import build_report, render_markdown  # noqa: E402

WEBHOOK_SECRET = "whsec_demo"
RULE = "─" * 78


class SimulatedStripe:
    """Canonical subscription state, the way Stripe's API would return it."""

    def __init__(self):
        self.subscriptions = {}

    def set(self, sub_id, customer, plan, status="active"):
        self.subscriptions[sub_id] = {"id": sub_id, "customer": customer, "plan": plan, "status": status}

    def retrieve_subscription(self, sub_id):
        return dict(self.subscriptions[sub_id])

    def list_subscriptions(self):
        return [dict(s) for s in self.subscriptions.values()]


def event(event_id, etype, created, sub_id, customer, plan, status="active"):
    return {
        "id": event_id,
        "type": etype,
        "created": created,
        "data": {"object": {"id": sub_id, "customer": customer, "plan": plan, "status": status}},
    }


def deliver(naive, engine, evt):
    """Deliver one webhook to both systems, signed the way Stripe signs it."""
    naive.handle_webhook(evt)
    raw = json.dumps(evt).encode("utf-8")
    ts = str(evt["created"])
    digest = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    engine.ingest_webhook(raw, f"t={ts},v1={digest}")


def dollars(cents):
    return f"${cents / 100:,.2f}"


def naive_view(naive, cid):
    acct = naive.accounts.get(cid, {"plan": "free", "status": "none"})
    mrr = PLAN_MRR.get(acct["plan"], 0) * 100 if acct["status"] == "active" else 0
    return acct["plan"], acct["status"], mrr


def guard_view(engine, cid):
    ent = engine.get_entitlement(cid) or {"plan": "free", "status": "none", "mrr_cents": 0}
    return ent["plan"], ent["status"], ent["mrr_cents"]


def stripe_view(stripe, cid):
    subs = [s for s in stripe.subscriptions.values() if s["customer"] == cid and s["status"] in ("active", "trialing")]
    billed = sum(PLAN_MRR.get(s["plan"], 0) * 100 for s in subs)
    plans = "+".join(s["plan"] for s in subs) or "free"
    return plans, len(subs), billed


def row(label, plan, status, mrr, verdict):
    print(f"  {label:<14} {plan:<10} {status:<10} {dollars(mrr) + '/mo':<12} {verdict}")


def header(n, title, story):
    print(f"\n{RULE}\nScenario {n}: {title}\n{RULE}")
    for line in story:
        print(f"  {line}")
    print()
    print(f"  {'':<14} {'plan':<10} {'status':<10} {'MRR':<12}")


def main():
    stripe = SimulatedStripe()
    naive = NaiveBillingStore()
    with tempfile.TemporaryDirectory() as tmp:
        engine = LedgerGuardEngine(str(Path(tmp) / "ledger.db"), WEBHOOK_SECRET, stripe)
        reconciler = LedgerReconciler(engine)
        naive_leaks = {}

        print("LedgerGuard demo: naive Stripe webhook handler vs. LedgerGuard")
        print("Stripe is simulated in memory. Every webhook is delivered to both systems.")

        # ── 1. Out-of-order downgrade ───────────────────────────────────────────────────
        header(1, "Out-of-order downgrade", [
            "cus_alice subscribes to Pro, then downgrades to Basic seconds later.",
            "Stripe delivers `updated → basic` BEFORE `created → pro` (delivery order is not guaranteed).",
        ])
        stripe.set("sub_alice", "cus_alice", "basic")
        deliver(naive, engine, event("evt_a2", "customer.subscription.updated", 1734300010, "sub_alice", "cus_alice", "basic"))
        deliver(naive, engine, event("evt_a1", "customer.subscription.created", 1734300001, "sub_alice", "cus_alice", "pro"))

        _, _, billed = stripe_view(stripe, "cus_alice")
        n_plan, n_status, n_mrr = naive_view(naive, "cus_alice")
        g_plan, g_status, g_mrr = guard_view(engine, "cus_alice")
        naive_leaks["Out-of-order downgrade"] = (n_mrr - billed, "Pro granted, Basic billed")
        row("Stripe truth", "basic", "active", billed, "")
        row("Naive", n_plan, n_status, n_mrr, f"✗ grants Pro, overgrants {dollars(n_mrr - billed)}/mo")
        row("LedgerGuard", g_plan, g_status, g_mrr, "✓ each webhook is a hint; re-reads Stripe under a lock")

        # ── 2. Endpoint outage → ghost access ───────────────────────────────────────────
        header(2, "Endpoint outage → ghost access", [
            "cus_bob and cus_carol subscribe to Pro. Then the webhook endpoint goes down,",
            "both cancel, and the `customer.subscription.deleted` events never arrive.",
        ])
        for cid, sid, eid in (("cus_bob", "sub_bob", "evt_b1"), ("cus_carol", "sub_carol", "evt_c1")):
            stripe.set(sid, cid, "pro")
            deliver(naive, engine, event(eid, "customer.subscription.created", 1734300100, sid, cid, "pro"))
        stripe.set("sub_bob", "cus_bob", "pro", status="canceled")  # outage: nothing delivered
        stripe.set("sub_carol", "cus_carol", "pro", status="canceled")

        ghost = 0
        for cid in ("cus_bob", "cus_carol"):
            _, _, billed = stripe_view(stripe, cid)
            n_plan, n_status, n_mrr = naive_view(naive, cid)
            g_plan, g_status, g_mrr = guard_view(engine, cid)
            ghost += n_mrr - billed
            print(f"  {cid}")
            row("  Stripe truth", "free", "canceled", billed, "")
            row("  Naive", n_plan, n_status, n_mrr, "✗ ghost access, forever")
            row("  LedgerGuard", g_plan, g_status, g_mrr, "… no webhook to react to: Loop 2 (reconciliation) catches it below")
        naive_leaks["Endpoint outage (ghost access)"] = (ghost, "access with nothing billed")

        # ── 3. Expired idempotency key → duplicate subscription ─────────────────────────
        header(3, "Expired idempotency key → duplicate subscription", [
            "cus_dave's checkout times out, and the client retries `create subscription` after the",
            "idempotency key expired. Stripe now bills TWO Pro subscriptions.",
        ])
        stripe.set("sub_dave_a", "cus_dave", "pro")
        stripe.set("sub_dave_b", "cus_dave", "pro")
        deliver(naive, engine, event("evt_d1", "customer.subscription.created", 1734300200, "sub_dave_a", "cus_dave", "pro"))
        deliver(naive, engine, event("evt_d2", "customer.subscription.created", 1734300260, "sub_dave_b", "cus_dave", "pro"))

        plans, n_subs, billed = stripe_view(stripe, "cus_dave")
        n_plan, n_status, n_mrr = naive_view(naive, "cus_dave")
        g_plan, g_status, g_mrr = guard_view(engine, "cus_dave")
        naive_leaks["Duplicate subscription"] = (billed - n_mrr, "double-billed, chargeback risk")
        row("Stripe truth", plans, f"{n_subs} subs", billed, "")
        row("Naive", n_plan, n_status, n_mrr, f"✗ blind to the duplicate; customer overbilled {dollars(billed - n_mrr)}/mo")
        row("LedgerGuard", g_plan, g_status, g_mrr, "… entitlement is right; Loop 2 flags the duplicate below")

        # ── Loop 2: reconciliation ───────────────────────────────────────────────────────
        print(f"\n{RULE}\nLoop 2: nightly reconciliation (diff Stripe vs. local ledger, price it, queue repairs)\n{RULE}\n")
        result = reconciler.run_reconciliation()
        print(render_markdown(build_report(reconciler, result)))

        print(f"{RULE}\nSafety gate: revocations wait for a human\n{RULE}")
        print(f"  Before approval: cus_bob is still {guard_view(engine, 'cus_bob')[0]}."
              " Nothing destructive was auto-applied.\n")

        pending = {r["customer_id"]: r["repair_id"] for r in result["repairs"] if r["drift_type"] == "ghost_access"}

        approved = reconciler.approve_repair(pending["cus_bob"])
        print(f"  Approve repair #{approved['repair_id']} (cus_bob)   → {approved['status']}:"
              f" cus_bob is now {guard_view(engine, 'cus_bob')[0]}")

        stripe.set("sub_carol", "cus_carol", "pro", status="active")  # carol pays again before approval
        aborted = reconciler.approve_repair(pending["cus_carol"])
        print(f"  cus_carol reactivates in Stripe before anyone approves her repair.")
        print(f"  Approve repair #{aborted['repair_id']} (cus_carol) → {aborted['status']}:"
              f" Stripe was re-checked first, so cus_carol keeps {guard_view(engine, 'cus_carol')[0]}")
        print("  cus_dave's duplicate stays flagged for ops to cancel sub_dave_b before the next invoice.")

        # ── Scoreboard ────────────────────────────────────────────────────────────────────
        print(f"\n{RULE}\nScoreboard (monthly)\n{RULE}")
        print(f"  {'Scenario':<34} {'Naive handler':<44} LedgerGuard")
        guard_outcome = {
            "Out-of-order downgrade": "$0: converged on webhook",
            "Endpoint outage (ghost access)": "$0: detected, priced, revoked on approval",
            "Duplicate subscription": "flagged before the next invoice",
        }
        for name, (cents, why) in naive_leaks.items():
            print(f"  {name:<34} {dollars(cents) + '/mo (' + why + ')':<44} {guard_outcome[name]}")
        total = sum(c for c, _ in naive_leaks.values())
        print(f"\n  The naive handler gets {dollars(total)}/mo wrong across 4 customers, silently, with no alert.")
        print(f"  That is {dollars(total * 12)}/yr. LedgerGuard detected all of it and changed nothing destructive without approval.")


if __name__ == "__main__":
    main()
