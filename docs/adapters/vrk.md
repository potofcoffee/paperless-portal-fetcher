# Mein VRK adapter

Status: implemented opt-in adapter with synthetic browser tests. **No live VSG/VRK source has been smoke-tested in this repository yet.** Treat all three source paths as unverified until an operator with explicit authorization performs the live checklist below and enables only verified sources.

The `vrk` adapter retrieves existing personal PDFs from Mein VRK (Versicherer im Raum der Kirchen) using the normal portal UI through an isolated Playwright Chromium context. It maps mailbox, contract and claims documents into the standard adapter contract and delivery pipeline. It is read-only: it never uploads, sends messages, changes settings, generates certificates, requests documents or deletes portal content.

## Requirements and prerequisites

- Docker with the packaged Chromium browser and system libraries (included in the production and development images; Playwright is pinned by `uv.lock` and the browser is installed under `/ms-playwright` during the image build).
- An account authorized by the provider for the intended retrieval method.
- Read [the adapter contract specification](../specs/adapters.md), [configuration](../specs/configuration.md), [delivery](../specs/delivery.md) and [operations](../specs/operations.md).
- Real credentials belong only in the untracked local `.env`. Never commit them, screenshots, traces, HAR files, session storage or portal documents.

## Configuration

See [config.vrk.example.yaml](../../config.vrk.example.yaml) and [.env.example](../../.env.example). The example account is disabled by default. Only a non-empty, unique subset of `mailbox`, `contracts` and `claims` is accepted; omitting `sources` defaults to all three.

```yaml
version: 1
defaults:
  interval_seconds: 21600
  request_timeout_seconds: 60
  max_document_bytes: 104857600
  max_attempts: 3
adapters:
  vrk:
    minimum_interval_seconds: 86400
accounts:
  - id: vrk-a
    adapter: vrk
    enabled: false          # enable after live verification
    output: person-a/vrk
    secrets:
      username: VRK_A_USERNAME
      password: VRK_A_PASSWORD
    settings:
      sources: [mailbox]    # omit unverified paths, or list all three after verification
```

Required secrets are `username` and `password`; they are used only for interactive enrollment on the normal login form. The SMS confirmation code is requested interactively and is never accepted through command arguments, YAML, environment variables, logs or database rows.

### Timing policy

The adapter declares a recommended `minimum_interval_seconds` of `86400` (rolling 24 hours). A top-level `adapters.vrk.minimum_interval_seconds` override replaces that default, subject to any future mandatory provider floor; reductions below the recommendation are deliberate operator decisions and must be documented for the deployment. Existing adapters without a minimum keep their previous behavior.

- The scheduler cadence is `max(account interval/default, effective adapter minimum)`; longer account intervals win.
- A persistent rolling gate reserves a UTC start timestamp under the account lock before any portal contact. It is independent of midnight, DST and wall-clock time; failures, cancellation and crashes consume the reserved slot; clock rollback cannot start early.
- Manual `fetch --all` and `fetch --account ID` runs respect the minimum interval and provider cooldown. `test-account` and interactive `auth` also check the gate to prevent accidental polling; `auth` checks without consuming a collection slot so initial enrollment leaves the first collection eligible immediately.
- Only explicit `fetch --account ID --force` may bypass the configured timing gate. It never bypasses a provider cooldown, active account lock, authentication pause or MFA/challenge. `--force` is rejected with `--all` and in scheduled mode. The override is recorded (`last_force_at`) and restarts the interval from that attempt.
- Local `status`, `validate`, `adapters list` and `backup` operations never contact the portal or consume a timing slot.

## Interactive session enrollment

Unattended runs never submit credentials or request SMS codes. They restore a session created by an explicit operator enrollment:

```bash
./paperless-portal-fetcher bootstrap
# Configure .env and config.yaml locally.
./paperless-portal-fetcher validate
./paperless-portal-fetcher auth --account vrk-a
```

`auth --account ID` must run from an interactive terminal attached to the one-off container. No browser control port or network listener is exposed. The flow:

1. Opens the normal login page at `https://www.vrk.de/zugang/anmelden/` in a headless Playwright context with request interception restricted to approved HTTPS origins (`www.vrk.de` and `portal.schaden.c.vrk.de`).
2. Fills `input[name="username"]` and activates the visible `button[type="submit"]` (“Weiter”). It never activates “Benutzerkonto suchen”, recovery, registration or credential changes.
3. If password login is offered, fills `input[name="password"]` and submits “Weiter”. Passkey-only prompts stop with `ReauthenticationRequired`; passkey login is optional and not automated.
4. If the SMS step appears, asks the terminal operator for the `input[name="pin"][autocomplete="one-time-code"]` code (using no-echo input) and submits “Jetzt bestätigen”. An empty or rejected code stops with `AuthenticationFailed`; no retry is attempted.
5. If a device-trust checkbox is present, asks the operator a yes/no question and leaves it unchanged unless the operator explicitly opts in after verifying the provider wording and trust scope. The adapter never silently changes security settings. The exact checkbox wording and persistence remain live verification items.
6. Verifies the authenticated dashboard on the intended origin, saves only the private Playwright storage state at `/data/sessions/<account-id>/vrk-session.json` (mode `0600`, directory `0700`), and closes the browser. Enrollment never enumerates, downloads or publishes documents.

Cancellation with Ctrl-C closes the browser and removes temporary files. Interactive prompts have the configured request timeout; the session state expires according to the portal and is revalidated on each run.

### Renewal and revocation

- If the saved session expires, trust is revoked or the portal presents MFA/CAPTCHA/passkey/unknown redirects, unattended runs raise `ReauthenticationRequired`, pause that account (`blocked` outcome) and do not attempt repeated logins or SMS requests. Other accounts continue. After resolving access with the provider, an operator reruns `auth --account ID` (subject to the timing gate and provider cooldown; there is no implicit force). A successful enrollment clears the pause.
- To revoke access: stop the service (`down` or set `enabled: false` and restart/validate), remove `/data/sessions/<account-id>/vrk-session.json` or the account session directory, rotate the account password in `.env` if appropriate, review active devices/sessions in the portal, and restart. This project never automatically deletes persistent state or consumes files.

## Source coverage and exclusions

All sources use accessible German labels, wait for hydrated/stable content, detect recognized empty states and loading shells, and bound page counts to detect cycles.

### Mailbox (`mailbox`)

- Follows **Mein Postfach** from the signed-in dashboard to `/mein-vrk/postfach/`.
- Enumerates the observed `main s-list > s-list-item > button.s-list-item__wrapper` document rows, including older-document navigation until exhausted and growth is verified.
- Reads list metadata first. Rows with a dot badge (`s-badge`), bold styling or explicit unread text are deferred as `unread`; contradictory or incomplete metadata is deferred as `ambiguous_row`. Unread/ambiguous rows are **never opened** to discover an ID. Deferred counts are reported through adapter listing issues and make the account run `partial`/degraded rather than a successful empty run.
- For clearly read rows, retrieves original files with the viewer’s visible **Herunterladen** control, re-resolving the row after navigation and keeping only short-lived in-memory handles. It never renders canvas pages, persists rotating detail URLs, or marks documents unread/read afterward.
- Recognized empty-state text yields a valid empty mailbox.

### Contracts (`contracts`)

- Expands **Alle Verträge anzeigen** and follows each distinct **Vertrag anzeigen** link, including multiple contracts sharing the same product path (parent card metadata distinguishes them; collisions fail closed).
- Waits for overview initialization, selects the **Dokumente** tab, verifies selection, and scopes personal files to **Ihre Dokumente**.
- Enumerates dated personal download buttons and repeated **Ältere Dokumente anzeigen** navigation until exhausted while verifying list growth/terminal state. Layouts without an expansion control are handled.
- Excludes generic conditions, guides, forms, service links and anything with request/generate/change/upload/message/submission wording. It never clicks **anfordern**, generates a certificate or changes a contract.

### Claims / Schadenservice (`claims`)

- Follows **Zu den Schadendetails** from the mailbox to the claims overview on `https://portal.schaden.c.vrk.de/schadenservice/mein-schadenservice/uebersicht`, reusing the authenticated browser context without manually copying cookies or credentials between origins.
- Expands **Alle Schadenvorgänge anzeigen** and follows each distinct **Details anzeigen** link; required origin/path and authenticated state are verified.
- Selects **Dokumente** in each case and scopes to **Dokumente zum Schaden**. **Keine Dokumente** is accepted as a valid empty case only. Individual **Herunterladen** buttons are enumerated; generic overview PDFs, uploads, reporting, messaging and submission actions are excluded and never clicked.

## Identity, downloads and delivery

- Local identity is opaque `vrk:<source>:<sha256 prefix>` derived from the source, normalized visible list metadata and, where applicable, stable parent identity metadata plus pathname. It never uses filenames, row position, dates alone, DOM IDs, rotating detail routes, signed URLs or access tokens. Identity collisions fail closed with `ProviderChanged`; deferred rows are reported as incomplete coverage.
- The observed UI does not provide a verified durable revision identifier. Documents are reported with `revision=None`; changed original bytes under unchanged visible metadata cannot be detected without a future explicit recheck/download mode. This limitation is tested.
- Listings carry only verified fields; dates, sizes and revisions are not invented. Delivered filenames are opaque `vrk-<source>-<hash>.pdf` names; the core adds its deterministic identity suffix.
- Downloads arm verified request/download handling before clicking, validate allowed HTTPS origin, session state, response semantics, PDF signature and `%%EOF` completeness, and enforce request timeout and maximum document bytes including browser staging. HTML, empty, truncated, oversized and unsupported responses are rejected with `InvalidDocument`/`DocumentUnavailable`; lost sessions raise `ReauthenticationRequired`; transient failures raise `TransientProviderError`; drift raises `ProviderChanged`. Browser temp files and downloads are removed on success, failure and cancellation.
- The core owns PDF parser validation, SHA-256, deduplication/aliases (within one account only), ledger transactions, atomic publication and recovery. The adapter never writes to the consume directory or contacts Paperless.

## Logging and privacy

The adapter logs no document titles, case/policy numbers, filenames, raw URLs, cookies, headers, OTPs, credentials or page content. Browser tracing, screenshots, HAR and video are disabled by default and are not created by the adapter or tests. Session storage is private and excluded from Git, Docker build context and backups. Operator diagnostics use safe categories and aggregate counts; `status` shows outcomes (`completed`, `partial`, `skipped`, `blocked`, `failed`), safe skip reasons, next eligible UTC time, and incomplete source summaries without personal metadata.

## Operations and troubleshooting

| Observation | Meaning / action |
| --- | --- |
| `blocked` with `reauthentication_required` | Session expired, MFA/CAPTCHA/passkey/trust issue or unexpected login redirect. Operator completes `auth --account ID` after provider login is possible; no automatic retry. |
| `skipped` with `minimum_interval` | Rolling minimum interval not elapsed. Use the reported next eligible UTC time; only explicit `--force` on one account bypasses timing. |
| `skipped` with `provider_cooldown` | Provider asked for cooldown. Wait; even `--force` does not bypass it. |
| `skipped` with `account_locked` | Another scheduled or manual process owns the account lock. Do not start parallel scans. |
| `partial` with `incomplete_sources` | Some documents failed or a source had deferred/incomplete coverage (for example unread mailbox rows). Review status/logs; never treat as complete success. |
| `failed` with `provider_changed` | UI/layout drift or ambiguous identity. Inspect with synthetic tests and an authorized live check; do not bypass access controls. |
| `failed` with `invalid_configuration` | Fix config/settings/secrets; validation happens before network access. |

Use `fetch --account ID` for one account, `fetch --all` for enabled accounts, `test-account --account ID` for authentication/listing only (no download/publish; respects the gate), `status` for health/outcomes/gates, and `backup DESTINATION` for a consistent ledger snapshot. Never use `--force` with `--all` or in automation.

## Live verification checklist (outside CI)

CI and all repository tests use only synthetic local routes and never contact VRK. Before enabling an account/source for unattended use, an authorized operator must:

1. Confirm provider permission and that the chosen normal UI flow is permitted.
2. Complete `auth --account ID` with a real account in a controlled environment; confirm no credentials/OTP/session artifacts appear in logs, Git, backups or support output.
3. Verify session restoration after a real container restart, and verify expiry/revocation produces `blocked` without login loops.
4. For each source separately, confirm durable identity across navigation, fresh sessions and changed sort order; retrieve actual original PDF bytes via the viewer/buttons; confirm PDF validation and unchanged mailbox read state; confirm no duplicate publication on the next eligible run.
5. Check that empty inboxes/cases/contract sections and excluded generic/service controls behave as documented and that unexpected layouts fail with `ProviderChanged`/incomplete coverage rather than empty success.
6. Keep unverified sources out of `settings.sources` (or keep the account disabled). Only enable each verified path explicitly and record sanitized findings in the deployment records, never in this repository with personal data.

Live verification has **not** been performed as part of this implementation because no production credentials or authorization were provided. Consequently the shipped example keeps the VRK account disabled and all sources are documented as pending live verification.
