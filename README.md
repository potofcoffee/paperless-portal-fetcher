# paperless-portal-fetcher

A self-hosted, Docker-based document fetcher for [Paperless-ngx](https://docs.paperless-ngx.com/).

Many insurers, banks, utilities and other service providers deliver documents to an online inbox instead of sending PDF attachments by email. This project periodically retrieves documents from such portals and delivers them to the Paperless-ngx consumption directory.

**Status:** milestones 1–4 are implemented and tested: Docker-first tooling, strict configuration, the versioned adapter contract, the deterministic `fixture` reference adapter, persistent SQLite state, safe atomic delivery, crash recovery, scheduling and operational commands. No production portal adapter is included yet; provider selection is milestone 5. See the [implementation milestones](docs/specs/implementation.md).

## How it works

```mermaid
flowchart LR
    A[Provider portal A] --> AA[Adapter A]
    B[Provider portal B] --> AB[Adapter B]
    AA --> C[Fetcher core]
    AB --> C
    E[".env credentials"] --> C
    F["config.yaml"] --> C
    C <--> S[(Persistent state)]
    C --> D[Validated document delivery]
    D --> I[Paperless consume directory]
    I --> P[Paperless-ngx]
```

- Provider-specific adapters implement a common abstract interface.
- Multiple accounts can use the same adapter with separate credentials and isolated sessions.
- All secrets come from the deployment's `.env` file, not from source code or committed configuration.
- The core handles scheduling, state, retries, deduplication and safe delivery.
- Paperless-ngx handles consumption, OCR, document classification, permissions and archiving.
- No Paperless API token, database connection, incoming network port or web interface is required.

Only retrieve documents from accounts you are authorized to access, in ways permitted by the provider. Interactive authentication challenges must not be bypassed.

## Requirements and quick start

Requirements: Docker Engine, Docker Compose v2 and a compatible shell. No host Python installation is required. The Paperless instance can run independently.

```bash
git clone https://github.com/potofcoffee/paperless-portal-fetcher.git
cd paperless-portal-fetcher
./paperless-portal-fetcher bootstrap
# Edit .env and config.yaml; the examples select the synthetic fixture adapter.
./paperless-portal-fetcher validate
./paperless-portal-fetcher build
./paperless-portal-fetcher up
./paperless-portal-fetcher status
```

Then check `./paperless-portal-fetcher logs` or run a one-shot scan with `./paperless-portal-fetcher fetch --all`.

All setup, development, testing and operation go through the root-level `./paperless-portal-fetcher` script. Its `help` command lists every command. The script locates the repository independently of the current working directory and only requires Docker, Compose and the shell.

## Configuration

All secrets are environment variables in `.env`; `config.yaml` contains only non-secret account settings and environment variable **names**. The configuration supports multiple accounts, a separate output subdirectory per account, configurable polling intervals and persistent state. For account-based routing, enable recursive consumption in Paperless-ngx and configure appropriate Paperless workflows using the source path. Keep staging files outside the watched directory.

See the [configuration specification](docs/specs/configuration.md), the [configuration example](config.example.yaml), the [environment example](.env.example) and the [operations specification](docs/specs/operations.md).

### Reference fixture adapter

The bundled `fixture` adapter performs no network requests and is deterministic. It demonstrates pagination, multiple accounts, authentication failures, expired sessions, rate limiting, malformed downloads, duplicate content and recovery scenarios using synthetic local data. It is intended for tests and demonstrations, not production portals.

See the [fixture adapter documentation](docs/adapters/fixture.md) for its settings and secrets. Real adapters must be developed and tested separately against each provider's permitted access method.

## Operations

Common commands:

```text
./paperless-portal-fetcher bootstrap
./paperless-portal-fetcher validate
./paperless-portal-fetcher up | down | restart
./paperless-portal-fetcher status
./paperless-portal-fetcher logs
./paperless-portal-fetcher fetch --all
./paperless-portal-fetcher fetch --account ID
./paperless-portal-fetcher test-account --account ID
./paperless-portal-fetcher adapters list
./paperless-portal-fetcher retry --account ID --document LOCAL_ID --confirm-uncertain
./paperless-portal-fetcher backup DESTINATION
```

Development commands also run in reproducible containers: `format`, `lint`, `typecheck`, `test`, `check`, `build` and `smoke`. For example:

```bash
./paperless-portal-fetcher check
./paperless-portal-fetcher build
./paperless-portal-fetcher smoke
```

`check` runs formatting, lint, strict typing, tests, dependency auditing and documentation/config consistency. CI uses the same central script and also builds and smoke-tests the production container.

### State, handoff and recovery

- `/data` contains the private SQLite ledger (`state.sqlite3`), account session namespaces, locks and migration backups.
- `/handoff/staging` is private temporary storage outside the watched tree.
- `/handoff/consume/<account output>` is the only directory visible to Paperless.
- Completed files are published atomically with a no-clobber hard link. Paperless never sees a partially written document.
- No credentials, raw provider URLs or document bytes are stored in SQLite. Logs and `status` output are sanitized; filenames and remote identifiers are not logged by default.
- A `handed_off` state means the file was published to the consume directory, not that Paperless has ingested, OCRed or archived it.

Filesystem-only delivery cannot share a transaction with Paperless and therefore cannot guarantee exactly-once Paperless ingestion. Pending work that was not yet published is republished on recovery when safe. Ambiguous delivery where publication may have started is recorded as `delivery_uncertain`, staged bytes are retained, and status reports it. After checking Paperless, an operator can explicitly retry it with `retry --account ID --document LOCAL_ID --confirm-uncertain`, acknowledging possible duplicate consumption.

`backup DESTINATION` creates a consistent SQLite snapshot without credentials or session files. Copy the backup to protected storage. To restore, stop the service, remove or move the current ledger aside, place the backup at `/data/state.sqlite3`, and start the service; session loss may require reauthentication but does not erase the delivery ledger. Migrations create a pre-migration backup in `/data/backups` before changing an existing database.

### Known limitations

- Milestones 1–4 implement only the synthetic `fixture` adapter; no real provider is supported yet.
- Exactly-once Paperless ingestion is impossible with a filesystem-only handoff. Recovery is conservative and surfaces uncertain deliveries.
- Encrypted PDFs that cannot be validated without a password are blocked and reported, not decrypted or published.
- Adapters that do not supply reliable revision identifiers cannot detect changed bytes under an unchanged remote ID without a future explicit recheck mode.
- An uncertain retry requires the retained private staged bytes; if they are missing, the retry fails with a `staged_missing` diagnostic instead of re-downloading.

## Security and privacy

- Run the service with the non-root container user and no exposed ports, no privileged mode, no host networking and no Docker socket.
- Keep `.env` private (mode 0600), never commit it, and protect session and ledger data like passwords.
- Use normal TLS verification and provider-approved access methods. Do not bypass CAPTCHAs, MFA, access controls or rate limits.
- Treat third-party adapters as trusted code: process isolation is not a sandbox against malicious adapter code.

See the [operations specification](docs/specs/operations.md) for deployment and security guidance.

## Development and specifications

- [Requirements and architecture](docs/specs/architecture.md)
- [Adapter contract](docs/specs/adapters.md)
- [Fixture adapter](docs/adapters/fixture.md)
- [Configuration and secret handling](docs/specs/configuration.md)
- [State, deduplication and delivery](docs/specs/delivery.md)
- [Operations, security and deployment](docs/specs/operations.md)
- [Implementation milestones and acceptance criteria](docs/specs/implementation.md)

## License

This project is licensed under the GNU General Public License, version 3 or (at your option) any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the complete GPL version 3 text.

This is an independent project, not an official Paperless-ngx component.
