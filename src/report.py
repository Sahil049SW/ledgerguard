"""Daily MRR drift report: a JSON document plus a Markdown rendering of the same data.

Money is kept in integer cents throughout; Markdown formats it as dollars.

    result = reconciler.run_reconciliation()
    report = build_report(reconciler, result)
    md_path, json_path = write_report(report, "reports/")
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from src.reconciler import LedgerReconciler

DRIFT_TYPES = ("ghost_access", "locked_out_payer", "plan_mismatch", "duplicate_subscription")


def build_report(
    reconciler: LedgerReconciler, run_result: Dict[str, Any], now: Optional[datetime] = None
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    repairs = run_result["repairs"]

    by_type = {t: {"count": 0, "mrr_cents": 0} for t in DRIFT_TYPES}
    for r in repairs:
        bucket = by_type.setdefault(r["drift_type"], {"count": 0, "mrr_cents": 0})
        bucket["count"] += 1
        bucket["mrr_cents"] += r["mrr_delta_cents"]

    with reconciler.engine._conn() as conn:
        booked_cents = conn.execute("SELECT COALESCE(SUM(mrr_cents), 0) FROM local_entitlements").fetchone()[0]
        pending = [
            dict(row)
            for row in conn.execute(
                """
                SELECT repair_id, customer_id, subscription_id, drift_type, local_plan, target_plan, mrr_delta_cents
                FROM repair_queue WHERE status = 'pending_approval' ORDER BY repair_id
                """
            )
        ]

    # Final-status subscriptions on retired prices that the Stripe adapter skipped, counted per price.
    skipped = [dict(e) for e in run_result.get("skipped_unmapped_prices", [])]

    return {
        "report_date": now.date().isoformat(),
        "generated_at": now.isoformat(timespec="seconds"),
        "currency": "usd",
        "summary": {
            "drift_count": run_result["drift_count"],
            "ghost_access_leak_cents": by_type["ghost_access"]["mrr_cents"],
            "total_mrr_at_risk_cents": sum(r["mrr_delta_cents"] for r in repairs),
            "auto_applied_count": sum(1 for r in repairs if r["status"] == "auto_applied"),
            "resolved_count": len(run_result.get("resolved_repair_ids", [])),
            "pending_approval_count": len(pending),
            "pending_approval_mrr_cents": sum(p["mrr_delta_cents"] for p in pending),
            "local_booked_mrr_cents": booked_cents,
            "skipped_unmapped_subscription_count": sum(e["subscription_count"] for e in skipped),
        },
        "by_drift_type": by_type,
        "pending_approvals": pending,
        "repairs_this_run": repairs,
        "skipped_unmapped_prices": skipped,
    }


def render_json(report: Dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def render_markdown(report: Dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"# LedgerGuard MRR Drift Report — {report['report_date']}",
        "",
        f"Generated {report['generated_at']}",
        "",
    ]
    if s["drift_count"] == 0:
        lines += ["**No drift detected.** Local entitlements match Stripe.", ""]

    lines += [
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Drifts detected | {s['drift_count']} |",
        f"| Ghost-access leak (MRR) | {_money(s['ghost_access_leak_cents'])} |",
        f"| Total MRR at risk | {_money(s['total_mrr_at_risk_cents'])} |",
        f"| Auto-applied payer restores | {s['auto_applied_count']} |",
        f"| Awaiting approval | {s['pending_approval_count']} ({_money(s['pending_approval_mrr_cents'])}) |",
        f"| Pending repairs closed (drift gone) | {s['resolved_count']} |",
        f"| Local booked MRR | {_money(s['local_booked_mrr_cents'])} |",
        "",
        "## Drift by type",
        "",
        "| Drift type | Count | MRR |",
        "|---|---|---|",
    ]
    lines += [
        f"| {_cell(t)} | {b['count']} | {_money(b['mrr_cents'])} |" for t, b in report["by_drift_type"].items()
    ]

    lines += ["", "## Awaiting approval", ""]
    if report["pending_approvals"]:
        lines += ["| Repair | Customer | Subscription | Drift | Local → Target | MRR |", "|---|---|---|---|---|---|"]
        lines += [
            f"| #{p['repair_id']} | {_cell(p['customer_id'])} | {_cell(p['subscription_id'])} "
            f"| {_cell(p['drift_type'])} | {_cell(p['local_plan'])} → {_cell(p['target_plan'])} "
            f"| {_money(p['mrr_delta_cents'])} |"
            for p in report["pending_approvals"]
        ]
    else:
        lines.append("_Nothing awaiting approval._")

    lines += ["", "## Repairs this run", ""]
    if report["repairs_this_run"]:
        lines += ["| Repair | Customer | Drift | MRR | Status |", "|---|---|---|---|---|"]
        lines += [
            f"| #{r['repair_id']} | {_cell(r['customer_id'])} | {_cell(r['drift_type'])} "
            f"| {_money(r['mrr_delta_cents'])} | {_cell(r['status'])}{' (already queued)' if r.get('already_pending') else ''} |"
            for r in report["repairs_this_run"]
        ]
    else:
        lines.append("_None._")

    if report["skipped_unmapped_prices"]:
        lines += [
            "",
            "## Skipped subscriptions (unmapped prices)",
            "",
            "Canceled or expired subscriptions on prices LedgerGuard has no plan for. They grant no access, so "
            "they were left out of drift detection rather than failing the run.",
            "",
            "| Price | Skipped subscriptions |",
            "|---|---|",
        ]
        lines += [f"| {_cell(e['price_id'])} | {e['subscription_count']} |" for e in report["skipped_unmapped_prices"]]

    return "\n".join(lines) + "\n"


def write_report(report: Dict[str, Any], out_dir) -> Tuple[Path, Path]:
    """Write drift-report-YYYY-MM-DD.{md,json}; a rerun on the same day overwrites that day's files."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"drift-report-{report['report_date']}"
    md_path, json_path = out / f"{stem}.md", out / f"{stem}.json"
    md_path.write_text(render_markdown(report), encoding="utf-8")
    json_path.write_text(render_json(report), encoding="utf-8")
    return md_path, json_path


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")
