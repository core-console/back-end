# Migrations

The first real revision, `20260802_01`, creates the persisted users schema and
its database constraints. Additive revisions from `20260818_01` onward create and
extend the Finance v1/v2 schema, including durable create-submission evidence and
corrections through `20261204_01_finance_settlement_cancellation`. Migrations
create schema only: they do not seed users, create an administrator, fabricate
submission identities, backfill historical Finance data, or run automatically
during application startup.
