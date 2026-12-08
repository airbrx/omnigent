"""merge upstream 3da6a64b2 into airbrx fork

Revision ID: b2f30088bacc
Revises: 0d24f49ad180, 8e1a06fad781
Create Date: 2026-12-01 09:23:41.729514
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "b2f30088bacc"
down_revision: str | Sequence[str] | None = ("0d24f49ad180", "8e1a06fad781")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
