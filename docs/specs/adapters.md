# Adapter contract

Status: contract version 1 is implemented in `src/paperless_portal_fetcher/adapters/base.py` with strict settings schemas in `core/settings_schema.py` and the explicit registry in `core/registry.py`. The bundled `fixture` adapter is the deterministic reference implementation. The opt-in `vrk` and `pfarrverein_wuerttemberg` adapters implement the contract with synthetic browser tests, deferred coverage reporting and operator-controlled enrollment; live verification remains outstanding for both. See [Mein VRK adapter](../adapters/vrk.md) and [EVPV Pfarrverein Württemberg adapter](../adapters/pfarrverein_wuerttemberg.md).

## Responsibilities

A provider adapter authenticates, lists documents, downloads their original bytes and releases provider resources. It uses only approved account access and may not alter unrelated portal settings, initiate transactions, delete documents or intentionally mark documents as read. Document any unavoidable read-state side effect before enabling an adapter.

The core owns configuration, scheduling, retries, validation, state, output paths and delivery. Provider adapters must not read arbitrary process environment variables, implement their own scheduler or write to Paperless directories.

## Proposed typed interface

```python
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar

@dataclass(frozen=True)
class PortalDocument:
    remote_id: str
    filename: str
    revision: str | None = None
    content_type: str | None = None
    created_at: datetime | None = None
    size_bytes: int | None = None

class BaseAdapter(ABC):
    adapter_id: ClassVar[str]
    contract_version: ClassVar[int] = 1

    def __init__(self, context: "AdapterContext") -> None:
        self.context = context

    @abstractmethod
    async def authenticate(self) -> None:
        """Establish or restore a valid isolated account session."""

    @abstractmethod
    def list_documents(self) -> AsyncIterator[PortalDocument]:
        """Enumerate all supported documents, including pagination."""

    @abstractmethod
    def download_document(
        self, document: PortalDocument
    ) -> AsyncIterator[bytes]:
        """Stream the original document bytes or raise a typed error."""

    @abstractmethod
    async def close(self) -> None:
        """Close network/browser resources, including after failure."""

    def listing_issues(self) -> tuple[ListingIssue, ...]:
        """Return sanitized coverage gaps observed during the latest listing."""

    async def enroll_interactive(self, interaction: EnrollmentInteraction) -> None:
        """Perform explicit operator-controlled authentication enrollment."""
```

Async iterator implementations normally use async generators. The core applies overall timeouts, maximum sizes and bounded chunks while consuming streams, and closes iterators when cancelled. `created_at`, when available, must be timezone-aware. Do not invent dates, sizes or revisions.

`AdapterContext` supplies the stable account ID, validated non-secret adapter settings, an immutable/redacted mapping of only that account's resolved secrets, a private account session directory, scoped logging and core timeout policy. Each registered adapter declares its settings schema, required/optional secret names, supported file types, authentication limitations, optional `minimum_interval_seconds` / `mandatory_minimum_interval_seconds` and whether interactive enrollment is supported. No secret values or live session data appear in descriptors or `repr` output. Adapters may report sanitized `ListingIssue` coverage gaps (for example deferred unsafe mailbox rows), which make a run `partial` rather than a successful empty result. Interactive enrollment is explicit, operator-driven, authentication-only and never triggers a scan; unattended runs must not attempt credential/SMS flows themselves.

Bundled adapters live under `src/paperless_portal_fetcher/adapters/<provider_id>/` and are registered explicitly in `adapters/__init__.py`. Adapter settings are validated against a strict JSON-Schema-like declaration (object schemas with explicit properties, required keys, types, bounds, enums, formats and defaults; `additionalProperties` must be `false`). The validated settings passed to an adapter are recursively immutable. See [the fixture adapter](../adapters/fixture.md) for a reference implementation and synthetic test coverage.

## Identity and enumeration

- `remote_id` is a stable non-empty identifier within a single account and adapter. It must not be an expiring download URL, a display filename alone or an access token.
- Use a reliable remote revision identifier when provided. If it is unavailable, state that limitation; changed bytes under an unchanged ID cannot be detected without re-downloading. See [delivery](delivery.md).
- Emit distinct remote IDs deterministically, handle pagination and detect pagination cycles. Fail explicitly when authentication, layout or expected response semantics cannot be verified.
- A download can use an ephemeral URL internally, but the URL must not be persisted in the core ledger or logged.
- Validate that a response belongs to the authenticated session; a login page or error page is not a document.
- Do not return or retain more document metadata than required for retrieval and delivery.

## Errors

Use typed, sanitized exceptions rather than parsing error strings:

| Error | Core behavior |
| --- | --- |
| InvalidConfiguration | Refuse that configuration before network access. |
| AuthenticationFailed | Stop repeated login attempts; request correction. |
| ReauthenticationRequired | Pause account; request operator action. |
| RateLimited | Honor a bounded provider retry-after/cooldown; do not hammer the service. |
| TransientProviderError | Apply a bounded retry with backoff and jitter. |
| ProviderChanged | Mark adapter/account degraded and report a safe diagnostic. |
| DocumentUnavailable | Record a document-level failure; continue eligible documents. |
| InvalidDocument | Do not publish; record a failure. |

Exceptions do not contain raw URLs, HTML, headers, cookie values, credentials, personal metadata or document text. Treat unknown exceptions as failures, not successful empty results.

## Authentication and transport

Choose the least complex authorized access method: documented API first, direct HTTP second, browser automation where necessary. Verify TLS, constrain redirects to authorized origins, apply timeouts and respect rate limits. Use Playwright with isolated contexts and dedicated account storage; never share sessions or browser profiles across accounts.

Use supported session restoration and standard authentication flows only. Mandatory MFA, CAPTCHA, app approval and security challenges must stop automatic attempts and surface `ReauthenticationRequired`. Do not bypass a challenge or weaken provider controls. Interactive session enrollment, if supported by a particular later adapter, requires a separately documented, operator-controlled process.

## Adding an adapter

1. Verify provider access permission, authentication and the available supported document retrieval method.
2. Implement the contract under `adapters/<provider_id>/`, declare descriptor and schema, and register by stable ID.
3. Add synthetic response/HTML fixtures, contract tests and provider-specific regressions (including browser tests where Playwright is used). Never commit real accounts, sessions, screenshots, traces, HAR, documents or personal data.
4. Document provider prerequisites, supported account/document types, limitations, required environment references, permitted authentication flow, enrollment/renewal/revocation, timing policy, exclusions and a live verification checklist.
5. Run the central check command and obtain explicit consent before any real-account smoke test. Leave unverified paths disabled and visible in status/documentation.

The first version uses bundled, explicitly registered adapters. External packages through a versioned plugin entry-point mechanism may be introduced later; arbitrary imports from runtime configuration are not permitted.
