# Fixture adapter

Status: implemented reference adapter for tests and demonstrations. Not a production provider.

The `fixture` adapter is a deterministic, local implementation of the adapter contract. It performs no network access and generates synthetic documents only. It demonstrates multiple accounts, scoped credentials and sessions, pagination, authentication failures, session expiry, rate limiting, transient errors, malformed content, duplicate content and streaming chunking.

## Credentials

Required secrets:

| Secret | Purpose |
| --- | --- |
| `username` | Synthetic account identity used in the local session fingerprint. |
| `password` | Synthetic account credential used in the local session fingerprint. |

Both values must be non-empty. Secret values are never written to logs, SQLite, descriptors or session files; the session file stores only a SHA-256 fingerprint scoped to the account ID and credentials.

Credentials are supplied as environment variable names in `config.yaml` and values in `.env`. For example, see [config.example.yaml](../../config.example.yaml) and [.env.example](../../.env.example). The example values are synthetic placeholders.

## Settings

Every setting is optional and validated strictly; unknown keys fail configuration validation.

| Setting | Type | Default | Description |
| --- | --- | --- | --- |
| `documents` | list of document objects | `[]` | Synthetic inbox contents. An empty list is a valid empty inbox. |
| `pagination_size` | integer 1–1000 | `50` | Number of documents per synthetic page. Use `1` to exercise pagination. |
| `pagination_cycle` | boolean | `false` | Simulates a provider pagination cycle; listing raises `ProviderChanged`. |
| `simulate_duplicate_remote_id` | boolean | `false` | Duplicates the first remote ID to exercise duplicate detection; listing raises `ProviderChanged`. |
| `list_delay_seconds` | number 0–30 | `0` | Artificial listing delay for timeout and shutdown tests. |
| `list_error` | `none`, `transient`, `rate_limited`, `provider_changed` | `none` | Simulates an account-level listing failure. |
| `list_transient_failures` | integer 0–20 | `1` | Number of initial transient listing failures before success. |
| `list_retry_after_seconds` | number 0–86400 | unset | Retry-after hint for a rate-limited listing. |
| `auth_failure` | `none`, `invalid_credentials`, `reauth_required` | `none` | Simulates authentication failure or an interactive challenge. |
| `session_expiry_scans` | integer 0–100000 | `0` | If positive, an existing session is invalidated after this many authentications and raises `ReauthenticationRequired` once. |
| `chunk_size` | integer 1–65536 | `8192` | Streaming chunk size for downloaded bytes. |

Each `documents` entry supports:

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `remote_id` | string, 1–512 chars | yes | Stable synthetic document identifier. Must be unique per listing. |
| `filename` | string, 1–255 chars | yes | Synthetic remote filename; the core sanitizes it for delivery. |
| `revision` | string, 1–255 chars | no | Optional provider revision identifier. |
| `content_type` | string | no | Declared content type; default `application/pdf`. Other declared types fail validation. |
| `created_at` | RFC 3339 date-time with timezone | no | Optional document date. |
| `content` | `pdf`, `text`, `html`, `malformed_pdf`, `truncated_pdf`, `empty`, `encrypted_pdf` | no | Synthetic content variant; default `pdf`. |
| `text` | string, max 4096 chars | no | Text embedded in generated PDF/handling content; default `Fixture document`. |
| `declared_size` | integer ≥ 0 | no | Overrides the announced size to exercise size-mismatch validation. |
| `download_error` | `none`, `transient`, `unavailable`, `invalid_document`, `rate_limited`, `partial` | no | Simulates a document-level failure. Default `none`. |
| `download_transient_failures` | integer 0–20 | `1` | Number of initial transient download failures before success. |
| `download_delay_seconds` | number 0–30 | `0` | Artificial delay for timeout and cancellation tests. |
| `retry_after_seconds` | number 0–86400 | unset | Retry-after hint for a rate-limited document download. |

## Session behavior

The adapter persists a private `session.json` in its account-specific session directory (`/data/sessions/<account-id>/`). The file is mode `0600` inside a mode `0700` directory and contains the account ID, adapter ID, authentication count and a credential fingerprint. Separate accounts always use separate session directories and never share sessions.

If the configured session expiry is reached, the adapter removes its local session file and raises `ReauthenticationRequired`. The core pauses scheduled runs for that account until an operator runs a manual `fetch --account ID` or `test-account --account ID` successfully.

## Limitations

- The adapter is a test/reference implementation only; it makes no network requests and cannot retrieve real provider documents.
- `reauth_required` and `invalid_credentials` are persistent simulated failures controlled by configuration; fixing the setting or using the session-expiry path represents operator correction.
- The adapter does not simulate real provider rate-limit protocols, HTML scraping, MFA enrollment or browser automation.
