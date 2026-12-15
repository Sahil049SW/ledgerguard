from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from tests.test_ledgerguard_loop1 import FakeStripeAPI, SECRET, sign_payload


def test_outage_ghost_access_detected_priced_and_gated_for_approval(tmp_path):
    fake_stripe = FakeStripeAPI({
        "sub_1": {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"},
        "sub_2": {"id": "sub_2", "customer": "cus_2", "plan": "pro", "status": "active"},
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)

    for cid, sid in [("cus_1", "sub_1"), ("cus_2", "sub_2")]:
        raw, sig = sign_payload({
            "id": f"evt_{cid}",
            "type": "customer.subscription.created",
            "created": 1734300100,
            "data": {"object": {"id": sid, "customer": cid, "plan": "pro", "status": "active"}},
        })
        engine.ingest_webhook(raw, sig)

    # Simulate endpoint outage: both cancel in Stripe, no webhooks arrive
    fake_stripe.subscriptions["sub_1"]["status"] = "canceled"
    fake_stripe.subscriptions["sub_2"]["status"] = "canceled"

    reconciler = LedgerReconciler(engine)
    report = reconciler.run_reconciliation()

    assert report["drift_count"] == 2
    assert report["ghost_access_leak_dollars"] == 198.0
    # Revocations must wait for human approval
    assert all(r["status"] == "pending_approval" for r in report["repairs"])
    assert engine.get_entitlement("cus_1")["status"] == "active"

    # Approve repair #1 -> cus_1 revoked to free
    reconciler.approve_repair(report["repairs"][0]["repair_id"])
    assert engine.get_entitlement("cus_1")["plan"] == "free"
    assert engine.get_entitlement("cus_1")["status"] == "canceled"


def test_locked_out_payer_auto_restored_safely(tmp_path):
    # Paying customer in Stripe whose webhook was dropped before local row was created
    fake_stripe = FakeStripeAPI({
        "sub_vip": {"id": "sub_vip", "customer": "cus_vip", "plan": "pro", "status": "active"}
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)
    reconciler = LedgerReconciler(engine)

    report = reconciler.run_reconciliation(auto_restore_payers=True)
    assert report["drift_count"] == 1
    assert report["repairs"][0]["drift_type"] == "locked_out_payer"
    assert report["repairs"][0]["status"] == "auto_applied"

    ent = engine.get_entitlement("cus_vip")
    assert ent["plan"] == "pro"
    assert ent["mrr_cents"] == 9900


def test_expired_idempotency_key_duplicate_subscription_flagged(tmp_path):
    fake_stripe = FakeStripeAPI({
        "sub_a": {"id": "sub_a", "customer": "cus_dup", "plan": "pro", "status": "active"},
        "sub_b": {"id": "sub_b", "customer": "cus_dup", "plan": "pro", "status": "active"},
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)
    reconciler = LedgerReconciler(engine)

    report = reconciler.run_reconciliation()
    dup_items = [r for r in report["repairs"] if r["drift_type"] == "duplicate_subscription"]
    assert len(dup_items) == 1
    assert dup_items[0]["mrr_delta_dollars"] == 99.0
