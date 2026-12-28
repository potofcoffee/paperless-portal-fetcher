# Development guidelines

These instructions apply throughout the repository. Read [the specifications](docs/specs/architecture.md) and the relevant subordinate specifications before changing behavior. If a requirement is ambiguous or a change conflicts with the design, resolve or document it before implementation. Do not silently expand scope.

## Language, licensing and commits

- Use English for source comments, identifiers, documentation, tests, user-facing messages, issues, pull requests and commit messages.
- License original project code under GPL-3.0-or-later. Use SPDX identifiers in new source files and preserve third-party notices. Do not import code or dependencies with incompatible terms.
- Use Conventional Commits (e.g. `feat(adapter): add provider support`, `fix(delivery): prevent partial imports`, `docs: clarify configuration`). Mark breaking changes explicitly.
- Keep changes small, coherent and reviewable. Do not change unrelated files or commit runtime data, generated secrets, private documents or personal information.

## Docker-only workflow

- All setup, development, formatting, linting, type checking, testing, dependency management, building and operation must run through the executable root script `./paperless-portal-fetcher`. It is the authoritative entry point for humans, agents and CI.
- Use Docker Compose v2 and a reproducible Docker build. Require only Docker, Compose and a compatible shell on the host. A CI workflow must use the same central script and checks as local development.
- The script must locate the project root independently of the caller's working directory, fail clearly, preserve exit statuses, provide help, and never print secrets. Use strict shell error handling and quote arguments.
- Do not require a host Python installation, manually installed browser or separate database server. Do not add host-only developer shortcuts to documentation.
- Never automatically destroy volumes, reset state, remove consumed files or overwrite existing config/credentials.

## Architecture and quality

- Use supported Python (baseline 3.12+; pin a supported minor version in images and CI), a `src/` package layout, `pyproject.toml`, a committed dependency lockfile and reproducible dependency installation.
- Use type annotations for public and internal interfaces, including adapter methods, models and error types. Require strict static type checking (mypy), Ruff linting and formatting, and pytest. Avoid untyped boundaries; narrow and validate third-party data explicitly.
- Apply separation of concerns: a central orchestration core, an abstract adapter contract, typed configuration, isolated provider adapters, persistent state and a filesystem delivery boundary. Do not hardcode providers in the scheduler or require adapters to know about Paperless.
- Use asynchronous interfaces for network and browser operations; bound resource use, concurrency, retries and timeouts. Avoid needless frameworks and dependencies.
- Prefer documented provider APIs; use HTTP clients or Playwright only where appropriate. Do not bypass CAPTCHAs, MFA, access controls or provider rate limits.
- Validate and sanitize external data, identifiers and filenames. Fail closed on authentication ambiguity, incorrect content, unsafe paths and missing configuration. Treat remote pages and files as untrusted.
- Do not put credentials, authentication tokens, session cookies, document contents, private filenames, raw portal URLs or private account data in logs, examples, fixtures or CI artifacts. Never request production credentials for automated tests.
- Run containers as non-root with minimal mounts and privileges; never require a Docker socket, host networking, privileged mode or inbound public access.
- Keep changes to behavior, configuration, commands and adapter interfaces synchronized with the specifications, examples and README.

## Verification

- Add or update tests for every behavioral change, including negative paths and regressions; use deterministic synthetic fixtures and mocked or local HTTP services.
- Test authorization failure, expired sessions, pagination, duplicate documents, malformed downloads, interruptions, filesystem failures, restart recovery, secrets redaction and account isolation.
- New adapters must pass common adapter contract tests and provider-specific tests without contacting real accounts in CI.
- The central `check` command must gate formatting (check mode), lint, strict typing, tests, dependency/security checks and documentation/config consistency; CI must also build and smoke-test the container.
- Report verification commands and results accurately. Never claim a test, build or live provider check was performed if it was not.
- No live downloads, provider mutations, production deployments, destructive operations or publishing releases without explicit authorization.
