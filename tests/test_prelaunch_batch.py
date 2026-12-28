"""Regression tests for the pre-launch patch batch (docs/ULTRAREVIEW_FINDINGS.md items #1-#6, #8, #10)."""
import hashlib
import hmac
import json
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from src.api import LedgerGuardServer, serve_in_thread
from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from src.report import build_report, render_json, render_markdown
from src.stripe_adapter import StripeAPIError, StripeHTTPClient
from tests.test_ledgerguard_loop1 import SECRET, FakeStripeAPI, sign_payload
from tests.test_reconciler_invariants import _outage_with_ghosts, _project
from tests.test_stripe_adapter import FakeResponse, FakeUrlopen, http_error, stripe_sub

NOW = datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)
REPO = Path(__file__).resolve().parent.parent


def _engine(tmp_path, fake):
    return LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)


def _webhook(engine, cid, sid, event_id, etype="customer.subscription.updated", created=1734300100):
    raw, sig = sign_payload({
        "id": event_id,
        "type": etype,
        "created": created,
        "data": {"object": {"id": sid, "customer": cid}},
    })
    return engine.ingest_webhook(raw, sig)


def _sub(sid, cid, plan, status, created):
    return {"id": sid, "customer": cid, "plan": plan, "status": status, "created": created}


class CustomerAwareStripe(FakeStripeAPI):
    """list_subscriptions(customer=...) like StripeHTTPClient; records every customer filter it is given."""

    def __init__(self, subscriptions):
        super().__init__(subscriptions)
        self.list_calls = []

    def list_subscriptions(self, customer=None):
        self.list_calls.append(customer)
        return [dict(s) for s in self.subscriptions.values() if customer in (None, s["customer"])]


class RoutedUrlopen:
    """urlopen stand-in that behaves like Stripe's REST API over a dict of raw subscription objects."""

    def __init__(self, *subs):
        self.subs = {s["id"]: s for s in subs}
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        url = urlparse(request.full_url)
        if url.path == "/v1/subscriptions":
            customer = parse_qs(url.query).get("customer", [None])[0]
            data = [s for s in self.subs.values() if customer in (None, s["customer"])]
            return FakeResponse({"object": "list", "has_more": False, "data": data})
        sub_id = unquote(url.path.rsplit("/", 1)[1])
        if sub_id not in self.subs:
            raise http_error(404, f"No such subscription: '{sub_id}'")
        return FakeResponse(self.subs[sub_id])


def _adapter_engine(tmp_path, *subs, price_to_plan=None):
    fake = RoutedUrlopen(*subs)
    client = StripeHTTPClient("sk_test", price_to_plan=price_to_plan, urlopen=fake)
    return fake, _engine(tmp_path, client)


# --- #1 projection decides entitlement across all of the customer's subscriptions -----------------

def test_old_sub_cancel_landing_last_does_not_overwrite_new_plan(tmp_path):
    fake = FakeStripeAPI({
        "sub_old": _sub("sub_old", "cus_a", "pro", "canceled", 100),
        "sub_new": _sub("sub_new", "cus_a", "basic", "active", 200),
    })
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_a", "sub_new", "evt_new", "customer.subscription.created", 1734300100)
    _webhook(engine, "cus_a", "sub_old", "evt_old_del", "customer.subscription.deleted", 1734300101)

    ent = engine.get_entitlement("cus_a")
    assert (ent["plan"], ent["status"], ent["subscription_id"], ent["mrr_cents"]) == ("basic", "active", "sub_new", 2900)


def test_oldest_entitled_subscription_wins_ties_whichever_event_fired(tmp_path):
    fake = FakeStripeAPI({
        "sub_a": _sub("sub_a", "cus_t", "pro", "active", 100),
        "sub_b": _sub("sub_b", "cus_t", "basic", "trialing", 200),
    })
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_t", "sub_b", "evt_b")  # the newer sub's event projects first

    ent = engine.get_entitlement("cus_t")
    assert (ent["plan"], ent["subscription_id"]) == ("pro", "sub_a")


def test_projection_with_only_canceled_subscriptions_is_still_free(tmp_path):
    fake = FakeStripeAPI({
        "sub_old": _sub("sub_old", "cus_c", "pro", "canceled", 100),
        "sub_newer": _sub("sub_newer", "cus_c", "basic", "canceled", 200),
    })
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_c", "sub_old", "evt_old")

    ent = engine.get_entitlement("cus_c")
    assert (ent["plan"], ent["status"], ent["mrr_cents"]) == ("free", "canceled", 0)


def test_projection_ignores_other_customers_subscriptions(tmp_path):
    fake = FakeStripeAPI({
        "sub_mine": _sub("sub_mine", "cus_me", "pro", "canceled", 100),
        "sub_other": _sub("sub_other", "cus_other", "pro", "active", 50),
    })
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_me", "sub_mine", "evt_mine")

    assert engine.get_entitlement("cus_me")["plan"] == "free"


def test_projection_uses_live_retrieve_over_stale_list_entry(tmp_path):
    from tests.test_reconciler_invariants import StaleListStripe

    fake = StaleListStripe(
        live={"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)},
        listed=[_sub("sub_1", "cus_1", "pro", "canceled", 100)],
    )
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_1", "sub_1", "evt_1")

    assert engine.get_entitlement("cus_1")["plan"] == "pro"


# --- #2 past_due stays entitled -----------------------------------------------------------------

def test_past_due_projection_keeps_paid_access(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "past_due", 100)})
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_1", "sub_1", "evt_1")

    ent = engine.get_entitlement("cus_1")
    assert (ent["plan"], ent["status"], ent["mrr_cents"]) == ("pro", "past_due", 9900)


@pytest.mark.parametrize("status", ["unpaid", "incomplete", "incomplete_expired", "paused"])
def test_non_entitled_statuses_still_project_to_free(tmp_path, status):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", status, 100)})
    engine = _engine(tmp_path, fake)

    _webhook(engine, "cus_1", "sub_1", "evt_1")

    assert engine.get_entitlement("cus_1")["plan"] == "free"


def test_past_due_in_stripe_is_not_flagged_as_ghost_access(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)  # cus_1/cus_2 active Pro locally
    fake.subscriptions["sub_1"]["status"] = "past_due"
    fake.subscriptions["sub_2"]["status"] = "past_due"

    result = reconciler.run_reconciliation()

    assert result["drift_count"] == 0
    assert result["repairs"] == []


def test_past_due_then_canceled_with_lost_webhook_is_still_ghost_access(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "past_due", 100)})
    engine = _engine(tmp_path, fake)
    _webhook(engine, "cus_1", "sub_1", "evt_1")
    fake.subscriptions["sub_1"]["status"] = "canceled"  # the cancel webhook never arrives

    result = LedgerReconciler(engine).run_reconciliation()

    assert [(r["drift_type"], r["status"]) for r in result["repairs"]] == [("ghost_access", "pending_approval")]
    assert result["ghost_access_leak_dollars"] == 99.0
    assert engine.get_entitlement("cus_1")["plan"] == "pro"  # revocation still waits for a human


# --- #3 approving a duplicate subscription only acknowledges it ---------------------------------

def test_approving_duplicate_subscription_never_rewrites_entitlement(tmp_path):
    fake = FakeStripeAPI({
        "sub_a": _sub("sub_a", "cus_d", "pro", "active", 100),
        "sub_b": _sub("sub_b", "cus_d", "basic", "active", 200),
    })
    engine = _engine(tmp_path, fake)
    _webhook(engine, "cus_d", "sub_a", "evt_a")
    before = engine.get_entitlement("cus_d")
    reconciler = LedgerReconciler(engine)
    dup = [r for r in reconciler.run_reconciliation()["repairs"] if r["drift_type"] == "duplicate_subscription"]
    assert len(dup) == 1 and dup[0]["status"] == "pending_approval"

    result = reconciler.approve_repair(dup[0]["repair_id"])

    assert result["status"] == "approved_applied"
    assert engine.get_entitlement("cus_d") == before
    assert before["subscription_id"] == "sub_a"


def test_duplicate_repair_still_aborts_when_extra_subscription_stopped_billing(tmp_path):
    fake = FakeStripeAPI({
        "sub_a": _sub("sub_a", "cus_d", "pro", "active", 100),
        "sub_b": _sub("sub_b", "cus_d", "pro", "active", 200),
    })
    engine = _engine(tmp_path, fake)
    _webhook(engine, "cus_d", "sub_a", "evt_a")
    reconciler = LedgerReconciler(engine)
    repair_id = reconciler.run_reconciliation()["repairs"][0]["repair_id"]
    fake.subscriptions["sub_b"]["status"] = "canceled"

    assert reconciler.approve_repair(repair_id)["status"] == "aborted_stale"


# --- #4 stale check looks at every subscription the customer has ---------------------------------

def test_approve_aborts_revocation_when_unprojected_resubscription_is_active(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    repair_id = reconciler.run_reconciliation()["repairs"][0]["repair_id"]  # cus_1 / sub_1 canceled

    # cus_1 resubscribed under a new sub id; its webhook has not been projected yet (local still -> sub_1).
    fake.subscriptions["sub_1b"] = _sub("sub_1b", "cus_1", "basic", "active", 1734300400)

    assert reconciler.approve_repair(repair_id)["status"] == "aborted_stale"
    ent = engine.get_entitlement("cus_1")
    assert (ent["plan"], ent["status"], ent["subscription_id"]) == ("pro", "active", "sub_1")


def test_stale_check_asks_stripe_for_the_customers_subscriptions(tmp_path):
    fake = CustomerAwareStripe({
        "sub_1": _sub("sub_1", "cus_1", "pro", "active", 100),
        "sub_2": _sub("sub_2", "cus_2", "pro", "active", 100),
    })
    engine = _engine(tmp_path, fake)
    _project(engine, "cus_1", "sub_1", "evt_1")
    fake.subscriptions["sub_1"]["status"] = "canceled"
    reconciler = LedgerReconciler(engine)
    repair_id = reconciler.run_reconciliation()["repairs"][0]["repair_id"]
    fake.list_calls.clear()

    assert reconciler.approve_repair(repair_id)["status"] == "approved_applied"
    assert fake.list_calls == ["cus_1"]


def test_zero_arg_list_fake_still_works_for_revocation(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)  # FakeStripeAPI.list_subscriptions() takes no args
    repair_id = reconciler.run_reconciliation()["repairs"][1]["repair_id"]

    assert reconciler.approve_repair(repair_id)["status"] == "approved_applied"
    assert engine.get_entitlement("cus_2")["plan"] == "free"


def test_adapter_list_subscriptions_filters_by_customer():
    fake = FakeUrlopen({"object": "list", "has_more": False, "data": [stripe_sub("sub_1", "cus_1")]})
    client = StripeHTTPClient("sk_test", urlopen=fake)

    assert [s["id"] for s in client.list_subscriptions(customer="cus_1")] == ["sub_1"]
    assert fake.query(0) == {"status": "all", "limit": "100", "customer": "cus_1"}


# --- #5 every v1 signature is checked ---------------------------------------------------------------

def _signature(raw, ts=None, secret=SECRET):
    ts = int(time.time()) if ts is None else ts
    return hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()


@pytest.mark.parametrize("order", ["good_first", "good_last", "good_middle"])
def test_any_matching_v1_signature_is_accepted(tmp_path, order):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    raw = b'{"id": "evt_1"}'
    ts = int(time.time())
    good = _signature(raw, ts=ts)
    old_secret_sig = _signature(raw, ts=ts, secret="whsec_old_rotated_out")
    v1s = {
        "good_first": [good, old_secret_sig],
        "good_last": [old_secret_sig, good],
        "good_middle": [old_secret_sig, good, "0" * 64],
    }[order]
    header = f"t={ts}," + ",".join(f"v1={v}" for v in v1s)

    assert engine.verify_signature(raw, header) is True


def test_signature_rejected_when_no_v1_matches_or_malformed(tmp_path):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    raw = b'{"id": "evt_1"}'
    ts = int(time.time())
    wrong = _signature(raw, ts=ts, secret="whsec_someone_else")

    assert engine.verify_signature(raw, f"t={ts},v1={wrong},v1={'0' * 64}") is False
    assert engine.verify_signature(raw, f"t={ts},v0=abc") is False
    assert engine.verify_signature(raw, f"v1={_signature(raw, ts=ts)}") is False  # no timestamp
    assert engine.verify_signature(raw, f"t={ts},v1=café") is False  # non-ASCII must not raise


def test_signature_rejects_expired_timestamp(tmp_path):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    raw = b'{"id": "evt_1"}'
    ts = int(time.time()) - 400

    assert engine.verify_signature(raw, f"t={ts},v1={_signature(raw, ts=ts)}") is False


def test_signature_rejects_future_timestamp(tmp_path):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    raw = b'{"id": "evt_1"}'
    ts = int(time.time()) + 400

    assert engine.verify_signature(raw, f"t={ts},v1={_signature(raw, ts=ts)}") is False


def test_signature_rejects_malformed_timestamp(tmp_path):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    raw = b'{"id": "evt_1"}'

    assert engine.verify_signature(raw, f"t=not-an-int,v1={_signature(raw, ts='not-an-int')}") is False


def test_webhook_with_rotated_secret_signatures_is_ingested(tmp_path):
    fake = FakeStripeAPI({"sub_1": _sub("sub_1", "cus_1", "pro", "active", 100)})
    engine = _engine(tmp_path, fake)
    raw, sig = sign_payload({
        "id": "evt_1", "type": "customer.subscription.created", "created": 1734300001,
        "data": {"object": {"id": "sub_1", "customer": "cus_1"}},
    })
    header = f"{sig},v1={_signature(raw, secret='whsec_old_rotated_out')}"  # valid first, stale-secret second

    assert engine.ingest_webhook(raw, header) == "projected"


# --- #6 socket timeout -----------------------------------------------------------------------------------

@pytest.fixture
def timeout_server(tmp_path):
    engine = _engine(tmp_path, FakeStripeAPI({}))
    srv = LedgerGuardServer(("127.0.0.1", 0), engine)
    srv.request_timeout = 0.3  # set after construction: the failure mode is "ignored", not "unknown kwarg"
    serve_in_thread(srv)
    yield srv
    srv.shutdown()
    srv.server_close()


def _read_until_eof(sock, limit=3.0):
    sock.settimeout(limit)
    chunks = []
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                return b"".join(chunks)
            chunks.append(data)
    except socket.timeout:
        pytest.fail("server kept an idle/slow connection open past request_timeout")


def test_request_timeout_defaults_to_ten_seconds(tmp_path):
    srv = LedgerGuardServer(("127.0.0.1", 0), _engine(tmp_path, FakeStripeAPI({})))
    try:
        assert srv.request_timeout == 10.0
        assert LedgerGuardServer(("127.0.0.1", 0), srv.engine, request_timeout=2.5).request_timeout == 2.5
    finally:
        srv.server_close()


def test_idle_connection_is_dropped_after_request_timeout(timeout_server):
    host, port = timeout_server.server_address[:2]
    with socket.create_connection((host, port)) as sock:
        started = time.monotonic()
        assert _read_until_eof(sock) == b""
        assert time.monotonic() - started < 2.0


def test_stalled_request_body_gets_408_and_is_closed(timeout_server):
    host, port = timeout_server.server_address[:2]
    with socket.create_connection((host, port)) as sock:
        sock.sendall(b"POST /webhooks/stripe HTTP/1.1\r\nHost: x\r\nContent-Length: 500\r\n\r\n{partial")
        reply = _read_until_eof(sock)
    assert reply.startswith(b"HTTP/1.1 408")


def test_server_still_serves_normal_requests_with_timeout_set(timeout_server):
    host, port = timeout_server.server_address[:2]
    with socket.create_connection((host, port)) as sock:
        sock.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        reply = _read_until_eof(sock)
    assert reply.startswith(b"HTTP/1.1 200") and b'"status": "ok"' in reply


# --- #8 unmapped prices on final-status subscriptions ----------------------------------------------------

def _unmapped_sub(sub_id, customer, status, price_id="price_legacy_2019", created=1500000000):
    return stripe_sub(sub_id, customer, status=status, lookup_key="legacy_v1", price_id=price_id, created=created)


@pytest.mark.parametrize("status", ["canceled", "incomplete_expired"])
def test_unmapped_price_on_final_status_is_kept_with_plan_none(status):
    fake = RoutedUrlopen(_unmapped_sub("sub_old", "cus_1", status))
    client = StripeHTTPClient("sk_test", urlopen=fake)
    expected = {
        "id": "sub_old", "customer": "cus_1", "plan": None, "status": status,
        "created": 1500000000, "unmapped_price": "price_legacy_2019",
    }

    assert client.retrieve_subscription("sub_old") == expected
    assert client.list_subscriptions() == [expected]


@pytest.mark.parametrize("status", ["active", "trialing", "past_due", "unpaid", "paused", "incomplete", "brand_new_status"])
def test_unmapped_price_on_non_final_status_still_fails_fast(status):
    fake = RoutedUrlopen(_unmapped_sub("sub_x", "cus_1", status))
    client = StripeHTTPClient("sk_test", urlopen=fake)

    with pytest.raises(StripeAPIError, match="cannot map price 'price_legacy_2019'"):
        client.retrieve_subscription("sub_x")
    with pytest.raises(StripeAPIError, match="cannot map price 'price_legacy_2019'"):
        client.list_subscriptions()


def test_mapped_price_on_canceled_subscription_is_unchanged():
    fake = RoutedUrlopen(stripe_sub("sub_1", "cus_1", status="canceled", lookup_key="basic"))

    sub = StripeHTTPClient("sk_test", urlopen=fake).retrieve_subscription("sub_1")

    assert sub["plan"] == "basic" and "unmapped_price" not in sub


def test_one_unpaid_unmapped_subscription_still_aborts_the_whole_reconcile(tmp_path):
    fake, engine = _adapter_engine(
        tmp_path, _unmapped_sub("sub_old", "cus_1", "canceled"), _unmapped_sub("sub_bad", "cus_2", "unpaid")
    )

    with pytest.raises(StripeAPIError, match="cannot map price"):
        LedgerReconciler(engine).run_reconciliation()


def test_ghost_access_still_detected_when_local_row_points_to_unmapped_canceled_sub(tmp_path):
    fake, engine = _adapter_engine(tmp_path, _unmapped_sub("sub_old", "cus_g", "canceled"))
    reconciler = LedgerReconciler(engine)
    with engine._conn() as conn:
        reconciler._apply_entitlement_fix(conn, "cus_g", "sub_old", "pro", "active")

    result = reconciler.run_reconciliation()

    assert [(r["customer_id"], r["drift_type"], r["status"]) for r in result["repairs"]] == [
        ("cus_g", "ghost_access", "pending_approval")
    ]
    assert result["ghost_access_leak_dollars"] == 99.0
    assert result["skipped_unmapped_prices"] == [{"price_id": "price_legacy_2019", "subscription_count": 1}]

    # Approval re-reads the subscription and the customer's subscription list through the adapter.
    assert reconciler.approve_repair(result["repairs"][0]["repair_id"])["status"] == "approved_applied"
    assert engine.get_entitlement("cus_g")["plan"] == "free"


def test_skipped_counts_are_per_price_and_ignore_mapped_subscriptions(tmp_path):
    fake, engine = _adapter_engine(
        tmp_path,
        _unmapped_sub("sub_1", "cus_1", "canceled", price_id="price_a"),
        _unmapped_sub("sub_2", "cus_2", "canceled", price_id="price_a"),
        _unmapped_sub("sub_3", "cus_2", "incomplete_expired", price_id="price_a"),
        _unmapped_sub("sub_4", "cus_3", "canceled", price_id="price_b"),
        stripe_sub("sub_5", "cus_4", status="canceled", lookup_key="pro"),
    )

    result = LedgerReconciler(engine).run_reconciliation()

    assert result["skipped_unmapped_prices"] == [
        {"price_id": "price_a", "subscription_count": 3},
        {"price_id": "price_b", "subscription_count": 1},
    ]


def test_run_with_nothing_skipped_reports_empty_list(tmp_path):
    fake, engine = _adapter_engine(tmp_path, stripe_sub("sub_1", "cus_1"))
    assert LedgerReconciler(engine).run_reconciliation()["skipped_unmapped_prices"] == []


def test_drift_report_shows_skipped_counts_in_json_and_markdown(tmp_path):
    fake, engine = _adapter_engine(
        tmp_path,
        _unmapped_sub("sub_1", "cus_1", "canceled", price_id="price_a"),
        _unmapped_sub("sub_2", "cus_2", "canceled", price_id="price_a"),
        _unmapped_sub("sub_3", "cus_3", "canceled", price_id="price|b"),
    )
    reconciler = LedgerReconciler(engine)

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert report["skipped_unmapped_prices"] == [
        {"price_id": "price_a", "subscription_count": 2},
        {"price_id": "price|b", "subscription_count": 1},
    ]
    assert report["summary"]["skipped_unmapped_subscription_count"] == 3
    assert json.loads(render_json(report))["skipped_unmapped_prices"] == report["skipped_unmapped_prices"]
    md = render_markdown(report)
    assert "## Skipped subscriptions (unmapped prices)" in md
    assert "| price_a | 2 |" in md
    assert "| price\\|b | 1 |" in md


def test_drift_report_omits_skipped_section_when_nothing_skipped(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert report["skipped_unmapped_prices"] == []
    assert report["summary"]["skipped_unmapped_subscription_count"] == 0
    assert "Skipped subscriptions" not in render_markdown(report)


# --- #10 git hygiene ---------------------------------------------------------------------------------------

def _git(*args):
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True)


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="not a git checkout")
def test_bytecode_is_untracked_and_ignored():
    assert _git("ls-files", "*.pyc", "*/__pycache__/*").stdout.split() == []
    for path in ("src/__pycache__/x.cpython-312.pyc", "tests/__pycache__/y.cpython-312-pytest-7.4.4.pyc", "z.pyc"):
        assert _git("check-ignore", "-q", path).returncode == 0, f"{path} is not git-ignored"
