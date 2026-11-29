"""Retain original Settlement attribution and admit versioned attribution Corrections."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "20261128_01"
down_revision = "20261123_01"
branch_labels = None
depends_on = None

PREVIOUS_COMMAND = import_module(
    "migrations.versions.20261122_01_forgiveness_settlement_corrections"
).V2_COMMAND
ATTRIBUTION_COMMAND = (
    f"({PREVIOUS_COMMAND}) OR "
    "(command_version = '2' AND finance_advance_attribution_command_valid(canonical_command)) OR "
    "(command_version = '3' AND finance_settlement_attribution_command_valid(canonical_command))"
)
ORIGINAL_PARTICIPANT = "fk_finance_settlement_original_participant"

VALIDATORS = r"""
CREATE FUNCTION finance_advance_attribution_command_valid(command jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
    SELECT COALESCE(command->'commandVersion' = '"2"'::jsonb
        AND attribution = jsonb_build_object(
            'originalParticipantId', attribution->'originalParticipantId',
            'correctedParticipantId', attribution->'correctedParticipantId')
        AND jsonb_typeof(attribution->'originalParticipantId') = 'string'
        AND jsonb_typeof(attribution->'correctedParticipantId') = 'string'
        AND attribution->>'originalParticipantId' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
        AND attribution->>'correctedParticipantId' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
        AND finance_advance_correction_v1_command_valid(
            jsonb_set(command #- '{body,debtorAttribution}', '{commandVersion}', '"1"')), FALSE)
    FROM (SELECT command #> '{body,debtorAttribution}' AS attribution) AS intent
$function$;

CREATE FUNCTION finance_settlement_attribution_command_valid(command jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $function$
    SELECT COALESCE(command->'commandVersion' = '"3"'::jsonb
        AND jsonb_typeof(body->'correctedParticipantId') = 'string'
        AND body->>'correctedParticipantId' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
        AND body->>'excessDisposition' IN ('none', 'retainCredit')
        AND body->'categoryId' = 'null'::jsonb
        AND finance_settlement_correction_v1_command_valid(jsonb_set(
            jsonb_set(command #- '{body,correctedParticipantId}', '{commandVersion}', '"1"'),
            '{body,amount}', CASE WHEN body->'amount' = jsonb_build_object('currency', currency,
                    'amount', CASE currency WHEN 'JPY' THEN '0' ELSE '0.00' END)
                THEN jsonb_build_object('currency', currency,
                    'amount', CASE currency WHEN 'JPY' THEN '1' ELSE '1.00' END)
                ELSE body->'amount' END)), FALSE)
    FROM (
        SELECT command->'body' AS body, command #>> '{body,amount,currency}' AS currency
    ) AS intent
$function$;
"""


def _command_check(expression: str) -> None:
    op.drop_constraint("ck_finance_submissions_command", "finance_submissions", type_="check")
    op.create_check_constraint("ck_finance_submissions_command", "finance_submissions", expression)


def upgrade() -> None:
    op.execute(VALIDATORS)
    _command_check(ATTRIBUTION_COMMAND)
    op.add_column("finance_settlements", sa.Column("original_participant_id", sa.Uuid()))
    op.create_foreign_key(
        ORIGINAL_PARTICIPANT,
        "finance_settlements",
        "finance_participants",
        ["original_participant_id", "ledger_id"],
        ["id", "ledger_id"],
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM finance_submissions
                     WHERE finance_advance_attribution_command_valid(canonical_command)
                        OR finance_settlement_attribution_command_valid(canonical_command)) THEN
            RAISE EXCEPTION 'Participant attribution Corrections have been admitted';
          END IF;
        END $$;
    """)
    op.drop_constraint(ORIGINAL_PARTICIPANT, "finance_settlements", type_="foreignkey")
    op.drop_column("finance_settlements", "original_participant_id")
    _command_check(PREVIOUS_COMMAND)
    op.execute("DROP FUNCTION finance_settlement_attribution_command_valid(jsonb)")
    op.execute("DROP FUNCTION finance_advance_attribution_command_valid(jsonb)")
