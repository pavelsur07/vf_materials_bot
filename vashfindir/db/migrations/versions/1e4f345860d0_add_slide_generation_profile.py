"""add slide generation profile

Revision ID: 1e4f345860d0
Revises: 5239ebb56fdc
Create Date: 2026-12-19 21:08:34.695438

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "1e4f345860d0"
down_revision: str | None = "5239ebb56fdc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "slide_generations",
        sa.Column("profile", sa.String(length=32), server_default="slide", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("slide_generations", "profile")
