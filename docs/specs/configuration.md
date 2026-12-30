# Configuration and secret handling

Status: implemented (configuration schema v1).

## Files and mounts

| Location | Purpose |
| --- | --- |
| `.env` | Untracked host-side deployment variables and all credentials. |
| `config.yaml` | Local non-secret account configuration, mounted read-only. |
| `/app/config.yaml` | Container configuration path. |
| `/data` | Private persistent state, sessions and recovery ledger. |
| `/handoff/consume` | Completed files visible to Paperless. |
| `/handoff/staging` | Private temporary files, outside the watched tree. |

Commit `.env.example` and `config.example.yaml` containing safe synthetic examples only. Ignore actual `.env`, local config, state, session files, downloads and generated artifacts in Git and Docker build context.

## Configuration schema v1

The following hypothetical adapter name illustrates the schema; it is not a claim of provider support.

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
  - id: insurance-a
    adapter: example_insurance
    enabled: true
    output: person-a/insurance
    secrets:
      username: INSURANCE_A_USERNAME
      password: INSURANCE_A_PASSWORD
    settings: {}

  - id: insurance-b
    adapter: example_insurance
    enabled: true
    output: person-b/insurance
    interval_seconds: 43200
    secrets:
      username: INSURANCE_B_USERNAME
      password: INSURANCE_B_PASSWORD
    settings: {}
```

```dotenv
# Paths refer to host directories, resolved by Compose.
PAPERLESS_HANDOFF_DIR=/absolute/path/to/dedicated-handoff
FETCHER_STATE_DIR=./data
TZ=Europe/Berlin

# Example only. Fill these locally using proper dotenv quoting.
INSURANCE_A_USERNAME=
INSURANCE_A_PASSWORD=
INSURANCE_B_USERNAME=
INSURANCE_B_PASSWORD=
```

The YAML `secrets` mapping contains **environment variable names**, never values. Compose must explicitly inject the deployment's `.env` file using `env_file`; Compose interpolation alone does not populate container environment variables. The core resolves the names, verifies required values and supplies only the resolved account-specific mapping to the adapter. Do not mount or read the host `.env` file from adapters. Avoid generic string substitution or evaluating expressions in YAML.

All intervals, timeouts, attempt counts and byte limits are validated as positive and bounded:

| Setting | Default | Accepted range |
| --- | --- | --- |
| `interval_seconds` | `21600` | `60`–`604800` (7 days) |
| `request_timeout_seconds` | `60` | `1`–`600` |
| `max_document_bytes` | `104857600` | `1`–`1073741824` |
| `max_attempts` | `3` | `1`–`10` |

Each account may override any of the same four keys; omitted values inherit `defaults`. An explicit provider-specific rate-limit cooldown delays the next run independently of the polling interval. Adapters may further restrict settings through their declared settings schema.

An optional top-level `adapters` mapping is keyed by registered adapter ID and currently accepts only `minimum_interval_seconds`. The value must be a positive integer within 1–604800 seconds; unknown adapter IDs, unknown keys, booleans, strings, zero and negative values are rejected before network access. An override replaces the adapter descriptor default (for example `vrk` and `pfarrverein_wuerttemberg` default to 86400) but must not go below a descriptor's `mandatory_minimum_interval_seconds` when declared; deliberate reductions below a recommendation must be documented for the deployment. Existing configurations without `adapters` stay compatible. The scheduler cadence is the longer of the account interval/default and the effective adapter minimum; a persistent rolling gate applies the minimum to manual fetch, `test-account` and `auth`, with only explicit `fetch --account ID --force` allowed to bypass the timing gate while never bypassing provider cooldown, pauses, MFA or locks. See [Mein VRK adapter](../adapters/vrk.md).

## Validation

- Require known schema and adapter versions; fail on unknown keys, duplicate account IDs, invalid field types, unknown adapters and undeclared secret or settings keys.
- Use safe YAML loading with input size/depth limits; reject duplicate YAML keys, anchors/aliases, unsafe constructors and unexpected shapes.
- Validate account and adapter IDs against a conservative slug format; reject unsafe paths, absolute paths, traversal, reserved components and symlink escapes. `output` is relative to the consume root and unique for each enabled account. Path components allow conservative ASCII letters, digits, `.`, `_` and `-`, reject leading dots, trailing dots, control characters, backslashes and reserved device names.
- Reject overlapping account output directories, including ancestor/descendant paths, across configured accounts.
- Validate adapter settings against the adapter's strict declared schema; unknown settings keys fail and schema defaults are applied.
- Resolve required secrets for enabled accounts only; missing credentials are reported by reference name without values. Empty or whitespace-only values are invalid for any referenced secret on an enabled account. Required secret names must be mapped for disabled accounts too, but their environment values are not resolved. Disabled accounts must not initiate network access.
- Treat configuration errors as startup/validation failures with a non-zero exit; do not begin an invalid configuration. Runtime failures remain account-local.
- Store only secret references in non-secret diagnostics. Never output complete environment, expanded configuration, authorization headers or session storage.

## Account identity and changes

Account IDs identify persistent ledger and session namespaces. Keep them stable across restarts. Never reuse an ID for another portal identity. Changes to credentials for the same identity may invalidate its session; operator-confirmed changes of identity require a new account ID. Detect adapter ID or output changes for an existing account and refuse silent state reassignment. Removing an account does not delete its ledger, documents or session automatically.

Status and config validation work without real portal network calls. Connection testing is a separate explicit operation (`test-account`).
