"""Admit receiving Account-only Settlement Correction submissions."""

from importlib import import_module

from alembic import op

revision = "20261130_01"
down_revision = "20261128_01"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.20261128_01_attribution_corrections")
ACCOUNT_COMMAND = (
    f"({previous.ATTRIBUTION_COMMAND}) OR "
    "(command_version = '4' AND finance_settlement_account_command_valid(canonical_command))"
)


def upgrade() -> None:
    op.execute(r"""
        CREATE FUNCTION finance_settlement_account_command_valid(command jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
            SELECT COALESCE(command->'commandVersion' = '"4"'::jsonb
                AND body = jsonb_build_object(
                    'settlementId', body->'settlementId',
                    'correctedReceivingAccountId', body->'correctedReceivingAccountId',
                    'reason', body->'reason', 'previewToken', body->'previewToken')
                AND jsonb_typeof(body->'correctedReceivingAccountId') = 'string'
                AND body->>'correctedReceivingAccountId' ~
                    '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
                AND finance_settlement_correction_v1_command_valid(jsonb_set(
                    jsonb_set(command, '{commandVersion}', '"1"'),
                    '{body}', (body - 'correctedReceivingAccountId') ||
                    jsonb_build_object('amount', jsonb_build_object(
                        'currency', 'CNY', 'amount', '1.00'),
                        'excessDisposition', 'none', 'categoryId', 'null'::jsonb))), FALSE)
            FROM (SELECT command->'body' AS body) AS intent
        $function$;
    """)
    previous._command_check(ACCOUNT_COMMAND)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM finance_submissions
                     WHERE finance_settlement_account_command_valid(canonical_command)) THEN
            RAISE EXCEPTION 'Settlement receiving Account Corrections have been admitted';
          END IF;
        END $$;
    """)
    previous._command_check(previous.ATTRIBUTION_COMMAND)
    op.execute("DROP FUNCTION finance_settlement_account_command_valid(jsonb)")
