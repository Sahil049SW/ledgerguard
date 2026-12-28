import logging
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional
from src.ledger_engine import ENTITLED_STATUSES, LedgerGuardEngine, monthly_mrr_cents
from src.stripe_adapter import StripeAPIError

log = logging.getLogger("ledgerguard.reconciler")

ACTIVE_STATUSES = ENTITLED_STATUSES  # same definition as webhook projection, or every run flags what it wrote


def _is_active(sub: Optional[Dict[str, Any]]) -> bool:
    return sub is not None and sub.get("status") in ACTIVE_STATUSES


def _is_paid_active(sub: Optional[Dict[str, Any]]) -> bool:
    return _is_active(sub) and sub.get("plan") != "free"


def _implied_plan(sub: Optional[Dict[str, Any]]) -> str:
    return sub["plan"] if _is_active(sub) else "free"


@dataclass
class DriftItem:
    customer_id: str
    subscription_id: str
    drift_type: str  # ghost_access | locked_out_payer | plan_mismatch | duplicate_subscription
    local_plan: str
    stripe_plan: str
    mrr_delta_cents: int
    recommended_action: str
    stripe_mrr_cents: int = 0  # what the canonical Stripe subscription bills per month (0 if not entitled)
    stripe_status: str = ""  # live Stripe lifecycle status to project when this repair is applied


@dataclass
class _RunProgress:
    """What a reconciliation run has committed so far. A customer's results are added only after that
    customer's database transaction has committed, so an aborted run never reports rolled-back work."""

    drifts: List[DriftItem] = field(default_factory=list)
    repairs: List[Dict[str, Any]] = field(default_factory=list)
    resolved: List[int] = field(default_factory=list)
    skipped_by_price: Dict[str, set] = field(default_factory=dict)
    current_customer: Optional[str] = None
    customers_completed: int = 0

    def result(self) -> Dict[str, Any]:
        leak_cents = sum(d.mrr_delta_cents for d in self.drifts if d.drift_type == "ghost_access")
        return {
            "drift_count": len(self.drifts),
            "ghost_access_leak_dollars": leak_cents / 100.0,
            "total_mrr_at_risk_dollars": sum(d.mrr_delta_cents for d in self.drifts) / 100.0,
            "repairs": self.repairs,
            "resolved_repair_ids": sorted(self.resolved),
            "skipped_unmapped_prices": [
                {"price_id": price, "subscription_count": len(ids)}
                for price, ids in sorted(self.skipped_by_price.items())
            ],
        }

    def partial_result(self) -> Dict[str, Any]:
        return {
            **self.result(),
            "failed_customer_id": self.current_customer,
            "customers_completed": self.customers_completed,
        }


def _committed_summary(partial: Dict[str, Any]) -> str:
    auto = sum(1 for r in partial["repairs"] if r["status"] == "auto_applied")
    return (
        f"committed before abort: {auto} auto-applied, {len(partial['repairs']) - auto} queued for approval, "
        f"{len(partial['resolved_repair_ids'])} resolved"
    )


class ReconciliationAborted(StripeAPIError):
    """A Stripe call failed partway through run_reconciliation().

    Each customer's repairs commit as soon as that customer is done, so restores auto-applied and pending
    repairs resolved for earlier customers are already in the database. `partial` is the run result for
    exactly that committed work: the usual result keys plus `failed_customer_id` (None if the failure came
    before any customer, e.g. the bulk list) and `customers_completed`. `status` is the Stripe HTTP status.
    """

    def __init__(self, cause: StripeAPIError, partial: Dict[str, Any]):
        cid = partial["failed_customer_id"]
        where = f"at customer {cid!r}" if cid is not None else "before any customer was processed"
        super().__init__(f"reconciliation aborted {where} ({_committed_summary(partial)}): {cause}")
        self.status = cause.status
        self.partial = partial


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
        """Detect drift for every customer, queue repairs and auto-apply safe payer restores.

        Raises ReconciliationAborted (a StripeAPIError) if a Stripe call fails partway; its `partial` lists
        the work already committed. Any other error is logged with that same partial work and re-raised.
        """
        run = _RunProgress()
        try:
            self._reconcile_customers(run, auto_restore_payers)
        except Exception as exc:
            partial = run.partial_result()
            log.error(
                "reconciliation aborted at customer %r after %d completed customer(s): %s. "
                "Committed before abort: repairs=%s resolved_repair_ids=%s",
                partial["failed_customer_id"], partial["customers_completed"], exc,
                [f"#{r['repair_id']} {r['customer_id']} {r['drift_type']} {r['status']}" for r in partial["repairs"]],
                partial["resolved_repair_ids"],
            )
            if isinstance(exc, StripeAPIError):
                raise ReconciliationAborted(exc, partial) from exc
            raise
        return run.result()

    def _reconcile_customers(self, run: _RunProgress, auto_restore_payers: bool) -> None:
        # The bulk list is a cheap snapshot used to find candidates; it can be stale by the time
        # we act on it, so every candidate is re-read from Stripe under the customer's lock.
        subs_by_customer: Dict[str, List[Dict[str, Any]]] = {}
        for sub in self.engine.stripe_client.list_subscriptions():
            subs_by_customer.setdefault(sub["customer"], []).append(sub)
            if sub.get("unmapped_price") is not None:  # final-status sub the adapter could not map to a plan
                run.skipped_by_price.setdefault(sub["unmapped_price"], set()).add(sub["id"])

        with self.engine._conn() as conn:
            local_customers = {
                row["customer_id"] for row in conn.execute("SELECT customer_id FROM local_entitlements")
            }
            pending_types: Dict[str, set] = {}
            for row in conn.execute("SELECT customer_id, drift_type FROM repair_queue WHERE status = 'pending_approval'"):
                pending_types.setdefault(row["customer_id"], set()).add(row["drift_type"])

        for cid in sorted(set(subs_by_customer) | local_customers):
            run.current_customer = cid
            # Same lock as LedgerGuardEngine.project_subscription: a webhook projection for this
            # customer cannot interleave with detection, enqueueing or auto-applied repairs.
            with self.engine._customer_lock(cid):
                customer_pending = pending_types.get(cid, set())
                customer_drifts = self._detect_customer_drift(
                    cid, subs_by_customer.get(cid, []), force_refresh=bool(customer_pending)
                )
                gone = customer_pending - {d.drift_type for d in customer_drifts}
                customer_repairs: List[Dict[str, Any]] = []
                customer_resolved: List[int] = []
                if customer_drifts or gone:
                    with self.engine._conn() as conn:  # commits on exit, rolls back if anything raises
                        # Pending repairs whose drift no longer exists in live Stripe state are closed,
                        # so reports stop counting MRR that is no longer at risk.
                        for drift_type in sorted(gone):
                            customer_resolved += [
                                r["repair_id"]
                                for r in conn.execute(
                                    """
                                    SELECT repair_id FROM repair_queue
                                    WHERE customer_id = ? AND drift_type = ? AND status = 'pending_approval'
                                    """,
                                    (cid, drift_type),
                                )
                            ]
                            conn.execute(
                                """
                                UPDATE repair_queue SET status = 'resolved'
                                WHERE customer_id = ? AND drift_type = ? AND status = 'pending_approval'
                                """,
                                (cid, drift_type),
                            )
                        for d in customer_drifts:
                            customer_repairs.append(self._enqueue_repair(conn, d, auto_restore_payers))
                # Committed: only now does this customer's work count as done.
                run.drifts.extend(customer_drifts)
                run.repairs.extend(customer_repairs)
                run.resolved.extend(customer_resolved)
            run.customers_completed += 1

    def _detect_customer_drift(
        self, cid: str, snapshot_subs: List[Dict[str, Any]], force_refresh: bool = False
    ) -> List[DriftItem]:
        """Caller must hold the customer's lock. force_refresh re-reads Stripe even if the snapshot looks clean."""
        local = self.engine.get_entitlement(cid)
        if not force_refresh and not self._diff_customer(cid, snapshot_subs, local):
            return []

        # Candidate drift: confirm against live Stripe state before queueing or applying anything.
        sub_ids = [s["id"] for s in snapshot_subs]
        if local and local["subscription_id"] and local["subscription_id"] not in sub_ids:
            sub_ids.append(local["subscription_id"])
        for s in self.engine.customer_subscriptions(cid):
            if s["id"] not in sub_ids:
                sub_ids.append(s["id"])
        fresh_subs = [s for s in (self._retrieve_or_none(sid) for sid in sub_ids) if s is not None]
        return self._diff_customer(cid, fresh_subs, local)

    def _diff_customer(
        self, cid: str, subs: List[Dict[str, Any]], local: Optional[Dict[str, Any]]
    ) -> List[DriftItem]:
        # Oldest first when Stripe gives `created`; otherwise list order is kept (stable sort).
        subs = sorted(subs, key=lambda s: s.get("created") or 0)
        active = [s for s in subs if _is_paid_active(s)]
        local_plan = local["plan"] if local else "free"
        drifts: List[DriftItem] = []

        # 1. Duplicate active subscriptions in Stripe: the oldest is primary, the rest are extra.
        if len(active) > 1:
            drifts.append(
                DriftItem(
                    customer_id=cid,
                    subscription_id=active[-1]["id"],
                    drift_type="duplicate_subscription",
                    local_plan=local_plan,
                    stripe_plan=active[0]["plan"],
                    mrr_delta_cents=sum(self._monthly(s) for s in active[1:]),
                    recommended_action="flag_duplicate_sub_before_invoice",
                    stripe_status=active[0].get("status", "active"),
                )
            )

        # 2. Canonical subscription: an active/trialing one always beats a canceled one,
        #    whatever order Stripe listed them in; otherwise the newest.
        sub = active[0] if active else (subs[-1] if subs else None)

        stripe_active = _is_paid_active(sub)
        stripe_plan = _implied_plan(sub)
        stripe_mrr = self._monthly(sub) if stripe_active else 0

        local_active = _is_paid_active(local)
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
                    stripe_status=sub.get("status", "") if sub else "",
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
                    stripe_mrr_cents=stripe_mrr,
                    stripe_status=sub.get("status", "active"),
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
                    stripe_mrr_cents=stripe_mrr,
                    stripe_status=sub.get("status", "active"),
                )
            )
        return drifts

    def _enqueue_repair(self, conn, d: DriftItem, auto_restore_payers: bool) -> Dict[str, Any]:
        """Caller must hold the customer's lock. Safe payer restores auto-apply; the rest wait for approval."""
        target_status = "canceled" if d.stripe_plan == "free" else (d.stripe_status or "active")
        is_safe_restore = d.drift_type == "locked_out_payer" and auto_restore_payers
        status = "auto_applied" if is_safe_restore else "pending_approval"

        # At most one pending repair per (customer, drift_type): refresh/reuse it instead of piling up.
        existing = conn.execute(
            """
            SELECT repair_id FROM repair_queue
            WHERE customer_id = ? AND drift_type = ? AND status = 'pending_approval'
            ORDER BY repair_id LIMIT 1
            """,
            (d.customer_id, d.drift_type),
        ).fetchone()

        if existing:
            repair_id = existing["repair_id"]
            conn.execute(
                """
                UPDATE repair_queue
                SET subscription_id = ?, local_plan = ?, target_plan = ?, target_status = ?, mrr_delta_cents = ?, status = ?
                WHERE repair_id = ?
                """,
                (d.subscription_id, d.local_plan, d.stripe_plan, target_status, d.mrr_delta_cents, status, repair_id),
            )
        else:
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
            self._apply_entitlement_fix(
                conn, d.customer_id, d.subscription_id, d.stripe_plan, target_status, mrr_cents=d.stripe_mrr_cents
            )

        return {
            "repair_id": repair_id,
            "customer_id": d.customer_id,
            "drift_type": d.drift_type,
            "mrr_delta_cents": d.mrr_delta_cents,
            "mrr_delta_dollars": d.mrr_delta_cents / 100.0,
            "status": status,
            "already_pending": existing is not None,
        }

    def approve_repair(self, repair_id: int) -> Dict[str, Any]:
        row = self._get_repair(repair_id)
        with self.engine._customer_lock(row["customer_id"]):
            row = self._get_repair(repair_id)  # re-read: another approver may have won the race
            if row["status"] != "pending_approval":
                return row

            # Stripe may have changed between detection and approval: never apply a stale repair.
            fresh = self._retrieve_or_none(row["subscription_id"])
            new_status = "aborted_stale" if self._repair_is_stale(row, fresh) else "approved_applied"
            with self.engine._conn() as conn:
                # A duplicate flag is an acknowledgement only: its row names the *extra* subscription and
                # the primary's plan, and writing that over local_entitlements would repoint the customer.
                if new_status == "approved_applied" and row["drift_type"] != "duplicate_subscription":
                    # A restore or plan sync books what the re-read subscription bills; a revocation books 0.
                    entitled = _is_active(fresh) and row["target_plan"] != "free"
                    mrr_cents = self._monthly(fresh) if entitled else None
                    apply_status = fresh["status"] if entitled else row["target_status"]
                    self._apply_entitlement_fix(
                        conn, row["customer_id"], row["subscription_id"], row["target_plan"], apply_status,
                        mrr_cents=mrr_cents,
                    )
                conn.execute("UPDATE repair_queue SET status = ? WHERE repair_id = ?", (new_status, repair_id))
            return self._get_repair(repair_id)

    def _get_repair(self, repair_id: int) -> Dict[str, Any]:
        with self.engine._conn() as conn:
            row = conn.execute("SELECT * FROM repair_queue WHERE repair_id = ?", (repair_id,)).fetchone()
        if not row:
            raise ValueError(f"Repair {repair_id} not found")
        return dict(row)

    def _monthly(self, sub: Dict[str, Any]) -> int:
        return monthly_mrr_cents(sub, self.engine.plan_mrr_cents)

    def _repair_is_stale(self, row: Dict[str, Any], fresh: Optional[Dict[str, Any]]) -> bool:
        """`fresh` is the repair's subscription as just re-read from Stripe (None if it no longer exists)."""
        if row["drift_type"] == "duplicate_subscription":
            # Stale once the extra subscription is no longer billing.
            return not _is_active(fresh)

        if row["target_plan"] == "free":
            # Revocation: abort if the customer is paying again, on this subscription or on the
            # one the local entitlement now points to (e.g. they resubscribed and a webhook landed).
            local = self.engine.get_entitlement(row["customer_id"])
            local_sub_id = local["subscription_id"] if local else None
            if local_sub_id and local_sub_id != row["subscription_id"]:
                if _is_paid_active(self._retrieve_or_none(local_sub_id)):
                    return True
            if _is_paid_active(fresh):
                return True
            # ...or on a subscription we have not projected yet (resubscribed under a new id, webhook
            # still in flight): look at everything the customer has before taking access away.
            return any(_is_paid_active(s) for s in self.engine.customer_subscriptions(row["customer_id"]))

        # Restore / plan sync: only valid if Stripe still implies exactly the target plan.
        return _implied_plan(fresh) != row["target_plan"]

    def _retrieve_or_none(self, sub_id: Optional[str]) -> Optional[Dict[str, Any]]:
        # Clients signal an unknown subscription with LookupError (KeyError in fakes,
        # StripeNotFound in src.stripe_adapter).
        if not sub_id:
            return None
        try:
            return self.engine.stripe_client.retrieve_subscription(sub_id)
        except LookupError:
            return None

    def _apply_entitlement_fix(
        self, conn, customer_id: str, sub_id: str, plan: str, status: str, mrr_cents: Optional[int] = None
    ) -> None:
        if mrr_cents is None:  # no Stripe amount at hand: the plan's price (0 for free)
            mrr_cents = self.engine.plan_mrr_cents.get(plan, 0)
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
