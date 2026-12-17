"""add pronunciation consent to profiles

Revision ID: b7c2e4f19a03
Revises: 9c1f4b7a2d10
Create Date: 2026-12-17 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c2e4f19a03'
down_revision: Union[str, Sequence[str], None] = '9c1f4b7a2d10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the opt-in pronunciation flag (default off for every existing profile)."""
    op.add_column(
        'profiles',
        sa.Column('pronunciation_consent', sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column('profiles', 'pronunciation_consent')
