"""add library_snapshots, each radarr/sonarr root folder a day for library growth

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-08 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('library_snapshots',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('taken_on', sa.Date(), nullable=False),
    sa.Column('arr', sa.String(length=8), nullable=False),
    sa.Column('root_folder', sa.String(length=1000), nullable=False),
    sa.Column('items', sa.Integer(), nullable=False),
    sa.Column('files', sa.Integer(), nullable=False),
    sa.Column('size_bytes', sa.BigInteger(), nullable=False),
    sa.Column('free_bytes', sa.BigInteger(), nullable=True),
    sa.Column('total_bytes', sa.BigInteger(), nullable=True),
    sa.Column('disk', sa.String(length=1000), nullable=True),
    sa.Column('estimated', sa.Boolean(), nullable=False),
    sa.Column('recorded_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('taken_on', 'arr', 'root_folder', 'estimated')
    )
    with op.batch_alter_table('library_snapshots') as batch_op:
        batch_op.create_index(batch_op.f('ix_library_snapshots_taken_on'), ['taken_on'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('library_snapshots') as batch_op:
        batch_op.drop_index(batch_op.f('ix_library_snapshots_taken_on'))
    op.drop_table('library_snapshots')
