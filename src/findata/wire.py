"""Wire models shared by the daemon and its clients (agent-facing contract)."""

from __future__ import annotations

import calendar
import datetime as dt
import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def month_bounds(month: str) -> tuple[dt.date, dt.date]:
    """Return inclusive `(start, end)` dates for a `YYYY-MM` string, or raise `ValueError`."""
    if not MONTH_PATTERN.fullmatch(month):
        raise ValueError("month must be in YYYY-MM format.")
    year, month_num = int(month[:4]), int(month[5:7])
    if not dt.MINYEAR <= year <= dt.MAXYEAR:
        raise ValueError("month must be in YYYY-MM format.")
    last_day = calendar.monthrange(year, month_num)[1]
    return dt.date(year, month_num, 1), dt.date(year, month_num, last_day)


MAX_GRANT_TTL_S = 86_400  # a write grant lasts at most a day

# How a job waits for an Item's history by default (a sandbox-link request may choose its
# own): a sync every WAIT_INTERVAL_S until the history has loaded, for at most WAIT_TIMEOUT_S.
WAIT_TIMEOUT_S = 120.0
WAIT_INTERVAL_S = 5.0

# Event streams (`GET /v1/events`, `GET /v1/jobs/{id}/events`) are NDJSON: one JSON object per
# line. Besides events, a stream sends `{"event": KEEPALIVE_EVENT}` after a while without any,
# and `{"event": GAP_EVENT}` when events a client asked for are no longer buffered (it should
# re-read the state it shows). A job's stream ends with `{"event": JOB_FINISHED_EVENT, "state",
# "result"}`.
NDJSON = "application/x-ndjson"
KEEPALIVE_EVENT = "keepalive"
GAP_EVENT = "gap"
JOB_FINISHED_EVENT = "job_finished"

# How the daemon confirms a human-authority operation: Touch ID or the password on macOS, or
# no check on platforms that have none yet.
PresenceKind = Literal["touch_id", "unsupported"]

# Plaid's transactions_update_status once all history is loaded, and what each status means in
# plain language (the daemon's messages and the CLI's progress lines use the same words).
HISTORY_COMPLETE = "HISTORICAL_UPDATE_COMPLETE"

_STATUS_TEXT = {
    None: "Plaid has not reported a status yet.",
    "NOT_READY": "Plaid is still preparing this account's transactions.",
    "INITIAL_UPDATE_COMPLETE": "Recent transactions are loaded; older history is still loading.",
    HISTORY_COMPLETE: "All available history is loaded.",
}


def describe_status(status: str | None) -> str:
    """Plain-language meaning of Plaid's transactions_update_status."""
    return _STATUS_TEXT.get(status, f"Plaid reported status {status}.")


class ItemOut(BaseModel):
    id: str
    institution_name: str | None
    last_synced_at: dt.datetime | None
    accounts: int = 0
    transactions: int = 0


class AccountOut(BaseModel):
    id: str
    item_id: str
    name: str
    mask: str | None
    type: str | None
    subtype: str | None
    current_balance: Decimal | None
    available_balance: Decimal | None
    iso_currency_code: str | None


class TransactionOut(BaseModel):
    id: str
    account_id: str
    date: dt.date
    amount: Decimal
    iso_currency_code: str | None
    name: str
    merchant_name: str | None
    pending: bool
    category_primary: str | None
    category_detailed: str | None


class CategorySpendingOut(BaseModel):
    category: str
    gross_spent: Decimal
    refunds: Decimal
    net_spent: Decimal
    transaction_count: int


class CurrencySpendingOut(BaseModel):
    currency: str
    gross_spent: Decimal
    refunds: Decimal
    net_spent: Decimal
    transaction_count: int
    categories: list[CategorySpendingOut]


class SpendingExcludedOut(BaseModel):
    pending: int = 0
    transfers: int = 0
    income: int = 0


class MonthlySpendingOut(BaseModel):
    month: str
    start: dt.date
    end: dt.date
    account_id: str | None = None
    include_pending: bool = False
    include_transfers: bool = False
    transaction_count: int
    currencies: list[CurrencySpendingOut]
    excluded: SpendingExcludedOut


class ExchangeIn(BaseModel):
    public_token: str


class SyncOut(BaseModel):
    item_id: str
    added: int
    modified: int
    removed: int
    status: str | None
    # False while Plaid is still loading older transactions: more will arrive on a later sync.
    history_complete: bool
    detail: str


class StatusOut(BaseModel):
    version: str
    plaid_env: str
    schema_revision: str | None
    started_at: dt.datetime
    uptime_s: float
    user_presence: PresenceKind


class GrantIn(BaseModel):
    operations: list[str] = Field(min_length=1)
    ttl_s: int = Field(gt=0, le=MAX_GRANT_TTL_S)


class GrantOut(BaseModel):
    operations: list[str]
    expires_at: dt.datetime


class SandboxLinkIn(BaseModel):
    username: str | None = None
    new: bool = False
    wait: bool = True
    timeout: float = Field(WAIT_TIMEOUT_S, ge=0, le=3600)
    interval: float = Field(WAIT_INTERVAL_S, ge=0.5, le=60)


class HistoryJobIn(BaseModel):
    item_id: str


class JobOut(BaseModel):
    id: str
    state: Literal["running", "done", "failed"]
    events: list[dict] = []
    result: dict | None = None
