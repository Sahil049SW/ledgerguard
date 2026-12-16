"""scripts/audit.py: the read-only drift audit CLI used on discovery calls."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_prelaunch_batch import RoutedUrlopen
from tests.test_stripe_adapter import FakeUrlopen, http_error, stripe_sub

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "audit.py"
KEY = "rk_test_restricted_audit_key"

_spec = importlib.util.spec_from_file_location("ledgerguard_audit_script", SCRIPT)
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    # Never let a real key in the developer's environment reach api.stripe.com from a test.
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)


def _csv(tmp_path, text, name="entitlements.csv", bom=False):
    path = tmp_path / name
    path.write_text(("﻿" if bom else "") + text, encoding="utf-8")
    return str(path)


def _stripe():
    return RoutedUrlopen(
        stripe_sub("sub_ghost", "cus_ghost", status="canceled", lookup_key="pro"),
        stripe_sub("sub_ok", "cus_ok", lookup_key="basic", price_id="price_basic"),
        stripe_sub("sub_locked", "cus_locked", lookup_key="pro"),
    )


LOCAL = (
    "customer_id,subscription_id,plan,status\n"
    "cus_ghost,sub_ghost,pro,active\n"      # canceled in Stripe, still Pro in the app
    "cus_ok,sub_ok,basic,active\n"
    "cus_locked,,free,canceled\n"           # paying in Stripe, free in the app
    "cus_free,,free,active\n"               # never subscribed: no drift
)


def test_csv_audit_prints_report_and_writes_it(tmp_path, capsys):
    fake = _stripe()
    out = tmp_path / "out"

    code = audit.main(["--stripe-key", KEY, "--local-csv", _csv(tmp_path, LOCAL), "--out-dir", str(out)], urlopen=fake)

    assert code == 0
    stdout, stderr = capsys.readouterr()
    assert stdout.startswith("# LedgerGuard MRR Drift Report")
    assert "| Ghost-access leak (MRR) | $99.00 |" in stdout
    assert "| ghost_access | 1 | $99.00 |" in stdout
    assert "| locked_out_payer | 1 | $99.00 |" in stdout
    assert "| Auto-applied payer restores | 0 |" in stdout  # read-only: nothing is applied, even locally

    files = sorted(p.name for p in out.iterdir())
    assert len(files) == 2 and files[0].endswith(".json") and files[1].endswith(".md")
    assert (out / files[1]).read_text() == stdout
    assert json.loads((out / files[0]).read_text())["summary"]["ghost_access_leak_cents"] == 9900

    assert {r.get_method() for r in fake.requests} == {"GET"}
    assert KEY not in stdout + stderr
    # The audit DB is temporary: nothing but the CSV and the reports is left behind.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["entitlements.csv", "out"]


def test_stripe_only_mode_reports_duplicates_without_flagging_every_payer(tmp_path, capsys):
    fake = RoutedUrlopen(
        stripe_sub("sub_1a", "cus_1", lookup_key="pro", created=100),
        stripe_sub("sub_1b", "cus_1", lookup_key="pro", created=200),   # double-billed
        stripe_sub("sub_2", "cus_2", lookup_key="basic"),
        stripe_sub("sub_3", "cus_3", status="past_due", lookup_key="pro"),
        stripe_sub("sub_4", "cus_4", status="canceled", lookup_key="pro"),
    )

    assert audit.main(["--stripe-key", KEY], urlopen=fake) == 0

    stdout, stderr = capsys.readouterr()
    assert "| Drifts detected | 1 |" in stdout
    assert "| duplicate_subscription | 1 | $99.00 |" in stdout
    assert "| locked_out_payer | 0 | $0.00 |" in stdout
    assert "Stripe-only" in stderr
    assert {r.get_method() for r in fake.requests} == {"GET"}


def test_stripe_only_mode_counts_skipped_unmapped_final_prices(tmp_path, capsys):
    fake = RoutedUrlopen(
        stripe_sub("sub_1", "cus_1", lookup_key="pro"),
        stripe_sub("sub_old", "cus_2", status="canceled", lookup_key="legacy", price_id="price_2019"),
    )

    assert audit.main(["--stripe-key", KEY], urlopen=fake) == 0

    stdout = capsys.readouterr().out
    assert "| Drifts detected | 0 |" in stdout
    assert "| price_2019 | 1 |" in stdout


def test_key_from_env_and_flag_wins(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STRIPE_API_KEY", "rk_test_from_env")
    fake = _stripe()
    assert audit.main([], urlopen=fake) == 0
    assert fake.requests[0].get_header("Authorization") == "Bearer rk_test_from_env"

    fake = _stripe()
    assert audit.main(["--stripe-key", KEY], urlopen=fake) == 0
    assert fake.requests[0].get_header("Authorization") == f"Bearer {KEY}"


def test_missing_key_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as info:
        audit.main([], urlopen=_stripe())
    assert info.value.code == 2
    assert "STRIPE_API_KEY" in capsys.readouterr().err


def test_warns_when_key_is_not_a_restricted_key(tmp_path, capsys):
    assert audit.main(["--stripe-key", "sk_test_full_secret"], urlopen=_stripe()) == 0
    assert "restricted" in capsys.readouterr().err

    assert audit.main(["--stripe-key", KEY], urlopen=_stripe()) == 0
    assert "restricted" not in capsys.readouterr().err


def test_csv_with_bom_and_messy_case_is_accepted(tmp_path, capsys):
    text = "customer_id,subscription_id,plan,status\n cus_ghost , sub_ghost , Pro , ACTIVE \n"
    assert audit.main(["--stripe-key", KEY, "--local-csv", _csv(tmp_path, text, bom=True)], urlopen=_stripe()) == 0
    assert "| ghost_access | 1 | $99.00 |" in capsys.readouterr().out


@pytest.mark.parametrize("text, message", [
    ("customer_id,plan,status\ncus_1,pro,active\n", "missing column(s): subscription_id"),
    ("customer_id,subscription_id,plan,status\ncus_1,sub_1,enterprise,active\n", ":2: unknown plan 'enterprise'"),
    ("customer_id,subscription_id,plan,status\ncus_1,sub_1,pro,active\ncus_1,sub_2,basic,active\n", ":3: duplicate customer_id 'cus_1'"),
    ("customer_id,subscription_id,plan,status\n,sub_1,pro,active\n", ":2: customer_id is empty"),
    ("customer_id,subscription_id,plan,status\ncus_1,sub_1,pro,\n", ":2: status is empty"),
    # An app's own vocabulary would silently read as "no access" and flag every payer as locked out.
    ("customer_id,subscription_id,plan,status\ncus_1,sub_1,pro,paid\n", ":2: unknown status 'paid'"),
    ("", "empty"),
])
def test_bad_csv_is_rejected_with_line_numbers(tmp_path, capsys, text, message):
    fake = _stripe()
    with pytest.raises(SystemExit) as info:
        audit.main(["--stripe-key", KEY, "--local-csv", _csv(tmp_path, text)], urlopen=fake)
    assert info.value.code == 2
    assert message in capsys.readouterr().err
    assert fake.requests == []  # the CSV is validated before Stripe is called


def test_missing_csv_file_is_a_usage_error(tmp_path, capsys):
    with pytest.raises(SystemExit) as info:
        audit.main(["--stripe-key", KEY, "--local-csv", str(tmp_path / "nope.csv")], urlopen=_stripe())
    assert info.value.code == 2


def test_price_map_maps_custom_prices(tmp_path, capsys):
    fake = RoutedUrlopen(stripe_sub("sub_1", "cus_1", lookup_key=None, price_id="price_1Pq9xYz"))
    local = _csv(tmp_path, "customer_id,subscription_id,plan,status\ncus_1,sub_1,basic,active\n")

    assert audit.main(["--stripe-key", KEY, "--local-csv", local, "--price-map", "price_1Pq9xYz=pro"], urlopen=fake) == 0

    assert "| plan_mismatch | 1 | $70.00 |" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["price_1", "price_1=enterprise", "=pro"])
def test_bad_price_map_is_a_usage_error(tmp_path, capsys, bad):
    with pytest.raises(SystemExit) as info:
        audit.main(["--stripe-key", KEY, "--price-map", bad], urlopen=_stripe())
    assert info.value.code == 2


def test_unmapped_active_price_fails_fast_with_a_hint(tmp_path, capsys):
    fake = RoutedUrlopen(stripe_sub("sub_1", "cus_1", lookup_key=None, price_id="price_1Pq9xYz"))

    assert audit.main(["--stripe-key", KEY], urlopen=fake) == 1

    stdout, stderr = capsys.readouterr()
    assert stdout == ""
    assert "price_1Pq9xYz" in stderr and "--price-map" in stderr


def test_stripe_failure_exits_1_without_a_report(tmp_path, capsys):
    fake = FakeUrlopen(http_error(401, "Invalid API Key provided"))
    out = tmp_path / "out"

    assert audit.main(["--stripe-key", KEY, "--out-dir", str(out)], urlopen=fake) == 1

    stdout, stderr = capsys.readouterr()
    assert stdout == ""
    assert "401" in stderr and "Invalid API Key provided" in stderr
    assert not out.exists()
    assert KEY not in stderr


def _run_script(*args):
    env = {k: v for k, v in os.environ.items() if k != "STRIPE_API_KEY"}
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)


def test_script_runs_standalone_from_any_directory(tmp_path):
    help_run = _run_script("--help")
    assert help_run.returncode == 0
    assert "--local-csv" in help_run.stdout and "--stripe-key" in help_run.stdout

    no_key = _run_script()
    assert no_key.returncode == 2
    assert "STRIPE_API_KEY" in no_key.stderr
