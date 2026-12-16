#!/usr/bin/env python3
"""LedgerGuard read-only drift audit: one reconciliation against a live Stripe account, for discovery calls.

    STRIPE_API_KEY=rk_live_... python3 scripts/audit.py --local-csv entitlements.csv --out-dir audit/

Reads every subscription in the Stripe account (GET requests only: a restricted key with Subscriptions: Read
is enough) and, optionally, a CSV export of the app's entitlements:

    customer_id,subscription_id,plan,status
    cus_123,sub_456,pro,active

Both are loaded into a throwaway SQLite database in a temporary directory. The audit runs the same
reconciliation as the daily job, with auto-restores off, prints the Markdown MRR drift report, then deletes
the database. Nothing is written to Stripe, to the app, or to any LedgerGuard ledger.

Without --local-csv only Stripe-side drift is checked: duplicate subscriptions and skipped prices. Local
entitlements are then seeded from Stripe itself, because an empty local table would make every paying
customer look locked out.

Exit status: 0 report printed, 1 Stripe API error, 2 usage error (bad flags, unreadable CSV, no key).
"""
import argparse
import csv
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ledger_engine import ENTITLED_STATUSES, PLAN_MRR, LedgerGuardEngine, canonical_subscription  # noqa: E402
from src.reconciler import LedgerReconciler, ReconciliationAborted  # noqa: E402
from src.report import build_report, render_markdown, write_report  # noqa: E402
from src.stripe_adapter import StripeAPIError, StripeHTTPClient  # noqa: E402

CSV_COLUMNS = ("customer_id", "subscription_id", "plan", "status")
PLANS = ", ".join(PLAN_MRR)
# Stripe's subscription statuses. Anything else (an app's "paid", "enabled", ...) would silently count as no
# access and flag every payer as locked out, so it is rejected instead.
STRIPE_STATUSES = ENTITLED_STATUSES + ("canceled", "unpaid", "incomplete", "incomplete_expired", "paused")

LocalRow = Tuple[str, Optional[str], str, str, int]  # customer_id, subscription_id, plan, status, mrr_cents


def _row(customer_id: str, subscription_id: Optional[str], plan: str, status: str) -> LocalRow:
    mrr_cents = PLAN_MRR.get(plan, 0) * 100 if status in ENTITLED_STATUSES else 0
    return customer_id, subscription_id or None, plan, status, mrr_cents


def load_local_csv(path: str) -> List[LocalRow]:
    """Parse the app's entitlement export. Raises ValueError naming the file and line of the first problem."""
    try:
        handle = open(path, newline="", encoding="utf-8-sig")  # -sig: spreadsheets often prepend a BOM
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc.strerror}") from exc
    with handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{path}: CSV is empty (expected header: {','.join(CSV_COLUMNS)})")
        reader.fieldnames = [name.strip().lower() for name in reader.fieldnames]
        missing = [c for c in CSV_COLUMNS if c not in reader.fieldnames]
        if missing:
            raise ValueError(
                f"{path}: missing column(s): {', '.join(missing)} (expected header: {','.join(CSV_COLUMNS)})"
            )

        rows: List[LocalRow] = []
        first_seen: Dict[str, int] = {}
        for record in reader:
            line = reader.line_num
            customer_id, subscription_id, plan, status = ((record.get(c) or "").strip() for c in CSV_COLUMNS)
            plan, status = plan.lower(), status.lower()  # Stripe ids are case-sensitive; plan/status are not
            if not customer_id:
                raise ValueError(f"{path}:{line}: customer_id is empty")
            if customer_id in first_seen:
                raise ValueError(
                    f"{path}:{line}: duplicate customer_id {customer_id!r} (first on line {first_seen[customer_id]})"
                )
            if plan not in PLAN_MRR:
                raise ValueError(f"{path}:{line}: unknown plan {plan!r} (expected one of {PLANS})")
            if not status:
                raise ValueError(f"{path}:{line}: status is empty")
            if status not in STRIPE_STATUSES:
                raise ValueError(
                    f"{path}:{line}: unknown status {status!r} (expected Stripe's: {', '.join(STRIPE_STATUSES)})"
                )
            first_seen[customer_id] = line
            rows.append(_row(customer_id, subscription_id, plan, status))
        return rows


def parse_price_map(entries: List[str]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for entry in entries:
        price_id, sep, plan = entry.partition("=")
        price_id, plan = price_id.strip(), plan.strip().lower()
        if not sep or not price_id or plan not in PLAN_MRR:
            raise ValueError(f"--price-map {entry!r}: expected PRICE_ID=PLAN with PLAN one of {PLANS}")
        mapping[price_id] = plan
    return mapping


def rows_from_stripe(subs: List[Dict[str, Any]]) -> List[LocalRow]:
    """Mirror Stripe into local entitlements the way projection would, so only Stripe-side drift remains."""
    by_customer: Dict[str, List[Dict[str, Any]]] = {}
    for sub in subs:
        by_customer.setdefault(sub["customer"], []).append(sub)
    rows = []
    for customer_id, customer_subs in sorted(by_customer.items()):
        chosen = canonical_subscription(customer_subs)
        plan = chosen["plan"] if chosen["status"] in ENTITLED_STATUSES else "free"  # skipped subs have plan None
        rows.append(_row(customer_id, chosen["id"], plan, chosen["status"]))
    return rows


def run_audit(client: StripeHTTPClient, local_rows: Optional[List[LocalRow]]) -> Dict[str, Any]:
    """Reconcile `client`'s Stripe account against `local_rows` (None: Stripe-only) in a throwaway database."""
    with tempfile.TemporaryDirectory(prefix="ledgerguard-audit-") as tmp:
        # No webhooks are received, so the signing secret is a random placeholder.
        engine = LedgerGuardEngine(str(Path(tmp) / "audit.db"), secrets.token_hex(16), client)
        if local_rows is None:
            local_rows = rows_from_stripe(client.list_subscriptions())
        with engine._conn() as conn:
            conn.executemany(
                "INSERT INTO local_entitlements (customer_id, subscription_id, plan, status, mrr_cents)"
                " VALUES (?, ?, ?, ?, ?)",
                local_rows,
            )
        reconciler = LedgerReconciler(engine)
        # Read-only: nothing is auto-applied, every finding is reported as awaiting approval.
        return build_report(reconciler, reconciler.run_reconciliation(auto_restore_payers=False))


def main(argv: Optional[List[str]] = None, urlopen=None) -> int:
    parser = argparse.ArgumentParser(
        prog="audit.py",
        description="Read-only LedgerGuard drift audit: prints the Markdown MRR drift report. Never writes to Stripe.",
    )
    parser.add_argument(
        "--stripe-key", metavar="KEY",
        help="Stripe API key (default: $STRIPE_API_KEY). Prefer the env var: flags end up in shell history.",
    )
    parser.add_argument(
        "--local-csv", metavar="PATH",
        help="the app's entitlements, columns customer_id,subscription_id,plan,status. Omit for a Stripe-only audit.",
    )
    parser.add_argument("--out-dir", metavar="DIR", help="also write drift-report-YYYY-MM-DD.{md,json} here")
    parser.add_argument(
        "--price-map", metavar="PRICE_ID=PLAN", action="append", default=[],
        help=f"map a Stripe price to a plan ({PLANS}); repeatable. Needed for prices whose lookup key or "
             "metadata.plan is not a plan name.",
    )
    args = parser.parse_args(argv)

    key = args.stripe_key or os.environ.get("STRIPE_API_KEY")
    if not key:
        parser.error("no Stripe key: pass --stripe-key or set STRIPE_API_KEY")
    try:
        price_to_plan = parse_price_map(args.price_map)
        local_rows = load_local_csv(args.local_csv) if args.local_csv else None
    except ValueError as exc:
        parser.error(str(exc))

    if not key.startswith("rk_"):
        print(
            "warning: not a restricted key. The audit only reads, so a restricted key (rk_...) with "
            "Subscriptions: Read is enough.",
            file=sys.stderr,
        )
    if local_rows is None:
        mode = ("Stripe-only (no --local-csv): checks duplicate subscriptions and skipped prices; "
                "entitlement drift needs the app's data")
    else:
        mode = f"{len(local_rows)} local entitlement(s) from {args.local_csv}"
    print(f"LedgerGuard read-only audit, {mode}. Nothing is written to Stripe.", file=sys.stderr)

    client_options: Dict[str, Any] = {"price_to_plan": price_to_plan}
    if urlopen is not None:
        client_options["urlopen"] = urlopen
    try:
        report = run_audit(StripeHTTPClient(key, **client_options), local_rows)
    except StripeAPIError as exc:
        cause = exc.__cause__ if isinstance(exc, ReconciliationAborted) else exc  # the audit DB is discarded anyway
        print(f"error: {cause}", file=sys.stderr)
        if "cannot map price" in str(cause):
            print(f"hint: map it with --price-map PRICE_ID=PLAN (plans: {PLANS})", file=sys.stderr)
        return 1

    sys.stdout.write(render_markdown(report))
    if args.out_dir:
        md_path, json_path = write_report(report, args.out_dir)
        print(f"wrote {md_path} and {json_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
