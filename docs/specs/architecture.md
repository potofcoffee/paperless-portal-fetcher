# Requirements and architecture

Status: implemented for milestones 1–4, 2026-12-28. Provider adapters beyond the synthetic fixture are not implemented.

## Purpose

Extend the document acquisition capabilities of Paperless-ngx without modifying it. Retrieve documents from authenticated online inboxes on a configurable schedule and hand them off as ordinary files to its consumption directory. The service is a separate open-source project named `paperless-portal-fetcher`.

## Scope

The following are required for the initial release:

- Headless Docker service with a scheduled polling mode and a manual one-shot mode.
- Abstract, versioned provider adapter interface and an explicit adapter registry. Adding a bundled provider requires a new adapter, its registration, documentation and tests, not changes to orchestration.
- Multiple separately configured accounts for one or more providers.
- Secrets originating from the deployment's `.env` file; declarative non-secret YAML configuration.
- Persistent, isolated sessions where supported and a persistent SQLite ledger.
- Safe, complete file delivery into a mounted Paperless consumption directory.
- Per-account status, bounded retries, actionable errors and operational CLI commands.
- Deterministic reference adapter and integration tests. No production provider is implied by this specification.

Non-goals for the first release: a web UI, Paperless API integration, Paperless database access, OCR, classification, document ownership management, email ingestion, payment or account administration, remote deletion or acknowledgement, and automatic circumvention of interactive security challenges. Future extensions must preserve the filesystem-only baseline.

## Architecture decisions

| Concern | Chosen design | Rationale |
| --- | --- | --- |
| Paperless integration | Shared filesystem | No API credential or coupling to Paperless internals. |
| Provider integration | Abstract Python adapters | Isolate portal-specific logic and enable contributions. |
| Deployment | One Docker service, optional local SQLite state | Minimal operational overhead. |
| Authentication | Environment secrets and isolated persisted session state | Multiple accounts; no committed credentials. |
| Scheduling | Core interval-based scheduler | One central policy for all providers; no provider-specific cron logic. |
| Management | CLI via a root script | No management server or ports required. |
| Transport | Prefer official APIs; HTTPX or Playwright where appropriate | Match the provider's permitted and documented access method. |

A Paperless plugin or fork would tie releases to internal interfaces. Direct REST uploads offer acknowledgements and richer metadata but require additional credentials and operational coupling. Neither is necessary for the initial filesystem-based design.

## Proposed repository layout

```text
paperless-portal-fetcher/
  README.md
  LICENSE
  AGENTS.md
  paperless-portal-fetcher          # central executable management script
  pyproject.toml
  uv.lock                          # proposed dependency lock
  Dockerfile
  compose.yaml
  .env.example
  config.example.yaml
  .gitignore
  .dockerignore
  .github/workflows/
  docs/specs/
  src/paperless_portal_fetcher/
    cli.py
    core/
      config.py
      models.py
      errors.py
      registry.py
      scheduler.py
      runner.py
      state.py
      delivery.py
    adapters/
      base.py
      fixture/
      # individual provider packages
  tests/
    unit/
    contract/
    integration/
    fixtures/
```

The proposed tooling is Python 3.12 or newer, uv with a lockfile, Ruff, mypy in strict mode and pytest. Use a single application CLI shared by scheduled and one-shot execution. Keep Docker orchestration in the root script and provider-specific dependencies in adapters. Exact implementation versions must be pinned in the lockfile and Docker configuration.

## Component boundaries

1. Configuration validates accounts, adapter IDs, settings, secret references and paths before a scan begins.
2. Registry selects an installed adapter by a stable identifier and supplies its scoped context.
3. Runner establishes the account session, enumerates documents, consults persistent state, streams eligible content, and delegates validation, hashing and publication.
4. Scheduler starts due account runs, avoids overlap and applies per-account cooldown and retry rules.
5. Delivery writes complete documents to the shared filesystem; no adapter may write into the consumption directory itself.
6. State records discovery, handoff, failures and ambiguous recovery states; it never claims Paperless ingestion was confirmed.
7. CLI exposes lifecycle, validation, status, manual scans and diagnostics. Credentials and private content never enter diagnostic output.

## Runtime rules

Run enabled accounts at startup and then after their configured intervals; avoid unbounded catch-up runs following downtime. Initial defaults: six-hour polling, serial processing, bounded request timeouts and exponential backoff with jitter for transient failures. Adapters may declare/configure a rolling `minimum_interval_seconds`; scheduled cadence is the longer of the account interval and adapter minimum, and a persistent UTC reservation under the account lock applies to live manual, test-account and enrollment operations. Only explicit `fetch --account ID --force` bypasses timing, never provider cooldown, locks, auth pauses or MFA. An authentication challenge pauses that account until operator intervention; other accounts continue. A manual run honors the same locks, limits and state.

Enumerate the complete supported inbox, including pagination, on the initial scan; do not silently select only unread documents. Changed provider layouts or incomplete listings surface failures rather than treating an unexpected empty page as success. The initial scope does not promise historical retrieval beyond what each provider makes available.

Use graceful shutdown on SIGTERM, release resources and browser contexts, preserve recoverable state and do not publish partial downloads. Adapter listing gaps such as deferred unread/ambiguous rows render runs `partial` rather than successful empties.

See [adapter contract](adapters.md), [configuration](configuration.md), [delivery](delivery.md), [operations](operations.md) and [acceptance criteria](implementation.md).
