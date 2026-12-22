# Domain Docs

This repository is a single-context backend: domain documentation lives at the
repository root, not per source context.

## Before exploring, read these

- [`CONTEXT.md`](../../CONTEXT.md) — authoritative Core Console domain vocabulary
  (identity and Finance concepts).
- [`docs/adr/`](../adr/) — architecture decision records; read the ADRs that
  touch the area you are changing.

The backend repository is authoritative for backend-owned Core Console
identity/domain vocabulary and the backend-owned identity and OpenAPI decisions.
Do not duplicate or independently redefine those concepts in other repositories.
This does not make every architectural decision backend-owned; genuinely
frontend-owned vocabulary or durable decisions belong in the frontend repository.

## Use the glossary's vocabulary

When output names a domain concept (in an issue title, a refactor proposal, a
hypothesis, a test name), use the term as defined in `CONTEXT.md`. Do not drift
to synonyms the glossary explicitly avoids. If a needed concept is missing from
the glossary, note the gap rather than inventing project language.

## Flag ADR conflicts

If output contradicts an existing ADR, surface it explicitly rather than silently
overriding it, for example: "Contradicts ADR-0002 (backend-owned OpenAPI
contract) — worth reopening because...".
