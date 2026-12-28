import hmac
import hashlib
import inspect
import json
import sqlite3
import threading
import time
from typing import Dict, Any, List, Protocol, Optional

PLAN_MRR = {"free": 0, "basic": 29, "pro": 99}  # default monthly plan prices, in dollars
DEFAULT_PLAN_MRR_CENTS = {plan: dollars * 100 for plan, dollars in PLAN_MRR.items()}

# Statuses that keep paid access. past_due means Stripe is still retrying the card (dunning): the customer
# is entitled until Stripe gives up and cancels, so no code path may revoke them for it.
ENTITLED_STATUSES = ("active", "trialing", "past_due")


class StripeClientProtocol(Protocol):
    def retrieve_subscription(self, sub_id: str) -> Dict[str, Any]: ...
    def list_subscriptions(self, customer: Optional[str] = None) -> list[Dict[str, Any]]: ...


def resolve_plan_mrr_cents(custom: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    """The default plan prices with `custom` (monthly cents per plan) merged over them, validated."""
    prices = dict(DEFAULT_PLAN_MRR_CENTS)
    for plan, cents in (custom or {}).items():
        if plan not in PLAN_MRR:
            raise ValueError(f"unknown plan {plan!r} in plan_mrr_cents (plans: {', '.join(PLAN_MRR)})")
        if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:
            raise ValueError(f"plan price for {plan!r} must be a non-negative integer number of cents, got {cents!r}")
        prices[plan] = cents
    if prices["free"] != 0:
        raise ValueError("the free plan grants no paid access, so its price must be 0")
    return prices


def monthly_mrr_cents(sub: Dict[str, Any], plan_mrr_cents: Dict[str, int]) -> int:
    """What an entitled subscription is worth per month: Stripe's own price when the adapter could derive one
    (`mrr_cents`, from the price's unit_amount), else the plan's price from `plan_mrr_cents`."""
    if sub.get("mrr_cents") is not None:
        return int(sub["mrr_cents"])
    return plan_mrr_cents.get(sub.get("plan"), 0)


def canonical_subscription(subs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The one subscription that decides a customer's entitlement.

    An entitled subscription always beats a non-entitled one (so cancelling the old subscription during a
    plan switch cannot demote the new one); among entitled ones the oldest wins; if none is entitled the
    newest is reported. Order is by Stripe's `created`, list order breaks ties.
    """
    ordered = sorted(subs, key=lambda s: s.get("created") or 0)
    paid = [s for s in ordered if s.get("status") in ENTITLED_STATUSES and s.get("plan") != "free"]
    if paid:
        return paid[0]
    entitled = [s for s in ordered if s.get("status") in ENTITLED_STATUSES]
    return entitled[0] if entitled else (ordered[-1] if ordered else None)


def dedup_fingerprint(event: Dict[str, Any]) -> str:
    """Secondary dedup key (event_id is the primary one) for Stripe's twin Event objects.

    Stripe can emit two event ids for one state change; those carry identical `data`. Two *distinct* changes
    to one subscription can share object, type and `created` second, but never their `data` (object snapshot
    and previous_attributes), so the payload is part of the key. When in doubt this projects twice, which is
    harmless: projection re-reads Stripe. Dropping a real update is not.
    """
    obj = event["data"]["object"]
    payload = json.dumps(event["data"], sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{obj['id']}:{event['type']}:{int(event.get('created', 0))}:{digest}"


def _accepts_customer_filter(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "customer" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


class LedgerGuardEngine:
    def __init__(
        self,
        db_path: str,
        webhook_secret: str,
        stripe_client: StripeClientProtocol,
        plan_mrr_cents: Optional[Dict[str, int]] = None,
    ):
        """`plan_mrr_cents` overrides the default monthly plan prices (in cents), e.g. {"pro": 7900}. It prices
        subscriptions whose Stripe price has no usable unit_amount; LedgerReconciler uses the same map."""
        self.db_path = db_path
        self.plan_mrr_cents = resolve_plan_mrr_cents(plan_mrr_cents)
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

    def verify_signature(self, raw_body: bytes, signature_header: str, tolerance: int = 300) -> bool:
        # Stripe-style t=timestamp,v1=hex_digest verification. During a webhook secret rotation Stripe
        # signs with both secrets and sends several v1= entries: accept the event if any one matches.
        pairs = [item.split("=", 1) for item in signature_header.split(",") if "=" in item]
        ts = next((v for k, v in pairs if k == "t"), "")
        candidates = [v for k, v in pairs if k == "v1" and v]
        if not ts or not candidates:
            return False
        try:
            ts_int = int(ts)
        except ValueError:
            return False
        if abs(time.time() - ts_int) > tolerance:
            return False
        signed_payload = f"{ts}.".encode("utf-8") + raw_body
        expected = hmac.new(self.webhook_secret, signed_payload, hashlib.sha256).hexdigest().encode("ascii")
        return any(hmac.compare_digest(expected, c.encode("utf-8")) for c in candidates)

    def customer_subscriptions(self, customer_id: str) -> List[Dict[str, Any]]:
        """Every subscription (any status) the customer has in Stripe.

        Uses the client's server-side `customer` filter when it has one; clients whose list_subscriptions()
        takes no arguments are listed in full and filtered here.
        """
        lister = self.stripe_client.list_subscriptions
        subs = lister(customer=customer_id) if _accepts_customer_filter(lister) else lister()
        return [s for s in subs if s.get("customer") == customer_id]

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

        fingerprint = dedup_fingerprint(event)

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
                # Seen before (same event_id or Stripe twin). Only ignore it if it was actually projected:
                # a redelivery after a failed projection (e.g. Stripe API down -> 502) must project now.
                existing = conn.execute(
                    "SELECT event_id, processed FROM webhook_inbox WHERE event_id = ? OR dedup_fingerprint = ?",
                    (event_id, fingerprint),
                ).fetchone()
                if existing is None or existing["processed"]:
                    return "duplicate_ignored"
                event_id = existing["event_id"]

        # Treat webhook strictly as a hint -> re-read canonical state from Stripe API under per-customer lock
        self.project_subscription(customer_id=customer_id, sub_id=obj_id, event_id=event_id)
        return "projected"

    def project_subscription(self, customer_id: str, sub_id: str, event_id: Optional[str] = None) -> Dict[str, Any]:
        with self._customer_lock(customer_id):
            live_sub = self.stripe_client.retrieve_subscription(sub_id)
            # The webhook only names one subscription. Entitlement belongs to the customer, so decide it
            # across all of theirs; the live re-read replaces any (possibly stale) listed copy of that one.
            listed = self.customer_subscriptions(customer_id)
            subs = [live_sub if s.get("id") == live_sub["id"] else s for s in listed]
            if all(s.get("id") != live_sub["id"] for s in listed):
                subs.append(live_sub)
            chosen = canonical_subscription(subs)
            status = chosen["status"]
            plan = chosen["plan"] if status in ENTITLED_STATUSES else "free"
            mrr_cents = monthly_mrr_cents(chosen, self.plan_mrr_cents) if status in ENTITLED_STATUSES else 0
            sub_id = chosen["id"]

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
