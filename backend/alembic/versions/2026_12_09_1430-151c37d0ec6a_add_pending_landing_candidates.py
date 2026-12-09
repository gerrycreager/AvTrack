"""add pending_landing_candidates

Revision ID: 151c37d0ec6a
Revises: ea8862ff132c
Create Date: 2026-12-09 14:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '151c37d0ec6a'
down_revision: Union[str, Sequence[str], None] = 'ea8862ff132c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Transient table for auto-detected "Wheels Down" confirmation (Gerry,
    # 2026-12-09: a touchdown counts once there's no subsequent takeoff within
    # 10 minutes) -- see app/models.py's PendingLandingCandidate docstring for
    # why this is separate from the append-only tracking_events table.
    op.create_table(
        'pending_landing_candidates',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('sortie_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('aircraft_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('candidate_ts_utc', sa.DateTime(timezone=True), nullable=False),
        sa.Column('candidate_latitude', sa.Float(), nullable=False),
        sa.Column('candidate_longitude', sa.Float(), nullable=False),
        sa.Column('destination_airfield_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('triggering_position_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('bracket_seconds', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['aircraft_id'], ['aircraft.id'], name=op.f('fk_pending_landing_candidates_aircraft_id_aircraft')
        ),
        sa.ForeignKeyConstraint(
            ['destination_airfield_id'],
            ['airfields.id'],
            name=op.f('fk_pending_landing_candidates_destination_airfield_id_airfields'),
        ),
        sa.ForeignKeyConstraint(
            ['sortie_id'], ['sorties.id'], name=op.f('fk_pending_landing_candidates_sortie_id_sorties')
        ),
        sa.ForeignKeyConstraint(
            ['triggering_position_id'],
            ['positions.id'],
            name=op.f('fk_pending_landing_candidates_triggering_position_id_positions'),
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_pending_landing_candidates')),
        sa.UniqueConstraint('sortie_id', name=op.f('uq_pending_landing_candidates_sortie_id')),
    )
    op.create_index(
        op.f('ix_pending_landing_candidates_aircraft_id'), 'pending_landing_candidates', ['aircraft_id'], unique=False
    )
    op.create_index(
        op.f('ix_pending_landing_candidates_candidate_ts_utc'),
        'pending_landing_candidates',
        ['candidate_ts_utc'],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_pending_landing_candidates_candidate_ts_utc'), table_name='pending_landing_candidates')
    op.drop_index(op.f('ix_pending_landing_candidates_aircraft_id'), table_name='pending_landing_candidates')
    op.drop_table('pending_landing_candidates')
