# State, deduplication and filesystem delivery

Status: implemented.

## Persistent state

Use a versioned SQLite schema (currently v2) in the private `/data` mount. Use transactions, migrations with automatic pre-migration backups and account-specific session directories. Schema v2 adds a `run_gates` table keyed by `(adapter_id, account_id)` with separate `last_attempt_at`, `last_success_at`, `provider_cooldown_until` and `last_force_at`, plus account `last_outcome`, `last_skip_reason` and `last_incomplete_sources`; existing v1 rows are migrated with a backup. Persist at least:

- Stable account and adapter identifiers; non-secret configuration identity.
- Document remote ID and optional revision.
- SHA-256 digest, byte count and deterministic output identity for validated downloads.
- State, attempt count, safe error category, discovery and delivery timestamps.
- Per-account last attempt, last complete successful scan, last success, due time, health and provider cooldown.
- Reserved UTC start timestamps for rolling minimum-interval gates; reservations happen atomically under the account lock before portal contact and are consumed by failures, cancellation and crashes. Skips never advance last-success.

No credentials, raw URLs, provider HTML or document bytes belong in the database. Private metadata, hashes and filenames remain local and are still sensitive.

## Deduplication

The primary identity is the tuple (account ID, adapter ID, remote ID, revision if available). Use a SHA-256 digest as a secondary duplicate check **within the same account** after validation. Identical bytes from different remote IDs within one account may be recorded as aliases of an already delivered document. Never suppress cross-account duplicates: separate Paperless routing and ownership must be preserved.

Skip already handed-off revisions on normal subsequent polling. A provider with missing or unreliable revision identifiers must document the resulting limitation; an explicitly controlled future recheck mode may re-download and compare bytes. Correctly distinguish a new revision from a repeated listing. Do not delete the ledger simply because Paperless consumed the file or a portal no longer lists it.

The fetcher cannot detect copies already imported by email or manually without consulting Paperless. Its ledger is not a replacement for Paperless's own duplicate checks.

## Delivery protocol

1. Acquire exclusive account/run ownership (including between scheduled and manual invocations). Enumerate and check the persistent ledger.
2. Stream each document into a unique, private staging file under `/handoff/staging`. Enforce byte and duration limits. Compute its SHA-256 digest as it streams.
3. Validate completion and expected bytes/size, supported type and file signature. For PDF v1, require plausible complete PDF structure and a parser-based validation (strict `pypdf` parsing, PDF header and `%%EOF` marker, at least one page); reject login/error HTML, empty, incomplete or malformed files. Do not execute documents, decrypt password-protected content, discard originals or rewrite bytes. For v1, do not publish encrypted PDFs that cannot be validated without a password; report them as blocked (`encrypted_pdf`) for operator attention, without extraction or decryption. The private staged temporary copy is discarded for blocked encrypted files. Adding password-aware delivery is a separate decision.
4. Sanitize the basename, confine its resolved path to the configured output directory, reject symlinks and path traversal, and select a deterministic collision-safe filename including a stable digest/identity suffix. Never overwrite another file.
5. Persist a transactionally recoverable pending-delivery record with digest and destination; flush the complete staged file and publish using an atomic same-filesystem, no-clobber operation. The implementation records a pending record, then a `publication_started_at` marker immediately before performing an atomic hard-link creation into the consume directory, flushes file and directory metadata, marks the item handed off only after publication succeeds, and then removes the staging link.
6. Mark the item as handed off in SQLite only after publication succeeds. Record duplicate aliases without re-publishing. Preserve enough evidence to reconcile pending work on restart.

Paperless must never see a partially written document. Stage outside the watched tree; do not rely on filename extensions or watcher timing. Both staging and consume must be on the same filesystem and mount namespace, support the atomic operation used, and be validated at runtime. Reject unsupported layouts rather than silently fall back to a visible copy.

## Recovery semantics

SQLite and a filesystem watcher cannot share one transaction. With filesystem-only integration, exactly-once Paperless ingestion is not guaranteed.

- Before successful publication: retain recoverable staged content or re-download on retry. Do not mark as handed off.
- Pending delivery with matching complete destination present: reconcile by digest and record handoff.
- Pending delivery with destination absent: distinguish demonstrably unpublished work from ambiguous disappearance after publication wherever possible. A pending record whose `publication_started_at` marker is unset, with intact staged bytes matching the recorded digest, was demonstrably not published; recovery validates and publishes it. A pending record whose publication was started, or an already uncertain record with no destination, is ambiguous because the file may have been consumed before the ledger commit; mark `delivery_uncertain`, keep available staged bytes and surface it in status. Do not silently mark success.
- Operator can explicitly retry an uncertain item after checking Paperless, acknowledging possible duplicate consumption. Retrying uses deterministic identity and normal validation.
- Never overwrite a mismatched existing destination. Report conflict and keep evidence safely.
- Clean stale temporary files only when they are known to be unreferenced; do not remove published files. Referenced staged bytes for pending or uncertain records are retained. Bound staging size with the configured document limit and report capacity exhaustion (`capacity_exceeded`) without partial publication.

Account/run summary outcomes are `completed`, `partial`, `skipped`, `blocked` and `failed`; skips include a safe reason and next eligible UTC time. Adapter-reported coverage gaps (for example deferred unread/ambiguous rows or an unverified source path) render a run `partial`, never a successful empty run.

This protocol favors complete delivery and visible failures rather than an impossible exactly-once promise. The normal terminal state is `handed_off`, meaning the file was published, not necessarily OCRed, imported, classified or retained by Paperless.

## Routing

Use plain files, with no sidecars, arbitrary metadata files or proprietary formats in consume. The configured output path can be used by Paperless workflows for correspondents, ownership or tags. File permissions and Paperless workflows must be configured by the operator. Fetcher accounts and subdirectories do not themselves enforce Paperless access permissions.
