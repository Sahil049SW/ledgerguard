"""v0.1.1 regression tests: same-second webhook dedup (Ultrareview #7) and partial reconciliation runs (#9)."""
import json
import logging

import pytest

from src.api import LedgerGuardServer, serve_in_thread
from src.reconciler import LedgerReconciler
from src.stripe_adapter import StripeAPIError
from tests.test_api import Client
from tests.test_ledgerguard_loop1 import FakeStripeAPI, sign_payload
from tests.test_prelaunch_batch import _engine, _sub, _webhook

T = 1734300500  # one Stripe `created` second shared by every event below


def _event(event_id, sub_id, customer, created=T, etype="customer.subscription.updated", **object_fields):
    data = {"object": {"id": sub_id, "customer": customer, **object_fields}}
    if "previous_attributes" in object_fields:
        data["previous_attributes"] = data["object"].pop("previous_attributes")
    return sign_payload({"id": event_id, "type": etype, "created": created, "data": data})


# --- #7 same-second updates -------------------------------------------------------------------------------

def test_two_distinct_updates_in_the_same_second_are_both_projected(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "basic", "active", 100)})
    engine = _engine(tmp_path, fake)

    raw, sig = _event("evt_a", "sub_1", "cus_1", plan="basic", previous_attributes={"plan": "free"})
    assert engine.ingest_webhook(raw, sig) == "projected"
    assert engine.get_entitlement("cus_1")["plan"] == "basic"

    fake.subscriptions["sub_1"]["plan"] = "pro"  # a second, real change lands within the same second
    raw, sig = _event("evt_b", "sub_1", "cus_1", plan="pro", previous_attributes={"plan": "basic"})
    assert engine.ingest_webhook(raw, sig) == "projected"

    ent = engine.get_entitlement("cus_1")
    assert (ent["plan"], ent["mrr_cents"]) == ("pro", 9900)
    assert fake.retrieve_calls == 2


def test_twin_event_with_identical_payload_is_still_deduped(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)

    raw, sig = _event("evt_orig", "sub_1", "cus_1", plan="pro", previous_attributes={"plan": "basic"})
    twin_raw, twin_sig = _event("evt_twin", "sub_1", "cus_1", plan="pro", previous_attributes={"plan": "basic"})

    assert engine.ingest_webhook(raw, sig) == "projected"
    assert engine.ingest_webhook(twin_raw, twin_sig) == "duplicate_ignored"
    assert fake.retrieve_calls == 1


def test_twin_dedup_ignores_key_order_in_the_payload(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)
    first = {"id": "evt_1", "type": "customer.subscription.updated", "created": T,
             "data": {"object": {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"}}}
    reordered = {"created": T, "type": "customer.subscription.updated", "id": "evt_2",
                 "data": {"object": {"status": "active", "plan": "pro", "customer": "cus_1", "id": "sub_1"}}}

    assert engine.ingest_webhook(*sign_payload(first)) == "projected"
    assert engine.ingest_webhook(*sign_payload(reordered)) == "duplicate_ignored"


def test_event_id_idempotency_is_unchanged(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)
    raw, sig = _event("evt_1", "sub_1", "cus_1", plan="pro")
    assert engine.ingest_webhook(raw, sig) == "projected"

    assert engine.ingest_webhook(raw, sig) == "duplicate_ignored"
    # Stripe event ids are immutable; a replayed id is a replay even if the body differs.
    raw2, sig2 = _event("evt_1", "sub_1", "cus_1", plan="basic")
    assert engine.ingest_webhook(raw2, sig2) == "duplicate_ignored"
    assert fake.retrieve_calls == 1


def test_inbox_rows_written_before_the_fix_still_dedup_by_event_id(tmp_path):
    # A database from v0.1.0 holds fingerprints in the old obj:type:created format. No migration is needed:
    # replays still match on event_id, and new events never collide with the old-format fingerprints.
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)
    raw_old, sig_old = _event("evt_old", "sub_1", "cus_1", plan="pro")
    with engine._conn() as conn:
        conn.execute(
            "INSERT INTO webhook_inbox (event_id, dedup_fingerprint, event_type, object_id, created_ts, raw_payload, processed)"
            " VALUES (?, ?, ?, ?, ?, ?, 1)",
            ("evt_old", f"sub_1:customer.subscription.updated:{T}", "customer.subscription.updated", "sub_1", T, raw_old.decode()),
        )

    assert engine.ingest_webhook(raw_old, sig_old) == "duplicate_ignored"
    raw_new, sig_new = _event("evt_new", "sub_1", "cus_1", plan="pro", status="active")
    assert engine.ingest_webhook(raw_new, sig_new) == "projected"


# --- #9 partial reconciliation runs --------------------------------------------------------------------------

class FlakyRetrieveStripe(FakeStripeAPI):
    """retrieve_subscription() fails for the sub ids in `fail_on`, the way a mid-run Stripe outage would."""

    def __init__(self, subscriptions):
        super().__init__(subscriptions)
        self.fail_on = set()
        self.error = StripeAPIError("service unavailable", 503)

    def retrieve_subscription(self, sub_id):
        if sub_id in self.fail_on:
            raise self.error
        return super().retrieve_subscription(sub_id)


def _run_that_dies_at_cus_c(tmp_path):
    """Customers sort a, b, c. Run 2 auto-restores cus_a, resolves cus_b's pending repair, then dies on cus_c."""
    fake = FlakyRetrieveStripe({
        "sub_b": _sub("sub_b", "cus_b", "pro", "active", 100),
        "sub_c": _sub("sub_c", "cus_c", "pro", "active", 100),
    })
    engine = _engine(tmp_path, fake)
    _webhook(engine, "cus_b", "sub_b", "evt_b")
    _webhook(engine, "cus_c", "sub_c", "evt_c")
    reconciler = LedgerReconciler(engine)
    fake.subscriptions["sub_b"]["status"] = "canceled"
    ghost_id = reconciler.run_reconciliation()["repairs"][0]["repair_id"]

    fake.subscriptions["sub_b"]["status"] = "active"                         # cus_b reactivated: drift gone
    fake.subscriptions["sub_a"] = _sub("sub_a", "cus_a", "basic", "active", 200)  # new payer, webhook lost
    fake.subscriptions["sub_c"]["status"] = "canceled"                       # candidate drift...
    fake.fail_on.add("sub_c")                                                # ...whose re-read fails
    return fake, engine, reconciler, ghost_id


def test_aborted_run_reports_work_it_already_committed(tmp_path):
    fake, engine, reconciler, ghost_id = _run_that_dies_at_cus_c(tmp_path)

    with pytest.raises(StripeAPIError) as info:
        reconciler.run_reconciliation()

    exc = info.value
    partial = getattr(exc, "partial", None)
    assert partial is not None, "aborted run hid the work it had already committed"
    assert [(r["customer_id"], r["drift_type"], r["status"]) for r in partial["repairs"]] == [
        ("cus_a", "locked_out_payer", "auto_applied")
    ]
    assert partial["resolved_repair_ids"] == [ghost_id]
    assert partial["failed_customer_id"] == "cus_c"
    assert partial["customers_completed"] == 2
    assert exc.status == 503
    assert "cus_c" in str(exc) and "503" in str(exc)

    # ...and that work really is committed.
    assert engine.get_entitlement("cus_a")["plan"] == "basic"
    assert reconciler._get_repair(ghost_id)["status"] == "resolved"
    assert engine.get_entitlement("cus_c")["status"] == "active"  # untouched: its re-read never succeeded


def test_partial_result_never_lists_work_that_was_rolled_back(tmp_path, monkeypatch):
    fake = FlakyRetrieveStripe({"sub_b": _sub("sub_b", "cus_b", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)
    _webhook(engine, "cus_b", "sub_b", "evt_b")
    reconciler = LedgerReconciler(engine)
    fake.subscriptions["sub_b"]["status"] = "canceled"
    ghost_id = reconciler.run_reconciliation()["repairs"][0]["repair_id"]
    fake.subscriptions["sub_b"].update(status="active", plan="basic")  # ghost gone, plan_mismatch appears
    fake.subscriptions["sub_a"] = _sub("sub_a", "cus_a", "basic", "active", 200)

    original = reconciler._enqueue_repair

    def enqueue(conn, d, auto_restore):
        if d.customer_id == "cus_b":  # fail inside cus_b's write transaction, after its resolve UPDATE
            raise StripeAPIError("injected failure", 500)
        return original(conn, d, auto_restore)

    monkeypatch.setattr(reconciler, "_enqueue_repair", enqueue)
    with pytest.raises(StripeAPIError) as info:
        reconciler.run_reconciliation()

    partial = info.value.partial
    assert [r["customer_id"] for r in partial["repairs"]] == ["cus_a"]
    assert partial["resolved_repair_ids"] == []
    assert reconciler._get_repair(ghost_id)["status"] == "pending_approval"  # the resolve was rolled back


def test_failure_before_any_work_has_empty_partial(tmp_path):
    fake = FakeStripeAPI({})
    engine = _engine(tmp_path, fake)

    def boom():
        raise StripeAPIError("rate limited", 429)

    fake.list_subscriptions = boom
    with pytest.raises(StripeAPIError) as info:
        LedgerReconciler(engine).run_reconciliation()

    assert info.value.status == 429
    assert info.value.partial["repairs"] == [] and info.value.partial["resolved_repair_ids"] == []
    assert info.value.partial["customers_completed"] == 0


def test_non_stripe_failure_is_reraised_unchanged_but_partial_work_is_logged(tmp_path, caplog):
    fake, engine, reconciler, ghost_id = _run_that_dies_at_cus_c(tmp_path)
    fake.error = RuntimeError("bug in a client")

    with caplog.at_level(logging.ERROR, logger="ledgerguard.reconciler"):
        with pytest.raises(RuntimeError, match="bug in a client"):
            reconciler.run_reconciliation()

    assert "cus_c" in caplog.text
    assert "cus_a" in caplog.text and "auto_applied" in caplog.text
    assert f"resolved_repair_ids=[{ghost_id}]" in caplog.text


def test_api_reconcile_502_body_carries_partial_work(tmp_path):
    fake, engine, reconciler, ghost_id = _run_that_dies_at_cus_c(tmp_path)
    srv = LedgerGuardServer(("127.0.0.1", 0), engine, reconciler=reconciler, report_dir=str(tmp_path / "reports"))
    serve_in_thread(srv)
    try:
        host, port = srv.server_address[:2]
        status, body = Client(f"http://{host}:{port}").request("POST", "/reconcile")
    finally:
        srv.shutdown()
        srv.server_close()

    assert status == 502
    assert "503" in body["error"]
    assert [r["customer_id"] for r in body["partial"]["repairs"]] == ["cus_a"]
    assert body["partial"]["resolved_repair_ids"] == [ghost_id]
    assert json.dumps(body)  # serializable all the way down
    assert not (tmp_path / "reports").exists()  # a partial run must not overwrite the day's report
