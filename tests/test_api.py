import hashlib
import hmac
import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from src.api import MAX_BODY_BYTES, LedgerGuardServer, serve_in_thread
from src.ledger_engine import LedgerGuardEngine
from src.stripe_adapter import StripeAPIError
from tests.test_ledgerguard_loop1 import FakeStripeAPI, SECRET, sign_payload

ADMIN = "admin-token-123"


class Client:
    def __init__(self, base_url, token=None):
        self.base_url = base_url
        self.token = token

    def request(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=dict(headers or {}))
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def webhook(self, payload, signature=None):
        raw, sig = sign_payload(payload)
        return self.request("POST", "/webhooks/stripe", raw=raw, headers={"Stripe-Signature": signature or sig})


@pytest.fixture
def stripe():
    return FakeStripeAPI({
        "sub_1": {"id": "sub_1", "customer": "cus_1", "plan": "pro", "status": "active"},
        "sub_2": {"id": "sub_2", "customer": "cus_2", "plan": "pro", "status": "active"},
    })


@pytest.fixture
def server(tmp_path, stripe):
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, stripe)
    srv = LedgerGuardServer(("127.0.0.1", 0), engine, admin_token=ADMIN, report_dir=str(tmp_path / "reports"))
    serve_in_thread(srv)
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def api(server):
    host, port = server.server_address[:2]
    return Client(f"http://{host}:{port}", token=ADMIN)


@pytest.fixture
def anon(api):
    return Client(api.base_url)


def created_event(cid, sid, event_id=None, plan="pro", created=1734300100):
    return {
        "id": event_id or f"evt_{sid}",
        "type": "customer.subscription.created",
        "created": created,
        "data": {"object": {"id": sid, "customer": cid, "plan": plan, "status": "active"}},
    }


def test_health(anon):
    assert anon.request("GET", "/health") == (200, {"status": "ok"})


def test_webhook_projects_then_dedups_without_admin_token(anon, stripe):
    assert anon.webhook(created_event("cus_1", "sub_1")) == (200, {"result": "projected"})
    assert anon.webhook(created_event("cus_1", "sub_1")) == (200, {"result": "duplicate_ignored"})
    assert stripe.retrieve_calls == 1


def test_webhook_rejects_bad_or_missing_signature(anon, stripe):
    status, body = anon.webhook(created_event("cus_1", "sub_1"), signature=f"t={int(time.time())},v1=deadbeef")
    assert (status, body["error"]) == (401, "Invalid Stripe webhook signature")

    raw = json.dumps(created_event("cus_1", "sub_1")).encode()
    assert anon.request("POST", "/webhooks/stripe", raw=raw)[0] == 401
    assert stripe.retrieve_calls == 0


def test_webhook_malformed_or_irrelevant_events(anon, stripe):
    raw = b"not json"  # validly signed, but not an event
    ts = int(time.time())
    sig = f"t={ts},v1=" + hmac.new(SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    assert anon.request("POST", "/webhooks/stripe", raw=raw, headers={"Stripe-Signature": sig})[0] == 400

    status, body = anon.webhook({"id": "evt_inv", "type": "invoice.paid", "data": {"object": {"id": "in_1", "customer": "cus_1"}}})
    assert (status, body) == (200, {"result": "ignored_event_type"})
    assert stripe.retrieve_calls == 0


def test_webhook_502_when_stripe_unreachable_then_retry_projects(anon, api, server, stripe):
    def boom(sub_id):
        raise StripeAPIError("network error: timed out")

    stripe.retrieve_subscription = boom
    status, body = anon.webhook(created_event("cus_1", "sub_1"))
    assert status == 502
    assert "timed out" in body["error"]

    # Stripe retries the identical event once the API is back: it must project, not be "deduped" away.
    del stripe.retrieve_subscription
    assert anon.webhook(created_event("cus_1", "sub_1")) == (200, {"result": "projected"})
    assert api.request("GET", "/entitlements/cus_1")[1]["plan"] == "pro"
    with server.engine._conn() as conn:
        assert conn.execute("SELECT processed FROM webhook_inbox WHERE event_id = 'evt_sub_1'").fetchone()[0] == 1
    assert anon.webhook(created_event("cus_1", "sub_1")) == (200, {"result": "duplicate_ignored"})


def test_errors_close_keepalive_connection(api):
    # An error before the body is read must not leave bytes on a reused HTTP/1.1 connection.
    import http.client

    host, port = api.base_url.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request("POST", "/nope", body=b'{"x": 1}')
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 404
    assert resp.getheader("Connection") == "close"
    conn.close()


def test_entitlement_lookup(api, anon):
    api.webhook(created_event("cus_1", "sub_1"))

    status, ent = api.request("GET", "/entitlements/cus_1")
    assert status == 200
    assert (ent["plan"], ent["status"], ent["mrr_cents"]) == ("pro", "active", 9900)
    assert api.request("GET", "/entitlements/cus_nobody")[0] == 404
    assert anon.request("GET", "/entitlements/cus_1")[0] == 401


def test_reconcile_then_approve_flow(api, anon, stripe, tmp_path):
    api.webhook(created_event("cus_1", "sub_1"))
    api.webhook(created_event("cus_2", "sub_2"))
    stripe.subscriptions["sub_1"]["status"] = "canceled"  # outage: cancellation webhooks never arrive
    stripe.subscriptions["sub_2"]["status"] = "canceled"

    assert anon.request("POST", "/reconcile")[0] == 401
    status, body = api.request("POST", "/reconcile")
    assert status == 200
    report = body["report"]
    assert report["summary"]["ghost_access_leak_cents"] == 19800
    assert [p["customer_id"] for p in report["pending_approvals"]] == ["cus_1", "cus_2"]
    assert "| Ghost-access leak (MRR) | $198.00 |" in body["markdown"]
    assert (tmp_path / "reports" / f"drift-report-{report['report_date']}.md").exists()
    # Safety gate: nothing revoked yet.
    assert api.request("GET", "/entitlements/cus_1")[1]["plan"] == "pro"

    cus_1_repair, cus_2_repair = (p["repair_id"] for p in report["pending_approvals"])
    assert anon.request("POST", f"/repairs/{cus_1_repair}/approve")[0] == 401

    status, row = api.request("POST", f"/repairs/{cus_1_repair}/approve")
    assert (status, row["status"], row["customer_id"]) == (200, "approved_applied", "cus_1")
    assert api.request("GET", "/entitlements/cus_1")[1]["plan"] == "free"

    stripe.subscriptions["sub_2"]["status"] = "active"  # cus_2 paid again before approval
    status, row = api.request("POST", f"/repairs/{cus_2_repair}/approve")
    assert (status, row["status"]) == (200, "aborted_stale")
    assert api.request("GET", "/entitlements/cus_2")[1]["plan"] == "pro"


def test_reconcile_options_and_validation(api, stripe):
    # cus_1 and cus_2 pay in Stripe but have no local rows: locked-out payers, held for approval here.
    status, body = api.request("POST", "/reconcile", body={"auto_restore_payers": False})
    assert status == 200
    assert {r["status"] for r in body["report"]["repairs_this_run"]} == {"pending_approval"}

    assert api.request("POST", "/reconcile", body={"auto_restore_payers": "yes"})[0] == 400
    assert api.request("POST", "/reconcile", raw=b"[1, 2]")[0] == 400


def test_reconcile_fails_fast_with_502_on_stripe_error(api, stripe):
    def boom():
        raise StripeAPIError("rate limited", 429)

    stripe.list_subscriptions = boom
    status, body = api.request("POST", "/reconcile")
    assert status == 502
    assert "429" in body["error"]


def test_reconcile_shares_customer_lock_with_webhooks(api, server, stripe):
    api.webhook(created_event("cus_1", "sub_1"))
    stripe.subscriptions["sub_1"]["status"] = "canceled"
    result = {}
    worker = threading.Thread(target=lambda: result.update(zip(("status", "body"), api.request("POST", "/reconcile"))))

    with server.engine._customer_lock("cus_1"):  # a webhook projection for cus_1 in flight
        worker.start()
        worker.join(timeout=0.3)
        assert worker.is_alive(), "/reconcile did not wait for the customer lock"

    worker.join(timeout=5)
    assert result["status"] == 200
    assert result["body"]["report"]["summary"]["ghost_access_leak_cents"] == 9900


def test_approve_unknown_or_invalid_repair_ids(api):
    assert api.request("POST", "/repairs/999/approve")[0] == 404
    assert api.request("POST", "/repairs/abc/approve")[0] == 404


def test_routing_errors(api):
    assert api.request("GET", "/nope")[0] == 404
    assert api.request("GET", "/reconcile")[0] == 405
    assert api.request("POST", "/health")[0] == 405
    assert api.request("GET", "/repairs/1/approve")[0] == 405


def test_oversized_body_rejected_without_reading_it(api):
    parsed = urllib.parse.urlparse(api.base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.putrequest("POST", "/reconcile")
        conn.putheader("Authorization", f"Bearer {api.token}")
        conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 413
    finally:
        conn.close()


def test_chunked_transfer_encoding_rejected(api, server):
    parsed = urllib.parse.urlparse(api.base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.putrequest("POST", "/reconcile")
        conn.putheader("Authorization", f"Bearer {api.token}")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        assert json.loads(resp.read()) == {"error": "chunked Transfer-Encoding is not supported"}
        assert resp.getheader("Connection") == "close"
    finally:
        conn.close()
    with server.engine._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM local_entitlements").fetchone()[0] == 0


def test_duplicate_transfer_encoding_headers_rejected(api, server):
    parsed = urllib.parse.urlparse(api.base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.putrequest("POST", "/reconcile")
        conn.putheader("Authorization", f"Bearer {api.token}")
        conn.putheader("Transfer-Encoding", "identity")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        assert json.loads(resp.read()) == {"error": "chunked Transfer-Encoding is not supported"}
        assert resp.getheader("Connection") == "close"
    finally:
        conn.close()
    with server.engine._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM local_entitlements").fetchone()[0] == 0


def test_get_with_chunked_transfer_encoding_rejected(api):
    parsed = urllib.parse.urlparse(api.base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.putrequest("GET", "/health")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        assert json.loads(resp.read()) == {"error": "chunked Transfer-Encoding is not supported"}
        assert resp.getheader("Connection") == "close"
    finally:
        conn.close()
