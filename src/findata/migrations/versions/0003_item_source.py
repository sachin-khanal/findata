"""Item source discriminator and nullable token for file-based sources.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCE_CHECK = "source IN ('plaid', 'file')"
_SOURCE_CREDENTIAL_INVARIANT = (
    "(source = 'plaid' AND access_token_enc IS NOT NULL "
    "AND length(trim(access_token_enc)) > 0) "
    "OR (source = 'file' AND access_token_enc IS NULL)"
)


def upgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.add_column(sa.Column("source", sa.String(32), nullable=False, server_default="plaid"))
        batch.alter_column("access_token_enc", existing_type=sa.Text(), nullable=True)
        batch.create_check_constraint("ck_items_source", _SOURCE_CHECK)
        batch.create_check_constraint("ck_items_source_token", _SOURCE_CREDENTIAL_INVARIANT)


def downgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.drop_constraint("ck_items_source_token", type_="check")
        batch.drop_constraint("ck_items_source", type_="check")
        batch.alter_column("access_token_enc", existing_type=sa.Text(), nullable=False)
        batch.drop_column("source")
