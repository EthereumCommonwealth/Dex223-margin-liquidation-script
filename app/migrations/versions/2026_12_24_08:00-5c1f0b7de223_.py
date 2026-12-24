"""purchases of position holdings, for the daily limit

Revision ID: 5c1f0b7de223
Revises: a906ce7ebfa0
Create Date: 2026-12-24 08:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '5c1f0b7de223'
down_revision: Union[str, None] = 'a906ce7ebfa0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'purchases',
        sa.Column('position_id', sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column('base_asset', sa.String(length=42), nullable=False),
        sa.Column('amount', sa.Numeric(precision=78, scale=0), nullable=False,
                  comment='Most the purchase could cost, in base units'),
        sa.Column('at', sa.BigInteger(), nullable=False, comment='Unix time'),
        sa.PrimaryKeyConstraint('position_id', name=op.f('pk_purchases')),
    )
    op.create_index(op.f('ix_purchases_purchases_at'), 'purchases', ['at'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_purchases_purchases_at'), table_name='purchases')
    op.drop_table('purchases')
