# Python toolchain assessment

## December 2026 refresh assessment

Assessed against upstream stable releases on 2026-12-21. This section records
the current toolchain; the October and November 2026 sections below are retained
as dated historical evidence.

### Current pins and upgrades

Local development and CI now use CPython 3.15.3 and uv 0.14.0. Python 3.15.3
(released 2026-12-08) is the current stable 3.15 maintenance release and replaces
the 3.14.10 baseline. `.python-version` pins 3.15.3, `requires-python` is
`>=3.15,<3.16`, and mypy targets Python 3.15. This is an application with one
tested runtime, so it does not claim compatibility with untested 3.14 or 3.16
interpreters. Python 3.14.11 also shipped on 2026-12-08 for the previous minor,
but 3.15.3 is the current stable line and every pinned direct dependency declares
Python 3.10+ or 3.11+ support and publishes Python 3.15 wheels where native
wheels are used. The existing non-FIPS supported deployment scope is unchanged;
FIPS-enabled deployments remain unsupported pending actual serving-runtime
verification.

uv 0.14.0 (released 2026-12-17) replaces 0.13.7 and is pinned by
`tool.uv.required-version` and the CI setup-uv `version`. Reviewed breaking
changes: content-addressed caching is now the default; Windows and macOS use the
system certificate store by default (a clean Windows sync succeeded); package
index download size limits are enforced; lowering a lockfile revision requires
`--refresh` (the existing revision 5 lockfile remains valid); inline-script
lockfiles require locking under `UV_LOCKED`/`UV_FROZEN` (not used here); and
several deprecated flags/settings were removed (none used by this project).
`uv.lock` was regenerated with uv 0.14.0 and keeps lockfile version 1, revision
5.

Pinned direct dependency versions were updated to the latest stable releases
checked on 2026-12-21; all pins remain exact:

| Component | Before | After |
| --- | --- | --- |
| CPython (`.python-version`) | 3.14.10 | 3.15.3 |
| uv (`tool.uv.required-version`) | 0.13.7 | 0.14.0 |
| Hatchling (build backend) | 1.32.4 | 1.33.0 |
| Build constraints | packaging 26.3, pathspec 1.1.1, pluggy 1.6.0, tomlkit 0.15.1, trove-classifiers 2026.9.21.13 | packaging 26.4, pathspec 1.1.1, pluggy 1.7.0, tomlkit 0.15.3, trove-classifiers 2026.9.21.13 |
| Alembic | 1.20.0 | 1.20.1 |
| FastAPI | 0.142.2 | 0.168.3 |
| Psycopg (`psycopg[binary]`) | 3.3.6 | 3.3.10 |
| Pydantic | 2.13.5 | 2.14.4 |
| Pydantic Settings | 2.15.0 | 2.16.4 |
| SQLAlchemy (`asyncio` extra) | 2.1.2 | 2.1.10 |
| Starlette | 1.7.0 | 1.11.2 |
| Uvicorn | 0.54.0 | 0.58.0 |
| AnyIO | 4.15.1 | 4.16.0 |
| HTTPX | 0.28.1 | 0.29.0 |
| mypy | 2.4.0 | 2.5.0 |
| pytest | 9.1.1 | 9.2.0 |
| Ruff | 0.16.10 | 0.17.8 |
| CI PostgreSQL service | 17.11 | 17.12 |
| CI setup-uv action | v10.2.0 | v10.4.2 (with explicit uv 0.14.0) |

Transitive lock changes followed the pins: pydantic-core 2.46.5 → 2.50.5,
ast-serialize 0.11.2 → 0.13.1, librt 0.16.0 → 0.17.0, and mypy-extensions
1.1.0 → 1.2.0. The main resolution still records packaging 26.3 and pluggy 1.6.0
as transitive dependencies; the newer versions above constrain only Hatchling's
separate build-isolation environment.

### Compatibility review and contract

FastAPI 0.168.3, Pydantic 2.14.4, and Starlette 1.11.2 generate an OpenAPI
document byte-for-byte identical to the committed snapshot: generated output is
649,156 bytes with SHA-256
`9f77929ed47ebe14cf8d46a7cd017fe53b53f7a1992b7a71798b093da349dc9a`, matching
`openapi/openapi.json` from implementation baseline `e596c29`. No public-contract
drift or consumer coordination is required. SQLAlchemy 2.1.10 now types a scalar
`min(date)` result directly, so the redundant `cast` in
`core_console.modules.finance.queries` was removed. Alembic 1.20.1 and Psycopg
3.3.10 are patch-compatible; migration history, constraints, and migration
semantics are unchanged. mypy 2.5.0 typeshed updates required narrowing
`LogRecord.exc_info` in JSON logging and the test assertion on the same tuple.
pytest 9.2.0 replaced the private `Item._nodeid` storage with a structured
`Item._id: NodeId`; the diagnostic redaction hook now assigns a parsed `NodeId`
and preserves existing redaction behavior. Ruff 0.17.8's B010 rule replaced a
constant-attribute `setattr` call with direct assignment. HTTPX 0.29.0 only
raises its minimum supported Python version to 3.10 for this project's use.

### Deferred upgrades

No direct Python dependency upgrade was deferred; every pinned direct dependency
is at its latest stable release checked on 2026-12-21. PostgreSQL major versions
18 and 19 are deferred because changing the database major is a separate
database upgrade and migration-validation project; CI remains on the supported
17 line with the current 17.12 patch. Free-threaded CPython and OpenSSL FIPS
mode remain out of scope for the existing supported deployment boundary.

### Verification and security

`uv audit --locked --python-platform windows` and
`uv audit --locked --python-platform linux` were run with uv 0.14.0 on
2026-12-21. Both returned zero vulnerabilities and zero adverse statuses across
39 resolved packages (build constraints are resolved separately during build
isolation). In uv 0.14.0 the audit command and JSON output still emit
experimental-feature warnings; they are used explicitly for maintenance without
enabling project-wide preview features, and their output schema is not a
validation contract. No advisory suppression is configured.

The authoritative acceptance path remains the protected repository harness
described in [`agents/harness.md`](agents/harness.md): lock consistency,
format/lint, strict typing, the full unit and guarded PostgreSQL suite, and
deterministic OpenAPI drift. CI additionally builds the sdist and wheel from
`--no-sources`, installs the hash-verified runtime requirements outside the
checkout, and runs the isolated installation check.

## November 2026 security update

Local development and CI use uv 0.13.7 and CPython 3.14.10 through the
existing project pins. The locked HTTPX development dependency tree now uses
certifi 2026.10.23, and the FastAPI runtime tree uses OpenTelemetry API 1.45.2.
These releases address the emSign root distrust advisories for
[uv](https://github.com/astral-sh/uv/security/advisories/GHSA-hq85-5cpj-mr62) and
[certifi](https://github.com/certifi/python-certifi/security/advisories/GHSA-6q48-6c7w-9gw2),
the [CPython eMudhra intermediate key advisory](https://www.python.org/downloads/release/python-31410/),
and the [OpenTelemetry tracestate parsing advisory](https://github.com/advisories/GHSA-xcq7-p3pf-p88h).

### Supported deployment scope

Supported Backend deployments neither require nor enable OpenSSL FIPS mode.
CPython 3.14.10 is supported only within this non-FIPS scope. It remains affected
by CVE-2026-119170 when OpenSSL runs in FIPS mode.
[Python security advisory](https://mail.python.org/archives/list/security-announce%40python.org/thread/PXVTTOBPUMFJSSUXN6XCS7FC5DZOSZXK/)

FIPS-enabled deployments are currently unsupported. Future FIPS support requires
an officially released CPython build containing the upstream fix, followed by
verification of the actual serving runtime with OpenSSL FIPS mode enabled.
Reassess this policy when a serving deployment environment is introduced.
[Upstream fix](https://github.com/python/cpython/pull/160984)

## October 2026 assessment

Assessed against upstream stable releases on 2026-10-02. The modernization keeps
the existing uv project, `src` layout, FastAPI factory/lifespan, explicit Psycopg
dialect, migrations, and snapshot-bound validation/publication harness.

### Runtime and dependencies

At the time of this assessment, Python 3.14.8 was the newest stable release
listed by [Python.org](https://www.python.org/downloads/) and Python 3.15 was
still a prerelease.
`.python-version` pins the patch used locally and in CI. `requires-python`
deliberately retains `>=3.14,<3.15`: this backend is an application with a tested
runtime, and does not claim compatibility with an unvalidated future minor.
[PyPA advises considering Python upper bounds carefully](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/#requires-python);
the cap here is a support boundary, not a library dependency workaround.

Direct runtime versions are Alembic 1.20.0, FastAPI 0.142.2, Psycopg 3.3.6,
Pydantic 2.13.5, Pydantic Settings 2.15.0, SQLAlchemy 2.1.2, Starlette 1.7.0, and
Uvicorn 0.54.0. Development uses AnyIO 4.15.1, HTTPX 0.28.1, mypy 2.4.0,
pytest 9.1.1, and Ruff 0.16.10. Versions were checked against each project's
[PyPI metadata](https://pypi.org/) and the universal lock was regenerated with
uv 0.12.22. Exact dependency pins remain intentional for this application;
the lock records the complete resolved graph, hashes, and platform markers.

Starlette is now a direct requirement because application middleware and Problem
Details handling import its public APIs. AnyIO remains a development requirement
for its pytest plugin. SQLAlchemy's `asyncio` extra remains required for greenlet;
[SQLAlchemy 2.1 no longer installs it by default](https://docs.sqlalchemy.org/en/21/changelog/migration_21.html#asyncio-greenlet-dependency-no-longer-installs-by-default).
The 2.1 migration guide also identifies unconditional session autoflush and
PostgreSQL type handling as behavior changes; the protected database suite is
the compatibility gate for the existing transaction and migration semantics.

CI retains PostgreSQL 17 and updates its patch to 17.11, the
[current supported minor](https://www.postgresql.org/support/versioning/).
Changing the database major would be a separate database upgrade rather than a
Python toolchain requirement. The explicit test-target guard remains mandatory.

### Configuration and packaging conventions

- `[project]`, `[build-system]`, and `[project.scripts]` already follow
  [PyPA's pyproject conventions](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/).
  Repository and issue URLs now use standard metadata labels. License and author
  metadata are not invented; no license decision was authorized by this work.
- Development dependencies already use standardized
  [dependency groups](https://docs.astral.sh/uv/concepts/projects/dependencies/#dependency-groups),
  rather than deprecated `tool.uv.dev-dependencies` or runtime extras. No parallel
  requirements, Poetry, pip-tools, tox, or type checker is introduced.
- pytest now uses native `[tool.pytest]` TOML, supported since
  [pytest 9](https://docs.pytest.org/en/stable/reference/customize.html#pyproject-toml).
  The superseded INI-compatibility table is removed; options and test discovery
  remain the same. A separate `pytest.toml` is unnecessary.
- Ruff keeps its stable rule set and formatting policy; it
  [infers the minimum Python version from `requires-python`](https://docs.astral.sh/ruff/configuration/#inferring-the-python-version).
  mypy explicitly targets Python 3.14 and remains the sole type checker.
- Alembic's supported `alembic.ini` retains its Python logging configuration and
  existing migration-runner contract. Moving its project settings into
  `pyproject.toml` would still leave logging configuration and alter the tested
  runner; no obsolete Alembic option requires that migration.
- Hatchling 1.32.4 remains a supported PEP 517 backend. uv_build is an available
  [alternative](https://docs.astral.sh/uv/concepts/build-backend/), not a requirement
  of a uv-managed project. Switching would change distribution file-selection
  defaults without a demonstrated need. Hatchling's build dependencies are
  pinned with uv's
  [build constraints](https://docs.astral.sh/uv/reference/settings/#build-constraint-dependencies)
  because build isolation resolves separately from `uv.lock`.
- CI now uses uv's default
  [source-distribution-to-wheel build](https://docs.astral.sh/uv/concepts/projects/build/)
  with `--no-sources`, and installs hash-verified locked runtime dependencies
  before installing the wheel with `--no-deps`. The existing isolated installation
  check exercises package imports, application construction, and the `start`
  console entry point without the editable checkout or development dependencies.

No preview lint rules, free-threaded interpreter, dynamic versioning, package
publication metadata policy, or application architecture change is needed to
meet current Python/PyPA/uv conventions. Existing explicit loop factories remain
necessary for Psycopg on Windows; they avoid deprecated asyncio policy APIs.

### Verification and security

The authoritative acceptance path is the protected repository harness described
in [`agents/harness.md`](agents/harness.md). It retains lock consistency,
format/lint, strict typing, the full test suite, deterministic OpenAPI drift,
database safeguards, and diff checks. Canonical snapshot evidence lives in the
ignored `.agent/` directory. Packaging is checked separately using the CI build
and isolated installation procedure.

Use the existing uv command `uv audit --locked` for online advisory and adverse
package-status checks, including all dependency groups. Audit both Windows and
Linux resolutions and the pinned isolated build toolchain; do not add another
audit package or make ordinary tests depend on a public service. An audit is
evidence about currently published advisories, not a guarantee about unknown
vulnerabilities. In uv 0.12.22 the audit command and JSON output are experimental;
they are used explicitly for maintenance, without enabling project-wide preview
features or making their output schema a validation contract. No advisory
suppression is part of this modernization.

The 2026-10-02 audits returned zero vulnerabilities and zero adverse statuses for
39 resolved packages on each of Windows and Linux, plus seven packages in the
separate uv/Hatchling build-toolchain audit. The JSON results are retained as
`.agent/audit-windows.json`, `.agent/audit-linux.json`, and
`.agent/audit-build.json` for this candidate.
