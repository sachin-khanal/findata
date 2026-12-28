"""Schema versioning: fresh DBs, pre-migration DBs, pending migrations, backups."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from findata import cli, schema
from findata.contexts import raw_context, token_context
from findata.db import make_engine
from findata.schema import (
    BASELINE,
    SchemaOutOfDateError,
    current_revision,
    ensure_current,
    head_revision,
    schema_matches_models,
    upgrade,
)
from findata.security import Keys

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")

KEY = b"k" * 32
INSERT_ITEM = text(
    "INSERT INTO items (id, access_token_enc, created_at) VALUES ('i1', 'x', CURRENT_TIMESTAMP)"
)

# A pretend future migration on top of the real head (0003, item source discriminator).
NEXT_MIGRATION = """
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("items") as batch:
        batch.add_column(sa.Column("nickname", sa.String(64)))


def downgrade():
    with op.batch_alter_table("items") as batch:
        batch.drop_column("nickname")
"""


@pytest.fixture
def db(tmp_path) -> Path:
    return tmp_path / "d" / "findata.db"


@pytest.fixture
def with_next_migration(tmp_path, monkeypatch):
    """Point the schema module at a copy of the migrations plus a 0004 that adds a column."""
    src = Path(schema.__file__).parent / "migrations"
    dst = tmp_path / "migrations"
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
    (dst / "versions" / "0004_nickname.py").write_text(NEXT_MIGRATION)
    monkeypatch.setattr(schema, "_script_location", lambda: str(dst))


def _create_legacy_tables(engine) -> None:
    """Create the historical 0001 baseline tables without an alembic_version table."""
    with engine.begin() as conn:
        command.upgrade(schema._config(conn), BASELINE)
        conn.execute(text("DROP TABLE alembic_version"))


def _legacy_db(db: Path):
    """A database as the old code left it: baseline tables, no version table."""
    engine = make_engine(db, KEY)
    _create_legacy_tables(engine)
    with engine.begin() as conn:
        conn.execute(INSERT_ITEM)
    return engine


def _v0002_db(db: Path):
    """A database at revision 0002 (pre-source schema) with synthetic encrypted rows."""
    keys = Keys.from_master(KEY)
    engine = make_engine(db, keys.db_key)
    with engine.begin() as conn:
        command.upgrade(schema._config(conn), "0002")
    return engine, keys


def test_fresh_database_is_created_at_head_and_matches_the_models(db):
    engine = make_engine(db, KEY)
    ensure_current(engine)
    assert current_revision(engine) == head_revision()
    assert {"items", "accounts", "transactions", "audit_log"} <= set(
        inspect(engine).get_table_names()
    )
    cols = {c["name"]: c for c in inspect(engine).get_columns("items")}
    assert not cols["source"]["nullable"]
    assert cols["access_token_enc"]["nullable"]
    assert schema_matches_models(engine) == []  # models and migrations have not drifted


def test_pre_migration_database_is_adopted_without_touching_data(db):
    engine = _legacy_db(db)
    assert current_revision(engine) is None
    # adopted as the baseline, then refused: the audit log migration (0002) is pending
    with pytest.raises(SchemaOutOfDateError, match="findata migrate"):
        ensure_current(engine)
    assert current_revision(engine) == BASELINE
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id FROM items")).scalar() == "i1"
    assert "audit_log" not in inspect(engine).get_table_names()
    assert not list(db.parent.glob("*.bak-*"))  # adopting changes nothing, so no backup


def test_upgrade_reports_adoption_of_a_pre_migration_database(db):
    result = upgrade(_legacy_db(db))
    assert result.adopted and result.changed
    assert (result.from_revision, result.to_revision) == (BASELINE, head_revision())
    assert result.backup is not None and result.backup.exists()


def test_migration_0002_creates_audit_log_and_matches_models(db):
    engine = _legacy_db(db)
    result = upgrade(engine)
    assert result.from_revision == BASELINE and current_revision(engine) == head_revision()
    columns = {c["name"]: c for c in inspect(engine).get_columns("audit_log")}
    assert set(columns) == {"id", "at", "role", "operation", "summary", "outcome"}
    assert not any(c["nullable"] for c in columns.values())
    assert schema_matches_models(engine) == []
    with engine.connect() as conn:
        row = conn.execute(text("SELECT id, source FROM items")).one()
        assert (row.id, row.source) == ("i1", "plaid")
    with engine.begin() as conn:  # and it can be undone
        command.downgrade(schema._config(conn), BASELINE)
    assert "audit_log" not in inspect(engine).get_table_names()
    assert "source" not in {c["name"] for c in inspect(engine).get_columns("items")}


def test_upgrade_from_0002_preserves_encrypted_rows_accounts_transactions_and_fks(db):
    engine, keys = _v0002_db(db)
    tok_enc = keys.cipher.encrypt("access-sandbox-synthetic-token", token_context("item_v2"))
    payload = {"transaction_id": "txn_v2", "amount": 42.75, "name": "Synthetic Coffee"}
    raw_enc = keys.cipher.encrypt(json.dumps(payload), raw_context("txn_v2"))
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO items "
                "(id, institution_id, institution_name, access_token_enc, sync_cursor, "
                "last_synced_at, created_at) "
                "VALUES ('item_v2', 'ins_109508', 'Synthetic Bank', :tok, 'cursor_v2_abc', "
                "'2026-10-01 12:00:00', '2026-09-01 08:00:00')"
            ),
            {"tok": tok_enc},
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, item_id, name, current_balance, updated_at) "
                "VALUES ('acc_v2', 'item_v2', 'Checking', '250.00', '2026-10-01 12:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO transactions "
                "(id, account_id, amount, iso_currency_code, date, name, pending, raw_enc, "
                "updated_at) "
                "VALUES ('txn_v2', 'acc_v2', '42.75', 'USD', '2026-10-01', 'Synthetic Coffee', "
                "0, :raw, '2026-10-01 12:00:00')"
            ),
            {"raw": raw_enc},
        )
        conn.execute(
            text(
                "INSERT INTO audit_log (at, role, operation, summary, outcome) "
                "VALUES ('2026-10-01 12:00:00', 'cli', 'sync', 'POST /v1/sync', 'ok')"
            )
        )

    result = upgrade(engine)
    assert (result.from_revision, result.to_revision) == ("0002", "0003")
    assert not result.adopted and result.changed
    assert result.backup is not None and result.backup.exists()
    if os.name == "posix":
        assert stat.S_IMODE(result.backup.stat().st_mode) == 0o600
    backup_engine = make_engine(result.backup, keys.db_key)
    assert "source" not in {c["name"] for c in inspect(backup_engine).get_columns("items")}
    backup_engine.dispose()

    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        item = conn.execute(
            text(
                "SELECT id, source, institution_id, institution_name, access_token_enc, "
                "sync_cursor, last_synced_at, created_at FROM items"
            )
        ).one()
        assert (item.id, item.source) == ("item_v2", "plaid")
        assert (item.institution_id, item.institution_name) == ("ins_109508", "Synthetic Bank")
        assert item.sync_cursor == "cursor_v2_abc"
        assert item.access_token_enc == tok_enc
        assert (
            keys.cipher.decrypt(item.access_token_enc, token_context("item_v2"))
            == "access-sandbox-synthetic-token"
        )
        acct = conn.execute(text("SELECT id, item_id, name, current_balance FROM accounts")).one()
        assert (acct.id, acct.item_id, acct.name, acct.current_balance) == (
            "acc_v2",
            "item_v2",
            "Checking",
            "250.00",
        )
        txn = conn.execute(text("SELECT id, account_id, amount, raw_enc FROM transactions")).one()
        assert (txn.id, txn.account_id, txn.amount) == ("txn_v2", "acc_v2", "42.75")
        assert txn.raw_enc == raw_enc
        assert json.loads(keys.cipher.decrypt(txn.raw_enc, raw_context("txn_v2"))) == payload
        assert conn.execute(text("SELECT COUNT(*) FROM audit_log")).scalar() == 1

    assert schema_matches_models(engine) == []
    reopened = make_engine(db, keys.db_key)
    with reopened.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    reopened.dispose()
    ensure_current(engine)


def test_upgrade_from_0002_blank_token_rolls_back_atomically_and_retries(db):
    engine, keys = _v0002_db(db)
    blank_token = "   "
    payload = {"transaction_id": "txn_bad", "amount": 19.99, "name": "Synthetic Coffee"}
    raw_enc = keys.cipher.encrypt(json.dumps(payload), raw_context("txn_bad"))
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO items "
                "(id, institution_id, institution_name, access_token_enc, sync_cursor, "
                "last_synced_at, created_at) "
                "VALUES ('item_bad', 'ins_109508', 'Synthetic Bank', :tok, 'cursor_bad', "
                "'2026-10-01 12:00:00', '2026-09-01 08:00:00')"
            ),
            {"tok": blank_token},
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, item_id, name, current_balance, updated_at) "
                "VALUES ('acc_bad', 'item_bad', 'Checking', '125.00', '2026-10-01 12:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO transactions "
                "(id, account_id, amount, iso_currency_code, date, name, pending, raw_enc, "
                "updated_at) "
                "VALUES ('txn_bad', 'acc_bad', '19.99', 'USD', '2026-10-01', 'Synthetic Coffee', "
                "0, :raw, '2026-10-01 12:00:00')"
            ),
            {"raw": raw_enc},
        )
        conn.execute(
            text(
                "INSERT INTO audit_log (at, role, operation, summary, outcome) "
                "VALUES ('2026-10-01 12:00:00', 'cli', 'sync', 'POST /v1/sync', 'ok')"
            )
        )

    def _snapshot(eng):
        with eng.connect() as conn:
            return {
                "tables": sorted(inspect(eng).get_table_names()),
                "items": conn.execute(
                    text(
                        "SELECT id, institution_id, institution_name, access_token_enc, "
                        "sync_cursor, last_synced_at, created_at FROM items ORDER BY id"
                    )
                ).all(),
                "accounts": conn.execute(
                    text(
                        "SELECT id, item_id, name, current_balance, updated_at "
                        "FROM accounts ORDER BY id"
                    )
                ).all(),
                "transactions": conn.execute(
                    text(
                        "SELECT id, account_id, amount, iso_currency_code, date, name, pending, "
                        "raw_enc, updated_at FROM transactions ORDER BY id"
                    )
                ).all(),
                "audit_log": conn.execute(
                    text(
                        "SELECT id, at, role, operation, summary, outcome "
                        "FROM audit_log ORDER BY id"
                    )
                ).all(),
            }

    before = _snapshot(engine)

    with pytest.raises(IntegrityError, match="ck_items_source_token"):
        upgrade(engine)

    after_fail = _snapshot(engine)
    assert after_fail["tables"] == before["tables"]
    assert "_alembic_tmp_items" not in after_fail["tables"]
    assert after_fail == before
    assert after_fail["items"][0].access_token_enc.encode("utf-8") == blank_token.encode("utf-8")
    assert after_fail["transactions"][0].raw_enc.encode("utf-8") == raw_enc.encode("utf-8")
    assert current_revision(engine) == "0002"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        assert not conn.connection.driver_connection.in_transaction

    backups = list(db.parent.glob("*.bak-*"))
    assert len(backups) == 1
    backup_path = backups[0]
    if os.name == "posix":
        assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    backup_engine = make_engine(backup_path, keys.db_key)
    try:
        assert current_revision(backup_engine) == "0002"
        assert _snapshot(backup_engine) == before
    finally:
        backup_engine.dispose()

    # Repair the invalid synthetic row and prove the migration retry succeeds cleanly.
    tok_enc = keys.cipher.encrypt("access-sandbox-repaired-token", token_context("item_bad"))
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE items SET access_token_enc = :tok WHERE id = 'item_bad'"),
            {"tok": tok_enc},
        )

    result = upgrade(engine)
    assert (result.from_revision, result.to_revision) == ("0002", "0003")
    assert not result.adopted and result.changed
    assert current_revision(engine) == "0003"
    after_retry = _snapshot(engine)
    assert after_retry["tables"] == before["tables"]
    assert "_alembic_tmp_items" not in after_retry["tables"]
    assert after_retry["accounts"] == before["accounts"]
    assert after_retry["transactions"] == before["transactions"]
    assert after_retry["audit_log"] == before["audit_log"]
    assert after_retry["transactions"][0].raw_enc.encode("utf-8") == raw_enc.encode("utf-8")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        row = conn.execute(text("SELECT id, source, access_token_enc FROM items")).one()
        assert (row.id, row.source, row.access_token_enc) == ("item_bad", "plaid", tok_enc)
        assert (
            keys.cipher.decrypt(row.access_token_enc, token_context("item_bad"))
            == "access-sandbox-repaired-token"
        )
        assert json.loads(keys.cipher.decrypt(raw_enc, raw_context("txn_bad"))) == payload
    assert schema_matches_models(engine) == []
    ensure_current(engine)


def test_file_source_exists_without_token_and_constraints_enforce_invariants(db):
    engine = make_engine(db, KEY)
    ensure_current(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO items (id, source, access_token_enc, created_at) "
                "VALUES ('file_1', 'file', NULL, CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, item_id, name, updated_at) "
                "VALUES ('acc_f1', 'file_1', 'CSV Checking', CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO transactions "
                "(id, account_id, amount, date, name, pending, raw_enc, updated_at) "
                "VALUES ('txn_f1', 'acc_f1', '10.00', '2026-10-02', 'Row 1', 0, 'enc', "
                "CURRENT_TIMESTAMP)"
            )
        )
        # Omitting source defaults to 'plaid' for backward compatibility.
        conn.execute(INSERT_ITEM)

    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, source FROM items")).all())
        assert rows == {"file_1": "file", "i1": "plaid"}

    invalid_inserts = [
        ("p_null", "plaid", None),
        ("p_empty", "plaid", ""),
        ("p_space", "plaid", "   "),
        ("f_tok", "file", "tok"),
        ("f_empty", "file", ""),
        ("u_null", "csv", None),
        ("u_tok", "csv", "tok"),
        ("n_src", None, "tok"),
    ]
    for item_id, source, token in invalid_inserts:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO items (id, source, access_token_enc, created_at) "
                    "VALUES (:id, :source, :tok, CURRENT_TIMESTAMP)"
                ),
                {"id": item_id, "source": source, "tok": token},
            )

    # Foreign-key cascade remains active after migration.
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM items WHERE id = 'file_1'"))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar() == 0


def test_pending_migration_is_refused_until_migrate_is_run(db, with_next_migration):
    engine = _legacy_db(db)  # at the baseline; the code now expects 0004
    with pytest.raises(SchemaOutOfDateError, match="findata migrate"):
        ensure_current(engine)
    assert current_revision(engine) == BASELINE  # refusing changed nothing
    assert "nickname" not in {c["name"] for c in inspect(engine).get_columns("items")}
    assert "audit_log" not in inspect(engine).get_table_names()


def test_upgrade_applies_migration_keeps_data_and_backs_up_first(db, with_next_migration):
    engine = _legacy_db(db)
    result = upgrade(engine)
    assert (result.from_revision, result.to_revision) == (BASELINE, "0004")
    assert "nickname" in {c["name"] for c in inspect(engine).get_columns("items")}
    assert "source" in {c["name"] for c in inspect(engine).get_columns("items")}
    assert "audit_log" in inspect(engine).get_table_names()  # 0002 ran on the way
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id FROM items")).scalar() == "i1"
    assert result.backup is not None and result.backup.exists()
    if os.name == "posix":
        assert stat.S_IMODE(result.backup.stat().st_mode) == 0o600
    # the backup is the pre-migration database: still readable with the key, no new column
    old = make_engine(result.backup, KEY)
    assert "nickname" not in {c["name"] for c in inspect(old).get_columns("items")}
    ensure_current(engine)  # now passes


def test_upgrade_is_idempotent_and_makes_no_second_backup(db, with_next_migration):
    engine = _legacy_db(db)
    upgrade(engine)
    again = upgrade(engine)
    assert not again.changed and again.backup is None
    assert len(list(db.parent.glob("*.bak-*"))) == 1


def test_brand_new_database_upgrade_needs_no_backup(db):
    result = upgrade(make_engine(db, KEY))
    assert result.to_revision == head_revision() and result.backup is None


# ---------- CLI ----------


@pytest.fixture
def run(monkeypatch, settings):
    monkeypatch.setattr("findata.config.get_settings", lambda: settings)
    return lambda *args: CliRunner().invoke(cli.app, ["migrate", *args])


def test_migrate_creates_then_reports_current(run):
    first = run("--json")
    assert first.exit_code == 0, first.output
    assert json.loads(first.output)["event"] == "migrated"
    second = run("--check", "--json")
    assert second.exit_code == 0
    assert json.loads(second.output) == {"event": "current", "revision": head_revision()}


def test_migrate_check_fails_when_behind(run, settings, keys, with_next_migration):
    engine = make_engine(settings.db_path, keys.db_key)
    _create_legacy_tables(engine)  # a pre-migration database; the code now expects 0003
    r = run("--check", "--json")
    assert r.exit_code == 1
    assert json.loads(r.output)["error_code"] == "SCHEMA_OUT_OF_DATE"
    applied = run("--json")
    assert applied.exit_code == 0 and json.loads(applied.output)["to_revision"] == "0004"
    assert json.loads(applied.output)["backup"]


def test_migrate_refuses_while_a_daemon_holds_the_lock(run, settings, keys, with_next_migration):
    from findata.daemon.lock import DaemonLock
    from findata.locations import Locations

    engine = make_engine(settings.db_path, keys.db_key)
    _create_legacy_tables(engine)
    before = settings.db_path.read_bytes()
    locations = Locations(settings.data_dir)
    with DaemonLock(locations.lock, locations.pid):
        r = run("--json")
        assert r.exit_code == 1
        assert json.loads(r.output)["error_code"] == "DAEMON_RUNNING"
        assert "findata stop" in r.output
        assert run("--check", "--json").exit_code == 1  # read-only: reports, does not need the lock
    assert settings.db_path.read_bytes() == before
    assert not list(settings.db_path.parent.glob("*.bak-*"))
    assert run("--json").exit_code == 0  # the lock was free again


def test_migrate_holds_the_lock_so_a_daemon_cannot_start_meanwhile(run, settings, monkeypatch):
    import findata.schema
    from findata.daemon.lock import DaemonAlreadyRunning, DaemonLock
    from findata.locations import Locations

    locations = Locations(settings.data_dir)
    real_upgrade = findata.schema.upgrade
    seen: list[type] = []

    def upgrade_while_a_daemon_tries_to_start(*a, **kw):
        try:
            DaemonLock(locations.lock, locations.pid).acquire()
        except DaemonAlreadyRunning as exc:
            seen.append(type(exc))
        return real_upgrade(*a, **kw)

    monkeypatch.setattr("findata.schema.upgrade", upgrade_while_a_daemon_tries_to_start)
    assert run("--json").exit_code == 0
    assert seen == [DaemonAlreadyRunning]
    DaemonLock(locations.lock, locations.pid).acquire()  # released afterwards


def test_refused_migrate_loads_no_keys_and_opens_no_database(run, settings, monkeypatch):
    from findata.daemon.lock import DaemonLock
    from findata.locations import Locations

    def boom(*a, **kw):
        raise AssertionError("a refused migrate must not touch keys or the database")

    monkeypatch.setattr("findata.security.load_keys", boom)
    monkeypatch.setattr("findata.db.make_engine", boom)
    locations = Locations(settings.data_dir)
    with DaemonLock(locations.lock, locations.pid):
        r = run("--json")
    assert r.exit_code == 1 and json.loads(r.output)["error_code"] == "DAEMON_RUNNING"
    assert not settings.db_path.exists()
