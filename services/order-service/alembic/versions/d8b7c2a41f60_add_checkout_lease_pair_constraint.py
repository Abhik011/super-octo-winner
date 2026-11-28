
"""add checkout lease pair constraint

Revision ID: d8b7c2a41f60
Revises: cf4d68318e07
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d8b7c2a41f60"
down_revision: Union[str, Sequence[str], None] = "cf4d68318e07"
branch_labels = None
depends_on = None


CONSTRAINT_NAME = "ck_checkout_attempt_lease_pair"
TABLE_NAME = "checkout_attempts"
SCHEMA_NAME = "public"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    existing_constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints(
            TABLE_NAME,
            schema=SCHEMA_NAME,
        )
    }

    # The constraint was already added manually in the local database.
    # Skip creation there, but create it on fresh database installations.
    if CONSTRAINT_NAME not in existing_constraints:
        op.create_check_constraint(
            CONSTRAINT_NAME,
            TABLE_NAME,
            """
            (lease_token IS NULL AND lease_expires_at IS NULL)
            OR
            (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            """,
            schema=SCHEMA_NAME,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    existing_constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints(
            TABLE_NAME,
            schema=SCHEMA_NAME,
        )
    }

    if CONSTRAINT_NAME in existing_constraints:
        op.drop_constraint(
            CONSTRAINT_NAME,
            TABLE_NAME,
            type_="check",
            schema=SCHEMA_NAME,
        )
