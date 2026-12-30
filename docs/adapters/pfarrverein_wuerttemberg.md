# EVPV Pfarrverein Württemberg adapter

Status: implemented opt-in adapter (`pfarrverein_wuerttemberg`) with offline synthetic browser tests. **No live source has been smoke-tested in this repository.** Treat all source paths as unverified until an authorized operator completes the live verification checklist below and enables only verified sources.

The adapter retrieves existing personal PDFs from the EVPV Mitglieder-Portal at `https://portal.pfarrverein-wuerttemberg.de` using the normal portal UI in an isolated Playwright Chromium context. It never uploads, moves, deletes, submits, edits, withdraws or generates documents, never renders message bodies into PDFs, never opens unread or ambiguous messages and never bypasses authentication challenges.

## Configuration

See [config.pfarrverein_wuerttemberg.example.yaml](../../config.pfarrverein_wuerttemberg.example.yaml) and [.env.example](../../.env.example). The example account is disabled by default and uses synthetic secret placeholders only.

```yaml
version: 1
adapters:
  pfarrverein_wuerttemberg:
    minimum_interval_seconds: 86400
accounts:
  - id: membership-a
    adapter: pfarrverein_wuerttemberg
    enabled: false
    output: person-a/pfarrverein
    secrets:
      username: EVPV_A_USERNAME
      password: EVPV_A_PASSWORD
    settings:
      sources: [inbox, personal_downloads, disease_aid, document_center]
```

- `sources` must be a non-empty unique subset of `inbox`, `personal_downloads`, `disease_aid`, `document_center` and `archive`; unknown keys, duplicate values, wrong types, empty lists and unknown sources fail before network access. Omitting `sources` defaults to the four main sources.
- `archive` (`/mailbox/archived`) is accepted only as an explicitly deferred source until separately verified: when configured it produces a sanitized `partial` coverage issue and is never navigated. Omit unverified sources from `sources`.
- The descriptor declares a recommended rolling minimum interval of `86400` seconds (24 hours). A top-level override replaces the default subject to provider rules; deliberate reductions below the recommendation must be documented for the deployment. Existing scheduler/gate semantics apply unchanged: atomic UTC reservation under the account lock, scheduled cadence `max(account interval, minimum)`, separate last-attempt/last-success/cooldown/force fields, test-account and auth gating, and `fetch --account ID --force` bypassing only the timing gate.
- Required secrets are `username` (email) and `password`, supplied only as environment variable names in YAML and values in local `.env`.

## Authentication and session lifecycle

Unattended scans never submit credentials. Enrollment is explicit and operator-controlled:

```bash
./paperless-portal-fetcher bootstrap
# Edit local .env and config.yaml; leave the account disabled until verified.
./paperless-portal-fetcher validate
./paperless-portal-fetcher auth --account membership-a
```

`auth --account ID` must run from an interactive terminal attached to the one-off container; no management or browser control port is exposed. The flow:

1. Opens the normal login path `/login` in a headless isolated Playwright context restricted to the approved HTTPS origin `https://portal.pfarrverein-wuerttemberg.de`.
2. Fills `input#email` and `input#password` from the account secrets and activates the visible `button[type="submit"]` labelled “Anmelden”. Registration and password-recovery links are never activated.
3. Leaves `#remember_me` (“Angemeldet bleiben”) untouched. Its semantics, persistence and expiry have not been live-verified, so the adapter does not silently enable device trust; the example and tests confirm it remains unchecked.
4. Distinguishes invalid credentials (`AuthenticationFailed`) from MFA/CAPTCHA/passkey/unknown challenges (`ReauthenticationRequired`), provider drift (`ProviderChanged`), rate limits (`RateLimited`) and transient errors (`TransientProviderError`). No automatic retry loop is performed during enrollment.
5. Verifies authenticated navigation on the expected origin, atomically writes the private Playwright storage state to `/data/sessions/<account-id>/pfarrverein-session.json` (mode `0600`, directory `0700`) and closes the browser. Enrollment never lists, downloads or publishes documents.

Unattended runs restore that private session and revalidate authenticated navigation. Expired/invalid sessions, login redirects and any security challenge pause the account with `ReauthenticationRequired` and produce a `blocked` outcome visible in `status`; no repeated login attempts occur. Other accounts continue. After resolving access with the provider, an operator renews the session with `auth --account ID` (subject to the timing gate and provider cooldown; there is no implicit force). A successful enrollment clears the pause.

Revocation: disable the account and stop the service, remove `/data/sessions/<account-id>/pfarrverein-session.json` or the account session directory, rotate the local `.env` password if appropriate, review active portal sessions with the provider, and restart. The fetcher never deletes persistent ledger or consumed files automatically.

## Source behavior and exclusions

All source listings use the normal UI links, wait for hydrated content, handle delayed rendering, recognize explicit empty states and bound pagination (`10/25/50/100/Alle` filter controls and next-page navigation). Inbox and application listings select “Alle” when useful, verify refreshed results and fail closed on pagination cycles or missing layouts.

### `inbox`

- Follows **Postfach** to `/mailbox/messages` and enumerates actual message links ending in `/{id}`; cross-links to other sources are not treated as message documents.
- Read state uses the observed bold-row/medium-weight hint, explicit read indicators (`gelesen`/`ungelesen` in visible/accessible text) and reconciles the mailbox badge count where present. Conflicts or missing metadata are ambiguous; mismatched counts produce a `count_mismatch` coverage issue.
- Unread and ambiguous messages are **never opened** or clicked. They are deferred as sanitized `ListingIssue` entries (`unread`, `ambiguous_message`) so the run is `partial`, not a successful empty scan.
- For read messages only, the adapter opens the message detail to inspect attachments and distinguish files from navigation/cross-source links. Candidate attachment links must have stable message+attachment identity; rendered message bodies are never converted to PDFs. Cross-links to applications or personal downloads are ignored; unresolved attachment links are deferred with `unresolved_attachment_identity`.
- Download re-resolves the message link and verifies it is still safe/read before clicking the attachment link. Mailbox read state and badge counts are not mutated by listing or downloads.

### `personal_downloads`

- Follows **Meine Daten → Persönliche Downloads →** `/myData/personalDownloads`.
- Inspects **Jahresbescheinigungen** and **Bescheinigungen Vorsorgeaufwendungen** as independent scoped sections with their own year selectors. Available years and types are discovered from the page; selecting a year waits for refreshed results and detects selector loops/stale results. Recognized empty-year states are valid.
- Enumerates existing annual certificate links under `/myData/personalDownloads/yearlyAttestations/{year}/{type}` with four-digit year and types `benev_soc`, `parish_aid`, `parish_soc_disease_aid`. Unknown types are deferred with `unknown_certificate_type`.
- A missing section is reported as `missing_section` partial coverage while the other section continues; both sections missing is layout drift (`ProviderChanged`).
- Generation/request controls such as “Bescheinigung anfordern” are excluded and never clicked. If a certificate link opens a detail page, only a single unambiguous existing download control is followed; generation buttons are ignored. If no existing download is available, the document fails as unavailable and remains retryable.

### `disease_aid`

- Follows **Krankheitshilfe → Antragsübersicht →** `/diseaseAid/diseaseAidApplications`.
- Enumerates application details at `/{id}` and existing decision links at `/{id}/download` (and stable provider file suffixes where present), using the shared pagination/filter behavior.
- Reads application details for provider-issued documents in sections such as “Bescheide”, preferring `Bescheid`/`Widerspruchsbescheid`/`Entscheidung`/`Mitteilung` links. User uploads, original submitted invoices, receipts and documents under upload sections such as “Ihre Unterlagen” are excluded by default and never downloaded.
- A row/application without a decision downloads nothing and does not mark the parent delivered; it is revisited on every eligible run and a later-available decision is collected with the same canonical application/document identity. Multiple decision files per application are supported when their kind or stable provider file identifier distinguishes them; unresolved collisions are reported as `identity_collision` partial coverage.
- Never creates, edits, submits or withdraws applications; mutation controls (`Antrag einreichen`, `Bearbeiten`, `Zurückziehen`) are never activated.

### `document_center`

- Follows **Dokumentenablage →** `/documentCenter`.
- Follows existing file links under `/downloadFile/Mitglieder-Portal/{file}`. Generic templates, forms, guides and uploaded originals are excluded; upload/move/delete controls are never activated.
- A filename alone is not accepted as identity. A stable provider file identifier must be distinguishable from the visible filename/label; filename-only links are deferred with `unresolved_identity` partial coverage. Duplicate identity collisions are also deferred and reported.
- Recognized empty document storage is a valid empty result; missing layout fails with `ProviderChanged`.

### `archive`

Optional `/mailbox/archived` navigation was observed only and is not implemented. Configuring `archive` produces an `unverified_path` partial coverage issue and never navigates there.

## Identity, downloads and privacy

- IDs are opaque account-scoped hashes: annual certificate = year + type; decision = application ID + document kind + stable provider file ID when present; inbox attachment = message ID + stable attachment ID/provider file token; document center file = stable provider file ID distinct from filename. Raw provider IDs, filenames, subjects, case IDs and names are kept only in short-lived in-memory handles. Delivered filenames are neutral opaque `pfarrverein-<namespace>-<hash>.pdf` names; the core adds its deterministic identity suffix.
- No provider revision identifier is currently observed. Documents are listed with `revision=None`; changed bytes under unchanged identity cannot be detected until a future explicit recheck mode. Core revision behavior is covered by fixture tests; the adapter documents this limitation.
- Downloads verify approved HTTPS origin, authenticated session, response semantics, PDF signature and `%%EOF` completeness, size/time bounds and browser staging. Login HTML, error pages, empty, malformed, truncated, oversized and unsupported files are rejected; login redirects pause with `ReauthenticationRequired`; unavailable items fail as `DocumentUnavailable`/`InvalidDocument` and remain eligible for retry. Private browser temporary files are deleted on success, failure and cancellation.
- The core owns PDF parser validation, SHA-256, account-local aliasing, ledger transactions, atomic consume publication and crash recovery. The adapter never writes to consume or calls Paperless.
- Health-related information is especially sensitive: no message subjects, case/application details, medical information, original filenames, raw URLs, cookies, headers, HTML, session state or credentials are logged, persisted in public diagnostics, placed in filenames or committed. No browser tracing, screenshots, video or HAR files are created by default. `/data` session state, staging and backups are private; configure restrictive permissions and separate Paperless access controls for output folders (folders alone do not enforce ownership).

## Operations and troubleshooting

Use `status` to see outcomes `completed`/`partial`/`skipped`/`blocked`/`failed`, skip reasons, next eligible UTC times, minimum intervals and `incomplete_sources`. Logs are sanitized JSON with aggregate counts, elapsed time, safe error categories and next eligible time only.

| Observation | Meaning / action |
| --- | --- |
| `blocked` / `reauthentication_required` | Session expired or a challenge/redirect occurred. Resolve with provider, then run `auth --account ID`; no automatic retries. |
| `skipped` / `minimum_interval` or `provider_cooldown` | Rolling 24-hour minimum or provider cooldown active. Wait for reported eligible time; only explicit `fetch --account ID --force` bypasses timing, never cooldown/pause/lock. |
| `partial` with `unread`/`ambiguous_message` | Unsafe messages were intentionally left unopened. Use an authorized operator process if needed; never bypass read-state protections. |
| `partial` with `unresolved_attachment_identity`/`unresolved_identity`/`missing_section` | Source coverage is incomplete or identity/provenance is unverified. Keep path disabled and review/verify before enabling. |
| `failed` / `provider_changed` | UI/navigation drift or missing expected page sections. Inspect with synthetic tests and an authorized live check. |
| `failed` / `invalid_configuration` | Fix sources/settings/secrets; validation happens before network access. |

Commands: `fetch --account ID`, `fetch --all`, `test-account --account ID` (lists without downloading/publishing and consumes a timing slot), `auth --account ID`, `status`, `logs`, `validate`, `backup DESTINATION`. Never use `--force` with `--all` or in scheduled automation. See [operations](../specs/operations.md) and [delivery](../specs/delivery.md).

## Live verification checklist (outside CI)

CI and repository tests use only synthetic local routes and never contact the portal. Before enabling each source for unattended use, an authorized operator must:

1. Confirm provider access permission and that this read-only normal UI flow is permitted.
2. Complete `auth --account ID`; verify `#remember_me` semantics/persistence separately before relying on it, and confirm no credentials/challenge data appears in logs, backups or support output.
3. Verify session restoration after a real container restart and that expiry/challenges pause with `blocked` and no login loops.
4. For each source independently: confirm durable IDs across navigation, pagination, refreshed filters and fresh sessions; retrieve original PDF bytes from an already-read/safe sample; verify PDF validation success. Compare individual read markers and the mailbox badge before and after listing/downloads to confirm reading/attachments do not alter mailbox state.
5. Check cross-source behavior: application links in inbox resolve through canonical application source; personal download landing links are navigation only; disabled sources are not contacted; downloads outside inbox do not mark associated messages read.
6. Verify certificate existing-download vs generation semantics, application detail provider-issued vs user-upload exclusions, and document center provider file identity/provenance before enabling those paths.
7. Verify `archive` and application-detail additional documents separately; leave uncertain paths omitted/disabled. Record only sanitized findings, never real account data.

Live verification has **not** been performed as part of this implementation because no production credentials or authorization were provided. The example account stays disabled and all sources remain documented as pending live verification.
