"""Preserve original financial dates and admit date Corrections."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "20261201_01"
down_revision = "20261130_01"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.20261130_01_settlement_account_corrections")
DATE_COMMAND = (
    f"({previous.ACCOUNT_COMMAND}) OR "
    "(command_version = '5' AND finance_settlement_date_command_valid(canonical_command))"
    " OR (command_version = '3' AND finance_advance_date_command_valid(canonical_command))"
)


def upgrade() -> None:
    op.add_column("finance_advances", sa.Column("original_transaction_date", sa.Date()))
    op.add_column("finance_settlements", sa.Column("original_transaction_date", sa.Date()))
    op.execute("""
        UPDATE finance_advances AS advance
        SET original_transaction_date = (original.plan #>> '{before,transactionDate}')::date
        FROM finance_advance_corrections AS original
        WHERE original.advance_id = advance.id AND original.revision = 1
          AND EXISTS (
              SELECT 1 FROM finance_advance_corrections AS correction
              WHERE correction.advance_id = advance.id
                AND correction.plan #>> '{before,transactionDate}'
                 <> correction.plan #>> '{after,transactionDate}'
          )
    """)
    op.execute(r"""
        CREATE FUNCTION finance_settlement_date_command_valid(command jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
            SELECT COALESCE(command->'commandVersion' = '"5"'::jsonb
                AND jsonb_typeof(body->'correctedTransactionDate') = 'string'
                AND body->>'correctedTransactionDate' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
                AND pg_input_is_valid(body->>'correctedTransactionDate', 'date')
                AND NOT body ? 'correctedReceivingAccountId'
                AND finance_settlement_account_command_valid(jsonb_set(
                    jsonb_set(command, '{commandVersion}', '"4"'),
                    '{body}', (body - 'correctedTransactionDate') ||
                    jsonb_build_object('correctedReceivingAccountId',
                        '00000000-0000-0000-0000-000000000000'))), FALSE)
            FROM (SELECT command->'body' AS body) AS intent
        $function$;

        CREATE FUNCTION finance_advance_date_command_valid(command jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
            SELECT COALESCE(command->>'commandVersion' = '3'
                AND command->>'operation' = 'createFinanceAdvanceCorrection'
                AND NOT body ? 'settlementId'
                AND finance_settlement_date_command_valid(
                    command || jsonb_build_object(
                        'commandVersion', '5', 'operation', 'createFinanceSettlementCorrection',
                        'body', (body - 'advanceId') ||
                        jsonb_build_object('settlementId', body->'advanceId'))), FALSE)
            FROM (SELECT command->'body' AS body) AS intent
        $function$;
    """)
    previous.previous._command_check(DATE_COMMAND)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM finance_submissions
                     WHERE finance_settlement_date_command_valid(canonical_command)
                        OR finance_advance_date_command_valid(canonical_command)) THEN
            RAISE EXCEPTION 'Date Corrections have been admitted';
          END IF;
        END $$;
    """)
    previous.previous._command_check(previous.ACCOUNT_COMMAND)
    op.execute("DROP FUNCTION finance_advance_date_command_valid(jsonb)")
    op.execute("DROP FUNCTION finance_settlement_date_command_valid(jsonb)")
    op.drop_column("finance_settlements", "original_transaction_date")
    op.drop_column("finance_advances", "original_transaction_date")
