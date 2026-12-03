"""Retain ineffective Advance financial effects and admit cancellation."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "20261203_01"
down_revision = "20261201_01"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.20261201_01_finance_date_corrections")
CANCELLATION_COMMAND = (
    f"({previous.DATE_COMMAND}) OR "
    "(command_version = '4' AND finance_advance_cancellation_valid(canonical_command))"
)


def upgrade() -> None:
    op.add_column(
        "finance_advances",
        sa.Column("cancelled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "finance_transactions", sa.Column("cancelled_by_advance_correction_id", sa.Uuid())
    )
    op.create_foreign_key(
        "fk_finance_transactions_advance_cancellation",
        "finance_transactions",
        "finance_advance_corrections",
        ["cancelled_by_advance_correction_id", "ledger_id"],
        ["id", "ledger_id"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.execute("""
        CREATE FUNCTION finance_advance_cancellation_valid(command jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
            SELECT COALESCE(command->>'commandVersion' = '4'
                AND command->>'operation' = 'createFinanceAdvanceCorrection'
                AND body->'kind' = '"cancel"'::jsonb
                AND NOT body ? 'correctedTransactionDate'
                AND finance_advance_date_command_valid(
                    command || jsonb_build_object(
                        'commandVersion', '3',
                        'body', (body - 'kind') ||
                        jsonb_build_object('correctedTransactionDate', '2000-01-01'))), FALSE)
            FROM (SELECT command->'body' AS body) AS intent
        $function$;
    """)
    previous.previous.previous._command_check(CANCELLATION_COMMAND)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM finance_submissions
                     WHERE finance_advance_cancellation_valid(canonical_command))
             OR EXISTS (SELECT 1 FROM finance_advances WHERE cancelled) THEN
            RAISE EXCEPTION 'Advance cancellations have been admitted';
          END IF;
        END $$;
    """)
    previous.previous.previous._command_check(previous.DATE_COMMAND)
    op.execute("DROP FUNCTION finance_advance_cancellation_valid(jsonb)")
    op.drop_constraint("fk_finance_transactions_advance_cancellation", "finance_transactions")
    op.drop_column("finance_transactions", "cancelled_by_advance_correction_id")
    op.drop_column("finance_advances", "cancelled")
