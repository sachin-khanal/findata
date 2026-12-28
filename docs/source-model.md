# Source Model (Milestone A — In Progress)

This document records the vendor-neutral source persistence model introduced in Milestone A
(first reviewable slice). The long-term goal is automatic, authorized syncing across providers;
CSV statement import serves as an offline fallback and portability proof rather than the primary
workflow.

## Status

- **Done in this slice (code written, pending external test run & review):**
  - Explicit `items.source` discriminator and nullable `items.access_token_enc` (migration `0003`)
  - Database `CHECK` invariants and FK-safe SQLite batch rebuild in `findata.schema`
  - Fail-closed guards preventing non-Plaid items from ever reaching Plaid APIs
  - Synthetic migration and guard test suites (`tests/test_schema.py`, `tests/test_sources.py`)
- **Not yet designed or implemented (next slices):**
  - CSV statement parser and deduplication/idempotency rules
  - Statement import API / CLI contracts and wire-model additions (e.g. surfacing `source` in
    `ItemOut`)
  - Automatic authorized provider adapters beyond Plaid

## Data Model (`items`)

`findata.db.Item` stores both linked Plaid connections and local file-based sources using two
supported discriminator values:

- `SOURCE_PLAID = "plaid"` (default for existing and new Plaid rows; `server_default="plaid"`)
- `SOURCE_FILE = "file"` (local statement/file-based source with no provider token)

Column changes introduced by migration `0003_item_source.py`:

| Column | Type | Nullability | Default | Notes |
| --- | --- | --- | --- | --- |
| `source` | `String(32)` | `NOT NULL` | `'plaid'` | Explicit source discriminator |
| `access_token_enc` | `Text` | `NULL` allowed | none | AES-256-GCM ciphertext for `'plaid'`; `NULL` for `'file'` |

Database invariants enforced via named `CHECK` constraints:

- `ck_items_source`: `source IN ('plaid', 'file')`
- `ck_items_source_token`:
  - `source = 'plaid'` requires `access_token_enc IS NOT NULL AND length(trim(access_token_enc)) > 0`
  - `source = 'file'` requires `access_token_enc IS NULL`

Existing item IDs, `sync_cursor`, `last_synced_at`, `created_at`, `accounts`, `transactions`,
`audit_log`, SQLCipher whole-DB encryption, and per-field AES-256-GCM encryption semantics
(`items.access_token:<item_id>`, `transactions.raw:<transaction_id>`) are unchanged.

## Migration Safety (SQLite Foreign Keys)

Alembic batch mode rebuilds `items` by creating a temporary table, copying rows, dropping `items`,
and renaming the temporary table back. Because `accounts.item_id` references `items(id)` with
`ON DELETE CASCADE` and connections enable `PRAGMA foreign_keys=ON`, dropping `items` with foreign
keys enabled would cascade-delete linked `accounts` and `transactions`.

`findata.schema._run_upgrade` prevents this without changing persistent connection behavior:

1. Reads the connection's current `PRAGMA foreign_keys` value directly on the DBAPI connection
   (before SQLAlchemy autobegin emits `BEGIN`).
2. Temporarily executes `PRAGMA foreign_keys=OFF` only for the migration transaction if it was on.
3. Emits an explicit `BEGIN` inside the SQLAlchemy transaction before running
   `command.upgrade(_config(conn), "head")` so SQLite/SQLCipher batch DDL (`CREATE`/`DROP TABLE`)
   rolls back atomically on failure instead of autocommitting temporary tables.
4. Runs `PRAGMA foreign_key_check` before commit and raises `RuntimeError` (rolling back) if any
   violation is found.
5. Always restores `PRAGMA foreign_keys=ON` in `finally` if it was previously on.

Backup creation (`backup_database`, owner-only `0600`) and daemon lock checks in
`findata migrate` are unchanged.

## Network-Operation Guards

`findata.db.require_plaid_item(item)` raises `UnsupportedSourceError` (subclass of `ValueError`)
if `item.source != "plaid"` or if `item.access_token_enc` is `None`/blank.

Every Plaid-touching path enforces this boundary:

- `findata.queries`: `list_items`, `list_item_summaries`, and `find_item_by_institution` accept an
  optional keyword-only `source` filter (default `None` preserves existing read semantics).
- `findata.sync`:
  - `sync_all` queries only `source="plaid"` items, omitting file sources.
  - `sync_item` calls `require_plaid_item(item)` before decryption or calling Plaid.
- `findata.waiting`: `wait_for_history` calls `require_plaid_item(item)` before polling or calling
  `sync_item`.
- `findata.linking`:
  - `find_sandbox_item` filters by `source="plaid"` so a file item sharing the Sandbox
    institution ID is never reused as a Plaid link.
  - `link_item` refuses (`UnsupportedSourceError`) to overwrite an existing non-Plaid item on ID
    collision.
  - `remove_item` calls `require_plaid_item(item)` before decryption or calling
    `gateway.item_remove` unless `local_only=True`.
- Daemon HTTP routes (existing auth, grants, approvals, presence, and `wire.py` contracts
  unchanged):
  - `POST /v1/sync` skips file sources via `sync_all` (returns `[]` if only file sources exist).
  - `POST /v1/jobs/history` returns `409 UNSUPPORTED_SOURCE` for non-Plaid items before resolving
    the Plaid gateway or starting a job. `history_job` also re-checks `require_plaid_item(item)`.
  - `DELETE /v1/items/{item_id}` with `local_only=False` returns `409 UNSUPPORTED_SOURCE` for
    non-Plaid items before creating an approval request, prompting presence, resolving the gateway,
    or calling Plaid. Human `local_only=True` deletion still prompts presence and removes locally;
    `mcp` remains forbidden from `local_only=True`.

## Non-Goals for This Slice

- No changes to public CLI/API/MCP response shapes (including `ItemOut`).
- No changes to daemon authentication, role permissions, grants, approvals, or presence logic.
- No CSV/statement parser, upload endpoint, or automatic sync adapter for additional providers.
