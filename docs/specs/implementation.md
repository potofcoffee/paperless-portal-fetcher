# Implementation milestones and acceptance criteria

Status: milestones 1–4 are implemented and verified through the central script. The opt-in Mein VRK adapter (#1) and EVPV Pfarrverein Württemberg adapter (#2) are implemented with offline synthetic browser tests, privacy protections and operator enrollment; authorized live verification of their portal paths remains outstanding. Milestone 5 remains pending explicit provider selection/live verification with the maintainer.

## Milestone 1: repository and Docker foundation

- Create the Python package, locked dependency set, Dockerfiles/Compose configuration, central executable script and safe example files.
- Implement help/bootstrap and local-only development/check commands.
- Add CI using the same script, formatting, lint, strict typing, automated tests, dependency audit, image build and container smoke tests.
- Use synthetic fixtures only. Ensure runtime secrets, state, staging and downloads cannot enter Git or the build context.

Acceptance: a fresh checkout requires only Docker/Compose and a compatible shell; the central check command and image build succeed without production credentials or network access to providers.

## Milestone 2: configuration and abstract adapter boundary

- Implement strict configuration v1, environment-reference resolution, adapter descriptors, registry, typed models and safe error taxonomy.
- Implement an isolated deterministic fixture adapter capable of pagination, multiple accounts, authentication failure, document variants and simulated network failures.
- Add contract tests and provider author documentation.

Acceptance: two accounts can instantiate the same adapter with different scoped credentials and isolated sessions; unsafe paths, unknown adapters and missing secret references fail before network access. No secret values appear in logs or exceptions.

## Milestone 3: persistent acquisition and delivery

- Add SQLite migrations, account/run locking, streaming with limits, validation, hash/identity checks and atomic no-clobber delivery.
- Implement recovery and the uncertain-delivery workflow described in [delivery](delivery.md).
- Implement one-shot scan and sanitized account status.

Acceptance: the same fixture documents scanned twice or after restart are handed off once during normal operation; new revisions are delivered; equal content in different accounts remains independently routable. No incomplete files become visible to a watcher. Disk-full, malformed output, collision, crashes and ambiguous publication are handled without silent data loss or false ingestion confirmation.

## Milestone 4: scheduler and operational robustness

- Implement interval scheduling, bounded retries, rate-limit cooldown, per-account health, run summaries and graceful shutdown.
- Wire operational commands, consistent state backup and recovery instructions.
- Exercise a disposable consume directory and, where useful, a disposable Paperless instance in an integration test. Do not touch production.

Acceptance: one failed account does not stop successful accounts, manual and scheduled runs cannot overlap for the same account, and persistent state survives container restart. CI exercises the same command paths as the operator.

## Milestone 5: first real provider adapter

Select a provider with the maintainer. Investigate permitted access methods, authentication, inbox pagination, supported documents and any read-state side effects. Add only its adapter, registration, documentation, synthetic tests and necessary transport support. Document unsupported login modes.

Acceptance: contract and provider tests pass in CI without secrets; an explicitly authorized real-account smoke test confirms correct listing and download through the normal delivery pipeline. No unsupported authentication bypass is implemented. No provider is promised until verified.

## Required test matrix

| Area | Cases |
| --- | --- |
| Configuration | Missing/empty env secret, unknown adapter, duplicate ID/key, invalid YAML types, unsafe and overlapping output paths, disabled account. |
| Adapter | Empty inbox versus unexpected response, pagination/cycles, stable identities, auth failure, challenge, rate limiting, partial download, timeouts. |
| Delivery | PDF validation, wrong type, empty/truncated/oversize stream, content digest, same-account duplicate, cross-account isolation, revisions, name collision, symlink/traversal, unsupported atomic publication. |
| Recovery | Failure before staging completes, before publication, immediately after publication, consumed-before-ledger-commit ambiguity, restart, duplicate retry, interrupted migration. |
| Runtime | Per-account failure isolation, cooldown, locking, scheduler restart, graceful SIGTERM, filesystem permission failures and capacity limits. |
| Security | Secret/PII redaction, no credentials in images/fixtures, restricted mounts, non-root runtime, session isolation and unauthorized-origin rejection. |
| Documentation | README status, central script help and examples match actual behavior; relative links valid. |

## Release readiness

- The full central check, image build and smoke test pass.
- A verified adapter has provider-specific documentation and stated constraints.
- Operators can safely configure, run, diagnose, back up and update the service.
- Security and dependency findings are reviewed; license notices are present.
- No real data, credentials, private deployment paths or unverified provider claims appear in the repository.
- The known filesystem handoff limitation is prominently documented.

Future improvements (separate decisions): additional providers, external adapter packages, optional operator notifications, interactive authentication enrollment where permitted, and optional acknowledgement through the Paperless API. Keep the baseline headless and filesystem-oriented.
