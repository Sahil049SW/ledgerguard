"""Real plan prices: a custom plan price map (plan_mrr_cents / audit --plan-price) and Stripe's own unit_amount."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler
from src.report import build_report, render_json, render_markdown
from src.stripe_adapter import StripeHTTPClient
from tests.test_ledgerguard_loop1 import SECRET, FakeStripeAPI
from tests.test_prelaunch_batch import RoutedUrlopen, _sub, _webhook
from tests.test_stripe_adapter import stripe_sub

NOW = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
CUSTOM = {"free": 0, "basic": 1900, "pro": 7900}
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit.py"
KEY = "rk_test_restricted_audit_key"


def _engine_with_prices(tmp_path, client, prices=CUSTOM):
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, client)
    # Assigned after construction so the pre-fix failure is the wrong dollar amount, not an unknown kwarg.
    engine.plan_mrr_cents = dict(prices)
    return engine


def priced_sub(sub_id, customer, unit_amount, interval="month", interval_count=1, quantity=None,
               currency="usd", lookup_key="pro", status="active", created=1734300000):
    sub = stripe_sub(sub_id, customer, status=status, lookup_key=lookup_key, price_id=f"price_{sub_id}", created=created)
    item = sub["items"]["data"][0]
    item["price"].update(unit_amount=unit_amount, currency=currency)
    if interval is not None:
        item["price"]["recurring"] = {"interval": interval, "interval_count": interval_count}
    if quantity is not None:
        item["quantity"] = quantity
    return sub


# --- custom plan price map -------------------------------------------------------------------------------------

def test_custom_plan_prices_flow_into_leak_total_and_markdown(tmp_path):
    fake = FakeStripeAPI({
        "sub_1": _sub("sub_1", "cus_1", "pro", "active", 100),
        "sub_2": _sub("sub_2", "cus_2", "pro", "active", 100),
    })
    engine = _engine_with_prices(tmp_path, fake)
    _webhook(engine, "cus_1", "sub_1", "evt_1")
    _webhook(engine, "cus_2", "sub_2", "evt_2")
    assert engine.get_entitlement("cus_1")["mrr_cents"] == 7900  # projection books the custom price
    fake.subscriptions["sub_1"]["status"] = "canceled"
    fake.subscriptions["sub_2"]["status"] = "canceled"
    reconciler = LedgerReconciler(engine)

    result = reconciler.run_reconciliation()

    assert result["ghost_access_leak_dollars"] == 158.0
    assert result["total_mrr_at_risk_dollars"] == 158.0
    report = build_report(reconciler, result, now=NOW)
    assert report["summary"]["ghost_access_leak_cents"] == 15800
    md = render_markdown(report)
    assert "| Ghost-access leak (MRR) | $158.00 |" in md
    assert "| Total MRR at risk | $158.00 |" in md
    assert "| cus_1 | sub_1 | ghost_access | pro → free | $79.00 |" in md


def test_custom_plan_prices_price_every_drift_type_and_applied_repairs(tmp_path):
    fake = FakeStripeAPI({
        "sub_vip": _sub("sub_vip", "cus_vip", "pro", "active", 100),      # paying, no local row
        "sub_dn": _sub("sub_dn", "cus_dn", "pro", "active", 100),         # downgrade webhook lost
        "sub_d1": _sub("sub_d1", "cus_dup", "pro", "active", 100),
        "sub_d2": _sub("sub_d2", "cus_dup", "pro", "active", 200),        # double-billed
    })
    engine = _engine_with_prices(tmp_path, fake)
    _webhook(engine, "cus_dn", "sub_dn", "evt_dn")
    _webhook(engine, "cus_dup", "sub_d1", "evt_dup")
    fake.subscriptions["sub_dn"]["plan"] = "basic"
    reconciler = LedgerReconciler(engine)

    result = reconciler.run_reconciliation()

    deltas = {r["drift_type"]: r["mrr_delta_cents"] for r in result["repairs"]}
    assert deltas == {"locked_out_payer": 7900, "plan_mismatch": 6000, "duplicate_subscription": 7900}
    assert result["total_mrr_at_risk_dollars"] == 218.0
    assert engine.get_entitlement("cus_vip")["mrr_cents"] == 7900  # auto-applied restore books the custom price

    mismatch = next(r for r in result["repairs"] if r["drift_type"] == "plan_mismatch")
    assert reconciler.approve_repair(mismatch["repair_id"])["status"] == "approved_applied"
    assert engine.get_entitlement("cus_dn")["mrr_cents"] == 1900
    assert "| plan_mismatch | 1 | $60.00 |" in render_markdown(build_report(reconciler, result, now=NOW))


def test_default_prices_are_unchanged(tmp_path):
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, FakeStripeAPI({}))
    assert engine.plan_mrr_cents == {"free": 0, "basic": 2900, "pro": 9900}


def test_constructor_merges_partial_price_map(tmp_path):
    engine = LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, FakeStripeAPI({}), plan_mrr_cents={"pro": 7900})
    assert engine.plan_mrr_cents == {"free": 0, "basic": 2900, "pro": 7900}


@pytest.mark.parametrize("bad, message", [
    ({"enterprise": 50000}, "unknown plan"),
    ({"pro": -1}, "non-negative integer"),
    ({"pro": 79.5}, "non-negative integer"),
    ({"pro": True}, "non-negative integer"),
    ({"free": 500}, "free"),
])
def test_constructor_rejects_bad_price_maps(tmp_path, bad, message):
    with pytest.raises(ValueError, match=message):
        LedgerGuardEngine(str(tmp_path / "ledger.db"), SECRET, FakeStripeAPI({}), plan_mrr_cents=bad)


# --- Stripe unit_amount ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs, expected", [
    ({"unit_amount": 4900}, 4900),
    ({"unit_amount": 19900, "interval": "year"}, 1658),                   # 1658.33 -> 1658
    ({"unit_amount": 19950, "interval": "year"}, 1663),                   # 1662.5 rounds half up
    ({"unit_amount": 9000, "interval_count": 3}, 3000),                   # quarterly
    ({"unit_amount": 120000, "interval": "year", "interval_count": 2}, 5000),
    ({"unit_amount": 1000, "interval": "week"}, 4333),                    # 1000 * 52 / 12
    ({"unit_amount": 100, "interval": "day"}, 3042),                      # 100 * 365 / 12 = 3041.67
    ({"unit_amount": 1500, "quantity": 5}, 7500),                         # per-seat
])
def test_adapter_derives_monthly_cents_from_unit_amount(kwargs, expected):
    client = StripeHTTPClient("sk_test", urlopen=RoutedUrlopen(priced_sub("sub_1", "cus_1", **kwargs)))
    assert client.retrieve_subscription("sub_1")["mrr_cents"] == expected
    assert client.list_subscriptions()[0]["mrr_cents"] == expected


@pytest.mark.parametrize("kwargs", [
    {"unit_amount": None},                       # tiered / metered: no single unit amount
    {"unit_amount": 4900, "currency": "eur"},    # the report is in USD: never mix currencies
    {"unit_amount": 4900, "interval": None},     # one-time price
    {"unit_amount": 4900, "interval": "fortnight"},
    {"unit_amount": 4900, "interval_count": 0},
])
def test_adapter_falls_back_to_plan_price_when_amount_unusable(kwargs):
    client = StripeHTTPClient("sk_test", urlopen=RoutedUrlopen(priced_sub("sub_1", "cus_1", **kwargs)))
    sub = client.retrieve_subscription("sub_1")
    assert "mrr_cents" not in sub and sub["plan"] == "pro"


def test_stripe_unit_amount_beats_the_plan_price_map(tmp_path):
    fake = RoutedUrlopen(
        priced_sub("sub_paid", "cus_paid", 4900),                               # grandfathered Pro at $49
        priced_sub("sub_vip", "cus_vip", 4900),                                 # paying, no local row
        priced_sub("sub_d1", "cus_dup", 4900, created=100),
        priced_sub("sub_d2", "cus_dup", 2500, lookup_key="basic", created=200),  # extra sub at $25
    )
    engine = _engine_with_prices(tmp_path, StripeHTTPClient("sk_test", urlopen=fake))
    _webhook(engine, "cus_paid", "sub_paid", "evt_paid")
    _webhook(engine, "cus_dup", "sub_d1", "evt_dup")
    assert engine.get_entitlement("cus_paid")["mrr_cents"] == 4900

    fake.subs["sub_paid"]["status"] = "canceled"
    result = LedgerReconciler(engine).run_reconciliation()

    deltas = {r["drift_type"]: r["mrr_delta_cents"] for r in result["repairs"]}
    assert deltas == {"ghost_access": 4900, "locked_out_payer": 4900, "duplicate_subscription": 2500}
    assert result["ghost_access_leak_dollars"] == 49.0
    assert engine.get_entitlement("cus_vip")["mrr_cents"] == 4900


# --- audit --plan-price --------------------------------------------------------------------------------------------

def _audit():
    spec = importlib.util.spec_from_file_location("ledgerguard_audit_prices", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def audit(tmp_path, monkeypatch):
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    return _audit()


def _csv(tmp_path):
    path = tmp_path / "entitlements.csv"
    path.write_text(
        "customer_id,subscription_id,plan,status\n"
        "cus_ghost,sub_ghost,pro,active\n"
        "cus_locked,,free,canceled\n"
        "cus_ok,sub_ok,basic,active\n"
    )
    return str(path)


def _stripe():
    return RoutedUrlopen(
        stripe_sub("sub_ghost", "cus_ghost", status="canceled", lookup_key="pro"),
        stripe_sub("sub_locked", "cus_locked", lookup_key="pro"),
        stripe_sub("sub_ok", "cus_ok", lookup_key="basic"),
    )


def test_audit_plan_price_flows_into_report(tmp_path, capsys, audit):
    out = tmp_path / "out"
    args = ["--stripe-key", KEY, "--local-csv", _csv(tmp_path), "--out-dir", str(out),
            "--plan-price", "basic=19", "--plan-price", "pro=79"]

    assert audit.main(args, urlopen=_stripe()) == 0

    stdout = capsys.readouterr().out
    assert "| Ghost-access leak (MRR) | $79.00 |" in stdout
    assert "| Total MRR at risk | $158.00 |" in stdout
    assert "| Local booked MRR | $98.00 |" in stdout  # 79 (ghost, still granted) + 19
    summary = json.loads(next(out.glob("*.json")).read_text())["summary"]
    assert (summary["ghost_access_leak_cents"], summary["total_mrr_at_risk_cents"]) == (7900, 15800)


@pytest.mark.parametrize("value, cents", [("pro=19.99", 1999), ("pro=$79", 7900), ("PRO=79.5", 7950), ("pro=0", 0)])
def test_audit_plan_price_parses_dollars_exactly(tmp_path, capsys, audit, value, cents):
    out = tmp_path / "out"
    args = ["--stripe-key", KEY, "--local-csv", _csv(tmp_path), "--out-dir", str(out), "--plan-price", value]

    assert audit.main(args, urlopen=_stripe()) == 0

    assert json.loads(next(out.glob("*.json")).read_text())["summary"]["ghost_access_leak_cents"] == cents


@pytest.mark.parametrize("bad", ["pro", "pro=", "pro=abc", "pro=-5", "pro=19.999", "enterprise=10", "free=5", "=10", "pro=nan", "pro=1e3"])
def test_audit_bad_plan_price_is_a_usage_error_before_any_stripe_call(tmp_path, capsys, audit, bad):
    fake = _stripe()
    with pytest.raises(SystemExit) as info:
        audit.main(["--stripe-key", KEY, "--plan-price", bad], urlopen=fake)
    assert info.value.code == 2
    assert "--plan-price" in capsys.readouterr().err
    assert fake.requests == []


def test_audit_stripe_only_mode_uses_unit_amount(tmp_path, capsys, audit):
    fake = RoutedUrlopen(
        priced_sub("sub_1a", "cus_1", 4900, created=100),
        priced_sub("sub_1b", "cus_1", 4900, created=200),
    )

    assert audit.main(["--stripe-key", KEY, "--plan-price", "pro=79"], urlopen=fake) == 0

    stdout = capsys.readouterr().out
    assert "| duplicate_subscription | 1 | $49.00 |" in stdout
    assert "| Local booked MRR | $49.00 |" in stdout
