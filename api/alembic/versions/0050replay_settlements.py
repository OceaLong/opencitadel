"""Replay accounting marker on physical dispatches and their settlements."""

from alembic import op

revision = "0050replay_settlements"
down_revision = "0049evaluation_trajectories"
branch_labels = None
depends_on = None


def upgrade():
    # Set only for replay_full cassette sends: recorded usage, no provider call,
    # no budget reservation. Table-level grants and RLS already cover the column;
    # ADD COLUMN with a default fires no f07_immutable UPDATE trigger.
    for name in ("execution_model_dispatches", "execution_model_settlements"):
        op.execute(
            f"ALTER TABLE {name} ADD COLUMN IF NOT EXISTS replayed boolean NOT NULL DEFAULT false"
        )


def downgrade():
    for name in ("execution_model_settlements", "execution_model_dispatches"):
        op.execute(f"ALTER TABLE {name} DROP COLUMN IF EXISTS replayed")
