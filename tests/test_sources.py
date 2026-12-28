"""Vendor-neutral source persistence and network-operation guards for non-Plaid items."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from findata import queries
from findata.db import (
    SOURCE_FILE,
    SOURCE_PLAID,
    Account,
    Item,
    Transaction,
    UnsupportedSourceError,
    require_plaid_item,
)
from findata.linking import find_sandbox_item, link_item, remove_item
from findata.plaid_gateway import SANDBOX_INSTITUTION_ID
from findata.sync import sync_all, sync_item
from findata.waiting import wait_for_history
from tests.conftest import FakeGateway, account, txn
from tests.test_daemon_api import _build, _error


class NoNetworkGateway:
    """Fails the test immediately if any Plaid gateway method is invoked."""

    def _fail(self, name: str):
        raise AssertionError(f"Plaid gateway method {name!r} must not be called")

    def create_link_token(self, client_user_id: str) -> str:
        self._fail("create_link_token")

    def exchange_public_token(self, public_token: str) -> tuple[str, str]:
        self._fail("exchange_public_token")

    def sandbox_public_token(self, username: str = "") -> str:
        self._fail("sandbox_public_token")

    def get_item(self, access_token: str):
        self._fail("get_item")

    def item_remove(self, access_token: str) -> None:
        self._fail("item_remove")

    def transactions_sync(self, access_token: str, cursor: str | None, count: int = 500):
        self._fail("transactions_sync")


def _add_file_item(
    session,
    *,
    item_id: str = "file_item_1",
    institution_id: str | None = "file_bank",
    institution_name: str | None = "Offline Bank",
    with_rows: bool = True,
) -> Item:
    item = Item(
        id=item_id,
        source=SOURCE_FILE,
        institution_id=institution_id,
        institution_name=institution_name,
        access_token_enc=None,
    )
    session.add(item)
    if with_rows:
        session.flush()
        acct = Account(
            id=f"{item_id}_acc",
            item_id=item_id,
            name="Statement Checking",
            current_balance=Decimal("500.00"),
            iso_currency_code="USD",
        )
        session.add(acct)
        session.flush()
        session.add(
            Transaction(
                id=f"{item_id}_txn",
                account_id=acct.id,
                amount=Decimal("25.50"),
                iso_currency_code="USD",
                date=dt.date(2026, 10, 15),
                name="Imported Grocery",
                pending=False,
                raw_enc="enc-raw-placeholder",
            )
        )
    session.commit()
    return item


def _plaid_page(cursor: str, added=()):
    return {
        "added": list(added),
        "modified": [],
        "removed": [],
        "accounts": [account()],
        "next_cursor": cursor,
        "has_more": False,
        "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
    }


def test_file_source_round_trips_with_no_token_and_query_filtering(session, cipher):
    file_item = _add_file_item(session)
    plaid_item = link_item(session, FakeGateway(), cipher, "public-sandbox-ok")

    assert file_item.source == SOURCE_FILE and file_item.access_token_enc is None
    assert plaid_item.source == SOURCE_PLAID and plaid_item.access_token_enc is not None
    assert {i.id for i in queries.list_items(session)} == {file_item.id, plaid_item.id}
    assert [i.id for i in queries.list_items(session, source=SOURCE_FILE)] == [file_item.id]
    assert [i.id for i in queries.list_items(session, source=SOURCE_PLAID)] == [plaid_item.id]
    assert {s.item.id for s in queries.list_item_summaries(session)} == {
        file_item.id,
        plaid_item.id,
    }
    assert [s.item.id for s in queries.list_item_summaries(session, source=SOURCE_FILE)] == [
        file_item.id
    ]
    assert [a.id for a in queries.list_accounts(session)] == ["file_item_1_acc"]
    assert [t.id for t in queries.list_transactions(session)] == ["file_item_1_txn"]


def test_find_sandbox_item_ignores_file_source_with_same_institution(session, cipher):
    _add_file_item(session, institution_id=SANDBOX_INSTITUTION_ID, with_rows=False)
    assert find_sandbox_item(session) is None
    plaid_item = link_item(session, FakeGateway(), cipher, "public-sandbox-ok")
    assert find_sandbox_item(session).id == plaid_item.id


def test_sync_all_skips_file_sources_and_syncs_plaid_items(session, cipher):
    _add_file_item(session)
    assert sync_all(session, NoNetworkGateway(), cipher) == []

    link_item(session, FakeGateway(), cipher, "public-sandbox-ok")
    gw = FakeGateway({None: _plaid_page("c1", added=[txn("t1")])})
    results = sync_all(session, gw, cipher)
    assert [r.item_id for r in results] == ["item_1"]
    assert results[0].added == 1
    assert gw.sync_calls == [None]
    file_item = session.get(Item, "file_item_1")
    assert file_item.sync_cursor is None and file_item.last_synced_at is None


def test_per_item_operations_fail_closed_for_file_source(session, cipher):
    item = _add_file_item(session)
    gw = NoNetworkGateway()

    with pytest.raises(UnsupportedSourceError, match="file"):
        sync_item(session, gw, cipher, item)
    with pytest.raises(UnsupportedSourceError, match="file"):
        wait_for_history(session, gw, cipher, item)
    with pytest.raises(UnsupportedSourceError, match="file"):
        remove_item(session, gw, cipher, item, local_only=False)

    assert session.get(Item, item.id) is not None
    remove_item(session, gw, cipher, item, local_only=True)
    assert session.get(Item, item.id) is None
    assert queries.list_accounts(session) == []
    assert queries.list_transactions(session) == []


def test_link_item_refuses_to_overwrite_existing_file_source(session, cipher):
    _add_file_item(session, item_id="item_1")
    with pytest.raises(UnsupportedSourceError, match="file"):
        link_item(session, FakeGateway(), cipher, "public-sandbox-ok")
    kept = session.get(Item, "item_1")
    assert kept.source == SOURCE_FILE and kept.access_token_enc is None


def test_plaid_item_missing_token_fails_closed():
    for bad_token in (None, "", "   "):
        item = Item(id="p_bad", source=SOURCE_PLAID, access_token_enc=bad_token)
        with pytest.raises(UnsupportedSourceError, match="missing its encrypted access token"):
            require_plaid_item(item)


def test_daemon_routes_skip_or_refuse_file_sources_without_networking(settings, keys):
    gw = FakeGateway({None: _plaid_page("c1", added=[txn("t1")])})
    d = _build(settings, keys, gw)
    session_factory = d.client.app.state.daemon.runtime.session_factory
    with session_factory() as session:
        _add_file_item(session)

    # Automatic sync omits file sources and returns [] when none are Plaid.
    r = d.client.post("/v1/sync", headers=d.as_["cli"])
    assert r.status_code == 200 and r.json() == []
    assert gw.sync_calls == []

    # Per-item history job fails closed with 409 and starts no job.
    _error(
        d.client.post("/v1/jobs/history", headers=d.as_["cli"], json={"item_id": "file_item_1"}),
        409,
        "UNSUPPORTED_SOURCE",
    )
    assert d.client.app.state.daemon.jobs._jobs == {}
    assert gw.sync_calls == []

    # Read API keeps its existing response shape (no unapproved wire contract change).
    items = d.client.get("/v1/items", headers=d.as_["mcp"]).json()
    assert len(items) == 1
    assert set(items[0]) == {"id", "institution_name", "last_synced_at", "accounts", "transactions"}
    assert items[0]["id"] == "file_item_1"

    # Normal (Plaid-revoking) removal fails closed without presence prompt, approval, or Plaid.
    _error(
        d.client.delete("/v1/items/file_item_1", headers=d.as_["cli"]),
        409,
        "UNSUPPORTED_SOURCE",
    )
    assert d.presence.reasons == []
    assert gw.removed_tokens == []

    d.grants.grant({"items.remove"}, 600)
    _error(
        d.client.delete("/v1/items/file_item_1", headers=d.as_["mcp"]),
        409,
        "UNSUPPORTED_SOURCE",
    )
    assert d.approvals.pending() == []
    assert gw.removed_tokens == []

    # Agent still cannot use local_only removal.
    _error(
        d.client.delete("/v1/items/file_item_1", headers=d.as_["mcp"], params={"local_only": True}),
        403,
        "FORBIDDEN",
    )

    # Human local_only removal succeeds with presence confirmation and zero Plaid calls.
    r = d.client.delete("/v1/items/file_item_1", headers=d.as_["cli"], params={"local_only": True})
    assert r.status_code == 204, r.text
    assert len(d.presence.reasons) == 1
    assert gw.removed_tokens == []
    assert d.client.get("/v1/items", headers=d.as_["cli"]).json() == []


def test_daemon_history_job_refuses_file_source_even_without_plaid_keys(settings, keys):
    settings.plaid_client_id = ""
    d = _build(settings, keys, None)
    session_factory = d.client.app.state.daemon.runtime.session_factory
    with session_factory() as session:
        _add_file_item(session)
    _error(
        d.client.post("/v1/jobs/history", headers=d.as_["cli"], json={"item_id": "file_item_1"}),
        409,
        "UNSUPPORTED_SOURCE",
    )
