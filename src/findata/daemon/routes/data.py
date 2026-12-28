"""Read-only data routes: items (with counts), accounts, transactions."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Query

from findata import queries
from findata.daemon.deps import DaemonError, SessionDep, StateDep, require
from findata.wire import (
    AccountOut,
    CategorySpendingOut,
    CurrencySpendingOut,
    ItemOut,
    MonthlySpendingOut,
    SpendingExcludedOut,
    TransactionOut,
    month_bounds,
)

router = APIRouter(prefix="/v1", dependencies=[require("read")])


def item_out(summary: queries.ItemSummary) -> ItemOut:
    item = summary.item
    return ItemOut(
        id=item.id,
        institution_name=item.institution_name,
        last_synced_at=item.last_synced_at,
        accounts=summary.accounts,
        transactions=summary.transactions,
    )


@router.get("/items", name="items.list")
def items(session: SessionDep) -> list[ItemOut]:
    return [item_out(s) for s in queries.list_item_summaries(session)]


@router.get("/accounts", name="accounts.list")
def accounts(session: SessionDep) -> list[AccountOut]:
    return [
        AccountOut.model_validate(r, from_attributes=True) for r in queries.list_accounts(session)
    ]


@router.get("/transactions", name="transactions.list")
def transactions(
    session: SessionDep,
    start: dt.date | None = None,
    end: dt.date | None = None,
    account_id: str | None = None,
    category: str | None = Query(None, description="personal_finance_category.primary"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[TransactionOut]:
    rows = queries.list_transactions(
        session,
        start=start,
        end=end,
        account_id=account_id,
        category=category,
        limit=limit,
        offset=offset,
    )
    return [TransactionOut.model_validate(r, from_attributes=True) for r in rows]


@router.get("/spending/monthly", name="spending.monthly")
def monthly_spending(
    session: SessionDep,
    state: StateDep,
    month: str | None = Query(None, description="Calendar month in YYYY-MM format."),
    account_id: str | None = None,
    include_pending: bool = False,
    include_transfers: bool = False,
) -> MonthlySpendingOut:
    target_month = month if month is not None else state.clock().date().strftime("%Y-%m")
    try:
        month_bounds(target_month)
    except ValueError:
        raise DaemonError(422, "VALIDATION_ERROR", "month must be in YYYY-MM format.") from None
    summary = queries.monthly_spending(
        session,
        month=target_month,
        account_id=account_id,
        include_pending=include_pending,
        include_transfers=include_transfers,
    )
    return MonthlySpendingOut(
        month=summary.month,
        start=summary.start,
        end=summary.end,
        account_id=summary.account_id,
        include_pending=summary.include_pending,
        include_transfers=summary.include_transfers,
        transaction_count=summary.transaction_count,
        currencies=[
            CurrencySpendingOut(
                currency=cur.currency,
                gross_spent=cur.gross_spent,
                refunds=cur.refunds,
                net_spent=cur.net_spent,
                transaction_count=cur.transaction_count,
                categories=[
                    CategorySpendingOut(
                        category=cat.category,
                        gross_spent=cat.gross_spent,
                        refunds=cat.refunds,
                        net_spent=cat.net_spent,
                        transaction_count=cat.transaction_count,
                    )
                    for cat in cur.categories
                ],
            )
            for cur in summary.currencies
        ],
        excluded=SpendingExcludedOut(
            pending=summary.excluded.pending,
            transfers=summary.excluded.transfers,
            income=summary.excluded.income,
        ),
    )
