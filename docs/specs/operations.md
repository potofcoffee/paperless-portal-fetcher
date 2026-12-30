# Operations, deployment and security

Status: implemented for milestones 1–4. Commands below are provided by the central `./paperless-portal-fetcher` script.

## Central management script

The executable root script `./paperless-portal-fetcher` wraps Docker Compose v2 and the container CLI. It is the only supported entry point for development, CI and operation.

| Command | Expected behavior |
| --- | --- |
| `help` | List commands and options without requiring configuration. |
| `bootstrap` | Create missing local configuration and directories from examples, with restrictive permissions; never overwrite existing files. |
| `validate` | Validate local configuration, environment references and handoff prerequisites without portal requests. |
| `up` / `down` / `restart` | Start, stop or restart the scheduler without destroying state. |
| `status` | Show service and per-account health, last outcome (`completed`/`partial`/`skipped`/`blocked`/`failed`), skip reason, last attempt/success/scan, timing minimum, next due/eligible UTC time, cooldown, force timestamp, incomplete sources and failure categories without secrets. |
| `logs` | Show sanitized operational logs. |
| `fetch --all` / `fetch --account ID` | Trigger a one-shot scan; coordinate with scheduler locks; return a truthful summary and exit code. `--force` is accepted only with `--account ID` and bypasses only the configured timing gate, never provider cooldown, locks, authentication pauses or MFA. |
| `auth --account ID` | Interactive operator-controlled authentication enrollment for adapters that support it (`vrk`, `pfarrverein_wuerttemberg`); uses the account lock, private session directory, terminal prompts and no browser control port, never launches a scan, and respects the timing gate without consuming a collection slot. |
| `test-account --account ID` | Explicitly test authentication and inbox listing without downloading or publishing; respects the timing gate/cooldown and consumes a live-contact slot. |
| `adapters list` | Describe registered adapters and supported authentication without credentials. |
| `retry --account ID --document LOCAL_ID --confirm-uncertain` | Explicitly retry uncertain delivery by opaque local ledger identifier, with duplicate warning; without the confirmation flag it refuses safely. |
| `backup DESTINATION` | Create a consistent private ledger backup; do not include credentials/session files by default. |
| `format` / `lint` / `typecheck` / `test` | Run development tasks in reproducible development containers. |
| `check` | Run all quality gates without real credentials, portals or the real consume directory. |
| `build` | Build pinned production and development images. |
| `smoke` | Exercise the production container with disposable synthetic configuration and handoff directories. |
| `lock` | Regenerate the committed `uv.lock` in a pinned container. |

The central script exposes help, propagates exit codes, prevents accidental live access from test commands and resolves files relative to the repository root. Development containers do not mount `.env`, `/data` or `/handoff`. Destructive repair or state restoration requires explicit flags and backup/maintenance instructions; no command automatically deletes state, consumed files or credentials.

### Backup and recovery

`./paperless-portal-fetcher backup DESTINATION` writes a consistent SQLite snapshot using SQLite's online backup API, verifies the snapshot integrity, sets mode `0600`, refuses to overwrite an existing destination and does not include session files. Before applying migrations to an existing ledger, the service writes a pre-migration backup under `/data/backups/`.

To restore from a backup, stop the service, preserve the current `/data` directory, place the verified snapshot at `/data/state.sqlite3`, remove stale `-wal`/`-shm` companion files if present, and restart the service. Sessions may require reauthentication after restore, but the delivery ledger is preserved. Review `status` for `delivery_uncertain` items and use `retry` only after checking Paperless for possible duplicates.

## Proposed Compose layout

```yaml
services:
  fetcher:
    build:
      context: .
      target: runtime
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      - ./config.yaml:/app/config.yaml:ro
      - ${FETCHER_STATE_DIR:-./data}:/data
      - ${PAPERLESS_HANDOFF_DIR:?Set the dedicated handoff directory}:/handoff
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    read_only: true
```

The eventual Dockerfile must define a non-root runtime identity, pinned runtime dependencies and a proper signal-aware entry point. Production configuration may use a versioned GHCR image after release automation exists. Do not publish ports. Keep browser dependencies optional or scoped to the adapters requiring them, with a working browser sandbox; do not run the container privileged or disable security mechanisms merely to launch a browser.

Use a dedicated host handoff directory:

```text
handoff/
  staging/           # fetcher only, restrictive permissions
  consume/           # bind this directory into Paperless
    person-a/insurance/
    person-b/insurance/
```

Mount the root into the fetcher in one filesystem mount, and mount only `handoff/consume` into Paperless at its configured consumption location. If Paperless already consumes another directory, plan a dedicated parent and migrate or select a suitable existing layout explicitly; do not change its deployment automatically or expose unrelated parent directories. The handoff mount must support atomic no-clobber publication. Validate permissions with the actual container UID/GID; use a shared group for completed documents where necessary, not world-writable directories. `staging` and `/data` remain private.

For recursive routing, configure Paperless's recursive consumer (documented as `PAPERLESS_CONSUMER_RECURSIVE`) and test relevant workflows using a sample account path. Consult the current [Paperless-ngx configuration docs](https://docs.paperless-ngx.com/configuration/) and [advanced usage](https://docs.paperless-ngx.com/advanced_usage/) before deployment; behavior can vary by version. The fetcher makes no changes to Paperless.

## Security and privacy

- The operator must be authorized to access every account and comply with the applicable portal rules. Prefer supported official interfaces; do not bypass authentication, rate limits or access controls.
- `.env` is a local secret-bearing file, typically mode 0600. It is excluded from Git, image layers, backups by default and diagnostics. Docker environment variables are not an encrypted vault and may be readable by users with Docker/host privileges; restrict access accordingly. Protect persisted session data like passwords.
- Use normal TLS certificate validation, scoped sessions, approved destination origins and restrictive mounts. Treat third-party adapters as trusted code: process-level isolation of credentials is not a sandbox against malicious adapters. Only install reviewed code.
- No host networking, privileged mode, exposed management endpoint, Docker socket or direct Paperless database access. Document network egress and browser dependencies. The production image includes a pinned Playwright Chromium runtime under `/ms-playwright` with system libraries installed during build; the container stays read-only with dropped capabilities and `no-new-privileges`, and browser sandboxing is not disabled. Interactive enrollment uses a terminal-attached one-off container, never a browser control port.
- Documents, hashes, session state, backups and portal metadata are sensitive. Minimize retention and access; maintain recovery instructions; never collect analytics or send private data to third parties.
- Use sanitized structured logs with timestamp, opaque account identifier, operation, status, counts and safe error category. Do not log filenames or raw remote IDs by default. Never log credentials, cookies, tokens, response bodies, personal metadata or expanded config.
- Restrict debugging (including browser traces and screenshots) to explicitly authorized local investigations in disposable protected storage; no sensitive artifacts in CI or issue reports.
- Report authentication challenges, repeated failures, degraded providers, write errors or stale sessions via status and logs. A future optional notification hook may send sanitized summaries; no mandatory external notification service.

## Operational behavior

Use bounded retries and timeouts, no overlapping runs for one account, and a single deployed scheduler instance per state directory. A one-shot command must acquire the same cross-process lock. Continue other accounts after an account-local failure. On an unexpected global configuration/database/filesystem fault, return a failure and avoid unsafe publication.

Use `status` for liveness and per-account readiness rather than pretending Paperless ingestion is known. A partial failure returns a non-zero one-shot exit code; the daemon remains alive for healthy accounts. Persistent state survives container rebuilds and restarts. Backups must be consistent SQLite snapshots; session loss may require reauthentication but must not erase the delivery ledger.
