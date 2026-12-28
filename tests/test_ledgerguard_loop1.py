import hmac
import hashlib
import json
import time
import pytest
from src.ledger_engine import LedgerGuardEngine

SECRET = "whsec_test_secret_123"


class FakeStripeAPI:
    def __init__(self, subscriptions):
        self.subscriptions = subscriptions
        self.retrieve_calls = 0

    def retrieve_subscription(self, sub_id: str):
        self.retrieve_calls += 1
        return self.subscriptions[sub_id]

    def list_subscriptions(self):
        return list(self.subscriptions.values())


def sign_payload(payload: dict, ts=None) -> tuple[bytes, str]:
    ts = int(time.time()) if ts is None else ts
    raw = json.dumps(payload).encode("utf-8")
    digest = hmac.new(SECRET.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={digest}"


def test_out_of_order_downgrade_converges_to_stripe_truth(tmp_path):
    # Canonical truth in Stripe: Alice downgraded to Basic ($29/mo)
    fake_stripe = FakeStripeAPI({
        "sub_1": {"id": "sub_1", "customer": "cus_alice", "plan": "basic", "status": "active"}
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)

    # Event 2 (updated -> basic) arrives BEFORE Event 1 (created -> pro)
    raw2, sig2 = sign_payload({
        "id": "evt_2",
        "type": "customer.subscription.updated",
        "created": 1734300010,
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "basic", "status": "active"}},
    })
    raw1, sig1 = sign_payload({
        "id": "evt_1",
        "type": "customer.subscription.created",
        "created": 1734300001,
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "pro", "status": "active"}},
    })

    assert engine.ingest_webhook(raw2, sig2) == "projected"
    assert engine.ingest_webhook(raw1, sig1) == "projected"

    ent = engine.get_entitlement("cus_alice")
    assert ent["plan"] == "basic"
    assert ent["mrr_cents"] == 2900


def test_duplicate_event_ids_and_dual_stripe_events_deduped(tmp_path):
    fake_stripe = FakeStripeAPI({
        "sub_9": {"id": "sub_9", "customer": "cus_bob", "plan": "pro", "status": "active"}
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)

    payload = {
        "id": "evt_orig",
        "type": "customer.subscription.updated",
        "created": 1734300050,
        "data": {"object": {"id": "sub_9", "customer": "cus_bob", "plan": "pro", "status": "active"}},
    }
    raw, sig = sign_payload(payload)
    assert engine.ingest_webhook(raw, sig) == "projected"
    # Exact retry
    assert engine.ingest_webhook(raw, sig) == "duplicate_ignored"

    # Stripe emits a second distinct event_id for the exact same object+type+created timestamp
    payload_twin = dict(payload, id="evt_twin_from_stripe")
    raw_twin, sig_twin = sign_payload(payload_twin)
    assert engine.ingest_webhook(raw_twin, sig_twin) == "duplicate_ignored"
    assert fake_stripe.retrieve_calls == 1


def test_invalid_hmac_rejected(tmp_path):
    fake_stripe = FakeStripeAPI({})
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake_stripe)
    raw = json.dumps({"id": "evt_bad", "type": "customer.subscription.created", "data": {"object": {"id": "s", "customer": "c"}}}).encode()
    with pytest.raises(ValueError, match="Invalid Stripe webhook signature"):
        engine.ingest_webhook(raw, "t=123,v1=deadbeef")
