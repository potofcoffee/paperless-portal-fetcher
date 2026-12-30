# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt-in EVPV Pfarrverein Württemberg adapter (contract version 1).

The adapter uses the normal portal UI in an isolated Playwright context. It
never opens unread or ambiguous messages, never invokes mutation controls or
generation requests, never persists raw provider identifiers in public output
and only restores an explicitly enrolled private session during unattended runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import stat
import time
import unicodedata
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Download,
    Locator,
    Page,
    Playwright,
    Response,
    Route,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from ...core.errors import (
    AuthenticationFailed,
    DocumentUnavailable,
    FetcherError,
    InvalidConfiguration,
    InvalidDocument,
    ProviderChanged,
    ReauthenticationRequired,
    StorageError,
    TransientProviderError,
)
from ...core.models import (
    AdapterContext,
    EnrollmentInteraction,
    ListingIssue,
    PortalDocument,
)
from ..base import BaseAdapter

PORTAL_ORIGIN = "https://portal.pfarrverein-wuerttemberg.de"
LOGIN_PATH = "/login"
INBOX_PATH = "/mailbox/messages"
PERSONAL_DOWNLOADS_PATH = "/myData/personalDownloads"
DISEASE_AID_PATH = "/diseaseAid/diseaseAidApplications"
DOCUMENT_CENTER_PATH = "/documentCenter"
ARCHIVE_PATH = "/mailbox/archived"

_SOURCES = ("inbox", "personal_downloads", "disease_aid", "document_center", "archive")
_DEFAULT_SOURCES = ("inbox", "personal_downloads", "disease_aid", "document_center")
_KNOWN_CERTIFICATE_TYPES = frozenset({"benev_soc", "parish_aid", "parish_soc_disease_aid"})
_ALLOWED_HOSTS = frozenset({"portal.pfarrverein-wuerttemberg.de"})
_MAX_PAGES = 100
_MAX_OPTIONS = 100
_MAX_SESSION_BYTES = 1_048_576
_CHUNK_SIZE = 64 * 1024

_LOGIN_EMAIL_INPUT = "input#email"
_LOGIN_PASSWORD_INPUT = "input#password"  # noqa: S105 - selector, not a secret
_LOGIN_REMEMBER_CHECKBOX = "input#remember_me"

_SOURCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "sources": {
            "type": "array",
            "minItems": 1,
            "maxItems": len(_SOURCES),
            "uniqueItems": True,
            "items": {"type": "string", "enum": list(_SOURCES)},
            "default": list(_DEFAULT_SOURCES),
        }
    },
}

NetworkHook = Callable[[Route], Awaitable[None]]

_EXCLUDED_FILE_TERMS = (
    "vorlage",
    "muster",
    "formular",
    "hochgeladen",
    "upload",
    "original",
    "rechnung",
    "quittung",
    "beleg",
    "einreichung",
    "entwurf",
)
_GENERATION_TERMS = (
    "anfordern",
    "beantragen",
    "erstellen",
    "generieren",
    "bestellen",
    "anfragen",
    "request",
    "generate",
    "bescheinigung anfordern",
)
_MUTATION_TERMS = (
    "hochladen",
    "verschieben",
    "löschen",
    "loeschen",
    "bearbeiten",
    "einreichen",
    "absenden",
    "zurückziehen",
    "zurueckziehen",
    "widerrufen",
    "speichern",
    "ändern",
    "aendern",
    "registrieren",
    "passwort vergessen",
    "passwort zurücksetzen",
)
_PROVIDER_DOCUMENT_TERMS = (
    "bescheid",
    "widerspruchsbescheid",
    "entscheidung",
    "mitteilung",
    "verwaltungsakt",
    "bewilligung",
    "ablehnung",
)
_USER_DOCUMENT_TERMS = (
    "rechnung",
    "beleg",
    "quittung",
    "hochgeladen",
    "upload",
    "original",
    "einreichung",
)
_USER_SECTION_TERMS = (
    "ihre unterlagen",
    "meine unterlagen",
    "hochgeladen",
    "uploads",
    "eingereichte",
)

_ANNUAL_LINK_RE = re.compile(
    r"^/myData/personalDownloads/yearlyAttestations/(\d{4})/([A-Za-z0-9_]+)$"
)
_MESSAGE_LINK_RE = re.compile(r"^/mailbox/messages/([^/]+)$")
_MESSAGE_ATTACHMENT_RE = re.compile(
    r"^/mailbox/messages/([^/]+)/attachments/([^/]+)(?:/download)?$"
)
_PROVIDER_FILE_RE = re.compile(r"^/downloadFile/Mitglieder-Portal/([^/]+)$")
_DISEASE_DETAIL_RE = re.compile(r"^/diseaseAid/diseaseAidApplications/([^/]+)$")
_DISEASE_DOWNLOAD_RE = re.compile(
    r"^/diseaseAid/diseaseAidApplications/([^/]+)/download(?:/([^/]+))?$"
)


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    cleaned = re.sub(r"\s+", " ", normalized).strip()
    return cleaned.casefold()


def _contains_any(text: str, terms: Sequence[str]) -> bool:
    return any(term in text for term in terms)


@dataclass(frozen=True)
class _RetrievalHandle:
    source: str
    identity_parts: tuple[str, ...]
    file_name: str
    message_id: str | None = None
    attachment_id: str | None = None
    attachment_kind: str | None = None
    section_label: str | None = None
    year: str | None = None
    certificate_type: str | None = None
    application_id: str | None = None
    document_kind: str | None = None
    provider_file_id: str | None = None
    provider_file_token: str | None = None


@dataclass
class _InboxMessage:
    message_id: str
    href: str
    read: bool
    ambiguous: bool
    reason: str | None


@dataclass(frozen=True)
class _DownloadOutcome:
    kind: str  # "download", "response", "html"
    download: Download | None = None
    response: Response | None = None


@dataclass(frozen=True)
class _ApplicationCandidate:
    application_id: str
    document_kind: str
    provider_file_id: str
    href: str


class PfarrvereinWuerttembergAdapter(BaseAdapter):
    """Read-only browser adapter for the EVPV Mitglieder-Portal."""

    adapter_id = "pfarrverein_wuerttemberg"
    contract_version = 1
    description = (
        "Opt-in EVPV Pfarrverein Württemberg adapter for mailbox attachments, "
        "personal certificates, Krankheitshilfe decisions and document storage."
    )
    required_secrets = ("username", "password")
    optional_secrets = ()
    supported_content_types = ("application/pdf",)
    authentication_notes = (
        "Operator-controlled interactive enrollment through "
        "`paperless-portal-fetcher auth --account ID` using the normal login form. "
        "Unattended runs only restore the isolated private session or raise "
        "ReauthenticationRequired. MFA, CAPTCHA, passkeys or other challenges are "
        "never bypassed. The Angemeldet-bleiben option is left unchanged until its "
        "semantics and persistence are verified. Provider access permission and "
        "live behavior must be verified before enabling a source."
    )
    minimum_interval_seconds = 86400
    mandatory_minimum_interval_seconds = None
    supports_interactive_enrollment = True

    @classmethod
    def settings_schema(cls) -> dict[str, Any]:
        return _SOURCE_SCHEMA

    def __init__(
        self,
        context: AdapterContext,
        *,
        network_hook: NetworkHook | None = None,
    ) -> None:
        super().__init__(context)
        self._sources = self._parse_sources(context.settings)
        self._network_hook = network_hook
        self._timeout_seconds = float(context.timeouts.request_timeout_seconds)
        self._timeout_ms = max(1, context.timeouts.request_timeout_seconds) * 1000
        self._max_bytes = context.timeouts.max_document_bytes
        self._session_dir = context.session_dir
        self._session_file = self._session_dir / "pfarrverein-session.json"
        self._download_dir = self._session_dir / "downloads"
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._browser_context: BrowserContext | None = None
        self._page: Page | None = None
        self._handles: dict[str, _RetrievalHandle] = {}
        self._issues: list[ListingIssue] = []
        self._authenticated = False
        self._session_valid = False
        self._prepare_private_storage()

    @staticmethod
    def _parse_sources(settings: Mapping[str, object]) -> tuple[str, ...]:
        raw = settings.get("sources", _DEFAULT_SOURCES)
        if not isinstance(raw, (list, tuple)):
            raise InvalidConfiguration("pfarrverein sources must be a list")
        if not raw or len(raw) > len(_SOURCES):
            raise InvalidConfiguration("pfarrverein sources must be a non-empty known subset")
        selected: list[str] = []
        for item in raw:
            if not isinstance(item, str) or item not in _SOURCES:
                raise InvalidConfiguration("unknown pfarrverein source")
            if item in selected:
                raise InvalidConfiguration("pfarrverein sources must be unique")
            selected.append(item)
        return tuple(source for source in _SOURCES if source in selected)

    def _prepare_private_storage(self) -> None:
        for directory in (self._session_dir, self._download_dir):
            try:
                lstat = directory.lstat()
            except FileNotFoundError:
                try:
                    directory.mkdir(parents=True, mode=0o700)
                    lstat = directory.lstat()
                except OSError as exc:
                    raise StorageError("adapter private session directory is not writable") from exc
            except OSError as exc:
                raise StorageError("adapter private session directory is not accessible") from exc
            if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
                raise InvalidConfiguration(
                    "adapter session directory must be a real private directory"
                )
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                raise StorageError(
                    "adapter session directory permissions could not be secured"
                ) from exc
        self._cleanup_download_files()

    def _cleanup_download_files(self) -> None:
        try:
            entries = list(os.scandir(self._download_dir))
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False) or entry.is_symlink():
                    os.unlink(entry.path)
            except OSError:
                continue

    def listing_issues(self) -> tuple[ListingIssue, ...]:
        return tuple(self._issues)

    @staticmethod
    def _opaque_id(namespace: str, parts: Sequence[str]) -> str:
        material = "\0".join([namespace, *(str(part) for part in parts)]).encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()
        return f"pfarrverein:{namespace}:{digest[:32]}"

    @staticmethod
    def _safe_filename(remote_id: str) -> str:
        namespace, _, digest = remote_id.split(":", 2)
        return f"pfarrverein-{namespace}-{digest[:20]}.pdf"

    @staticmethod
    def _is_allowed_url(url: str) -> bool:
        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        if parsed.scheme != "https":
            return False
        if parsed.hostname not in _ALLOWED_HOSTS:
            return False
        if parsed.port not in (None, 443):
            return False
        return not (parsed.username is not None or parsed.password is not None)

    @staticmethod
    def _resolve_href(base_url: str, href: str) -> tuple[str, str]:
        absolute = urljoin(base_url, href)
        parsed = urlsplit(absolute)
        return absolute, parsed.path

    async def _install_network_guard(self, context: BrowserContext) -> None:
        async def handler(route: Route) -> None:
            if not self._is_allowed_url(route.request.url):
                await route.abort("blockedbyclient")
                return
            if self._network_hook is not None:
                await self._network_hook(route)
            else:
                await route.continue_()

        await context.route("**/*", handler)

    async def _start_browser(self, *, storage_state: Mapping[str, object] | None = None) -> None:
        await self._stop_browser()
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            kwargs: dict[str, Any] = {
                "accept_downloads": True,
                "ignore_https_errors": False,
            }
            if storage_state is not None:
                kwargs["storage_state"] = dict(storage_state)
            self._browser_context = await self._browser.new_context(**kwargs)
            self._browser_context.set_default_timeout(self._timeout_ms)
            self._browser_context.set_default_navigation_timeout(self._timeout_ms)
            await self._install_network_guard(self._browser_context)
            self._page = await self._browser_context.new_page()
        except PlaywrightError as exc:
            await self._stop_browser()
            raise TransientProviderError("browser could not be started") from exc

    async def _stop_browser(self) -> None:
        page = self._page
        context = self._browser_context
        browser = self._browser
        playwright = self._playwright
        self._page = None
        self._browser_context = None
        self._browser = None
        self._playwright = None
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        elif page is not None:
            with contextlib.suppress(Exception):
                await page.close()
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        if playwright is not None:
            with contextlib.suppress(Exception):
                await playwright.stop()
        self._cleanup_download_files()

    def _require_context(self) -> BrowserContext:
        if self._browser_context is None:
            raise ReauthenticationRequired("portal browser session is not established")
        return self._browser_context

    def _require_page(self) -> Page:
        if self._page is None:
            raise ReauthenticationRequired("portal browser page is not established")
        return self._page

    def _load_storage_state(self) -> dict[str, object]:
        try:
            lstat = self._session_file.lstat()
        except FileNotFoundError as exc:
            raise ReauthenticationRequired("portal interactive enrollment is required") from exc
        except OSError as exc:
            raise ReauthenticationRequired("portal saved session is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
            raise ReauthenticationRequired("portal saved session is invalid")
        if lstat.st_size <= 0 or lstat.st_size > _MAX_SESSION_BYTES:
            raise ReauthenticationRequired("portal saved session is invalid")
        try:
            raw = self._session_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ReauthenticationRequired("portal saved session is invalid") from exc
        if not isinstance(parsed, dict):
            raise ReauthenticationRequired("portal saved session is invalid")
        if not isinstance(parsed.get("cookies"), list) or not isinstance(
            parsed.get("origins"), list
        ):
            raise ReauthenticationRequired("portal saved session is invalid")
        return parsed

    async def _save_storage_state(self) -> None:
        context = self._browser_context
        if context is None:
            return
        try:
            state = await context.storage_state()
            payload = json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8")
        except (PlaywrightError, TypeError, ValueError) as exc:
            raise StorageError("portal session state could not be captured") from exc
        temp = self._session_file.with_name(f".{self._session_file.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temp, self._session_file)
            os.chmod(self._session_file, 0o600)
            self._fsync_directory(self._session_dir)
        except OSError as exc:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise StorageError("portal session state could not be saved") from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                temp.unlink()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    async def _goto(self, url: str) -> Response | None:
        if not self._is_allowed_url(url):
            raise ProviderChanged("navigation target is outside approved portal origin")
        page = self._require_page()
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        except PlaywrightTimeoutError as exc:
            raise TransientProviderError("portal page load timed out") from exc
        except PlaywrightError as exc:
            raise ProviderChanged("portal navigation failed") from exc
        await self._ensure_verified_location()
        if response is not None:
            if response.status in (401, 403):
                raise ReauthenticationRequired("portal session was rejected")
            if response.status >= 500:
                raise TransientProviderError("portal returned a temporary error")
            if response.status >= 400:
                raise ProviderChanged("portal returned an unexpected response status")
        return response

    async def _ensure_verified_location(self) -> None:
        page = self._require_page()
        if not self._is_allowed_url(page.url):
            raise ProviderChanged("portal navigation left the approved origin")

    async def _visible_locator(self, selectors: Sequence[str]) -> Locator | None:
        page = self._require_page()
        for selector in selectors:
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except PlaywrightError:
                continue
            for index in range(min(count, 25)):
                candidate = locator.nth(index)
                try:
                    if await candidate.is_visible():
                        return candidate
                except PlaywrightError:
                    continue
        return None

    async def _visible_text_exists(
        self, scope: Page | Locator, pattern: re.Pattern[str], *, limit: int = 30
    ) -> bool:
        try:
            matches = scope.get_by_text(pattern)
            count = await matches.count()
        except PlaywrightError:
            return False
        for index in range(min(count, limit)):
            try:
                if await matches.nth(index).is_visible():
                    return True
            except PlaywrightError:
                continue
        return False

    async def _find_visible_by_pattern(
        self, scope: Page | Locator, pattern: re.Pattern[str], *, limit: int = 80
    ) -> Locator | None:
        locator = scope.locator("a, button, [role='button'], [role='link']")
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("portal controls could not be inspected") from exc
        for index in range(min(count, limit)):
            candidate = locator.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                text = " ".join(
                    part
                    for part in (
                        await candidate.inner_text(),
                        await candidate.get_attribute("aria-label") or "",
                    )
                    if part
                )
            except PlaywrightError:
                continue
            if pattern.search(text) and not _contains_any(_normalize_text(text), _MUTATION_TERMS):
                return candidate
        return None

    async def _click_control(self, control: Locator) -> None:
        page = self._require_page()
        try:
            if not await control.is_visible() or not await control.is_enabled():
                raise ProviderChanged("portal control is not actionable")
            await control.click(timeout=self._timeout_ms)
        except PlaywrightTimeoutError as exc:
            raise TransientProviderError("portal action timed out") from exc
        except PlaywrightError as exc:
            raise ProviderChanged("portal control could not be clicked") from exc
        await self._ensure_verified_location()
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_load_state("domcontentloaded", timeout=self._timeout_ms)

    async def _login_form_visible(self) -> bool:
        return (
            await self._visible_locator([_LOGIN_EMAIL_INPUT])
            or await self._visible_locator([_LOGIN_PASSWORD_INPUT])
        ) is not None

    async def _challenge_visible(self) -> bool:
        for selector in (
            'iframe[title*="captcha" i]',
            'iframe[src*="captcha" i]',
            '[data-testid*="captcha" i]',
            'input[name="otp"]',
            'input[name="code"]',
            "text=/\\bCAPTCHA\\b/i",
            "text=/Sicherheitscode/i",
            "text=/Zwei-Faktor|Bestätigungscode|Passkey|Bestätigung erforderlich/i",
        ):
            if await self._visible_locator([selector]) is not None:
                return True
        return False

    async def _authenticated_visible(self) -> bool:
        page = self._require_page()
        for text in ("Postfach", "Meine Daten", "Krankheitshilfe", "Dokumentenablage"):
            try:
                matches = page.get_by_text(text, exact=False)
                count = await matches.count()
            except PlaywrightError:
                continue
            for index in range(min(count, 20)):
                try:
                    if await matches.nth(index).is_visible():
                        return True
                except PlaywrightError:
                    continue
        return False

    async def _error_message_visible(self) -> bool:
        page = self._require_page()
        pattern = re.compile(
            r"ungültig|falsch|fehlgeschlagen|nicht korrekt|invalid|failed|abgelaufen",
            re.I,
        )
        for selector in ('[role="alert"]', '[aria-live="assertive"]', ".error", ".error-message"):
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except PlaywrightError:
                continue
            for index in range(min(count, 10)):
                item = locator.nth(index)
                try:
                    if not await item.is_visible():
                        continue
                    text = await item.inner_text()
                except PlaywrightError:
                    continue
                if pattern.search(text):
                    return True
        return False

    async def _wait_for_auth_state(self, page: Page) -> str:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if self._browser_context is None:
                raise ReauthenticationRequired("portal browser session closed")
            if not self._is_allowed_url(page.url):
                raise ProviderChanged("portal navigation left the approved origin")
            try:
                if await self._challenge_visible():
                    return "challenge"
                if await self._error_message_visible():
                    return "error"
                if await self._login_form_visible():
                    return "login"
                if await self._authenticated_visible():
                    return "authenticated"
            except PlaywrightError:
                pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("portal page did not reach a recognized state")

    async def _goto_authenticated_dashboard(self) -> Page:
        page = self._require_page()
        await self._goto(f"{PORTAL_ORIGIN}/")
        state = await self._wait_for_auth_state(page)
        if state == "challenge":
            raise ReauthenticationRequired("portal requires operator reauthentication")
        if state != "authenticated":
            raise ReauthenticationRequired("portal session is not authenticated")
        return page

    async def _wait_path(self, expected_path: str, label: str) -> Page:
        page = self._require_page()
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            if urlsplit(page.url).path.startswith(expected_path):
                return page
            try:
                if await self._challenge_visible():
                    raise ReauthenticationRequired("portal requires operator reauthentication")
                if await self._login_form_visible():
                    raise ReauthenticationRequired("portal session expired")
            except PlaywrightError:
                pass
            await asyncio.sleep(0.05)
        raise ProviderChanged(f"portal did not reach expected {label} page")

    async def _loading_visible(self, scope: Page | Locator) -> bool:
        try:
            locator = scope.locator(
                '[aria-busy="true"], .s-spinner, .spinner, .loading, [data-loading="true"]'
            )
            count = await locator.count()
        except PlaywrightError:
            return False
        for index in range(min(count, 10)):
            try:
                if await locator.nth(index).is_visible():
                    return True
            except PlaywrightError:
                continue
        return False

    async def _wait_loading_done(self, scope: Page | Locator) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if not await self._loading_visible(scope):
                return
            await asyncio.sleep(0.05)
        raise ProviderChanged("portal page did not finish loading")

    async def _check_reauthentication(self) -> None:
        if await self._challenge_visible() or await self._login_form_visible():
            raise ReauthenticationRequired("portal session requires reauthentication")

    async def _find_visible_input(self, selector: str) -> Locator:
        locator = self._require_page().locator(selector)
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("login form could not be inspected") from exc
        for index in range(min(count, 20)):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible():
                    return candidate
            except PlaywrightError:
                continue
        raise ProviderChanged("expected login input is missing")

    async def _fill_input(self, selector: str, value: str) -> None:
        locator = await self._find_visible_input(selector)
        try:
            await locator.fill(value, timeout=self._timeout_ms)
        except PlaywrightError as exc:
            raise ProviderChanged("login input could not be filled") from exc

    async def _click_login_submit(self) -> None:
        page = self._require_page()
        candidates = page.locator("form button[type='submit'], form input[type='submit'], button")
        try:
            count = await candidates.count()
        except PlaywrightError as exc:
            raise ProviderChanged("login submit control could not be inspected") from exc
        for index in range(min(count, 20)):
            candidate = candidates.nth(index)
            try:
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                text = _normalize_text(
                    " ".join(
                        part
                        for part in (
                            await candidate.inner_text(),
                            await candidate.get_attribute("value") or "",
                            await candidate.get_attribute("aria-label") or "",
                        )
                        if part
                    )
                )
            except PlaywrightError:
                continue
            if not text or _contains_any(text, _MUTATION_TERMS) or "vergessen" in text:
                continue
            if "anmelden" not in text:
                continue
            try:
                await candidate.click(timeout=self._timeout_ms)
            except PlaywrightTimeoutError as exc:
                raise TransientProviderError("login submission timed out") from exc
            except PlaywrightError as exc:
                raise ProviderChanged("login submit control was not actionable") from exc
            await self._ensure_verified_location()
            return
        raise ProviderChanged("expected login submit control is missing")

    async def enroll_interactive(self, interaction: EnrollmentInteraction) -> None:
        """Authentication-only operator enrollment; never scans or downloads."""

        self._issues = []
        self._handles = {}
        email = self.context.secrets["username"]
        password = self.context.secrets["password"]
        await self._start_browser(storage_state=None)
        try:
            await self._goto(f"{PORTAL_ORIGIN}{LOGIN_PATH}")
            state = await self._wait_for_auth_state(self._require_page())
            if state == "challenge":
                raise ReauthenticationRequired("interactive challenge requires operator action")
            if state == "authenticated":
                self._session_valid = True
                await self._save_storage_state()
                return
            if state != "login":
                raise ProviderChanged("expected login form is missing")
            form = await self._visible_locator(["form"])
            if form is not None:
                remember = form.locator(_LOGIN_REMEMBER_CHECKBOX)
                # The checkbox semantics are not live-verified; leave it untouched.
                _ = remember
            await self._fill_input(_LOGIN_EMAIL_INPUT, email)
            await self._fill_input(_LOGIN_PASSWORD_INPUT, password)
            await self._click_login_submit()
            page = self._require_page()
            state = await self._wait_for_auth_state(page)
            if state == "error":
                raise AuthenticationFailed("portal rejected the supplied credentials")
            if state == "challenge":
                raise ReauthenticationRequired("interactive challenge requires operator action")
            if state != "authenticated":
                raise ProviderChanged("authenticated portal state could not be verified")
            self._session_valid = True
            await self._save_storage_state()
        finally:
            self._handles.clear()
            self._session_valid = False
            await self._stop_browser()

    async def authenticate(self) -> None:
        self._issues = []
        self._handles = {}
        self._authenticated = False
        storage_state = self._load_storage_state()
        await self._start_browser(storage_state=storage_state)
        try:
            page = self._require_page()
            await self._goto(f"{PORTAL_ORIGIN}{LOGIN_PATH}")
            state = await self._wait_for_auth_state(page)
            if state != "authenticated":
                if state == "challenge":
                    raise ReauthenticationRequired("portal requires operator reauthentication")
                if state in {"login", "error"}:
                    await self._goto(f"{PORTAL_ORIGIN}/")
                    state = await self._wait_for_auth_state(page)
                if state == "challenge":
                    raise ReauthenticationRequired("portal requires operator reauthentication")
                if state != "authenticated":
                    raise ReauthenticationRequired("portal saved session is no longer valid")
            self._authenticated = True
            self._session_valid = True
            await self._save_storage_state()
        except BaseException:
            await self._stop_browser()
            raise

    async def _save_storage_state_if_valid(self) -> None:
        if self._session_valid and self._browser_context is not None:
            with contextlib.suppress(FetcherError):
                await self._save_storage_state()

    async def _open_inbox(self) -> Page:
        page = await self._goto_authenticated_dashboard()
        control = await self._find_visible_by_pattern(page, re.compile(r"Postfach", re.I))
        if control is None:
            raise ProviderChanged("Postfach navigation is missing")
        await self._click_control(control)
        return await self._wait_path(INBOX_PATH, "inbox")

    async def _open_personal_downloads(self) -> Page:
        page = await self._goto_authenticated_dashboard()
        data_link = await self._find_visible_by_pattern(page, re.compile(r"Meine Daten", re.I))
        if data_link is not None:
            await self._click_control(data_link)
            page = self._require_page()
        if not urlsplit(page.url).path.startswith(PERSONAL_DOWNLOADS_PATH):
            download_link = await self._find_visible_by_pattern(
                page, re.compile(r"Persönliche Downloads", re.I)
            )
            if download_link is not None:
                await self._click_control(download_link)
        return await self._wait_path(PERSONAL_DOWNLOADS_PATH, "personal downloads")

    async def _open_disease_aid(self) -> Page:
        page = await self._goto_authenticated_dashboard()
        aid_link = await self._find_visible_by_pattern(page, re.compile(r"Krankheitshilfe", re.I))
        if aid_link is None:
            raise ProviderChanged("Krankheitshilfe navigation is missing")
        await self._click_control(aid_link)
        page = self._require_page()
        if not urlsplit(page.url).path.startswith(DISEASE_AID_PATH):
            overview = await self._find_visible_by_pattern(
                page, re.compile(r"Antragsübersicht", re.I)
            )
            if overview is None:
                raise ProviderChanged("Antragsübersicht navigation is missing")
            await self._click_control(overview)
        return await self._wait_path(DISEASE_AID_PATH, "disease aid applications")

    async def _open_document_center(self) -> Page:
        page = await self._goto_authenticated_dashboard()
        control = await self._find_visible_by_pattern(page, re.compile(r"Dokumentenablage", re.I))
        if control is None:
            raise ProviderChanged("Dokumentenablage navigation is missing")
        await self._click_control(control)
        return await self._wait_path(DOCUMENT_CENTER_PATH, "document center")

    # ------------------------------------------------------------------ inbox

    async def _inbox_links(self, page: Page) -> list[tuple[str, str, Locator]]:
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("inbox links could not be inspected") from exc
        found: list[tuple[str, str, Locator]] = []
        seen: set[str] = set()
        for index in range(min(count, 500)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                absolute, path = self._resolve_href(page.url, href)
                if not self._is_allowed_url(absolute):
                    continue
                match = _MESSAGE_LINK_RE.fullmatch(path)
                if match is None:
                    continue
                message_id = match.group(1)
                if message_id in seen:
                    continue
                seen.add(message_id)
                found.append((message_id, absolute, item))
            except PlaywrightError:
                continue
        return found

    async def _inbox_row_state(self, item: Locator) -> dict[str, object]:
        script = """
        el => {
          let container = el.closest('tr, li, article, [role="listitem"], .message-row, .row');
          if (!container) container = el.parentElement || el;
          const text = (container.innerText || '').toLowerCase();
          const aria = (
            (container.getAttribute('aria-label') || '') + ' ' +
            (el.getAttribute('aria-label') || '') + ' ' +
            (container.getAttribute('title') || '')
          ).toLowerCase();
          let weight = 0;
          const nodes = [container, ...container.querySelectorAll('p, span, strong, b, a, div')];
          for (const node of nodes) {
            if (node.querySelector && node.querySelector('strong, b')) {
              weight = Math.max(weight, 700);
            }
            const parsed = parseInt(getComputedStyle(node).fontWeight || '400', 10);
            if (!Number.isNaN(parsed)) weight = Math.max(weight, parsed);
          }
          const explicitUnread = /(^|[^a-zäöüß])ungelesen([^a-zäöüß]|$)/.test(text) ||
            /(^|[^a-zäöüß])ungelesen([^a-zäöüß]|$)/.test(aria);
          const explicitRead = /(^|[^a-zäöüß])gelesen([^a-zäöüß]|$)/.test(text) ||
            /(^|[^a-zäöüß])gelesen([^a-zäöüß]|$)/.test(aria);
          return {
            text: (container.innerText || '').trim(),
            weight,
            explicitUnread,
            explicitRead
          };
        }
        """
        try:
            raw = await item.evaluate(script)
        except PlaywrightError:
            return {"text": "", "weight": 0, "explicitUnread": False, "explicitRead": False}
        return (
            raw
            if isinstance(raw, dict)
            else {
                "text": "",
                "weight": 0,
                "explicitUnread": False,
                "explicitRead": False,
            }
        )

    async def _classify_inbox_row(self, item: Locator) -> tuple[bool, bool, str | None, str]:
        raw = await self._inbox_row_state(item)
        text = str(raw.get("text") or "")
        weight = raw.get("weight")
        weight_value = int(weight) if isinstance(weight, int) else 0
        explicit_unread = raw.get("explicitUnread") is True
        explicit_read = raw.get("explicitRead") is True
        bold = weight_value >= 600
        if not text:
            return False, True, "ambiguous_message", ""
        if explicit_unread and explicit_read:
            return False, True, "ambiguous_message", text
        if explicit_unread:
            return False, False, "unread", text
        if explicit_read:
            if bold:
                return False, True, "ambiguous_message", text
            return True, False, None, text
        if bold:
            return False, False, "unread", text
        return True, False, None, text

    async def _inbox_badge_count(self, page: Page) -> int | None:
        selectors = (
            "#mailbox-badge",
            ".mailbox-badge",
            "[data-mailbox-count]",
            "[data-unread-count]",
            "[aria-label*='ungelesen' i]",
        )
        for selector in selectors:
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except PlaywrightError:
                continue
            for index in range(min(count, 10)):
                item = locator.nth(index)
                try:
                    if not await item.is_visible():
                        continue
                    text = " ".join(
                        part
                        for part in (
                            await item.inner_text(),
                            await item.get_attribute("aria-label") or "",
                            await item.get_attribute("data-mailbox-count") or "",
                            await item.get_attribute("data-unread-count") or "",
                        )
                        if part
                    )
                except PlaywrightError:
                    continue
                match = re.search(r"\d+", text)
                if match is not None:
                    return int(match.group(0))
        return None

    async def _inbox_empty_state(self, page: Page) -> bool:
        return await self._visible_text_exists(
            page,
            re.compile(
                r"Keine Nachrichten|Postfach ist leer|Keine Einträge|Keine Eintraege",
                re.I,
            ),
            limit=15,
        )

    async def _wait_inbox_ready(self, page: Page) -> list[tuple[str, str, Locator]]:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                links = await self._inbox_links(page)
                if links:
                    return links
                if await self._inbox_empty_state(page):
                    return []
            await asyncio.sleep(0.05)
        raise ProviderChanged("inbox listing did not become ready")

    async def _inbox_signature(self, page: Page) -> tuple[str, ...]:
        links = await self._inbox_links(page)
        if not links:
            if await self._inbox_empty_state(page):
                return ("__empty__",)
            return ("__loading__",)
        return tuple(sorted(message_id for message_id, _href, _loc in links))

    async def _wait_refreshed_inbox(self, page: Page, previous: tuple[str, ...]) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                current = await self._inbox_signature(page)
                if current != previous and "__loading__" not in current:
                    return
            await asyncio.sleep(0.05)
        raise ProviderChanged("inbox filter or pagination did not refresh")

    async def _next_page_control(self, scope: Page | Locator) -> Locator | None:
        pattern = re.compile("Weiter|Nächste|Naechste|\u203a|\u00bb", re.I)
        locator = scope.locator("a, button, [role='button']")
        try:
            count = await locator.count()
        except PlaywrightError:
            return None
        for index in range(min(count, 80)):
            candidate = locator.nth(index)
            try:
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                label = " ".join(
                    part
                    for part in (
                        await candidate.inner_text(),
                        await candidate.get_attribute("aria-label") or "",
                    )
                    if part
                )
            except PlaywrightError:
                continue
            if pattern.search(label) and not _contains_any(_normalize_text(label), _MUTATION_TERMS):
                return candidate
        return None

    async def _maybe_select_all_filter(self, page: Page) -> None:
        controls = page.locator("a, button, [role='button']")
        try:
            count = await controls.count()
        except PlaywrightError:
            return
        for index in range(min(count, 120)):
            candidate = controls.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                text = _normalize_text(await candidate.inner_text())
                if text != "alle":
                    continue
                aria_current = await candidate.get_attribute("aria-current")
                aria_pressed = await candidate.get_attribute("aria-pressed")
                classes = (await candidate.get_attribute("class") or "").lower()
                if aria_current in {"true", "page"} or aria_pressed == "true":
                    return
                if any(token in classes for token in ("active", "selected", "current")):
                    return
            except PlaywrightError:
                continue
            previous = await self._inbox_signature(page)
            previous_url = page.url
            await self._click_control(candidate)
            deadline = time.monotonic() + self._timeout_seconds
            while time.monotonic() < deadline:
                await self._ensure_verified_location()
                await self._check_reauthentication()
                if not await self._loading_visible(page) and (
                    page.url != previous_url or await self._inbox_signature(page) != previous
                ):
                    return
                await asyncio.sleep(0.05)
            raise ProviderChanged("inbox filter did not refresh")

    async def _collect_inbox_messages(self, page: Page) -> list[_InboxMessage]:
        await self._wait_inbox_ready(page)
        await self._maybe_select_all_filter(page)
        messages: list[_InboxMessage] = []
        seen_ids: set[str] = set()
        seen_signatures: set[tuple[str, ...]] = set()
        for _page_index in range(_MAX_PAGES):
            links = await self._wait_inbox_ready(page)
            signature = await self._inbox_signature(page)
            if signature in seen_signatures:
                raise ProviderChanged("inbox pagination cycle detected")
            seen_signatures.add(signature)
            if not links:
                return messages
            for message_id, absolute, item in links:
                if message_id in seen_ids:
                    raise ProviderChanged("inbox listing repeated a message link")
                seen_ids.add(message_id)
                read, ambiguous, reason, _text = await self._classify_inbox_row(item)
                messages.append(
                    _InboxMessage(
                        message_id=message_id,
                        href=absolute,
                        read=read,
                        ambiguous=ambiguous,
                        reason=reason,
                    )
                )
            next_control = await self._next_page_control(page)
            if next_control is None:
                return messages
            previous = signature
            await self._click_control(next_control)
            await self._wait_refreshed_inbox(page, previous)
        raise ProviderChanged("inbox pagination exceeded the page limit")

    async def _wait_message_detail_ready(self, page: Page, message_id: str) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                path = urlsplit(page.url).path
                if _MESSAGE_LINK_RE.fullmatch(path) and path.endswith(f"/{message_id}"):
                    main = page.locator("main, [role='main']")
                    try:
                        if await main.count() > 0:
                            text = (await main.first.inner_text()).strip()
                            if text:
                                return
                    except PlaywrightError:
                        pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("message detail did not become ready")

    async def _message_attachments(
        self, page: Page, message_id: str
    ) -> tuple[list[tuple[str, str, str, str]], dict[str, int]]:
        """Return attachment candidates and deferred issue counts.

        Candidate tuple: (attachment_id, attachment_kind, relative_path, label)
        """

        issues: dict[str, int] = {}
        candidates: list[tuple[str, str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("message attachments could not be inspected") from exc
        for index in range(min(count, 300)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(page.url, href)
                label = " ".join(
                    part
                    for part in (
                        await item.inner_text(),
                        await item.get_attribute("aria-label") or "",
                        await item.get_attribute("title") or "",
                    )
                    if part
                )
            except PlaywrightError:
                continue
            lowered = _normalize_text(label)
            if path.startswith(
                ("/diseaseAid/", "/myData/", "/documentCenter", "/mailbox/archived")
            ):
                continue
            if _MESSAGE_LINK_RE.fullmatch(path):
                continue
            match = _MESSAGE_ATTACHMENT_RE.fullmatch(path)
            attachment_id = ""
            attachment_kind = ""
            if match is not None and match.group(1) == message_id:
                attachment_id = match.group(2)
                attachment_kind = "message_attachment"
            else:
                file_match = _PROVIDER_FILE_RE.fullmatch(path)
                if file_match is not None:
                    attachment_id = file_match.group(1)
                    attachment_kind = "provider_file"
            if not attachment_id:
                if (
                    "download" in path.lower()
                    or "/downloadfile/" in path.lower()
                    or "download" in lowered
                    or path.lower().endswith(".pdf")
                ):
                    issues["unresolved_attachment_identity"] = (
                        issues.get("unresolved_attachment_identity", 0) + 1
                    )
                continue
            key = (attachment_kind, attachment_id)
            if key in seen:
                continue
            seen.add(key)
            candidates.append((attachment_id, attachment_kind, path, label))
        return candidates, issues

    async def _enumerate_inbox(self) -> list[PortalDocument]:
        page = await self._open_inbox()
        messages = await self._collect_inbox_messages(page)
        deferred: dict[str, int] = {}
        badge_count = await self._inbox_badge_count(page)
        unread_hint = 0
        for message in messages:
            if not message.read:
                unread_hint += 1
        if badge_count is not None and badge_count != unread_hint:
            deferred["count_mismatch"] = 1
        documents: list[PortalDocument] = []
        seen_ids: set[str] = set()
        page = self._require_page()
        for message in messages:
            if not message.read:
                reason = message.reason or "ambiguous_message"
                deferred[reason] = deferred.get(reason, 0) + 1
                continue
            await self._goto(message.href)
            await self._wait_message_detail_ready(page, message.message_id)
            attachments, attachment_issues = await self._message_attachments(
                page, message.message_id
            )
            for reason, count in attachment_issues.items():
                deferred[reason] = deferred.get(reason, 0) + count
            for attachment_id, attachment_kind, _relative_path, _label in attachments:
                remote_id = self._opaque_id("inbox_attachment", (message.message_id, attachment_id))
                if remote_id in seen_ids:
                    deferred["identity_collision"] = deferred.get("identity_collision", 0) + 1
                    continue
                seen_ids.add(remote_id)
                self._handles[remote_id] = _RetrievalHandle(
                    source="inbox",
                    identity_parts=("inbox_attachment", message.message_id, attachment_id),
                    file_name=self._safe_filename(remote_id),
                    message_id=message.message_id,
                    attachment_id=attachment_id,
                    attachment_kind=attachment_kind,
                )
                documents.append(
                    PortalDocument(
                        remote_id=remote_id,
                        filename=self._safe_filename(remote_id),
                        revision=None,
                        content_type="application/pdf",
                        created_at=None,
                        size_bytes=None,
                    )
                )
        for reason, count in deferred.items():
            if count > 0:
                self._issues.append(ListingIssue(source="inbox", reason=reason, count=count))
        return documents

    async def _resolve_inbox_attachment(self, handle: _RetrievalHandle) -> Locator:
        message_id = handle.message_id or ""
        attachment_id = handle.attachment_id or ""
        if not message_id or not attachment_id:
            raise DocumentUnavailable("inbox attachment reference is incomplete")
        page = await self._open_inbox()
        await self._wait_inbox_ready(page)
        await self._maybe_select_all_filter(page)
        seen_signatures: set[tuple[str, ...]] = set()
        message_href: str | None = None
        message_item: Locator | None = None
        for _page_index in range(_MAX_PAGES):
            links = await self._wait_inbox_ready(page)
            signature = await self._inbox_signature(page)
            if signature in seen_signatures:
                raise ProviderChanged("inbox pagination cycle detected")
            seen_signatures.add(signature)
            for found_id, absolute, item in links:
                if found_id == message_id:
                    message_href = absolute
                    message_item = item
                    break
            if message_href is not None:
                break
            next_control = await self._next_page_control(page)
            if next_control is None:
                break
            previous = signature
            await self._click_control(next_control)
            await self._wait_refreshed_inbox(page, previous)
        if message_href is None or message_item is None:
            raise DocumentUnavailable("inbox message is no longer listed")
        read, ambiguous, reason, _text = await self._classify_inbox_row(message_item)
        if not read or ambiguous or reason is not None:
            raise DocumentUnavailable("inbox message is no longer safe to open")
        await self._goto(message_href)
        await self._wait_message_detail_ready(page, message_id)
        attachments, _issues = await self._message_attachments(page, message_id)
        for found_attachment_id, found_kind, _path, _label in attachments:
            if found_attachment_id == attachment_id and (
                handle.attachment_kind is None or found_kind == handle.attachment_kind
            ):
                target = await self._visible_attachment_link(
                    page, message_id, found_attachment_id, found_kind
                )
                if target is None:
                    raise DocumentUnavailable("inbox attachment is no longer listed")
                return target
        raise DocumentUnavailable("inbox attachment is no longer listed")

    async def _visible_attachment_link(
        self, page: Page, message_id: str, attachment_id: str, attachment_kind: str
    ) -> Locator | None:
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError:
            return None
        for index in range(min(count, 300)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(page.url, href)
            except PlaywrightError:
                continue
            if attachment_kind == "message_attachment":
                match = _MESSAGE_ATTACHMENT_RE.fullmatch(path)
                if match and match.group(1) == message_id and match.group(2) == attachment_id:
                    return item
            else:
                match = _PROVIDER_FILE_RE.fullmatch(path)
                if match and match.group(1) == attachment_id:
                    return item
        return None

    # -------------------------------------------------------- personal data

    async def _find_section_by_heading(
        self, page: Page, pattern: re.Pattern[str]
    ) -> Locator | None:
        headings = page.locator("h1, h2, h3, h4, h5, h6, [role='heading'], legend")
        try:
            count = await headings.count()
        except PlaywrightError:
            return None
        for index in range(min(count, 80)):
            heading = headings.nth(index)
            try:
                if not await heading.is_visible():
                    continue
                text = await heading.inner_text()
            except PlaywrightError:
                continue
            if not pattern.search(text):
                continue
            for xpath in (
                "ancestor::section[1]",
                "ancestor::article[1]",
                "ancestor::*[@role='tabpanel'][1]",
                "parent::*",
            ):
                try:
                    candidate = heading.locator(f"xpath={xpath}")
                    if await candidate.count() > 0 and await candidate.first.is_visible():
                        return candidate.first
                except PlaywrightError:
                    continue
        return None

    async def _section_links(self, section: Locator) -> list[tuple[str, str, str, Locator]]:
        links = section.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("personal download links could not be inspected") from exc
        result: list[tuple[str, str, str, Locator]] = []
        for index in range(min(count, 400)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(self._require_page().url, href)
                label = " ".join(
                    part
                    for part in (
                        await item.inner_text(),
                        await item.get_attribute("aria-label") or "",
                    )
                    if part
                )
            except PlaywrightError:
                continue
            if _contains_any(_normalize_text(label), _GENERATION_TERMS):
                continue
            result.append((path, label, href, item))
        return result

    async def _wait_personal_section_ready(
        self, page: Page, section: Locator, year: str | None = None
    ) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(section):
                links = await self._section_links(section)
                matching: list[str] = []
                for path, _label, _href, _loc in links:
                    match = _ANNUAL_LINK_RE.fullmatch(path)
                    if match is not None and (year is None or match.group(1) == year):
                        matching.append(path)
                if matching:
                    return
                if await self._visible_text_exists(
                    section,
                    re.compile(
                        r"Keine (Jahres)?bescheinigungen|Keine Dokumente|Keine Einträge", re.I
                    ),
                    limit=10,
                ):
                    if year is None:
                        return
                    select = section.locator("select")
                    try:
                        if await select.count() > 0:
                            selected = await select.first.input_value()
                            if str(selected) == year or year in str(selected):
                                return
                    except PlaywrightError:
                        pass
                    # An empty state after a selector refresh is valid when the
                    # selected option is the requested year.
                    try:
                        if await select.count() > 0:
                            option_text = await select.first.locator("option:checked").inner_text()
                            if year in option_text:
                                return
                    except PlaywrightError:
                        pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("personal downloads section did not refresh")

    async def _collect_certificate_section(
        self,
        page: Page,
        section_label: str,
        section_pattern: re.Pattern[str],
        deferred: dict[str, int],
        seen_certificates: dict[str, tuple[str, str]],
        documents: list[PortalDocument],
    ) -> bool:
        section = await self._find_section_by_heading(page, section_pattern)
        if section is None:
            return False
        await self._wait_personal_section_ready(page, section)
        select = section.locator("select")
        try:
            select_count = await select.count()
        except PlaywrightError:
            select_count = 0
        collected: list[tuple[str, list[tuple[str, str, str, Locator]]]] = []
        if select_count > 0:
            selector = select.first
            options = selector.locator("option")
            try:
                option_count = await options.count()
            except PlaywrightError as exc:
                raise ProviderChanged("personal downloads year selector is invalid") from exc
            if option_count == 0:
                raise ProviderChanged("personal downloads year selector has no options")
            seen_option_values: set[str] = set()
            for index in range(min(option_count, _MAX_OPTIONS)):
                option = options.nth(index)
                value = (await option.get_attribute("value") or "").strip()
                label = (await option.inner_text()).strip()
                if value in seen_option_values:
                    raise ProviderChanged("personal downloads selector loop detected")
                seen_option_values.add(value)
                year_match = re.search(r"\b(\d{4})\b", value) or re.search(r"\b(\d{4})\b", label)
                if year_match is None:
                    continue
                year = year_match.group(1)
                current = await selector.input_value()
                if current != value:
                    try:
                        await selector.select_option(value=value)
                    except PlaywrightError as exc:
                        raise ProviderChanged(
                            "personal downloads year selector could not be changed"
                        ) from exc
                await self._wait_personal_section_ready(page, section, year)
                links = await self._section_links(section)
                matching_years: set[str] = set()
                annual_links: list[tuple[str, str, str, Locator]] = []
                for path, link_label, href, locator in links:
                    match = _ANNUAL_LINK_RE.fullmatch(path)
                    if match is not None:
                        matching_years.add(match.group(1))
                        annual_links.append((path, link_label, href, locator))
                if matching_years and matching_years != {year}:
                    raise ProviderChanged(
                        "personal downloads selector returned stale or unexpected years"
                    )
                collected.append((year, annual_links))
        else:
            links = await self._section_links(section)
            grouped: dict[str, list[tuple[str, str, str, Locator]]] = {}
            for path, link_label, href, locator in links:
                match = _ANNUAL_LINK_RE.fullmatch(path)
                if match is not None:
                    grouped.setdefault(match.group(1), []).append((path, link_label, href, locator))
            if not grouped and not await self._visible_text_exists(
                section,
                re.compile(r"Keine (Jahres)?bescheinigungen|Keine Dokumente|Keine Einträge", re.I),
                limit=10,
            ):
                raise ProviderChanged("personal downloads section did not become ready")
            collected.extend(grouped.items())
        for year, links in collected:
            for path, _label, _href, _loc in links:
                match = _ANNUAL_LINK_RE.fullmatch(path)
                if match is None or match.group(1) != year:
                    continue
                certificate_type = match.group(2)
                if certificate_type not in _KNOWN_CERTIFICATE_TYPES:
                    deferred["unknown_certificate_type"] = (
                        deferred.get("unknown_certificate_type", 0) + 1
                    )
                    continue
                remote_id = self._opaque_id(
                    "personal_download_certificate", (year, certificate_type)
                )
                previous = seen_certificates.get(remote_id)
                if previous is not None:
                    if previous == (section_label, f"{year}:{certificate_type}"):
                        continue
                    deferred["identity_collision"] = deferred.get("identity_collision", 0) + 1
                    continue
                seen_certificates[remote_id] = (section_label, f"{year}:{certificate_type}")
                self._handles[remote_id] = _RetrievalHandle(
                    source="personal_downloads",
                    identity_parts=("personal_download_certificate", year, certificate_type),
                    file_name=self._safe_filename(remote_id),
                    section_label=section_label,
                    year=year,
                    certificate_type=certificate_type,
                )
                documents.append(
                    PortalDocument(
                        remote_id=remote_id,
                        filename=self._safe_filename(remote_id),
                        revision=None,
                        content_type="application/pdf",
                        created_at=None,
                        size_bytes=None,
                    )
                )
        return True

    async def _enumerate_personal_downloads(self) -> list[PortalDocument]:
        page = await self._open_personal_downloads()
        await self._wait_loading_done(page)
        deferred: dict[str, int] = {}
        documents: list[PortalDocument] = []
        seen_certificates: dict[str, tuple[str, str]] = {}
        sections = (
            ("Jahresbescheinigungen", re.compile(r"Jahresbescheinigungen", re.I)),
            (
                "Bescheinigungen Vorsorgeaufwendungen",
                re.compile(r"Bescheinigungen Vorsorgeaufwendungen", re.I),
            ),
        )
        found_sections = 0
        for label, pattern in sections:
            found = await self._collect_certificate_section(
                page,
                label,
                pattern,
                deferred,
                seen_certificates,
                documents,
            )
            if found:
                found_sections += 1
            else:
                deferred["missing_section"] = deferred.get("missing_section", 0) + 1
        if found_sections == 0:
            raise ProviderChanged("personal downloads sections are missing")
        for reason, count in deferred.items():
            if count > 0:
                self._issues.append(
                    ListingIssue(source="personal_downloads", reason=reason, count=count)
                )
        return documents

    async def _resolve_personal_download(self, handle: _RetrievalHandle) -> Locator:
        section_label = handle.section_label or ""
        year = handle.year or ""
        certificate_type = handle.certificate_type or ""
        pattern_map = {
            "Jahresbescheinigungen": re.compile(r"Jahresbescheinigungen", re.I),
            "Bescheinigungen Vorsorgeaufwendungen": re.compile(
                r"Bescheinigungen Vorsorgeaufwendungen", re.I
            ),
        }
        pattern = pattern_map.get(section_label, re.compile(re.escape(section_label), re.I))
        page = await self._open_personal_downloads()
        await self._wait_loading_done(page)
        section = await self._find_section_by_heading(page, pattern)
        if section is None:
            raise ProviderChanged("personal downloads section is missing")
        select = section.locator("select")
        try:
            if await select.count() > 0:
                selector = select.first
                options = selector.locator("option")
                option_count = await options.count()
                target_value: str | None = None
                for index in range(min(option_count, _MAX_OPTIONS)):
                    option = options.nth(index)
                    value = (await option.get_attribute("value") or "").strip()
                    label = (await option.inner_text()).strip()
                    if year in value or year in label:
                        target_value = value
                        break
                if target_value is None:
                    raise DocumentUnavailable("annual certificate year is no longer available")
                if await selector.input_value() != target_value:
                    await selector.select_option(value=target_value)
        except PlaywrightError as exc:
            raise ProviderChanged("personal downloads selector is not usable") from exc
        await self._wait_personal_section_ready(page, section, year)
        links = await self._section_links(section)
        for path, _label, _abs, locator in links:
            match = _ANNUAL_LINK_RE.fullmatch(path)
            if match is not None and match.group(1) == year and match.group(2) == certificate_type:
                return locator
        raise DocumentUnavailable("annual certificate is no longer listed")

    # ---------------------------------------------------------- disease aid

    async def _disease_application_links(self, page: Page) -> list[tuple[str, str, Locator]]:
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("application links could not be inspected") from exc
        result: list[tuple[str, str, Locator]] = []
        seen: set[str] = set()
        for index in range(min(count, 500)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                absolute, path = self._resolve_href(page.url, href)
                if not self._is_allowed_url(absolute):
                    continue
                match = _DISEASE_DETAIL_RE.fullmatch(path)
                if match is not None:
                    app_id = match.group(1)
                else:
                    download = _DISEASE_DOWNLOAD_RE.fullmatch(path)
                    if download is None:
                        continue
                    app_id = download.group(1)
                if app_id in seen:
                    continue
                seen.add(app_id)
                result.append((app_id, absolute, item))
            except PlaywrightError:
                continue
        return result

    async def _wait_disease_list_ready(self, page: Page) -> list[tuple[str, str, Locator]]:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                links = await self._disease_application_links(page)
                if links:
                    return links
                if await self._visible_text_exists(
                    page,
                    re.compile(
                        r"Keine Anträge|Keine Antraege|Keine Einträge|Keine Eintraege", re.I
                    ),
                    limit=15,
                ):
                    return []
            await asyncio.sleep(0.05)
        raise ProviderChanged("disease aid applications did not become ready")

    async def _disease_list_signature(self, page: Page) -> tuple[str, ...]:
        links = await self._disease_application_links(page)
        if not links:
            if await self._visible_text_exists(
                page,
                re.compile(r"Keine Anträge|Keine Antraege|Keine Einträge|Keine Eintraege", re.I),
                limit=15,
            ):
                return ("__empty__",)
            return ("__loading__",)
        return tuple(sorted(app_id for app_id, _href, _loc in links))

    async def _wait_refreshed_disease_list(self, page: Page, previous: tuple[str, ...]) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                current = await self._disease_list_signature(page)
                if current != previous and "__loading__" not in current:
                    return
            await asyncio.sleep(0.05)
        raise ProviderChanged("application filter or pagination did not refresh")

    async def _maybe_select_all_disease_filter(self, page: Page) -> None:
        controls = page.locator("a, button, [role='button']")
        try:
            count = await controls.count()
        except PlaywrightError:
            return
        for index in range(min(count, 120)):
            candidate = controls.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                if _normalize_text(await candidate.inner_text()) != "alle":
                    continue
                aria_current = await candidate.get_attribute("aria-current")
                aria_pressed = await candidate.get_attribute("aria-pressed")
                classes = (await candidate.get_attribute("class") or "").lower()
                if aria_current in {"true", "page"} or aria_pressed == "true":
                    return
                if any(token in classes for token in ("active", "selected", "current")):
                    return
            except PlaywrightError:
                continue
            previous = await self._disease_list_signature(page)
            previous_url = page.url
            await self._click_control(candidate)
            deadline = time.monotonic() + self._timeout_seconds
            while time.monotonic() < deadline:
                await self._ensure_verified_location()
                await self._check_reauthentication()
                if not await self._loading_visible(page) and (
                    page.url != previous_url or await self._disease_list_signature(page) != previous
                ):
                    return
                await asyncio.sleep(0.05)
            raise ProviderChanged("application filter did not refresh")

    async def _collect_disease_applications(
        self, page: Page
    ) -> list[tuple[str, str | None, str | None]]:
        """Return (application_id, detail_href, row_download_href)."""

        await self._wait_disease_list_ready(page)
        await self._maybe_select_all_disease_filter(page)
        applications: dict[str, tuple[str | None, str | None]] = {}
        seen_signatures: set[tuple[str, ...]] = set()
        for _page_index in range(_MAX_PAGES):
            await self._wait_disease_list_ready(page)
            signature = await self._disease_list_signature(page)
            if signature in seen_signatures:
                raise ProviderChanged("application pagination cycle detected")
            seen_signatures.add(signature)
            if signature == ("__empty__",):
                return [(app_id, href, dl) for app_id, (href, dl) in applications.items()]
            links_locator = page.locator("a[href]")
            try:
                count = await links_locator.count()
            except PlaywrightError as exc:
                raise ProviderChanged("application rows could not be inspected") from exc
            for index in range(min(count, 500)):
                item = links_locator.nth(index)
                try:
                    if not await item.is_visible():
                        continue
                    href = await item.get_attribute("href") or ""
                    absolute, path = self._resolve_href(page.url, href)
                    if not self._is_allowed_url(absolute):
                        continue
                    detail = _DISEASE_DETAIL_RE.fullmatch(path)
                    download = _DISEASE_DOWNLOAD_RE.fullmatch(path)
                    if detail is not None:
                        app_id = detail.group(1)
                        prev = applications.get(app_id)
                        if prev is None:
                            applications[app_id] = (absolute, None)
                        else:
                            applications[app_id] = (absolute, prev[1])
                    elif download is not None:
                        app_id = download.group(1)
                        prev = applications.get(app_id)
                        if prev is None:
                            applications[app_id] = (None, absolute)
                        else:
                            applications[app_id] = (prev[0], absolute)
                except PlaywrightError:
                    continue
            next_control = await self._next_page_control(page)
            if next_control is None:
                break
            previous = signature
            await self._click_control(next_control)
            await self._wait_refreshed_disease_list(page, previous)
        else:
            raise ProviderChanged("application pagination exceeded the page limit")
        return [(app_id, href, dl) for app_id, (href, dl) in applications.items()]

    async def _wait_application_detail_ready(self, page: Page) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                main = page.locator("main, [role='main']")
                try:
                    if await main.count() > 0:
                        text = (await main.first.inner_text()).strip()
                        if text:
                            return
                except PlaywrightError:
                    pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("application detail did not become ready")

    @staticmethod
    def _document_kind(label: str, default: str = "bescheid") -> str:
        normalized = _normalize_text(label)
        if "widerspruchsbescheid" in normalized:
            return "widerspruchsbescheid"
        if "bescheid" in normalized:
            return "bescheid"
        if "entscheidung" in normalized:
            return "entscheidung"
        if "mitteilung" in normalized:
            return "mitteilung"
        if "verwaltungsakt" in normalized:
            return "verwaltungsakt"
        return default

    async def _provider_download_links(
        self, page: Page, application_id: str
    ) -> tuple[list[_ApplicationCandidate], dict[str, int]]:
        issues: dict[str, int] = {}
        candidates: list[_ApplicationCandidate] = []
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("application documents could not be inspected") from exc
        for index in range(min(count, 400)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(page.url, href)
                match = _DISEASE_DOWNLOAD_RE.fullmatch(path)
                if match is None or match.group(1) != application_id:
                    continue
                raw = await item.evaluate(
                    """
                    el => {
                      let node = el;
                      let headingText = '';
                      let best = el.parentElement || el;
                      while (node && node !== document.body) {
                        const heading = node.querySelector &&
                          node.querySelector('h1,h2,h3,h4,h5,h6,legend');
                        if (heading) {
                          const t = (heading.innerText || '').trim();
                          if (t) { headingText = t; best = node; break; }
                        }
                        node = node.parentElement;
                      }
                      const row = el.closest(
                        'tr, li, [role="listitem"], .card, section, article'
                      ) || best;
                      return {
                        label: (el.innerText || el.getAttribute('aria-label') || '').trim(),
                        context: (row ? row.innerText : '') || '',
                        heading: headingText || ''
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("label") or "")
            context = _normalize_text(str(raw.get("context") or ""))
            heading = _normalize_text(str(raw.get("heading") or ""))
            lowered = _normalize_text(label)
            if _contains_any(heading, _USER_SECTION_TERMS) or _contains_any(
                context, _USER_SECTION_TERMS
            ):
                continue
            if _contains_any(lowered, _USER_DOCUMENT_TERMS):
                continue
            if not (
                _contains_any(lowered, _PROVIDER_DOCUMENT_TERMS)
                or _contains_any(heading, _PROVIDER_DOCUMENT_TERMS)
                or "download" in path.lower()
            ):
                issues["unsupported_document"] = issues.get("unsupported_document", 0) + 1
                continue
            file_id = (match.group(2) or "").strip()
            if not file_id:
                url = urlsplit(urljoin(page.url, href))
                query = parse_qs(url.query)
                for key in ("fileId", "documentId", "document", "file"):
                    values = query.get(key)
                    if values and re.fullmatch(r"[A-Za-z0-9._-]{1,160}", values[0]):
                        file_id = values[0]
                        break
            kind = self._document_kind(label)
            candidates.append(
                _ApplicationCandidate(
                    application_id=application_id,
                    document_kind=kind,
                    provider_file_id=file_id,
                    href=path,
                )
            )
        return candidates, issues

    async def _enumerate_disease_aid(self) -> list[PortalDocument]:
        page = await self._open_disease_aid()
        applications = await self._collect_disease_applications(page)
        deferred: dict[str, int] = {}
        documents: list[PortalDocument] = []
        handles: dict[str, _RetrievalHandle] = {}
        page = self._require_page()
        for application_id, detail_href, row_download_href in applications:
            candidates: list[_ApplicationCandidate] = []
            if row_download_href is not None:
                row_path = urlsplit(row_download_href).path
                row_match = _DISEASE_DOWNLOAD_RE.fullmatch(row_path)
                if row_match is not None and row_match.group(1) == application_id:
                    file_id = (row_match.group(2) or "").strip()
                    candidates.append(
                        _ApplicationCandidate(
                            application_id=application_id,
                            document_kind="bescheid",
                            provider_file_id=file_id,
                            href=row_path,
                        )
                    )
            if detail_href:
                await self._goto(detail_href)
                await self._wait_application_detail_ready(page)
                detail_candidates, detail_issues = await self._provider_download_links(
                    page, application_id
                )
                candidates.extend(detail_candidates)
                for reason, amount in detail_issues.items():
                    deferred[reason] = deferred.get(reason, 0) + amount
            by_identity: dict[str, list[_ApplicationCandidate]] = {}
            for candidate in candidates:
                identity = self._opaque_id(
                    "disease_aid_decision",
                    (
                        application_id,
                        candidate.document_kind,
                        candidate.provider_file_id,
                    ),
                )
                by_identity.setdefault(identity, []).append(candidate)
            for identity, group in by_identity.items():
                unique_paths = {candidate.href for candidate in group}
                if len(unique_paths) > 1:
                    deferred["identity_collision"] = deferred.get("identity_collision", 0) + 1
                    continue
                candidate = group[0]
                if identity in handles:
                    existing = handles[identity]
                    if (
                        existing.application_id != candidate.application_id
                        or existing.document_kind != candidate.document_kind
                        or existing.provider_file_id != candidate.provider_file_id
                    ):
                        deferred["identity_collision"] = deferred.get("identity_collision", 0) + 1
                    continue
                handle = _RetrievalHandle(
                    source="disease_aid",
                    identity_parts=(
                        "disease_aid_decision",
                        candidate.application_id,
                        candidate.document_kind,
                        candidate.provider_file_id,
                    ),
                    file_name=self._safe_filename(identity),
                    application_id=candidate.application_id,
                    document_kind=candidate.document_kind,
                    provider_file_id=candidate.provider_file_id,
                )
                handles[identity] = handle
                self._handles[identity] = handle
                documents.append(
                    PortalDocument(
                        remote_id=identity,
                        filename=self._safe_filename(identity),
                        revision=None,
                        content_type="application/pdf",
                        created_at=None,
                        size_bytes=None,
                    )
                )
        for reason, count in deferred.items():
            if count > 0:
                self._issues.append(ListingIssue(source="disease_aid", reason=reason, count=count))
        return documents

    async def _find_application_links(
        self, page: Page, application_id: str
    ) -> tuple[str | None, Locator | None, list[Locator]]:
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError:
            return None, None, []
        details_href: str | None = None
        detail_locator: Locator | None = None
        downloads: list[Locator] = []
        for index in range(min(count, 500)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                absolute, path = self._resolve_href(page.url, href)
                if not self._is_allowed_url(absolute):
                    continue
                detail = _DISEASE_DETAIL_RE.fullmatch(path)
                download = _DISEASE_DOWNLOAD_RE.fullmatch(path)
                if detail is not None and detail.group(1) == application_id:
                    details_href = absolute
                    detail_locator = item
                elif download is not None and download.group(1) == application_id:
                    downloads.append(item)
            except PlaywrightError:
                continue
        return details_href, detail_locator, downloads

    async def _resolve_disease_download(self, handle: _RetrievalHandle) -> Locator:
        app_id = handle.application_id or ""
        kind = handle.document_kind or "bescheid"
        file_id = handle.provider_file_id or ""
        page = await self._open_disease_aid()
        await self._wait_disease_list_ready(page)
        await self._maybe_select_all_disease_filter(page)
        seen_signatures: set[tuple[str, ...]] = set()
        details_href: str | None = None
        row_downloads: list[Locator] = []
        for _page_index in range(_MAX_PAGES):
            await self._wait_disease_list_ready(page)
            signature = await self._disease_list_signature(page)
            if signature in seen_signatures:
                raise ProviderChanged("application pagination cycle detected")
            seen_signatures.add(signature)
            if signature == ("__empty__",):
                break
            found_details, found_locator, found_downloads = await self._find_application_links(
                page, app_id
            )
            if found_details is not None or found_downloads:
                details_href = found_details
                _ = found_locator
                row_downloads = found_downloads
                break
            next_control = await self._next_page_control(page)
            if next_control is None:
                break
            previous = signature
            await self._click_control(next_control)
            await self._wait_refreshed_disease_list(page, previous)
        if details_href is None and not row_downloads:
            raise DocumentUnavailable("application is no longer listed")
        candidates: list[_ApplicationCandidate] = []
        for row_link in row_downloads:
            href = await row_link.get_attribute("href") or ""
            _absolute, path = self._resolve_href(page.url, href)
            match = _DISEASE_DOWNLOAD_RE.fullmatch(path)
            if match is not None and match.group(1) == app_id:
                row_file_id = (match.group(2) or "").strip()
                candidates.append(
                    _ApplicationCandidate(
                        application_id=app_id,
                        document_kind="bescheid",
                        provider_file_id=row_file_id,
                        href=path,
                    )
                )
                if kind == "bescheid" and row_file_id == file_id:
                    return row_link
        if details_href is None:
            raise DocumentUnavailable("application details are no longer listed")
        await self._goto(details_href)
        await self._wait_application_detail_ready(page)
        detail_candidates, _issues = await self._provider_download_links(page, app_id)
        candidates.extend(detail_candidates)
        matching = [
            candidate
            for candidate in candidates
            if candidate.document_kind == kind and candidate.provider_file_id == file_id
        ]
        unique_paths = {candidate.href for candidate in matching}
        if len(unique_paths) > 1:
            raise ProviderChanged("application document identity is ambiguous")
        locators = page.locator("a[href]")
        try:
            locator_count = await locators.count()
        except PlaywrightError as exc:
            raise ProviderChanged("application documents could not be inspected") from exc
        for index in range(min(locator_count, 300)):
            locator_item = locators.nth(index)
            try:
                if not await locator_item.is_visible():
                    continue
                href = await locator_item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(page.url, href)
                match = _DISEASE_DOWNLOAD_RE.fullmatch(path)
                if match is None or match.group(1) != app_id:
                    continue
                if matching and path == matching[0].href:
                    label = await locator_item.inner_text()
                    if _contains_any(_normalize_text(label), _USER_DOCUMENT_TERMS):
                        continue
                    return locator_item
            except PlaywrightError:
                continue
        raise DocumentUnavailable("application decision is no longer listed")

    # --------------------------------------------------------- document center

    async def _document_center_links(self, page: Page) -> list[tuple[str, str, str, Locator]]:
        links = page.locator("a[href]")
        try:
            count = await links.count()
        except PlaywrightError as exc:
            raise ProviderChanged("document center links could not be inspected") from exc
        result: list[tuple[str, str, str, Locator]] = []
        seen: set[str] = set()
        for index in range(min(count, 500)):
            item = links.nth(index)
            try:
                if not await item.is_visible():
                    continue
                href = await item.get_attribute("href") or ""
                _absolute, path = self._resolve_href(page.url, href)
                match = _PROVIDER_FILE_RE.fullmatch(path)
                if match is None:
                    continue
                token = unquote(match.group(1))
                if token in seen:
                    continue
                seen.add(token)
                raw = await item.evaluate(
                    """
                    el => {
                      const container = el.closest(
                        'tr, li, [role="listitem"], .card, article, section'
                      ) || el.parentElement || el;
                      return {
                        label: (el.innerText || '').trim(),
                        context: (container.innerText || '').trim()
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            label = str(raw.get("label") or "") if isinstance(raw, dict) else ""
            context = str(raw.get("context") or "") if isinstance(raw, dict) else ""
            result.append((token, label, context, item))
        return result

    async def _wait_document_center_ready(self, page: Page) -> list[tuple[str, str, str, Locator]]:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_location()
            await self._check_reauthentication()
            if not await self._loading_visible(page):
                links = await self._document_center_links(page)
                if links:
                    return links
                if await self._visible_text_exists(
                    page,
                    re.compile(
                        r"Keine Dokumente|Keine Dateien|Keine Einträge|Keine Eintraege", re.I
                    ),
                    limit=15,
                ):
                    return []
            await asyncio.sleep(0.05)
        raise ProviderChanged("document center did not become ready")

    async def _enumerate_document_center(self) -> list[PortalDocument]:
        page = await self._open_document_center()
        links = await self._wait_document_center_ready(page)
        documents: list[PortalDocument] = []
        deferred: dict[str, int] = {}
        seen_ids: set[str] = set()
        for token, label, context, _locator in links:
            combined = _normalize_text(f"{label} {context}")
            if _contains_any(combined, _EXCLUDED_FILE_TERMS):
                continue
            label_normalized = _normalize_text(label)
            token_normalized = _normalize_text(token)
            if (
                not token
                or token_normalized == label_normalized
                or token.lower().endswith(".pdf")
                or "/" in token
                or "\\" in token
            ):
                deferred["unresolved_identity"] = deferred.get("unresolved_identity", 0) + 1
                continue
            remote_id = self._opaque_id("provider_file", (token,))
            if remote_id in seen_ids:
                deferred["identity_collision"] = deferred.get("identity_collision", 0) + 1
                continue
            seen_ids.add(remote_id)
            self._handles[remote_id] = _RetrievalHandle(
                source="document_center",
                identity_parts=("provider_file", token),
                file_name=self._safe_filename(remote_id),
                provider_file_token=token,
            )
            documents.append(
                PortalDocument(
                    remote_id=remote_id,
                    filename=self._safe_filename(remote_id),
                    revision=None,
                    content_type="application/pdf",
                    created_at=None,
                    size_bytes=None,
                )
            )
        for reason, count in deferred.items():
            if count > 0:
                self._issues.append(
                    ListingIssue(source="document_center", reason=reason, count=count)
                )
        return documents

    async def _resolve_document_center_file(self, handle: _RetrievalHandle) -> Locator:
        token = handle.provider_file_token or ""
        page = await self._open_document_center()
        links = await self._wait_document_center_ready(page)
        for found_token, label, context, locator in links:
            if found_token != token:
                continue
            combined = _normalize_text(f"{label} {context}")
            if _contains_any(combined, _EXCLUDED_FILE_TERMS):
                raise DocumentUnavailable("document is no longer in an approved scope")
            return locator
        raise DocumentUnavailable("document center file is no longer listed")

    # ------------------------------------------------------------- downloads

    @staticmethod
    def _validate_complete_pdf_bytes(body: bytes) -> None:
        if not body.startswith(b"%PDF-"):
            raise InvalidDocument("downloaded document is not a PDF")
        if b"%%EOF" not in body[-2048:]:
            raise InvalidDocument("downloaded PDF is incomplete")

    @staticmethod
    def _validate_complete_pdf_file(path: Path, size_bytes: int) -> None:
        if size_bytes <= 0:
            raise InvalidDocument("downloaded document is empty")
        try:
            with path.open("rb") as handle:
                header = handle.read(8)
                handle.seek(max(0, size_bytes - 2048))
                tail = handle.read(2048)
        except OSError as exc:
            raise DocumentUnavailable("downloaded document could not be read") from exc
        if not header.startswith(b"%PDF-"):
            raise InvalidDocument("downloaded document is not a PDF")
        if b"%%EOF" not in tail:
            raise InvalidDocument("downloaded PDF is incomplete")

    async def _observe_click(self, click: Callable[[], Awaitable[None]]) -> _DownloadOutcome:
        page = self._require_page()
        context = self._require_context()
        loop = asyncio.get_running_loop()
        download_future: asyncio.Future[Download] = loop.create_future()
        responses: list[Response] = []

        def on_download(download: Download) -> None:
            if not download_future.done():
                download_future.set_result(download)

        def on_response(response: Response) -> None:
            try:
                resource_type = response.request.resource_type
                method = response.request.method
            except PlaywrightError:
                return
            if resource_type not in {"document", "xhr", "fetch", "other"}:
                return
            if method not in {"GET", "POST"}:
                return
            responses.append(response)

        page.on("download", on_download)
        page.on("response", on_response)
        try:
            await click()
            deadline = time.monotonic() + self._timeout_seconds
            while time.monotonic() < deadline:
                if download_future.done():
                    return _DownloadOutcome(kind="download", download=download_future.result())
                if responses:
                    response = responses[-1]
                    content_type = (response.headers.get("content-type") or "").lower()
                    disposition = (response.headers.get("content-disposition") or "").lower()
                    if "attachment" in disposition:
                        pass
                    elif "pdf" in content_type or (
                        response.request.resource_type == "document"
                        and "text/html" not in content_type
                    ):
                        return _DownloadOutcome(kind="response", response=response)
                    elif (
                        response.request.resource_type == "document" and "text/html" in content_type
                    ):
                        return _DownloadOutcome(kind="html", response=response)
                if not self._is_allowed_url(page.url):
                    raise ProviderChanged("download navigation left approved origin")
                await self._check_reauthentication()
                await asyncio.sleep(0.02)
            if download_future.done():
                return _DownloadOutcome(kind="download", download=download_future.result())
            if responses:
                response = responses[-1]
                content_type = (response.headers.get("content-type") or "").lower()
                if "text/html" in content_type and response.request.resource_type == "document":
                    return _DownloadOutcome(kind="html", response=response)
                return _DownloadOutcome(kind="response", response=response)
            raise DocumentUnavailable("document download did not produce a response")
        finally:
            with contextlib.suppress(Exception):
                page.remove_listener("download", on_download)
            with contextlib.suppress(Exception):
                page.remove_listener("response", on_response)
            _ = context

    async def _consume_outcome(self, outcome: _DownloadOutcome) -> AsyncGenerator[bytes, None]:
        temp_path: Path | None = None
        try:
            if outcome.kind == "download":
                download = outcome.download
                if download is None:
                    raise DocumentUnavailable("document download did not start")
                if not self._is_allowed_url(download.url):
                    with contextlib.suppress(PlaywrightError):
                        await download.cancel()
                    raise ProviderChanged("download origin is not approved")
                failure = await download.failure()
                if failure is not None:
                    raise DocumentUnavailable("browser download failed")
                temp_path = self._download_dir / f"dl-{uuid.uuid4().hex}.pdf"
                try:
                    await download.save_as(temp_path)
                    os.chmod(temp_path, 0o600)
                    lstat = temp_path.lstat()
                except (PlaywrightError, OSError) as exc:
                    raise DocumentUnavailable("document download could not be saved") from exc
                if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
                    raise InvalidDocument("download staging file is invalid")
                if lstat.st_size > self._max_bytes:
                    raise InvalidDocument("document exceeds configured maximum size")
                self._validate_complete_pdf_file(temp_path, lstat.st_size)
                total = 0
                with temp_path.open("rb") as handle:
                    while True:
                        chunk = handle.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > self._max_bytes:
                            raise InvalidDocument("document exceeds configured maximum size")
                        yield chunk
                return
            response = outcome.response
            if response is None:
                raise DocumentUnavailable("document download did not produce a response")
            if not self._is_allowed_url(response.url):
                raise ProviderChanged("download origin is not approved")
            status = response.status
            if status in (401, 403):
                raise ReauthenticationRequired("portal session was rejected")
            if status >= 500:
                raise TransientProviderError("portal returned a temporary download error")
            if status >= 400:
                raise DocumentUnavailable("document is not available")
            content_type = (response.headers.get("content-type") or "").lower()
            disposition = (response.headers.get("content-disposition") or "").lower()
            if "text/html" in content_type and "attachment" not in disposition:
                await self._check_reauthentication()
                raise InvalidDocument("download response was an HTML page")
            if not (
                "pdf" in content_type
                or "octet-stream" in content_type
                or "attachment" in disposition
            ):
                raise InvalidDocument("download response has an unsupported content type")
            content_length = response.headers.get("content-length")
            if content_length is not None:
                with contextlib.suppress(ValueError):
                    if int(content_length) > self._max_bytes:
                        raise InvalidDocument("document exceeds configured maximum size")
            try:
                body = await response.body()
            except PlaywrightError as exc:
                raise TransientProviderError("download response could not be read") from exc
            if not body:
                raise InvalidDocument("downloaded document is empty")
            if len(body) > self._max_bytes:
                raise InvalidDocument("document exceeds configured maximum size")
            self._validate_complete_pdf_bytes(body)
            for offset in range(0, len(body), _CHUNK_SIZE):
                yield body[offset : offset + _CHUNK_SIZE]
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()

    async def _find_safe_detail_download_control(self) -> Locator | None:
        page = self._require_page()
        controls = page.locator("a, button, [role='button'], [role='link']")
        try:
            count = await controls.count()
        except PlaywrightError:
            return None
        matches: list[Locator] = []
        for index in range(min(count, 120)):
            item = controls.nth(index)
            try:
                if not await item.is_visible() or not await item.is_enabled():
                    continue
                text = _normalize_text(
                    " ".join(
                        part
                        for part in (
                            await item.inner_text(),
                            await item.get_attribute("aria-label") or "",
                            await item.get_attribute("title") or "",
                        )
                        if part
                    )
                )
            except PlaywrightError:
                continue
            if (
                not text
                or _contains_any(text, _GENERATION_TERMS)
                or _contains_any(text, _MUTATION_TERMS)
            ):
                continue
            if "download" in text or "herunterladen" in text or text.endswith(".pdf"):
                matches.append(item)
        if len(matches) != 1:
            return None
        return matches[0]

    async def _download_from_control(
        self, control: Locator, *, allow_detail_page: bool
    ) -> AsyncGenerator[bytes, None]:
        outcome = await self._observe_click(lambda: self._click_control(control))
        if outcome.kind == "html" and allow_detail_page:
            await self._wait_loading_done(self._require_page())
            await self._check_reauthentication()
            detail_control = await self._find_safe_detail_download_control()
            if detail_control is None:
                raise DocumentUnavailable("no existing document download is available")
            outcome = await self._observe_click(lambda: self._click_control(detail_control))
            if outcome.kind == "html":
                await self._check_reauthentication()
                raise InvalidDocument("download response was an HTML page")
        async with contextlib.aclosing(self._consume_outcome(outcome)) as stream:
            async for chunk in stream:
                yield chunk

    async def _download_document_impl(
        self, document: PortalDocument
    ) -> AsyncGenerator[bytes, None]:
        if not self._authenticated:
            raise ReauthenticationRequired("portal session is not authenticated")
        handle = self._handles.get(document.remote_id)
        if handle is None:
            raise DocumentUnavailable("document retrieval handle is not available")
        if handle.source == "inbox":
            control = await self._resolve_inbox_attachment(handle)
            async with contextlib.aclosing(
                self._download_from_control(control, allow_detail_page=False)
            ) as stream:
                async for chunk in stream:
                    yield chunk
            return
        if handle.source == "personal_downloads":
            control = await self._resolve_personal_download(handle)
            async with contextlib.aclosing(
                self._download_from_control(control, allow_detail_page=True)
            ) as stream:
                async for chunk in stream:
                    yield chunk
            return
        if handle.source == "disease_aid":
            control = await self._resolve_disease_download(handle)
            async with contextlib.aclosing(
                self._download_from_control(control, allow_detail_page=True)
            ) as stream:
                async for chunk in stream:
                    yield chunk
            return
        if handle.source == "document_center":
            control = await self._resolve_document_center_file(handle)
            async with contextlib.aclosing(
                self._download_from_control(control, allow_detail_page=True)
            ) as stream:
                async for chunk in stream:
                    yield chunk
            return
        raise DocumentUnavailable("document retrieval source is not available")

    # -------------------------------------------------------------- listing

    async def _list_documents_impl(self) -> AsyncIterator[PortalDocument]:
        if not self._authenticated:
            raise ReauthenticationRequired("portal session is not authenticated")
        self._handles.clear()
        self._issues.clear()
        try:
            for source in self._sources:
                if source == "archive":
                    self._issues.append(
                        ListingIssue(source="archive", reason="unverified_path", count=1)
                    )
                    continue
                if source == "inbox":
                    documents = await self._enumerate_inbox()
                elif source == "personal_downloads":
                    documents = await self._enumerate_personal_downloads()
                elif source == "disease_aid":
                    documents = await self._enumerate_disease_aid()
                else:
                    documents = await self._enumerate_document_center()
                for document in documents:
                    yield document
        finally:
            await self._save_storage_state_if_valid()

    def list_documents(self) -> AsyncIterator[PortalDocument]:
        return self._list_documents_impl()

    def download_document(self, document: PortalDocument) -> AsyncIterator[bytes]:
        return self._download_document_impl(document)

    async def close(self) -> None:
        self._handles.clear()
        self._authenticated = False
        try:
            await self._save_storage_state_if_valid()
        finally:
            self._session_valid = False
            await self._stop_browser()
            self._issues.clear()
