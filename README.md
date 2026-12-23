# Core Console backend

Core Console's main backend is a modular FastAPI application. Frontend business requests enter here
first. It is a modular monolith: ordinary CRUD, queries, and workflows stay here until a concrete
need justifies a specialist service. PostgreSQL is the only persistence target.

## Prerequisites

Python and uv are pinned by `.python-version` (CPython 3.15.3) and `tool.uv.required-version` (uv
0.14.0) in `pyproject.toml`:

```console
uv python install
uv sync --locked --all-groups
```

No PostgreSQL, Keycloak, Kubernetes, or network service is needed for install or unit tests;
integration tests need a dedicated `TEST_DATABASE_URL`. See
[`docs/python-toolchain.md`](docs/python-toolchain.md) for pins, boundaries, and audits.

## Development quickstart

Copy `.env.example` to `.env` or supply the variables through the environment; never commit `.env`
or real credentials. Run the local development entrypoint (automatic reload; application middleware
owns request logging):

```console
uv run start
```

Useful endpoints:

- `GET /api/helloWorld`, `GET /api/me`, `GET/POST /api/users`, `PATCH /api/users/{userId}`, `/deactivate`, `/reactivate`
- Finance v1/v2 routes under `/api/finance`: currencies, ledgers, accounts, categories,
  overview, transactions and history, balance adjustments, participants, advances,
  settlements, previews, corrections, cancellations, and create-submission lookup at
  `GET /api/finance/submissions/{submissionId}`
- `GET /health/live`, `GET /health/ready`, `/api/docs`, `/api/openapi.json`

Readiness checks PostgreSQL; without `DATABASE_URL` it returns 503 while startup, liveness, and
infrastructure-independent APIs still work.

## Configuration

Pydantic Settings validates all environment input:

- `APP_ENV`: `development`, `test`, or `production`
- `AUTH_MODE`: required; currently only `development`
- `DEV_IDENTITY_ISSUER`: required non-blank issuer for the fixed development identity
- `DEV_IDENTITY_SUBJECT`: required non-blank subject for the fixed development identity
- `DATABASE_URL`: optional; must use `postgresql+psycopg://` when present
- `DATABASE_CONNECT_TIMEOUT_SECONDS`: readiness timeout, 0.1 to 30 seconds (default 2.0)

`DATABASE_URL` is a secret with no implicit fallback. Development authentication resolves the fixed
issuer/subject to a pre-provisioned PostgreSQL user; client headers, query parameters, and cookies
cannot select an identity, and only an active local user can call `GET /api/me`.

## API contract

The backend owns the committed `openapi/openapi.json`. Business routes are served under `/api`
(Hello, Users, Finance v1/v2); the contract represents that prefix as an OpenAPI server and keeps
path keys without it, so consumers never use `/api/api/...`. Health endpoints are excluded.

Nine Finance create operations use the durable submission protocol and return submission receipts
with lookup support: `createFinanceLedger`, `createFinanceAccount`, `createFinanceCategory`,
`createFinanceTransaction`, `createBalanceAdjustment`, `createFinanceAdvance`,
`createFinanceSettlement`, `createFinanceAdvanceCorrection`, and
`createFinanceSettlementCorrection`. See
[`docs/finance-create-submission-protocol.md`](docs/finance-create-submission-protocol.md).

Review contract changes with the API implementation; the frontend snapshot is a consumer copy.
Export or check the deterministic contract (sorted JSON, fixed newline, no timestamps or paths):

```console
uv run --frozen python scripts/export_openapi.py
uv run --frozen python scripts/export_openapi.py --check
```

## Database and migrations

SQLAlchemy uses its async engine and session factory with psycopg 3. Construction never opens a
connection; the engine is created in the lifespan only when `DATABASE_URL` exists and is disposed on
shutdown. Request-level `AsyncSession` injection lives in `core_console.database.dependencies`;
there are no fabricated tables, generic repositories, or SQLite fallbacks.

Migrations create schema only and do not seed rows or backfill data. The users schema starts at
`20260802_01`; Finance v1/v2 revisions reach head `20261204_01_finance_settlement_cancellation`.
Startup does not run migrations. Alembic reads the same validated `DATABASE_URL`:

```console
uv run --frozen alembic current
uv run --frozen alembic revision --autogenerate -m "describe the schema change"
uv run --frozen alembic upgrade head
```

Alembic fails clearly without a database URL; add a migration only with its model.

## Testing and validation

Run focused tests and checks during development; GitHub CI runs the complete suite. The
deterministic gate in `scripts/validate.py` runs six checks: `uv.lock` consistency, Ruff formatting,
Ruff lint, strict mypy, pytest, and OpenAPI drift:

```console
uv run --frozen python scripts/validate.py
```

Most tests use HTTPX's in-process ASGI transport and need no network or PostgreSQL.
`tests/integration/` uses real PostgreSQL only through `TEST_DATABASE_URL` (a dedicated test-marked
database; it never falls back to `DATABASE_URL` and skips without a safe target). Protected
validation and the optional publication harness: see [`docs/agents/harness.md`](docs/agents/harness.md).

## Packaging and audits

Build a source distribution, then a wheel (`uv build --no-sources`). Hatchling and its isolated
build dependencies are pinned in `pyproject.toml`. CI installs the wheel outside the checkout with
only the hash-verified runtime dependencies from `uv.lock`, then runs
`scripts/validate_installation.py` in isolated mode. Run the separate online dependency audit for
both platforms:

```console
uv audit --locked --python-platform windows
uv audit --locked --python-platform linux
```

Audits require network access and remain separate from the deterministic gate.

## Request correlation and logging

The backend reuses an inbound `X-Request-ID` only when it is at most 128 characters and contains
ASCII letters, digits, `-`, `_`, `.`, or `:`; otherwise it generates `uuid4().hex`. It travels
through a `ContextVar` and is returned as `X-Request-ID`. Each
non-successful-health request emits one JSON completion event with method, matched route template,
status, and monotonic `duration_ms`; successful liveness and readiness probes are suppressed. Logs
go only to the process console; no file logging, metrics, tracing, or collector is configured.
APISIX will later own external request-ID generation while this backend keeps validating and
generating safe fallbacks.

## Deferred capabilities

Production authentication, authorization, Redis, task queues, brokers, Agent or LLM SDKs, vector
databases, service discovery, Kubernetes clients/manifests, and distributed-service frameworks are
intentionally absent. Future authentication validates Bearer access tokens forwarded by APISIX
(issuer, audience, expiry, required claims) once the identity and gateway contract is available.

## Where to read more

- [`CONTEXT.md`](CONTEXT.md) and [`docs/adr/`](docs/adr/) — domain vocabulary and architecture decisions
- [`docs/finance-v1-product-api.md`](docs/finance-v1-product-api.md) — Finance v1 product and API specification
- [`docs/finance-v2-personal-receivable-settlement-spec.md`](docs/finance-v2-personal-receivable-settlement-spec.md) — Finance v2 Personal Receivable & Settlement specification
- [`docs/finance-create-submission-protocol.md`](docs/finance-create-submission-protocol.md) — durable create-submission protocol
