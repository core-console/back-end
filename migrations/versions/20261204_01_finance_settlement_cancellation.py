"""Retain ineffective Settlement postings and admit cancellation submissions."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "20261204_01"
down_revision = "20261203_01"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.20261203_01_finance_advance_cancellation")
command_check = previous.previous.previous.previous._command_check
COMMAND = (
    f"({previous.CANCELLATION_COMMAND}) OR "
    "(command_version = '6' AND finance_settlement_cancellation_valid(canonical_command))"
)


def upgrade() -> None:
    op.add_column(
        "finance_settlements",
        sa.Column("cancelled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "finance_transactions", sa.Column("cancelled_by_settlement_correction_id", sa.Uuid())
    )
    op.create_foreign_key(
        "fk_finance_transactions_settlement_cancellation",
        "finance_transactions",
        "finance_settlement_corrections",
        ["cancelled_by_settlement_correction_id", "ledger_id"],
        ["id", "ledger_id"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.execute("""
        CREATE FUNCTION finance_settlement_cancellation_valid(command jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
            SELECT COALESCE(command->'commandVersion' = '"6"'::jsonb
                AND body->'kind' = '"cancel"'::jsonb
                AND jsonb_typeof(body->'cashDidNotOccur') = 'boolean'
                AND NOT body ? 'correctedReceivingAccountId'
                AND finance_settlement_account_command_valid(
                    command || jsonb_build_object(
                        'commandVersion', '4', 'body', (body - 'kind' - 'cashDidNotOccur') ||
                        jsonb_build_object('correctedReceivingAccountId',
                            '00000000-0000-0000-0000-000000000000'))), FALSE)
            FROM (SELECT command->'body' AS body) AS intent
        $function$;
    """)
    command_check(COMMAND)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM finance_submissions
                     WHERE finance_settlement_cancellation_valid(canonical_command))
             OR EXISTS (SELECT 1 FROM finance_settlements WHERE cancelled)
             OR EXISTS (SELECT 1 FROM finance_transactions
                        WHERE cancelled_by_settlement_correction_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Settlement cancellations have been admitted';
          END IF;
        END $$;
    """)
    command_check(previous.CANCELLATION_COMMAND)
    op.execute("DROP FUNCTION finance_settlement_cancellation_valid(jsonb)")
    op.drop_constraint("fk_finance_transactions_settlement_cancellation", "finance_transactions")
    op.drop_column("finance_transactions", "cancelled_by_settlement_correction_id")
    op.drop_column("finance_settlements", "cancelled")
