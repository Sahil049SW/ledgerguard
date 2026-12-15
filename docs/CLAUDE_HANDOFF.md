# LedgerGuard — Engineering Contract & Current Codebase State

## 1. System Rules & Guardrails (Strict)
- **Hardware & Runtime:** Linux Mint 22.3, 8 GB RAM, no local GPU. Must run under 100 MB RAM with SQLite (`sqlite3`) and zero heavy containers.
- **Core Thesis:** Every incoming Stripe webhook is treated strictly as a *hint* to re-read canonical subscription state from the Stripe API under a per-customer `threading.Lock`. Never trust webhook arrival order or payload snapshots.
- **Safety Gate:** Safe restores (`locked_out_payer`) may auto-apply (`status='auto_applied'`). Destructive revocations (`ghost_access`) must always land in `repair_queue` with `status='pending_approval'` until explicitly approved via `approve_repair(repair_id)`.
- **Code Style:** Keep existing SQLite tables (`webhook_inbox`, `local_entitlements`, `repair_queue`), class names (`LedgerGuardEngine`, `LedgerReconciler`), and test signatures intact. Every new feature requires a pytest test that passes alongside the existing 8 tests.

## 2. Current File Tree
- `pyproject.toml`
- `src/naive_handler.py`
- `src/ledger_engine.py`
- `src/reconciler.py`
- `tests/test_naive_failures.py`
- `tests/test_ledgerguard_loop1.py`
- `tests/test_ledgerguard_loop2.py`

## 3. Existing Source & Test Files

### `pyproject.toml`
```python
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]
```

### `src/naive_handler.py`
```python
from dataclasses import dataclass, field
from typing import Dict, Any

PLAN_MRR = {"free": 0, "basic": 29, "pro": 99}

@dataclass
class NaiveBillingStore:
    # customer_id -> {"plan": str, "status": str, "sub_ids": list[str]}
    accounts: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def handle_webhook(self, event: Dict[str, Any]) -> None:
        etype = event["type"]
        obj = event["data"]["object"]
        cid = obj["customer"]
        sub_id = obj["id"]
        plan = obj.get("plan", "free")

        if etype == "customer.subscription.created":
            acct = self.accounts.setdefault(cid, {"plan": "free", "status": "inactive", "sub_ids": []})
            acct["plan"] = plan
            acct["status"] = "active"
            if sub_id not in acct["sub_ids"]:
                acct["sub_ids"].append(sub_id)

        elif etype == "customer.subscription.updated":
            if cid in self.accounts:
                self.accounts[cid]["plan"] = plan
                self.accounts[cid]["status"] = obj.get("status", "active")

        elif etype == "customer.subscription.deleted":
            if cid in self.accounts:
                self.accounts[cid]["plan"] = "free"
                self.accounts[cid]["status"] = "canceled"
```

### `src/ledger_engine.py`
```python
import hmac
import hashlib
import json
import sqlite3
import threading
from typing import Dict, Any, Protocol, Optional

PLAN_MRR = {"free": 0, "basic": 29, "pro": 99}


class StripeClientProtocol(Protocol):
    def retrieve_subscription(self, sub_id: str) -> Dict[str, Any]: ...
    def list_subscriptions(self) -> list[Dict[str, Any]]: ...


class LedgerGuardEngine:
    def __init__(self, db_path: str, webhook_secret: str, stripe_client: StripeClientProtocol):
        self.db_path = db_path
        self.webhook_secret = webhook_secret.encode("utf-8")
        self.stripe_client = stripe_client
        self._locks: Dict[str, threading.Lock] = {}
        self._global_lock = threading.Lock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS webhook_inbox (
                    event_id TEXT PRIMARY KEY,
                    dedup_fingerprint TEXT UNIQUE NOT NULL,
                    event_type TEXT NOT NULL,
                    object_id TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    raw_payload TEXT NOT NULL,
                    processed INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS local_entitlements (
                    customer_id TEXT PRIMARY KEY,
                    subscription_id TEXT,
                    plan TEXT NOT NULL,
                    status TEXT NOT NULL,
                    mrr_cents INTEGER NOT NULL,
                    updated_from_sub_version INTEGER DEFAULT 0
                );
                """
            )

    def _customer_lock(self, customer_id: str) -> threading.Lock:
        with self._global_lock:
            if customer_id not in self._locks:
                self._locks[customer_id] = threading.Lock()
            return self._locks[customer_id]

    def verify_signature(self, raw_body: bytes, signature_header: str) -> bool:
        # Stripe-style t=timestamp,v1=hex_digest verification
        parts = dict(item.split("=", 1) for item in signature_header.split(",") if "=" in item)
        ts = parts.get("t", "")
        v1 = parts.get("v1", "")
        if not ts or not v1:
            return False
        signed_payload = f"{ts}.".encode("utf-8") + raw_body
        expected = hmac.new(self.webhook_secret, signed_payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, v1)

    def ingest_webhook(self, raw_body: bytes, signature_header: str) -> str:
        if not self.verify_signature(raw_body, signature_header):
            raise ValueError("Invalid Stripe webhook signature")

        event = json.loads(raw_body.decode("utf-8"))
        event_id = event["id"]
        etype = event["type"]
        created_ts = int(event.get("created", 0))
        obj = event["data"]["object"]
        obj_id = obj["id"]
        customer_id = obj["customer"]

        # Secondary dedup key prevents Stripe's duplicate Event objects for one state change
        fingerprint = f"{obj_id}:{etype}:{created_ts}"

        with self._conn() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO webhook_inbox (event_id, dedup_fingerprint, event_type, object_id, created_ts, raw_payload)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, fingerprint, etype, obj_id, created_ts, raw_body.decode("utf-8")),
                )
            except sqlite3.IntegrityError:
                return "duplicate_ignored"

        # Treat webhook strictly as a hint -> re-read canonical state from Stripe API under per-customer lock
        self.project_subscription(customer_id=customer_id, sub_id=obj_id, event_id=event_id)
        return "projected"

    def project_subscription(self, customer_id: str, sub_id: str, event_id: Optional[str] = None) -> Dict[str, Any]:
        with self._customer_lock(customer_id):
            live_sub = self.stripe_client.retrieve_subscription(sub_id)
            status = live_sub["status"]
            plan = live_sub["plan"] if status in ("active", "trialing") else "free"
            mrr_cents = PLAN_MRR.get(plan, 0) * 100

            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO local_entitlements (customer_id, subscription_id, plan, status, mrr_cents)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(customer_id) DO UPDATE SET
                        subscription_id = excluded.subscription_id,
                        plan = excluded.plan,
                        status = excluded.status,
                        mrr_cents = excluded.mrr_cents
                    """,
                    (customer_id, sub_id, plan, status, mrr_cents),
                )
                if event_id:
                    conn.execute("UPDATE webhook_inbox SET processed = 1 WHERE event_id = ?", (event_id,))

            return {"customer_id": customer_id, "plan": plan, "status": status, "mrr_cents": mrr_cents}

    def get_entitlement(self, customer_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM local_entitlements WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            return dict(row) if row else None
```

### `src/reconciler.py`
```python
import json
from dataclasses import dataclass
from typing import Dict, Any, List
from src.ledger_engine import LedgerGuardEngine, PLAN_MRR


@dataclass
class DriftItem:
    customer_id: str
    subscription_id: str
    drift_type: str  # ghost_access | locked_out_payer | plan_mismatch | duplicate_subscription
    local_plan: str
    stripe_plan: str
    mrr_delta_cents: int
    recommended_action: str


class LedgerReconciler:
    def __init__(self, engine: LedgerGuardEngine):
        self.engine = engine
        self._init_repair_table()

    def _init_repair_table(self) -> None:
        with self.engine._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS repair_queue (
                    repair_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL,
                    subscription_id TEXT NOT NULL,
                    drift_type TEXT NOT NULL,
                    local_plan TEXT NOT NULL,
                    target_plan TEXT NOT NULL,
                    target_status TEXT NOT NULL,
                    mrr_delta_cents INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_approval'
                );
                """
            )

    def run_reconciliation(self, auto_restore_payers: bool = True) -> Dict[str, Any]:
        stripe_subs = self.engine.stripe_client.list_subscriptions()

        with self.engine._conn() as conn:
            local_rows = {
                row["customer_id"]: dict(row)
                for row in conn.execute("SELECT * FROM local_entitlements").fetchall()
            }

        # Group active subscriptions by customer to detect duplicates
        active_by_customer: Dict[str, List[Dict[str, Any]]] = {}
        latest_by_customer: Dict[str, Dict[str, Any]] = {}

        for sub in stripe_subs:
            cid = sub["customer"]
            latest_by_customer[cid] = sub
            if sub["status"] in ("active", "trialing"):
                active_by_customer.setdefault(cid, []).append(sub)

        drifts: List[DriftItem] = []

        # 1. Check duplicate active subscriptions in Stripe
        for cid, subs in active_by_customer.items():
            if len(subs) > 1:
                extra_mrr = sum(PLAN_MRR.get(s["plan"], 0) * 100 for s in subs[1:])
                drifts.append(
                    DriftItem(
                        customer_id=cid,
                        subscription_id=subs[-1]["id"],
                        drift_type="duplicate_subscription",
                        local_plan=local_rows.get(cid, {}).get("plan", "free"),
                        stripe_plan=subs[0]["plan"],
                        mrr_delta_cents=extra_mrr,
                        recommended_action="flag_duplicate_sub_before_invoice",
                    )
                )

        # 2. Diff Stripe canonical state against local entitlements
        seen_customers = set(latest_by_customer.keys()) | set(local_rows.keys())
        for cid in sorted(seen_customers):
            sub = latest_by_customer.get(cid)
            local = local_rows.get(cid)

            stripe_active = sub is not None and sub["status"] in ("active", "trialing")
            stripe_plan = sub["plan"] if stripe_active else "free"
            stripe_status = sub["status"] if sub else "canceled"
            stripe_mrr = PLAN_MRR.get(stripe_plan, 0) * 100

            local_active = local is not None and local["status"] in ("active", "trialing") and local["plan"] != "free"
            local_plan = local["plan"] if local else "free"
            local_mrr = local["mrr_cents"] if local else 0

            if local_active and not stripe_active:
                # Ghost access: canceled/unpaid in Stripe, still active locally -> revenue leak
                drifts.append(
                    DriftItem(
                        customer_id=cid,
                        subscription_id=sub["id"] if sub else (local["subscription_id"] or ""),
                        drift_type="ghost_access",
                        local_plan=local_plan,
                        stripe_plan="free",
                        mrr_delta_cents=local_mrr,
                        recommended_action="revoke_to_free",
                    )
                )
            elif stripe_active and not local_active:
                # Locked-out payer: paying in Stripe, free/inactive locally
                drifts.append(
                    DriftItem(
                        customer_id=cid,
                        subscription_id=sub["id"],
                        drift_type="locked_out_payer",
                        local_plan=local_plan,
                        stripe_plan=stripe_plan,
                        mrr_delta_cents=stripe_mrr,
                        recommended_action="restore_paid_access",
                    )
                )
            elif stripe_active and local_active and stripe_plan != local_plan:
                drifts.append(
                    DriftItem(
                        customer_id=cid,
                        subscription_id=sub["id"],
                        drift_type="plan_mismatch",
                        local_plan=local_plan,
                        stripe_plan=stripe_plan,
                        mrr_delta_cents=abs(local_mrr - stripe_mrr),
                        recommended_action=f"sync_plan_to_{stripe_plan}",
                    )
                )

        # 3. Enqueue repairs (safe payer restores auto-apply; revocations require approval)
        queued = []
        with self.engine._conn() as conn:
            for d in drifts:
                target_status = "active" if d.stripe_plan != "free" else "canceled"
                is_safe_restore = d.drift_type == "locked_out_payer" and auto_restore_payers
                status = "auto_applied" if is_safe_restore else "pending_approval"

                cur = conn.execute(
                    """
                    INSERT INTO repair_queue
                    (customer_id, subscription_id, drift_type, local_plan, target_plan, target_status, mrr_delta_cents, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (d.customer_id, d.subscription_id, d.drift_type, d.local_plan, d.stripe_plan, target_status, d.mrr_delta_cents, status),
                )
                repair_id = cur.lastrowid

                if is_safe_restore:
                    self._apply_entitlement_fix(conn, d.customer_id, d.subscription_id, d.stripe_plan, target_status)

                queued.append({
                    "repair_id": repair_id,
                    "customer_id": d.customer_id,
                    "drift_type": d.drift_type,
                    "mrr_delta_dollars": d.mrr_delta_cents / 100.0,
                    "status": status,
                })

        total_leak_cents = sum(d.mrr_delta_cents for d in drifts if d.drift_type == "ghost_access")
        total_at_risk_cents = sum(d.mrr_delta_cents for d in drifts)

        return {
            "drift_count": len(drifts),
            "ghost_access_leak_dollars": total_leak_cents / 100.0,
            "total_mrr_at_risk_dollars": total_at_risk_cents / 100.0,
            "repairs": queued,
        }

    def approve_repair(self, repair_id: int) -> Dict[str, Any]:
        with self.engine._conn() as conn:
            row = conn.execute("SELECT * FROM repair_queue WHERE repair_id = ?", (repair_id,)).fetchone()
            if not row:
                raise ValueError(f"Repair {repair_id} not found")
            if row["status"] != "pending_approval":
                return dict(row)

            self._apply_entitlement_fix(
                conn, row["customer_id"], row["subscription_id"], row["target_plan"], row["target_status"]
            )
            conn.execute("UPDATE repair_queue SET status = 'approved_applied' WHERE repair_id = ?", (repair_id,))
            updated = conn.execute("SELECT * FROM repair_queue WHERE repair_id = ?", (repair_id,)).fetchone()
            return dict(updated)

    def _apply_entitlement_fix(self, conn, customer_id: str, sub_id: str, plan: str, status: str) -> None:
        mrr_cents = PLAN_MRR.get(plan, 0) * 100
        conn.execute(
            """
            INSERT INTO local_entitlements (customer_id, subscription_id, plan, status, mrr_cents)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(customer_id) DO UPDATE SET
                subscription_id = excluded.subscription_id,
                plan = excluded.plan,
                status = excluded.status,
                mrr_cents = excluded.mrr_cents
            """,
            (customer_id, sub_id, plan, status, mrr_cents),
        )
```

### `tests/test_naive_failures.py`
```python
from src.naive_handler import NaiveBillingStore

def test_failure_1_out_of_order_downgrade_leaves_ghost_pro():
    """
    Stripe sends subscription.updated (Pro -> Basic) BEFORE subscription.created (Pro).
    Naive handler drops the update because account doesn't exist yet, then overwrites with Pro.
    """
    store = NaiveBillingStore()

    # Arrives first (t+2s in Stripe, delivered early)
    store.handle_webhook({
        "id": "evt_2",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "basic", "status": "active"}}
    })
    # Arrives second (t+0s in Stripe, delayed in transit)
    store.handle_webhook({
        "id": "evt_1",
        "type": "customer.subscription.created",
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "pro"}}
    })

    # Bug: Alice pays $29 (Basic) in Stripe, but local state grants $99 (Pro) -> $70/mo MRR leak
    assert store.accounts["cus_alice"]["plan"] == "pro"

def test_failure_2_missed_webhook_during_outage_leaves_ghost_access():
    """
    Receiver goes down; 2 customers cancel in Stripe; endpoint disabled/events missed.
    Naive handler has no nightly reconciler, so ghost access stays active forever.
    """
    store = NaiveBillingStore()
    for cid, sub in [("cus_1", "sub_1"), ("cus_2", "sub_2")]:
        store.handle_webhook({
            "id": f"evt_create_{cid}",
            "type": "customer.subscription.created",
            "data": {"object": {"id": sub, "customer": cid, "plan": "pro"}}
        })

    # Stripe ground truth after outage: both canceled (webhook never arrived)
    stripe_ground_truth = {
        "cus_1": {"plan": "free", "status": "canceled"},
        "cus_2": {"plan": "free", "status": "canceled"},
    }

    # Bug: Local store still thinks both are active Pro ($198/mo unbilled ghost access)
    assert store.accounts["cus_1"]["status"] == "active"
    assert store.accounts["cus_2"]["status"] == "active"
    assert store.accounts["cus_1"]["status"] != stripe_ground_truth["cus_1"]["status"]
```

### `tests/test_ledgerguard_loop1.py`
```python
import hmac
import hashlib
import json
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


def sign_payload(payload: dict, ts: int = 1734300000) -> tuple[bytes, str]:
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
```

### `tests/test_ledgerguard_loop2.py`
```python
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
```
