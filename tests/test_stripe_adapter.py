import http.client
import io
import json
import urllib.error
from urllib.parse import parse_qs, urlparse

import pytest

from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from src.stripe_adapter import StripeAPIError, StripeHTTPClient, StripeNotFound
from tests.test_ledgerguard_loop1 import SECRET, sign_payload


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RawResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeUrlopen:
    """Stands in for urllib.request.urlopen: replays queued responses and records requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return FakeResponse(response)

    def query(self, i):
        return {k: v[0] for k, v in parse_qs(urlparse(self.requests[i].full_url).query).items()}


def stripe_sub(sub_id, customer, status="active", lookup_key="pro", price_id="price_pro", created=1734300000):
    return {
        "id": sub_id,
        "object": "subscription",
        "customer": customer,
        "status": status,
        "created": created,
        "items": {"object": "list", "data": [{"price": {"id": price_id, "lookup_key": lookup_key, "metadata": {}}}]},
    }


def http_error(code, message):
    body = io.BytesIO(json.dumps({"error": {"message": message}}).encode("utf-8"))
    return urllib.error.HTTPError("https://api.stripe.com/v1/x", code, "err", {}, body)


def test_api_key_from_env_and_bearer_auth(monkeypatch):
    monkeypatch.setenv("STRIPE_API_KEY", "sk_test_env")
    fake = FakeUrlopen(stripe_sub("sub_1", "cus_1"))

    StripeHTTPClient(urlopen=fake, stripe_version="2024-06-20").retrieve_subscription("sub_1")

    request = fake.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == "https://api.stripe.com/v1/subscriptions/sub_1"
    assert request.get_header("Authorization") == "Bearer sk_test_env"
    assert request.get_header("Stripe-version") == "2024-06-20"


def test_missing_api_key_raises(monkeypatch):
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="STRIPE_API_KEY"):
        StripeHTTPClient()


def test_retrieve_normalizes_subscription():
    sub = stripe_sub("sub_1", {"id": "cus_1", "object": "customer"}, status="trialing", lookup_key="basic")
    client = StripeHTTPClient("sk_test", urlopen=FakeUrlopen(sub))

    assert client.retrieve_subscription("sub_1") == {
        "id": "sub_1", "customer": "cus_1", "plan": "basic", "status": "trialing", "created": 1734300000,
    }


def test_plan_resolution_order_and_unmapped_price():
    by_map = stripe_sub("sub_1", "cus_1", lookup_key="pro", price_id="price_legacy")
    by_metadata = stripe_sub("sub_2", "cus_2", lookup_key=None)
    by_metadata["items"]["data"][0]["price"]["metadata"] = {"plan": "basic"}
    unmapped = stripe_sub("sub_3", "cus_3", lookup_key="enterprise_v2", price_id="price_ent")
    client = StripeHTTPClient(
        "sk_test", price_to_plan={"price_legacy": "basic"}, urlopen=FakeUrlopen(by_map, by_metadata, unmapped)
    )

    assert client.retrieve_subscription("sub_1")["plan"] == "basic"  # explicit map beats lookup_key
    assert client.retrieve_subscription("sub_2")["plan"] == "basic"
    with pytest.raises(StripeAPIError, match="cannot map price 'price_ent'"):
        client.retrieve_subscription("sub_3")


def test_unknown_price_to_plan_value_rejected():
    with pytest.raises(ValueError, match="unknown plan"):
        StripeHTTPClient("sk_test", price_to_plan={"price_123": "enterprise"})


@pytest.mark.parametrize("exc", [TimeoutError("timed out"), http.client.IncompleteRead(b"{")])
def test_mid_read_errors_become_stripe_api_error(exc):
    client = StripeHTTPClient("sk_test", urlopen=lambda request, timeout=None: RawResponse(exc))

    with pytest.raises(StripeAPIError):
        client.retrieve_subscription("sub_1")


@pytest.mark.parametrize("body", [b'{"id": "sub_1"', b"not json"])
def test_truncated_or_invalid_json_becomes_stripe_api_error(body):
    client = StripeHTTPClient("sk_test", urlopen=lambda request, timeout=None: RawResponse(body))

    with pytest.raises(StripeAPIError):
        client.retrieve_subscription("sub_1")


@pytest.mark.parametrize("body", [b"null", b"[]"])
def test_non_object_json_becomes_stripe_api_error(body):
    client = StripeHTTPClient("sk_test", urlopen=lambda request, timeout=None: RawResponse(body))

    with pytest.raises(StripeAPIError, match="expected JSON object"):
        client.retrieve_subscription("sub_1")


def test_subscription_id_is_url_escaped():
    fake = FakeUrlopen(stripe_sub("sub/../x", "cus_1"))
    StripeHTTPClient("sk_test", urlopen=fake).retrieve_subscription("sub/../x")
    assert fake.requests[0].full_url == "https://api.stripe.com/v1/subscriptions/sub%2F..%2Fx"


def test_list_follows_starting_after_pagination():
    fake = FakeUrlopen(
        {"object": "list", "has_more": True, "data": [stripe_sub("sub_1", "cus_1"), stripe_sub("sub_2", "cus_2")]},
        {"object": "list", "has_more": True, "data": [stripe_sub("sub_3", "cus_3", status="canceled")]},
        {"object": "list", "has_more": False, "data": [stripe_sub("sub_4", "cus_4")]},
    )
    client = StripeHTTPClient("sk_test", page_size=2, urlopen=fake)

    subs = client.list_subscriptions()

    assert [s["id"] for s in subs] == ["sub_1", "sub_2", "sub_3", "sub_4"]
    assert subs[2]["status"] == "canceled"
    assert fake.query(0) == {"status": "all", "limit": "2"}
    assert fake.query(1) == {"status": "all", "limit": "2", "starting_after": "sub_2"}
    assert fake.query(2) == {"status": "all", "limit": "2", "starting_after": "sub_3"}
    assert urlparse(fake.requests[0].full_url).path == "/v1/subscriptions"


def test_list_stops_on_empty_page_even_if_has_more():
    fake = FakeUrlopen({"object": "list", "has_more": True, "data": []})
    assert StripeHTTPClient("sk_test", urlopen=fake).list_subscriptions() == []
    assert len(fake.requests) == 1


def test_404_raises_not_found_which_is_a_lookup_error():
    client = StripeHTTPClient("sk_test", urlopen=FakeUrlopen(http_error(404, "No such subscription: 'sub_x'")))
    with pytest.raises(StripeNotFound, match="No such subscription") as info:
        client.retrieve_subscription("sub_x")
    assert isinstance(info.value, LookupError)
    assert info.value.status == 404


def test_other_http_and_network_errors_raise_stripe_api_error():
    client = StripeHTTPClient(
        "sk_test", urlopen=FakeUrlopen(http_error(401, "Invalid API Key provided"), urllib.error.URLError("timed out"))
    )
    with pytest.raises(StripeAPIError, match="401: Invalid API Key provided") as info:
        client.list_subscriptions()
    assert not isinstance(info.value, LookupError)
    with pytest.raises(StripeAPIError, match="network error: timed out"):
        client.list_subscriptions()


def test_engine_projects_from_live_api_not_webhook_payload(tmp_path):
    # Webhook claims Pro; Stripe's API says Basic. The engine must book Basic.
    live = stripe_sub("sub_1", "cus_alice", lookup_key="basic", price_id="price_basic")
    # Projection re-reads the triggering sub, then lists the customer's subscriptions to decide entitlement.
    fake = FakeUrlopen(live, {"object": "list", "has_more": False, "data": [live]})
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, StripeHTTPClient("sk_test", urlopen=fake))
    raw, sig = sign_payload({
        "id": "evt_1",
        "type": "customer.subscription.created",
        "created": 1734300001,
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "pro", "status": "active"}},
    })

    assert engine.ingest_webhook(raw, sig) == "projected"
    assert engine.get_entitlement("cus_alice")["plan"] == "basic"


def test_reconciler_runs_end_to_end_on_adapter(tmp_path):
    # Local row exists for a sub Stripe no longer has (404): reconciler treats it as ghost access.
    fake = FakeUrlopen(
        {"object": "list", "has_more": False, "data": []},  # bulk list
        {"object": "list", "has_more": False, "data": []},  # live customer-filtered list under lock
        http_error(404, "No such subscription: 'sub_gone'"),
    )
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, StripeHTTPClient("sk_test", urlopen=fake))
    reconciler = LedgerReconciler(engine)
    with engine._conn() as conn:
        reconciler._apply_entitlement_fix(conn, "cus_gone", "sub_gone", "pro", "active")

    report = reconciler.run_reconciliation()

    assert [(r["customer_id"], r["drift_type"], r["status"]) for r in report["repairs"]] == [
        ("cus_gone", "ghost_access", "pending_approval")
    ]
