import json
from datetime import datetime, timezone

from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from src.report import build_report, render_json, render_markdown, write_report
from tests.test_ledgerguard_loop1 import FakeStripeAPI, SECRET
from tests.test_reconciler_invariants import _outage_with_ghosts, _project

NOW = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)


def test_ghost_access_report_prices_leak_and_lists_pending_approvals(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert report["report_date"] == "2026-12-15"
    s = report["summary"]
    assert s["drift_count"] == 2
    assert s["ghost_access_leak_cents"] == 19800
    assert s["total_mrr_at_risk_cents"] == 19800
    assert s["pending_approval_count"] == 2
    assert s["pending_approval_mrr_cents"] == 19800
    assert s["local_booked_mrr_cents"] == 19800  # still granted locally until approved
    assert report["by_drift_type"]["ghost_access"] == {"count": 2, "mrr_cents": 19800}
    assert report["by_drift_type"]["plan_mismatch"] == {"count": 0, "mrr_cents": 0}
    assert [p["customer_id"] for p in report["pending_approvals"]] == ["cus_1", "cus_2"]

    md = render_markdown(report)
    assert "# LedgerGuard MRR Drift Report — 2026-12-15" in md
    assert "| Ghost-access leak (MRR) | $198.00 |" in md
    assert "| cus_1 | sub_1 | ghost_access | pro → free | $99.00 |" in md
    assert "No drift detected" not in md


def test_mixed_drift_types_and_auto_applied_restore(tmp_path):
    fake = FakeStripeAPI({
        "sub_vip": {"id": "sub_vip", "customer": "cus_vip", "plan": "pro", "status": "active"},
        "sub_dn": {"id": "sub_dn", "customer": "cus_dn", "plan": "pro", "status": "active"},
    })
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    _project(engine, "cus_dn", "sub_dn", "evt_dn")
    fake.subscriptions["sub_dn"]["plan"] = "basic"  # downgrade webhook lost
    reconciler = LedgerReconciler(engine)

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert report["by_drift_type"]["locked_out_payer"] == {"count": 1, "mrr_cents": 9900}
    assert report["by_drift_type"]["plan_mismatch"] == {"count": 1, "mrr_cents": 7000}
    assert report["summary"]["auto_applied_count"] == 1
    assert report["summary"]["pending_approval_count"] == 1  # only the plan sync waits
    assert report["summary"]["total_mrr_at_risk_cents"] == 16900
    assert "| Auto-applied payer restores | 1 |" in render_markdown(report)


def test_clean_ledger_report(tmp_path):
    fake = FakeStripeAPI({"sub_ok": {"id": "sub_ok", "customer": "cus_ok", "plan": "basic", "status": "active"}})
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    _project(engine, "cus_ok", "sub_ok", "evt_ok", plan="basic")
    reconciler = LedgerReconciler(engine)

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert report["summary"]["drift_count"] == 0
    assert report["summary"]["local_booked_mrr_cents"] == 2900
    md = render_markdown(report)
    assert "**No drift detected.**" in md
    assert "_Nothing awaiting approval._" in md


def test_pending_list_shrinks_after_approval_and_rerun_marks_already_queued(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    first = reconciler.run_reconciliation()
    reconciler.approve_repair(first["repairs"][0]["repair_id"])

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert [p["customer_id"] for p in report["pending_approvals"]] == ["cus_2"]
    assert report["summary"]["local_booked_mrr_cents"] == 9900
    assert "pending_approval (already queued)" in render_markdown(report)


def test_self_healed_drift_leaves_awaiting_approval(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    reconciler.run_reconciliation()
    fake.subscriptions["sub_1"]["status"] = "active"

    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    assert [p["customer_id"] for p in report["pending_approvals"]] == ["cus_2"]
    assert report["summary"]["pending_approval_mrr_cents"] == 9900
    assert report["summary"]["resolved_count"] == 1
    assert "| Pending repairs closed (drift gone) | 1 |" in render_markdown(report)


def test_write_report_creates_dated_markdown_and_json(tmp_path):
    fake, engine, reconciler = _outage_with_ghosts(tmp_path)
    report = build_report(reconciler, reconciler.run_reconciliation(), now=NOW)

    md_path, json_path = write_report(report, tmp_path / "reports")

    assert md_path.name == "drift-report-2026-12-15.md"
    assert json_path.name == "drift-report-2026-12-15.json"
    assert json.loads(json_path.read_text()) == report
    assert md_path.read_text() == render_markdown(report)
    assert render_json(report).endswith("\n")


def test_markdown_escapes_table_pipes(tmp_path):
    fake = FakeStripeAPI({"sub|x": {"id": "sub|x", "customer": "cus|x", "plan": "pro", "status": "active"}})
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, fake)
    reconciler = LedgerReconciler(engine)

    md = render_markdown(build_report(reconciler, reconciler.run_reconciliation(auto_restore_payers=False), now=NOW))

    assert "| cus\\|x | sub\\|x |" in md
