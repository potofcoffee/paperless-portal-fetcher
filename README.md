# paperless-portal-fetcher

A self-hosted, Docker-based document fetcher for [Paperless-ngx](https://docs.paperless-ngx.com/).

Many insurers, banks, utilities and other service providers deliver documents to an online inbox instead of sending PDF attachments by email. This project is intended to periodically retrieve documents from such portals and deliver them to the Paperless-ngx consumption directory.

**Status:** specification phase. No runnable application, published container image or production portal adapter is available yet. The commands and configuration examples below describe the intended first release.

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
- Multiple accounts can use the same adapter with separate credentials and sessions.
- All secrets come from the deployment's `.env` file, not from source code or committed configuration.
- The core handles scheduling, state, retries, deduplication and safe delivery.
- Paperless-ngx handles consumption, OCR, document classification, permissions and archiving.
- No Paperless API token, database connection, incoming network port or web interface is required.

Only retrieve documents from accounts you are authorized to access, in ways permitted by the provider. Interactive authentication challenges must not be bypassed.

## Planned deployment

Requirements: Docker Engine, Docker Compose v2 and a writable shared handoff directory. The Paperless instance can run independently.

```bash
git clone https://github.com/potofcoffee/paperless-portal-fetcher.git
cd paperless-portal-fetcher
./paperless-portal-fetcher bootstrap
# Edit .env and config.yaml; consult the operations specification.
./paperless-portal-fetcher validate
./paperless-portal-fetcher up
./paperless-portal-fetcher status
```

All operational and development commands will go through the root-level `./paperless-portal-fetcher` script. No host Python installation is required.

The configuration supports multiple accounts, a separate output subdirectory per account, configurable polling intervals and persistent state. For account-based routing, enable recursive consumption in Paperless-ngx and configure appropriate Paperless workflows using the source path. Keep staging files outside the watched directory.

See the [configuration specification](docs/specs/configuration.md) and [operations specification](docs/specs/operations.md) for the planned configuration and commands.

## Supported portals

None yet. The initial implementation will include a deterministic fixture adapter to exercise the contract and delivery pipeline. Real adapters must be separately developed, documented and tested against each provider's permitted access method.

Contributions of new adapters are welcome. Read the [adapter specification](docs/specs/adapters.md) and [development guidelines](AGENTS.md).

## Specifications

- [Requirements and architecture](docs/specs/architecture.md)
- [Adapter contract](docs/specs/adapters.md)
- [Configuration and secret handling](docs/specs/configuration.md)
- [State, deduplication and delivery](docs/specs/delivery.md)
- [Operations, security and deployment](docs/specs/operations.md)
- [Implementation milestones and acceptance criteria](docs/specs/implementation.md)

The specifications describe the target design; they do not imply that any component has already been implemented.

## License

This project is licensed under the GNU General Public License, version 3 or (at your option) any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the complete GPL version 3 text.

This is an independent project, not an official Paperless-ngx component.
