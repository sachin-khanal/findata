"""Read-only queries over the local database.

The one place that knows how to read Items, accounts and transactions. The HTTP API, the CLI
and (later) the MCP server all go through here instead of writing their own `select`s.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from findata.db import Account, Item, Transaction
from findata.wire import month_bounds

UNCATEGORIZED = "UNCATEGORIZED"
UNKNOWN_CURRENCY = "UNKNOWN"
TRANSFER_CATEGORIES = frozenset({"TRANSFER_IN", "TRANSFER_OUT"})
INCOME_CATEGORIES = frozenset({"INCOME"})
_ZERO = Decimal("0.00")


@dataclass(frozen=True)
class ItemSummary:
    item: Item
    accounts: int
    transactions: int


def list_items(session: Session) -> list[Item]:
    return list(session.scalars(select(Item).order_by(Item.created_at)))


def list_item_summaries(session: Session) -> list[ItemSummary]:
    """Every Item with its account and transaction counts."""
    rows = session.execute(
        select(
            Item,
            select(func.count())
            .select_from(Account)
            .where(Account.item_id == Item.id)
            .scalar_subquery(),
            select(func.count())
            .select_from(Transaction)
            .join(Account, Account.id == Transaction.account_id)
            .where(Account.item_id == Item.id)
            .scalar_subquery(),
        ).order_by(Item.created_at)
    ).all()
    return [ItemSummary(item, accounts, txns) for item, accounts, txns in rows]


def find_items_by_prefix(session: Session, prefix: str) -> list[Item]:
    return list(session.scalars(select(Item).where(Item.id.startswith(prefix))))


def find_item_by_institution(session: Session, institution_id: str) -> Item | None:
    """The oldest Item linked to `institution_id`, if any."""
    return session.scalars(
        select(Item).where(Item.institution_id == institution_id).order_by(Item.created_at)
    ).first()


def list_accounts(session: Session) -> list[Account]:
    return list(session.scalars(select(Account).order_by(Account.name)))


def count_accounts(session: Session, item_id: str) -> int:
    return (
        session.scalar(select(func.count()).select_from(Account).where(Account.item_id == item_id))
        or 0
    )


def list_transactions(
    session: Session,
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
    account_id: str | None = None,
    category: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Transaction]:
    """Transactions newest first, optionally filtered by date range, account or category."""
    q = select(Transaction)
    if start:
        q = q.where(Transaction.date >= start)
    if end:
        q = q.where(Transaction.date <= end)
    if account_id:
        q = q.where(Transaction.account_id == account_id)
    if category:
        q = q.where(Transaction.category_primary == category)
    q = q.order_by(Transaction.date.desc(), Transaction.id).limit(limit).offset(offset)
    return list(session.scalars(q))


@dataclass(frozen=True)
class SpendingRow:
    """Minimal normalized transaction input for monthly spending aggregation."""

    amount: Decimal
    category_primary: str | None
    txn_currency: str | None
    account_currency: str | None
    pending: bool = False


@dataclass(frozen=True)
class CategorySpending:
    category: str
    gross_spent: Decimal
    refunds: Decimal
    net_spent: Decimal
    transaction_count: int


@dataclass(frozen=True)
class CurrencySpending:
    currency: str
    gross_spent: Decimal
    refunds: Decimal
    net_spent: Decimal
    transaction_count: int
    categories: list[CategorySpending]


@dataclass(frozen=True)
class SpendingExcluded:
    pending: int = 0
    transfers: int = 0
    income: int = 0


@dataclass(frozen=True)
class MonthlySpending:
    month: str
    start: dt.date
    end: dt.date
    account_id: str | None
    include_pending: bool
    include_transfers: bool
    transaction_count: int
    currencies: list[CurrencySpending]
    excluded: SpendingExcluded


def _normalize_category(value: str | None) -> str:
    return (value or "").strip().upper() or UNCATEGORIZED


def _resolve_currency(txn_currency: str | None, account_currency: str | None) -> str:
    for candidate in (txn_currency, account_currency):
        cleaned = (candidate or "").strip().upper()
        if cleaned:
            return cleaned
    return UNKNOWN_CURRENCY


def aggregate_monthly_spending(
    rows: Iterable[SpendingRow],
    *,
    month: str,
    start: dt.date,
    end: dt.date,
    account_id: str | None = None,
    include_pending: bool = False,
    include_transfers: bool = False,
) -> MonthlySpending:
    """Deterministically summarize spending by currency and category using Plaid sign rules.

    * Positive amounts are outflows (`gross_spent`); negative amounts are refunds/credits
      (`refunds`, reported non-negative), so `net_spent = gross_spent - refunds`.
    * Exclusions are checked in fixed order so every row lands in exactly one bucket:
      pending (unless `include_pending`), then `INCOME`, then `TRANSFER_IN`/`TRANSFER_OUT`
      (unless `include_transfers`).
    * Currencies are never combined; missing transaction currency falls back to the account's
      currency, and then to `"UNKNOWN"`.
    """
    excluded_pending = 0
    excluded_income = 0
    excluded_transfers = 0
    included_count = 0

    # currency -> category -> (gross_spent, refunds, count)
    buckets: dict[str, dict[str, tuple[Decimal, Decimal, int]]] = defaultdict(dict)

    for row in rows:
        if row.pending and not include_pending:
            excluded_pending += 1
            continue
        category = _normalize_category(row.category_primary)
        if category in INCOME_CATEGORIES:
            excluded_income += 1
            continue
        if not include_transfers and category in TRANSFER_CATEGORIES:
            excluded_transfers += 1
            continue

        currency = _resolve_currency(row.txn_currency, row.account_currency)
        gross, refunds, count = buckets[currency].get(category, (_ZERO, _ZERO, 0))
        amount = row.amount if isinstance(row.amount, Decimal) else Decimal(str(row.amount))
        if amount > 0:
            gross += amount
        elif amount < 0:
            refunds += -amount
        buckets[currency][category] = (gross, refunds, count + 1)
        included_count += 1

    currencies: list[CurrencySpending] = []
    for currency in sorted(buckets):
        cat_items: list[CategorySpending] = []
        cur_gross = _ZERO
        cur_refunds = _ZERO
        cur_count = 0
        for category, (gross, refunds, count) in buckets[currency].items():
            net = gross - refunds
            cat_items.append(
                CategorySpending(
                    category=category,
                    gross_spent=gross,
                    refunds=refunds,
                    net_spent=net,
                    transaction_count=count,
                )
            )
            cur_gross += gross
            cur_refunds += refunds
            cur_count += count
        cat_items.sort(key=lambda c: (-c.net_spent, c.category))
        currencies.append(
            CurrencySpending(
                currency=currency,
                gross_spent=cur_gross,
                refunds=cur_refunds,
                net_spent=cur_gross - cur_refunds,
                transaction_count=cur_count,
                categories=cat_items,
            )
        )

    return MonthlySpending(
        month=month,
        start=start,
        end=end,
        account_id=account_id,
        include_pending=include_pending,
        include_transfers=include_transfers,
        transaction_count=included_count,
        currencies=currencies,
        excluded=SpendingExcluded(
            pending=excluded_pending,
            transfers=excluded_transfers,
            income=excluded_income,
        ),
    )


def monthly_spending(
    session: Session,
    *,
    month: str,
    account_id: str | None = None,
    include_pending: bool = False,
    include_transfers: bool = False,
) -> MonthlySpending:
    """Compute a deterministic monthly spending summary from normalized transactions."""
    start, end = month_bounds(month)
    q = (
        select(
            Transaction.amount,
            Transaction.category_primary,
            Transaction.iso_currency_code,
            Account.iso_currency_code,
            Transaction.pending,
        )
        .join(Account, Account.id == Transaction.account_id)
        .where(Transaction.date >= start, Transaction.date <= end)
    )
    if account_id:
        q = q.where(Transaction.account_id == account_id)
    q = q.order_by(Transaction.date, Transaction.id)
    rows = (
        SpendingRow(
            amount=amount,
            category_primary=category_primary,
            txn_currency=txn_currency,
            account_currency=account_currency,
            pending=bool(pending),
        )
        for amount, category_primary, txn_currency, account_currency, pending in session.execute(
            q
        ).all()
    )
    return aggregate_monthly_spending(
        rows,
        month=month,
        start=start,
        end=end,
        account_id=account_id,
        include_pending=include_pending,
        include_transfers=include_transfers,
    )
