"""Monthly spending summary: pure aggregation rules, DB query, daemon API, web UI, and CLI."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from importlib.resources import files

import pytest
from fastapi.testclient import TestClient

from findata.cli import app as cli_app
from findata.client import DaemonClient
from findata.db import Account, Item, Transaction
from findata.queries import SpendingRow, aggregate_monthly_spending, monthly_spending
from findata.web.app import create_web_app
from findata.web.session import KEY_HEADER, WebSessions
from findata.wire import month_bounds
from tests.conftest import FakeGateway, account, txn
from tests.test_daemon_api import _build


def _seed_page(added: list[dict], accounts: list[dict] | None = None) -> dict:
    return {
        None: {
            "added": added,
            "modified": [],
            "removed": [],
            "accounts": accounts or [account("acc_usd")],
            "next_cursor": "c1",
            "has_more": False,
            "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
        },
        "c1": {
            "added": [],
            "modified": [],
            "removed": [],
            "accounts": accounts or [account("acc_usd")],
            "next_cursor": "c1",
            "has_more": False,
            "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
        },
    }


def _link_and_sync(d) -> None:
    r = d.client.post(
        "/v1/link/exchange", headers=d.as_["cli"], json={"public_token": "public-sandbox-ok"}
    )
    assert r.status_code == 200, r.text
    assert d.client.post("/v1/sync", headers=d.as_["cli"]).status_code == 200


# ---------- month boundaries ----------


@pytest.mark.parametrize(
    ("month", "start", "end"),
    [
        ("2026-09", dt.date(2026, 9, 1), dt.date(2026, 9, 30)),
        ("2026-10", dt.date(2026, 10, 1), dt.date(2026, 10, 31)),
        ("2024-02", dt.date(2024, 2, 1), dt.date(2024, 2, 29)),
        ("2026-02", dt.date(2026, 2, 1), dt.date(2026, 2, 28)),
    ],
)
def test_month_bounds_handles_month_lengths_and_leap_years(month, start, end):
    assert month_bounds(month) == (start, end)


@pytest.mark.parametrize(
    "bad",
    ["", "2026-00", "2026-13", "2026-9", "26-09", "2026-09-01", "0000-01", "2026-09\n", "nope"],
)
def test_month_bounds_rejects_invalid_values(bad):
    with pytest.raises(ValueError, match="YYYY-MM"):
        month_bounds(bad)


# ---------- pure aggregation semantics ----------


def test_empty_dataset_returns_no_currencies():
    start, end = month_bounds("2026-09")
    out = aggregate_monthly_spending([], month="2026-09", start=start, end=end)
    assert out.month == "2026-09"
    assert out.start == start and out.end == end
    assert out.transaction_count == 0
    assert out.currencies == []
    assert (out.excluded.pending, out.excluded.transfers, out.excluded.income) == (0, 0, 0)


def test_refunds_transfers_income_pending_and_decimals():
    start, end = month_bounds("2026-09")
    rows = [
        # Exact Decimal addition (0.10 + 0.20 = 0.30) and a refund in the same category.
        SpendingRow(Decimal("0.10"), "FOOD_AND_DRINK", "USD", "USD"),
        SpendingRow(Decimal("0.20"), "food_and_drink ", "USD", "USD"),
        SpendingRow(Decimal("-0.05"), "FOOD_AND_DRINK", "USD", "USD"),
        # Standalone refund produces negative net_spent (not clamped to 0).
        SpendingRow(Decimal("-25.00"), "GENERAL_MERCHANDISE", "USD", "USD"),
        # Zero-amount transaction still counts in transaction_count.
        SpendingRow(Decimal("0.00"), "ENTERTAINMENT", "USD", "USD"),
        # Missing/blank category normalizes to UNCATEGORIZED.
        SpendingRow(Decimal("12.345"), None, "USD", "USD"),
        # Income is always excluded from spending totals.
        SpendingRow(Decimal("-2500.00"), "INCOME", "USD", "USD"),
        # Transfers are excluded unless include_transfers=True.
        SpendingRow(Decimal("500.00"), "TRANSFER_OUT", "USD", "USD"),
        SpendingRow(Decimal("-500.00"), "TRANSFER_IN", "USD", "USD"),
        # Pending rows are counted under pending first (no double-counting).
        SpendingRow(Decimal("18.50"), "FOOD_AND_DRINK", "USD", "USD", pending=True),
        SpendingRow(Decimal("99.00"), "TRANSFER_OUT", "USD", "USD", pending=True),
        SpendingRow(Decimal("-100.00"), "INCOME", "USD", "USD", pending=True),
    ]

    default = aggregate_monthly_spending(rows, month="2026-09", start=start, end=end)
    assert default.transaction_count == 6
    assert (default.excluded.pending, default.excluded.transfers, default.excluded.income) == (
        3,
        2,
        1,
    )
    assert len(default.currencies) == 1
    usd = default.currencies[0]
    assert usd.currency == "USD"
    assert usd.gross_spent == Decimal("12.645")
    assert usd.refunds == Decimal("25.05")
    assert usd.net_spent == Decimal("-12.405")
    assert [(c.category, c.net_spent, c.transaction_count) for c in usd.categories] == [
        ("UNCATEGORIZED", Decimal("12.345"), 1),
        ("FOOD_AND_DRINK", Decimal("0.25"), 3),
        ("ENTERTAINMENT", Decimal("0.00"), 1),
        ("GENERAL_MERCHANDISE", Decimal("-25.00"), 1),
    ]

    with_all = aggregate_monthly_spending(
        rows,
        month="2026-09",
        start=start,
        end=end,
        include_pending=True,
        include_transfers=True,
    )
    assert with_all.transaction_count == 10
    assert (with_all.excluded.pending, with_all.excluded.transfers, with_all.excluded.income) == (
        0,
        0,
        2,
    )
    assert with_all.currencies[0].net_spent == Decimal("105.095")


def test_currencies_are_never_combined_and_fall_back_deterministically():
    start, end = month_bounds("2026-09")
    rows = [
        SpendingRow(Decimal("40.00"), "FOOD_AND_DRINK", "USD", "USD"),
        SpendingRow(Decimal("20.00"), "FOOD_AND_DRINK", "EUR", "USD"),
        SpendingRow(Decimal("10.00"), None, None, "cad"),
        SpendingRow(Decimal("5.00"), "TRAVEL", " ", None),
    ]
    out = aggregate_monthly_spending(rows, month="2026-09", start=start, end=end)
    assert [c.currency for c in out.currencies] == ["CAD", "EUR", "UNKNOWN", "USD"]
    assert {c.currency: c.net_spent for c in out.currencies} == {
        "CAD": Decimal("10.00"),
        "EUR": Decimal("20.00"),
        "UNKNOWN": Decimal("5.00"),
        "USD": Decimal("40.00"),
    }


def test_category_tie_breaks_alphabetically():
    start, end = month_bounds("2026-09")
    rows = [
        SpendingRow(Decimal("15.00"), "TRAVEL", "USD", "USD"),
        SpendingRow(Decimal("15.00"), "ENTERTAINMENT", "USD", "USD"),
    ]
    out = aggregate_monthly_spending(rows, month="2026-09", start=start, end=end)
    assert [c.category for c in out.currencies[0].categories] == ["ENTERTAINMENT", "TRAVEL"]


# ---------- database query integration ----------


def test_db_monthly_spending_respects_month_bounds_and_account_filter(session):
    session.add(
        Item(
            id="item_1",
            institution_id="ins_1",
            institution_name="Test Bank",
            access_token_enc="enc",
        )
    )
    session.flush()
    session.add_all(
        [
            Account(id="acc_1", item_id="item_1", name="Checking", iso_currency_code="USD"),
            Account(id="acc_2", item_id="item_1", name="Euro", iso_currency_code="EUR"),
        ]
    )
    session.flush()
    session.add_all(
        [
            Transaction(
                id="before",
                account_id="acc_1",
                amount=Decimal("10.00"),
                iso_currency_code="USD",
                date=dt.date(2026, 8, 31),
                name="Prev month",
                category_primary="FOOD_AND_DRINK",
                raw_enc="enc",
            ),
            Transaction(
                id="first",
                account_id="acc_1",
                amount=Decimal("20.00"),
                iso_currency_code=None,  # falls back to acc_1 USD
                date=dt.date(2026, 9, 1),
                name="First day",
                category_primary="FOOD_AND_DRINK",
                raw_enc="enc",
            ),
            Transaction(
                id="last",
                account_id="acc_2",
                amount=Decimal("30.00"),
                iso_currency_code=None,  # falls back to acc_2 EUR
                date=dt.date(2026, 9, 30),
                name="Last day",
                category_primary="TRAVEL",
                raw_enc="enc",
            ),
            Transaction(
                id="after",
                account_id="acc_1",
                amount=Decimal("40.00"),
                iso_currency_code="USD",
                date=dt.date(2026, 10, 1),
                name="Next month",
                category_primary="FOOD_AND_DRINK",
                raw_enc="enc",
            ),
        ]
    )
    session.commit()

    full = monthly_spending(session, month="2026-09")
    assert [c.currency for c in full.currencies] == ["EUR", "USD"]
    assert full.transaction_count == 2

    only_acc1 = monthly_spending(session, month="2026-09", account_id="acc_1")
    assert [c.currency for c in only_acc1.currencies] == ["USD"]
    assert only_acc1.currencies[0].net_spent == Decimal("20.00")

    empty = monthly_spending(session, month="2026-11")
    assert empty.transaction_count == 0 and empty.currencies == []


# ---------- daemon API, audit, web UI, and CLI ----------


def _synthetic_daemon(settings, keys):
    pages = _seed_page(
        [
            txn("t1", amount=45.00, account_id="acc_usd", date=dt.date(2026, 9, 5)),
            txn("t2", amount=-15.00, account_id="acc_usd", date=dt.date(2026, 9, 12)),
            txn(
                "t3",
                amount=200.00,
                account_id="acc_usd",
                date=dt.date(2026, 9, 15),
                personal_finance_category={"primary": "TRANSFER_OUT", "detailed": None},
            ),
            txn(
                "t4",
                amount=19.99,
                account_id="acc_usd",
                date=dt.date(2026, 10, 2),
                personal_finance_category={"primary": "TRAVEL", "detailed": None},
            ),
            txn(
                "t5",
                amount=12.00,
                account_id="acc_usd",
                date=dt.date(2026, 9, 20),
                iso_currency_code="EUR",
                personal_finance_category={"primary": "TRAVEL", "detailed": None},
            ),
            txn(
                "t6",
                amount=8.00,
                account_id="acc_usd",
                date=dt.date(2026, 9, 21),
                pending=True,
                merchant_name="PendingSecretMerchant",
            ),
        ]
    )
    return _build(settings, keys, FakeGateway(pages))


def test_daemon_monthly_spending_roles_default_month_validation_and_audit(settings, keys):
    d = _synthetic_daemon(settings, keys)
    _link_and_sync(d)

    # Requires authentication.
    assert d.client.get("/v1/spending/monthly").status_code == 401

    # Defaults to FakeClock's month (2026-10).
    default = d.client.get("/v1/spending/monthly", headers=d.as_["mcp"])
    assert default.status_code == 200
    assert default.json()["month"] == "2026-10"
    assert default.json()["currencies"][0]["net_spent"] == "19.99"

    # Available to all read roles.
    for role in ("cli", "web", "mcp"):
        r = d.client.get(
            "/v1/spending/monthly",
            headers=d.as_[role],
            params={"month": "2026-09", "account_id": "acc_usd"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["excluded"] == {"pending": 1, "transfers": 1, "income": 0}
        assert [c["currency"] for c in body["currencies"]] == ["EUR", "USD"]
        usd = body["currencies"][1]
        assert (usd["gross_spent"], usd["refunds"], usd["net_spent"]) == (
            "45.00",
            "15.00",
            "30.00",
        )

    # Validation error does not echo rejected input.
    bad = d.client.get(
        "/v1/spending/monthly", headers=d.as_["cli"], params={"month": "SECRET_BAD_MONTH"}
    )
    assert bad.status_code == 422
    assert bad.json()["error_code"] == "VALIDATION_ERROR"
    assert "SECRET_BAD_MONTH" not in bad.text

    # Audit log captures only route template and declared query parameter names.
    rows = d.client.get("/v1/audit", headers=d.as_["cli"], params={"limit": 20}).json()
    spending_rows = [r for r in rows if r["operation"] == "spending.monthly"]
    assert spending_rows
    dumped = json.dumps(spending_rows)
    assert "GET /v1/spending/monthly query=[account_id,month]" in dumped
    for secret in ("2026-09", "acc_usd", "SECRET_BAD_MONTH", "PendingSecretMerchant", "45.00"):
        assert secret not in dumped


def test_web_spending_route_and_ui_elements(settings, keys):
    d = _synthetic_daemon(settings, keys)
    _link_and_sync(d)
    daemon_http = TestClient(d.client.app, base_url="http://daemon")
    web_client = DaemonClient(d.locations.data_dir, "web", http_client=daemon_http)
    browser = TestClient(create_web_app(web_client, WebSessions()), base_url="http://127.0.0.1")

    assert browser.get("/api/spending/monthly").status_code == 401
    secret = browser.app.state.sessions.launch_url("127.0.0.1", 8765).split("#launch=")[1]
    key = browser.post("/api/session", json={"launch": secret}).json()["request_key"]
    headers = {KEY_HEADER: key}

    r = browser.get("/api/spending/monthly", headers=headers, params={"month": "2026-09"})
    assert r.status_code == 200
    assert [c["currency"] for c in r.json()["currencies"]] == ["EUR", "USD"]

    with_transfers = browser.get(
        "/api/spending/monthly",
        headers=headers,
        params={"month": "2026-09", "include_transfers": "true", "include_pending": "true"},
    )
    assert with_transfers.status_code == 200
    assert with_transfers.json()["excluded"] == {"pending": 0, "transfers": 0, "income": 0}

    acct_only = browser.get(
        "/api/spending/monthly",
        headers=headers,
        params={"month": "2026-09", "account_id": "acc_none"},
    )
    assert acct_only.status_code == 200
    assert acct_only.json()["currencies"] == []

    bad = browser.get("/api/spending/monthly", headers=headers, params={"month": "BAD_WEB_MONTH"})
    assert bad.status_code == 422
    assert bad.json()["error_code"] == "VALIDATION_ERROR"
    assert "BAD_WEB_MONTH" not in bad.text

    html = files("findata.web").joinpath("index.html").read_text()
    assert 'id="spending-month"' in html
    assert "/api/spending/monthly" in html
    assert "spending-currencies" in html


def test_cli_spending_human_and_json_output(cli_against, settings, keys):
    d = _synthetic_daemon(settings, keys)
    _link_and_sync(d)
    invoke = cli_against(d.client.app)

    r = invoke("spending", "--month", "2026-09")
    assert r.exit_code == 0, r.output
    assert "Monthly spending: 2026-09 (2026-09-01 to 2026-09-30)" in r.output
    assert "Excluded: 1 pending, 1 transfers" in r.output
    assert "EUR (1 txns)" in r.output and "USD (2 txns)" in r.output
    assert "FOOD_AND_DRINK" in r.output and "30.00" in r.output

    rj = invoke(
        "spending",
        "--month",
        "2026-09",
        "--account-id",
        "acc_usd",
        "--include-pending",
        "--include-transfers",
        "--json",
    )
    assert rj.exit_code == 0, rj.output
    payload = json.loads(rj.stdout)
    assert payload["month"] == "2026-09"
    assert payload["account_id"] == "acc_usd"
    assert payload["include_pending"] is True
    assert payload["include_transfers"] is True
    assert payload["excluded"] == {"pending": 0, "transfers": 0, "income": 0}

    bad = invoke("spending", "--month", "BAD_CLI_MONTH", "--json")
    assert bad.exit_code == 1
    bad_event = json.loads(bad.stdout)
    assert bad_event["event"] == "error"
    assert bad_event["error_code"] == "VALIDATION_ERROR"
    assert "BAD_CLI_MONTH" not in bad.stdout

    empty = invoke("spending", "--month", "2026-11")
    assert empty.exit_code == 0
    assert "No spending transactions for 2026-11." in empty.output

    # Sanity check CLI app exposes the command name.
    assert any(
        cmd.name == "spending" or (cmd.callback is not None and cmd.callback.__name__ == "spending")
        for cmd in cli_app.registered_commands
    )
