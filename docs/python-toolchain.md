# Python toolchain

## Current pins

- CPython 3.15.3 (`.python-version`) with `requires-python` `>=3.15,<3.16` and
  mypy targeting Python 3.15. One tested runtime; no untested 3.14 or 3.16
  compatibility claim.
- uv 0.14.0 (`tool.uv.required-version`, CI `setup-uv`); other versions are
  rejected. `uv.lock` records the resolved graph, hashes, and platform markers.

| Component | Pin |
| --- | --- |
| CPython (`.python-version`) | 3.15.3 |
| uv (`tool.uv.required-version`) | 0.14.0 |
| Hatchling (build backend) | 1.33.0 |
| Build constraints | packaging 26.4, pathspec 1.1.1, pluggy 1.7.0, tomlkit 0.15.3, trove-classifiers 2026.9.21.13 |
| Alembic | 1.20.1 |
| FastAPI | 0.168.3 |
| Psycopg (`psycopg[binary]`) | 3.3.10 |
| Pydantic | 2.14.4 |
| Pydantic Settings | 2.16.4 |
| SQLAlchemy (`asyncio` extra) | 2.1.10 |
| Starlette | 1.11.2 |
| Uvicorn | 0.58.0 |
| AnyIO | 4.16.0 |
| HTTPX | 0.29.0 |
| mypy | 2.5.0 |
| pytest | 9.2.0 |
| Ruff | 0.17.8 |
| CI PostgreSQL service | 17.12 |
| CI setup-uv action | v10.4.2 (with explicit uv 0.14.0) |

Dependencies are pinned exactly in `pyproject.toml`; Hatchling's build-isolation environment is
constrained by `tool.uv.build-constraint-dependencies`.

## Supported deployment boundary

Supported deployments neither require nor enable OpenSSL FIPS mode; FIPS-enabled deployments remain
unsupported pending CPython and serving-runtime verification. Free-threaded CPython is out of scope.

## Contract checks

FastAPI, Pydantic, and Starlette generate the committed OpenAPI contract. Check drift against
`openapi/openapi.json` instead of hardcoded sizes or hashes:

```console
uv run --frozen python scripts/export_openapi.py --check
```

## Dependency audits

Audits require network access and are separate from the deterministic gate:

```console
uv audit --locked --python-platform windows
uv audit --locked --python-platform linux
```

In uv 0.14.0 the audit command and JSON output emit experimental-feature warnings; they are used for
maintenance without enabling project-wide preview features. Their output schema is not a validation
contract; no advisory suppression is configured. Review Hatchling's build constraints.

## Validation entry points

The deterministic gate runs six checks in `scripts/validate.py` (`uv.lock` consistency, Ruff format,
Ruff lint, strict mypy, pytest, OpenAPI drift):

```console
uv run --frozen python scripts/validate.py
```

Protected validation for sensitive infrastructure adds diff checks, guarded PostgreSQL requirements,
and retained evidence; see [`agents/harness.md`](agents/harness.md):

```console
uv run --frozen python scripts/agent_harness.py validate --base <sha> --protected
```

CI also builds the sdist and wheel with `--no-sources`, installs the hash-verified runtime
requirements outside the checkout, and runs `scripts/validate_installation.py` in isolated mode.
