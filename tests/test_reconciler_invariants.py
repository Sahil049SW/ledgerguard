import threading

from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from tests.test_ledgerguard_loop1 import FakeStripeAPI, SECRET, sign_payload


def _project(engine, cid, sid, event_id, plan="pro", created=1734300100):
    raw, sig = sign_payload({
        "id": event_id,
        "type": "customer.subscription.created",
        "created": created,
        "data": {"object": {"id": sid, "customer": cid, "plan": plan, "status": "active"}},
    })
    assert engine.ingest_webhook(raw, sig) == "projected"


def _outage_with_ghosts(tmp_path):
    """cus_1 and cus_2 are active Pro locally, then both cancel in Stripe while webhooks are lost."""
    fake = FakeStripeAPI({
        "sub_1": {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"},
        "sub_2": {"id": "sub_2", "customer": "cus_2", "plan": "pro", "status": "active"},
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    _project(engine, "cus_1", "sub_1", "evt_c1")
    _project(engine, "cus_2", "sub_2", "evt_c2")
    fake.subscriptions["sub_1"]["status"] = "canceled"
    fake.subscriptions["sub_2"]["status"] = "canceled"
    return fake, engine, LedgerReconciler(engine)


class StaleListStripe(FakeStripeAPI):
    """list_subscriptions() returns an old snapshot; retrieve_subscription() returns live truth."""

    def __init__(self, live, listed):
        super().__init__(live)
        self.listed = listed

    def list_subscriptions(self):
        return [dict(s) for s in self.listed]


def test_active_subscription_beats_older_canceled_one_listed_last(tmp_path):
    # Customer resubscribed: Stripe lists the new active sub first and the old canceled one last.
    fake = FakeStripeAPI({
        "sub_new": {"id": "sub_new", "customer": "cus_x", "plan": "pro", "status": "active"},
        "sub_old": {"id": "sub_old", "customer": "cus_x", "plan": "pro", "status": "canceled"},
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    _project(engine, "cus_x", "sub_new", "evt_new")

    report = LedgerReconciler(engine).run_reconciliation()

    assert report["drift_count"] == 0  # previously a false ghost_access on sub_old
    assert engine.get_entitlement("cus_x")["plan"] == "pro"


def test_stale_list_snapshot_is_rechecked_before_flagging_drift(tmp_path):
    # The bulk list still says canceled, but the customer reactivated (and a webhook projected it)
    # before the reconciler reached them. The live re-read under lock must win.
    fake = StaleListStripe(
        live={"sub_1": {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"}},
        listed=[{"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "canceled"}],
    )
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    _project(engine, "cus_1", "sub_1", "evt_1")

    report = LedgerReconciler(engine).run_reconciliation()

    assert report["drift_count"] == 0
    assert report["repairs"] == []


def test_reconciliation_waits_for_customer_lock(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    result = {}
    worker = threading.Thread(target=lambda: result.update(reconciler.run_reconciliation()))

    with engine._customer_lock("cus_1"):  # e.g. a webhook projection in flight for cus_1
        worker.start()
        worker.join(timeout=0.3)
        assert worker.is_alive(), "reconciliation touched cus_1 without taking its lock"
        assert engine.get_entitlement("cus_1")["status"] == "active"

    worker.join(timeout=5)
    assert not worker.is_alive()
    assert result["drift_count"] == 2


def test_rerun_does_not_duplicate_pending_repairs(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)

    first = reconciler.run_reconciliation()
    second = reconciler.run_reconciliation()

    assert [r["repair_id"] for r in second["repairs"]] == [r["repair_id"] for r in first["repairs"]]
    assert all(r["already_pending"] for r in second["repairs"])
    assert second["ghost_access_leak_dollars"] == 198.0
    with engine._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM repair_queue").fetchone()[0] == 2

    # Once approved, a later drift for the same customer gets a fresh repair row.
    reconciler.approve_repair(first["repairs"][0]["repair_id"])
    _project(engine, "cus_1", "sub_1", "evt_c1_again", created=1734300200)  # state now matches Stripe
    third = reconciler.run_reconciliation()
    assert [r["customer_id"] for r in third["repairs"]] == ["cus_2"]


def test_pending_repair_resolved_when_drift_disappears(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    first = reconciler.run_reconciliation()
    cus_1_repair = first["repairs"][0]["repair_id"]

    fake.subscriptions["sub_1"]["status"] = "active"  # cus_1 reactivated; no approval ever happened
    second = reconciler.run_reconciliation()

    assert second["resolved_repair_ids"] == [cus_1_repair]
    assert [r["customer_id"] for r in second["repairs"]] == ["cus_2"]
    assert reconciler._get_repair(cus_1_repair)["status"] == "resolved"
    assert reconciler.approve_repair(cus_1_repair)["status"] == "resolved"  # terminal, nothing applied
    assert engine.get_entitlement("cus_1")["plan"] == "pro"


def test_stale_snapshot_does_not_resolve_real_pending_repair(tmp_path):
    # The list snapshot looks clean (stale "active"), but live Stripe still says canceled:
    # the pending revocation must survive.
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    reconciler.run_reconciliation()
    stale = StaleListStripe(live=fake.subscriptions, listed=[
        {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"},
        {"id": "sub_2", "customer": "cus_2", "plan": "pro", "status": "active"},
    ])
    engine.stripe_client = stale

    second = reconciler.run_reconciliation()

    assert second["resolved_repair_ids"] == []
    assert second["drift_count"] == 2


def test_approve_aborts_revocation_if_subscription_reactivated(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    report = reconciler.run_reconciliation()
    repair_id = report["repairs"][0]["repair_id"]

    fake.subscriptions["sub_1"]["status"] = "active"  # cus_1 paid again before anyone approved

    result = reconciler.approve_repair(repair_id)
    assert result["status"] == "aborted_stale"
    ent = engine.get_entitlement("cus_1")
    assert (ent["plan"], ent["status"]) == ("pro", "active")

    # Terminal: approving again changes nothing.
    assert reconciler.approve_repair(repair_id)["status"] == "aborted_stale"


def test_approve_aborts_revocation_if_customer_resubscribed_on_new_subscription(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    report = reconciler.run_reconciliation()
    repair_id = report["repairs"][0]["repair_id"]

    # cus_1 starts a brand-new subscription; its webhook lands and local now points at sub_1b.
    fake.subscriptions["sub_1b"] = {"id": "sub_1b", "customer": "cus_1", "plan": "basic", "status": "active"}
    _project(engine, "cus_1", "sub_1b", "evt_c1b", plan="basic", created=1734300300)

    assert reconciler.approve_repair(repair_id)["status"] == "aborted_stale"
    ent = engine.get_entitlement("cus_1")
    assert (ent["plan"], ent["subscription_id"]) == ("basic", "sub_1b")


def test_approve_still_applies_when_stripe_unchanged(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    report = reconciler.run_reconciliation()

    result = reconciler.approve_repair(report["repairs"][1]["repair_id"])

    assert result["status"] == "approved_applied"
    assert engine.get_entitlement("cus_2")["plan"] == "free"
