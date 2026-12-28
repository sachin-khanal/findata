"""SQLite storage via SQLAlchemy 2.0."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool
from sqlalchemy.types import TypeDecorator

from findata.security import create_private_file


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class DecimalString(TypeDecorator):
    """Store money as exact decimal strings (SQLite has no native DECIMAL)."""

    impl = String(32)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else str(Decimal(str(value)))

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


SOURCE_PLAID = "plaid"
SOURCE_FILE = "file"
ITEM_SOURCES = (SOURCE_PLAID, SOURCE_FILE)


class UnsupportedSourceError(ValueError):
    """A source-specific operation was attempted on an Item with an incompatible source."""


class Base(DeclarativeBase):
    pass


class Item(Base):
    """A data source: a linked Plaid Item or a local file-based source."""

    __tablename__ = "items"
    __table_args__ = (
        CheckConstraint("source IN ('plaid', 'file')", name="ck_items_source"),
        CheckConstraint(
            "(source = 'plaid' AND access_token_enc IS NOT NULL "
            "AND length(trim(access_token_enc)) > 0) "
            "OR (source = 'file' AND access_token_enc IS NULL)",
            name="ck_items_source_token",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # provider/source item id
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default=SOURCE_PLAID, server_default=SOURCE_PLAID
    )
    institution_id: Mapped[str | None] = mapped_column(String(64))
    institution_name: Mapped[str | None] = mapped_column(String(255))
    # AES-GCM ciphertext for Plaid items (never plaintext); NULL for file-based sources.
    access_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    sync_cursor: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    accounts: Mapped[list[Account]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


def require_plaid_item(item: Item) -> str:
    """Ensure `item` is a Plaid Item with a stored encrypted token; return that ciphertext."""
    if item.source != SOURCE_PLAID:
        raise UnsupportedSourceError(
            f"Item {item.id!r} has source {item.source!r}; only 'plaid' items support this "
            "Plaid operation."
        )
    if item.access_token_enc is None or not item.access_token_enc.strip():
        raise UnsupportedSourceError(
            f"Plaid item {item.id!r} is missing its encrypted access token."
        )
    return item.access_token_enc


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # Plaid account_id
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    official_name: Mapped[str | None] = mapped_column(String(255))
    mask: Mapped[str | None] = mapped_column(String(8))
    type: Mapped[str | None] = mapped_column(String(32))
    subtype: Mapped[str | None] = mapped_column(String(64))
    current_balance: Mapped[Decimal | None] = mapped_column(DecimalString)
    available_balance: Mapped[Decimal | None] = mapped_column(DecimalString)
    iso_currency_code: Mapped[str | None] = mapped_column(String(8))
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    item: Mapped[Item] = relationship(back_populates="accounts")


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # Plaid transaction_id
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    # Plaid convention: positive = money out of the account, negative = money in.
    amount: Mapped[Decimal] = mapped_column(DecimalString)
    iso_currency_code: Mapped[str | None] = mapped_column(String(8))
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    authorized_date: Mapped[dt.date | None] = mapped_column(Date)
    name: Mapped[str] = mapped_column(String(512))
    merchant_name: Mapped[str | None] = mapped_column(String(255))
    pending: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_transaction_id: Mapped[str | None] = mapped_column(String(64))
    payment_channel: Mapped[str | None] = mapped_column(String(32))
    category_primary: Mapped[str | None] = mapped_column(String(64), index=True)
    category_detailed: Mapped[str | None] = mapped_column(String(128))
    # Full Plaid payload as AES-GCM ciphertext (see sync.raw_context), kept for future
    # feature engineering / ML.
    raw_enc: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class AuditEntry(Base):
    """One request to the daemon: who, which operation, when, and how it ended.

    Never holds request data: `summary` is only the method, route template and query-parameter
    names (see `findata.daemon.audit`), so no transaction data or secrets land here.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    role: Mapped[str] = mapped_column(String(16))
    operation: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(String(255))
    outcome: Mapped[str] = mapped_column(String(32))


def _sqlite_pragmas(dbapi_conn, _record):
    # Registered per engine in make_engine, *after* the dialect's own connect hook has applied
    # the SQLCipher key. A class-wide listener would run first and hit an unreadable database.
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.close()


def make_engine(db_path: Path | str, db_key: bytes) -> Engine:
    """Open (creating if needed) the SQLCipher database at `db_path`, or ":memory:".

    Only opens and unlocks it; the tables are created and versioned by `findata.schema`.

    `db_key` is the raw 32-byte SQLCipher key. It is passed as a hex blob, so SQLCipher skips
    password stretching and the key never has to be quoted or escaped.
    """
    in_memory = str(db_path) == ":memory:"
    if not in_memory:
        # Transaction data is PII: owner-only from creation. SQLite's -wal/-shm files inherit
        # the main file's mode, so creating it first closes the window a later chmod would leave.
        create_private_file(Path(db_path))
    url = URL.create(
        "sqlite+pysqlcipher",
        password=f"x'{db_key.hex()}'",
        database=None if in_memory else str(db_path),
    )
    kwargs: dict = {"connect_args": {"check_same_thread": False}}
    if in_memory:
        kwargs["poolclass"] = StaticPool
    else:
        # Not the pysqlcipher dialect's default, SingletonThreadPool: it keeps a connection per
        # thread and, once more than five threads have connected, closes other threads'
        # connections whether or not they are in use, which crashes the process mid-statement.
        # The daemon's request, job and audit threads pass five quickly. A QueuePool connection
        # is the caller's alone until returned, and with no overflow cap no caller waits for one.
        kwargs["poolclass"] = QueuePool
        kwargs["max_overflow"] = -1
    engine = create_engine(url, **kwargs)
    event.listen(engine, "connect", _sqlite_pragmas)
    try:
        with engine.connect() as conn:  # surfaces a wrong key / unencrypted file right away
            conn.exec_driver_sql("SELECT count(*) FROM sqlite_master")
    except DatabaseError as exc:
        engine.dispose()
        raise RuntimeError(
            f"Could not unlock {db_path}: wrong master key, or the file is not a findata "
            "encrypted database (a database created before encryption was added must be "
            "re-created)."
        ) from exc
    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)
