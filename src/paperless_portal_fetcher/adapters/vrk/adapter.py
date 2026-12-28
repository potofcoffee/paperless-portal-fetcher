# SPDX-License-Identifier: GPL-3.0-or-later
"""Mein VRK adapter implementing the version-1 adapter contract.

All portal interaction uses the normal UI in an isolated Playwright context.
Credentials and one-time codes are never logged, persisted, command-line
arguments or configuration values. Unattended runs only restore an explicitly
enrolled session; interactive challenges stop with ReauthenticationRequired.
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
from urllib.parse import urlsplit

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

VRK_ORIGIN = "https://www.vrk.de"
PORTAL_ORIGIN = "https://portal.schaden.c.vrk.de"
LOGIN_PATH = "/zugang/anmelden/"
DASHBOARD_PATH = "/mein-vrk/startseite"
MAILBOX_PATH = "/mein-vrk/postfach/"
CLAIMS_OVERVIEW_PATH = "/schadenservice/mein-schadenservice/uebersicht"

_ALLOWED_ORIGINS = frozenset({VRK_ORIGIN, PORTAL_ORIGIN})
_ALLOWED_HOSTS = frozenset({"www.vrk.de", "portal.schaden.c.vrk.de"})
_MAX_PAGES = 100
_MAX_SESSION_BYTES = 1_048_576
_CHUNK_SIZE = 64 * 1024
_SOURCES = ("mailbox", "contracts", "claims")

_LOGIN_PASSWORD_INPUT = 'input[name="password"]'  # noqa: S105 - selector, not a secret
_LOGIN_USERNAME_INPUT = 'input[name="username"]'
_LOGIN_PIN_INPUT = 'input[name="pin"][autocomplete="one-time-code"]'
_MAILBOX_ROW_SELECTOR = "main s-list > s-list-item > button.s-list-item__wrapper"

_SOURCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "sources": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "uniqueItems": True,
            "items": {"type": "string", "enum": list(_SOURCES)},
            "default": list(_SOURCES),
        }
    },
}

NetworkHook = Callable[[Route], Awaitable[None]]


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    collapsed = re.sub(r"\s+", " ", normalized).strip()
    return collapsed.casefold()


@dataclass(frozen=True)
class _RetrievalHandle:
    source: str
    parts: tuple[str, ...]
    file_name: str


@dataclass(frozen=True)
class _MailboxRow:
    paragraphs: tuple[str, ...]
    identity_paragraphs: tuple[str, ...]
    unread: bool
    ambiguous: bool
    reason: str | None


@dataclass(frozen=True)
class _Control:
    label: str
    text: str
    aria: str
    href: str
    tag: str


@dataclass(frozen=True)
class _ContractLink:
    key: tuple[str, ...]
    href: str


@dataclass(frozen=True)
class _ClaimLink:
    key: tuple[str, ...]
    href: str


@dataclass(frozen=True)
class _DownloadOutcome:
    kind: str  # "download" or "response"
    download: Download | None = None
    response: Response | None = None


class VrkAdapter(BaseAdapter):
    """Read-only browser adapter for Mein VRK documents."""

    adapter_id = "vrk"
    contract_version = 1
    description = (
        "Opt-in Mein VRK adapter for existing personal PDFs from mailbox, contracts and claims."
    )
    required_secrets = ("username", "password")
    optional_secrets = ()
    supported_content_types = ("application/pdf",)
    authentication_notes = (
        "Operator-controlled interactive session enrollment through "
        "`paperless-portal-fetcher auth --account ID`. SMS, passkey, CAPTCHA and "
        "other challenges are never bypassed. Unattended runs only restore the "
        "private saved session or raise ReauthenticationRequired. Passkey login is "
        "not automated. Provider access permission and live behavior must be "
        "verified before enabling a source for unattended use."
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
        self._session_file = self._session_dir / "vrk-session.json"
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
        raw = settings.get("sources", _SOURCES)
        if not isinstance(raw, (list, tuple)):
            raise InvalidConfiguration("vrk sources must be a list")
        if not raw or len(raw) > len(_SOURCES):
            raise InvalidConfiguration("vrk sources must contain one to three sources")
        normalized: list[str] = []
        for item in raw:
            if not isinstance(item, str) or item not in _SOURCES:
                raise InvalidConfiguration("vrk sources must be mailbox, contracts or claims")
            if item in normalized:
                raise InvalidConfiguration("vrk sources must be unique")
            normalized.append(item)
        return tuple(source for source in _SOURCES if source in normalized)

    def _prepare_private_storage(self) -> None:
        for directory in (self._session_dir, self._download_dir):
            try:
                lstat = directory.lstat()
            except FileNotFoundError:
                try:
                    directory.mkdir(parents=True, mode=0o700)
                    lstat = directory.lstat()
                except OSError as exc:
                    raise StorageError("VRK private session directory is not writable") from exc
            except OSError as exc:
                raise StorageError("VRK private session directory is not accessible") from exc
            if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
                raise InvalidConfiguration("VRK session directory must be a real private directory")
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                raise StorageError(
                    "VRK session directory permissions could not be secured"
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
        return f"vrk:{namespace}:{digest[:32]}"

    @staticmethod
    def _safe_filename(remote_id: str) -> str:
        namespace, _, digest = remote_id.split(":", 2)
        return f"vrk-{namespace}-{digest[:20]}.pdf"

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
    def _origin_for(url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and parsed.port in (None, 443):
            if parsed.hostname == "www.vrk.de":
                return VRK_ORIGIN
            if parsed.hostname == "portal.schaden.c.vrk.de":
                return PORTAL_ORIGIN
        return ""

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
            context_kwargs: dict[str, Any] = {
                "accept_downloads": True,
                "ignore_https_errors": False,
            }
            if storage_state is not None:
                context_kwargs["storage_state"] = dict(storage_state)
            self._browser_context = await self._browser.new_context(**context_kwargs)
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
            raise ReauthenticationRequired("VRK browser session is not established")
        return self._browser_context

    def _require_page(self) -> Page:
        if self._page is None:
            raise ReauthenticationRequired("VRK browser page is not established")
        return self._page

    def _load_storage_state(self) -> dict[str, object]:
        try:
            lstat = self._session_file.lstat()
        except FileNotFoundError as exc:
            raise ReauthenticationRequired("VRK interactive enrollment is required") from exc
        except OSError as exc:
            raise ReauthenticationRequired("VRK saved session is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
            raise ReauthenticationRequired("VRK saved session is invalid")
        if lstat.st_size <= 0 or lstat.st_size > _MAX_SESSION_BYTES:
            raise ReauthenticationRequired("VRK saved session is invalid")
        try:
            raw = self._session_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ReauthenticationRequired("VRK saved session is invalid") from exc
        if not isinstance(parsed, dict):
            raise ReauthenticationRequired("VRK saved session is invalid")
        if not isinstance(parsed.get("cookies"), list) or not isinstance(
            parsed.get("origins"), list
        ):
            raise ReauthenticationRequired("VRK saved session is invalid")
        return parsed

    async def _save_storage_state(self) -> None:
        context = self._browser_context
        if context is None:
            return
        try:
            state = await context.storage_state()
            payload = json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8")
        except (PlaywrightError, TypeError, ValueError) as exc:
            raise StorageError("VRK session state could not be captured") from exc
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
            raise StorageError("VRK session state could not be saved") from exc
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
            raise ProviderChanged("navigation target is outside approved portal origins")
        page = self._require_page()
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        except PlaywrightTimeoutError as exc:
            raise TransientProviderError("portal page load timed out") from exc
        except PlaywrightError as exc:
            raise ProviderChanged("portal navigation failed") from exc
        await self._ensure_verified_page_location()
        if response is not None:
            if response.status in (401, 403):
                raise ReauthenticationRequired("portal session was rejected")
            if response.status >= 500:
                raise TransientProviderError("portal returned a temporary error")
            if response.status >= 400:
                raise ProviderChanged("portal returned an unexpected response status")
        return response

    async def _ensure_verified_page_location(self) -> None:
        page = self._require_page()
        if not self._is_allowed_url(page.url):
            raise ProviderChanged("portal navigation left approved origins")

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

    async def _challenge_visible(self) -> bool:
        if await self._visible_locator([_LOGIN_PIN_INPUT]) is not None:
            return True
        page = self._require_page()
        for selector in (
            'iframe[title*="captcha" i]',
            'iframe[src*="captcha" i]',
            '[data-testid*="captcha" i]',
            "text=/\\bCAPTCHA\\b/i",
            "text=/Passkey (erforderlich|bestätigen)/i",
            "text=/Mit Passkey anmelden/i",
        ):
            if await self._visible_locator([selector]) is not None:
                return True
        return await self._visible_text_exists(
            page,
            re.compile(r"Sicherheitsüberprüfung|Bestätigung erforderlich|Passkey", re.I),
            limit=10,
        )

    async def _login_form_visible(self) -> bool:
        return (
            await self._visible_locator([_LOGIN_USERNAME_INPUT])
            or await self._visible_locator([_LOGIN_PASSWORD_INPUT])
        ) is not None

    async def _dashboard_visible(self) -> bool:
        page = self._require_page()
        for text in ("Mein Postfach", "Alle Verträge anzeigen", "Abmelden"):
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
        selectors = (
            '[role="alert"]',
            '[aria-live="assertive"]',
            "s-alert",
            ".s-alert",
            '[data-testid*="error" i]',
            ".error-message",
        )
        error_pattern = re.compile(
            r"ungültig|falsch|fehlgeschlagen|nicht korrekt|abgelaufen|invalid|failed",
            re.I,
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
                    text = await item.inner_text()
                except PlaywrightError:
                    continue
                if error_pattern.search(text):
                    return True
        return False

    async def _wait_for_auth_state(self, page: Page) -> str:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if self._browser_context is None:
                raise ReauthenticationRequired("VRK browser session closed")
            if not self._is_allowed_url(page.url):
                raise ProviderChanged("portal navigation left approved origins")
            try:
                if await self._challenge_visible():
                    return "challenge"
                if await self._login_form_visible():
                    return "login"
                if await self._dashboard_visible():
                    return "authenticated"
            except PlaywrightError:
                pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("portal page did not reach a recognized state")

    async def _wait_for_enrollment_state(self) -> str:
        page = self._require_page()
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if not self._is_allowed_url(page.url):
                raise ProviderChanged("portal navigation left approved origins")
            try:
                if await self._error_message_visible():
                    return "error"
                if await self._visible_locator([_LOGIN_PIN_INPUT]) is not None:
                    return "pin"
                if await self._visible_locator([_LOGIN_PASSWORD_INPUT]) is not None:
                    return "password"
                if await self._visible_locator([_LOGIN_USERNAME_INPUT]) is not None:
                    return "username"
                if await self._dashboard_visible():
                    return "authenticated"
                for selector in (
                    'iframe[title*="captcha" i]',
                    'iframe[src*="captcha" i]',
                    "text=/\\bCAPTCHA\\b/i",
                    "text=/Mit Passkey anmelden/i",
                    "text=/Passkey (erforderlich|bestätigen)/i",
                ):
                    if await self._visible_locator([selector]) is not None:
                        return "challenge"
            except PlaywrightError:
                pass
            await asyncio.sleep(0.05)
        raise ProviderChanged("portal login did not reach a recognized step")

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

    async def _click_action_button(self, *, label: str | None = None) -> None:
        page = self._require_page()
        forbidden = (
            "benutzerkonto suchen",
            "registrieren",
            "konto erstellen",
            "passwort vergessen",
            "anfordern",
            "ändern",
            "hochladen",
            "melden",
            "einreichen",
            "senden",
        )
        candidates = page.locator("button[type='submit'], input[type='submit'], button")
        try:
            count = await candidates.count()
        except PlaywrightError as exc:
            raise ProviderChanged("portal action controls could not be inspected") from exc
        for index in range(min(count, 40)):
            candidate = candidates.nth(index)
            try:
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                text = await candidate.inner_text()
                value = await candidate.get_attribute("value")
                aria = await candidate.get_attribute("aria-label")
                combined = _normalize_text(
                    " ".join(part for part in (text, value or "", aria or "") if part)
                )
            except PlaywrightError:
                continue
            if not combined:
                continue
            if any(term in combined for term in forbidden):
                continue
            if label is not None and _normalize_text(label) not in combined:
                continue
            try:
                await candidate.click(timeout=self._timeout_ms)
            except PlaywrightTimeoutError as exc:
                raise TransientProviderError("portal action timed out") from exc
            except PlaywrightError as exc:
                raise ProviderChanged("portal action control was not actionable") from exc
            await self._ensure_verified_page_location()
            return
        raise ProviderChanged("expected portal action control is missing")

    async def _fill_input(self, selector: str, value: str) -> None:
        locator = await self._find_visible_input(selector)
        try:
            await locator.fill(value, timeout=self._timeout_ms)
        except PlaywrightError as exc:
            raise ProviderChanged("login input could not be filled") from exc

    async def enroll_interactive(self, interaction: EnrollmentInteraction) -> None:
        """Explicit authentication-only enrollment; never enumerates or downloads."""

        self._issues = []
        self._handles = {}
        username = self.context.secrets["username"]
        password = self.context.secrets["password"]
        await self._start_browser(storage_state=None)
        try:
            await self._goto(f"{VRK_ORIGIN}{LOGIN_PATH}")
            state = await self._wait_for_enrollment_state()
            if state == "authenticated":
                self._session_valid = True
                await self._save_storage_state()
                return
            if state == "challenge":
                raise ReauthenticationRequired(
                    "interactive challenge or passkey approval is required"
                )
            if state != "username":
                raise ProviderChanged("expected username login step is missing")
            await self._fill_input(_LOGIN_USERNAME_INPUT, username)
            await self._click_action_button(label="Weiter")
            state = await self._wait_for_enrollment_state()
            if state == "error":
                raise AuthenticationFailed("portal rejected the supplied credentials")
            if state == "challenge":
                raise ReauthenticationRequired(
                    "interactive challenge or passkey approval is required"
                )
            if state == "password":
                await self._fill_input(_LOGIN_PASSWORD_INPUT, password)
                await self._click_action_button(label="Weiter")
                state = await self._wait_for_enrollment_state()
                if state == "error":
                    raise AuthenticationFailed("portal rejected the supplied credentials")
                if state == "challenge":
                    raise ReauthenticationRequired(
                        "interactive challenge or passkey approval is required"
                    )
            if state == "pin":
                checkbox = self._require_page().locator("input[type='checkbox']")
                try:
                    checkbox_count = await checkbox.count()
                except PlaywrightError as exc:
                    raise ProviderChanged("confirmation form could not be inspected") from exc
                visible_boxes: list[Locator] = []
                for index in range(min(checkbox_count, 10)):
                    box = checkbox.nth(index)
                    try:
                        if await box.is_visible():
                            visible_boxes.append(box)
                    except PlaywrightError:
                        continue
                if visible_boxes:
                    confirmed = await interaction.confirm(
                        "The portal offers a device trust checkbox. Enable it for this "
                        "isolated profile only after verifying the provider wording and "
                        "trust scope. Leave it unchanged unless explicitly intended."
                    )
                    if confirmed:
                        if len(visible_boxes) != 1:
                            raise ProviderChanged(
                                "device trust control is ambiguous and was left unchanged"
                            )
                        try:
                            await visible_boxes[0].check(timeout=self._timeout_ms)
                        except PlaywrightError as exc:
                            raise ProviderChanged(
                                "device trust control could not be selected safely"
                            ) from exc
                code = await interaction.request_secret(
                    "Enter the VRK SMS confirmation code (not stored or logged):"
                )
                code = code.strip()
                if not code:
                    raise AuthenticationFailed("confirmation code was empty")
                await self._fill_input(_LOGIN_PIN_INPUT, code)
                await self._click_action_button(label="Jetzt bestätigen")
                state = await self._wait_for_enrollment_state()
                if state == "error":
                    raise AuthenticationFailed("portal rejected the confirmation code")
                if state == "challenge":
                    raise ReauthenticationRequired(
                        "interactive challenge or passkey approval is required"
                    )
            if state != "authenticated":
                raise ReauthenticationRequired("authenticated VRK session could not be verified")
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
            await self._goto(f"{VRK_ORIGIN}{LOGIN_PATH}")
            state = await self._wait_for_auth_state(page)
            if state != "authenticated":
                if state == "challenge":
                    raise ReauthenticationRequired("VRK requires operator reauthentication")
                await self._goto(f"{VRK_ORIGIN}{DASHBOARD_PATH}")
                state = await self._wait_for_auth_state(page)
                if state != "authenticated":
                    raise ReauthenticationRequired("VRK saved session is no longer valid")
            self._authenticated = True
            self._session_valid = True
            await self._save_storage_state()
        except BaseException:
            await self._stop_browser()
            raise

    async def _open_dashboard(self) -> Page:
        page = self._require_page()
        await self._goto(f"{VRK_ORIGIN}{DASHBOARD_PATH}")
        state = await self._wait_for_auth_state(page)
        if state == "challenge":
            raise ReauthenticationRequired("VRK requires operator reauthentication")
        if state != "authenticated":
            raise ReauthenticationRequired("VRK session is not authenticated")
        return page

    async def _find_visible_by_pattern(
        self, scope: Page | Locator, pattern: re.Pattern[str], *, limit: int = 50
    ) -> Locator | None:
        locator = scope.locator("button, a, [role='button'], [role='link']")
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
            if pattern.search(text):
                return candidate
        return None

    async def _open_mailbox(self) -> Page:
        page = await self._open_dashboard()
        control = await self._find_visible_by_pattern(page, re.compile(r"Mein Postfach", re.I))
        if control is None:
            raise ProviderChanged("Mein Postfach navigation is missing")
        await self._click_control(control)
        await self._wait_page_path(MAILBOX_PATH, "mailbox")
        page = self._require_page()
        await self._wait_mailbox_ready(page)
        return page

    async def _click_control(self, control: Locator) -> None:
        try:
            if not await control.is_visible() or not await control.is_enabled():
                raise ProviderChanged("portal control is not actionable")
            await control.click(timeout=self._timeout_ms)
        except PlaywrightTimeoutError as exc:
            raise TransientProviderError("portal action timed out") from exc
        except PlaywrightError as exc:
            raise ProviderChanged("portal control could not be clicked") from exc
        await self._ensure_verified_page_location()

    async def _wait_page_path(self, expected_path: str, label: str) -> None:
        page = self._require_page()
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_page_location()
            parsed = urlsplit(page.url)
            if parsed.path.startswith(expected_path):
                return
            try:
                if await self._login_form_visible() or await self._challenge_visible():
                    raise ReauthenticationRequired("portal session requires reauthentication")
            except PlaywrightError:
                pass
            await asyncio.sleep(0.05)
        raise ProviderChanged(f"portal did not reach expected {label} page")

    def _classify_mailbox_row(self, raw: object) -> _MailboxRow:
        if not isinstance(raw, dict):
            return _MailboxRow(
                paragraphs=(),
                identity_paragraphs=(),
                unread=False,
                ambiguous=True,
                reason="ambiguous_row",
            )
        paragraphs_raw = raw.get("paragraphs")
        paragraphs: list[str] = []
        if isinstance(paragraphs_raw, list):
            for item in paragraphs_raw:
                if isinstance(item, str):
                    normalized = re.sub(r"\s+", " ", item).strip()
                    if normalized:
                        paragraphs.append(normalized)
        identity_paragraphs = tuple(
            paragraph
            for paragraph in paragraphs
            if _normalize_text(paragraph) not in {"ungelesen", "gelesen"}
        )
        badge = raw.get("badge") is True
        bold = raw.get("bold") is True
        explicit_unread = raw.get("explicitUnread") is True
        explicit_read = raw.get("explicitRead") is True
        unread_indicator = badge or bold or explicit_unread
        if unread_indicator and explicit_read:
            return _MailboxRow(
                paragraphs=tuple(paragraphs),
                identity_paragraphs=tuple(_normalize_text(part) for part in identity_paragraphs),
                unread=False,
                ambiguous=True,
                reason="ambiguous_row",
            )
        if unread_indicator:
            return _MailboxRow(
                paragraphs=tuple(paragraphs),
                identity_paragraphs=tuple(_normalize_text(part) for part in identity_paragraphs),
                unread=True,
                ambiguous=False,
                reason="unread",
            )
        if len(identity_paragraphs) < 2:
            return _MailboxRow(
                paragraphs=tuple(paragraphs),
                identity_paragraphs=tuple(_normalize_text(part) for part in identity_paragraphs),
                unread=False,
                ambiguous=True,
                reason="ambiguous_row",
            )
        return _MailboxRow(
            paragraphs=tuple(paragraphs),
            identity_paragraphs=tuple(_normalize_text(part) for part in identity_paragraphs),
            unread=False,
            ambiguous=False,
            reason=None,
        )

    async def _mailbox_rows(self, page: Page) -> list[tuple[Locator, _MailboxRow]]:
        rows_locator = page.locator(_MAILBOX_ROW_SELECTOR)
        try:
            count = await rows_locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("mailbox rows could not be inspected") from exc
        result: list[tuple[Locator, _MailboxRow]] = []
        script = """
        el => {
          const paragraphs = Array.from(el.querySelectorAll('p'))
            .map(p => (p.innerText || '').trim())
            .filter(Boolean);
          const container = el.closest('s-list-item') || el;
          const badge = !!container.querySelector('s-badge, .s-badge');
          let bold = false;
          const nodes = [container, ...container.querySelectorAll('p, span, strong, b')];
          for (const node of nodes) {
            if (node.querySelector && node.querySelector('strong, b')) {
              bold = true;
              break;
            }
            const weight = parseInt(getComputedStyle(node).fontWeight || '400', 10);
            if (!Number.isNaN(weight) && weight >= 600) {
              bold = true;
              break;
            }
          }
          const text = (container.innerText || '').toLowerCase();
          const aria = (
            (container.getAttribute('aria-label') || '') + ' ' +
            (container.querySelector('[aria-label]')?.getAttribute('aria-label') || '')
          ).toLowerCase();
          const explicitUnread = /(^|[^a-zäöüß])ungelesen([^a-zäöüß]|$)/.test(text) ||
            /(^|[^a-zäöüß])ungelesen([^a-zäöüß]|$)/.test(aria);
          const explicitRead = /(^|[^a-zäöüß])gelesen([^a-zäöüß]|$)/.test(text) ||
            /(^|[^a-zäöüß])gelesen([^a-zäöüß]|$)/.test(aria);
          return { paragraphs, badge, bold, explicitUnread, explicitRead };
        }
        """
        for index in range(min(count, 2000)):
            row = rows_locator.nth(index)
            try:
                if not await row.is_visible():
                    continue
                raw = await row.evaluate(script)
            except PlaywrightError:
                continue
            result.append((row, self._classify_mailbox_row(raw)))
        return result

    async def _mailbox_empty_state(self, page: Page) -> bool:
        scope = page.locator("main")
        try:
            if await scope.count() == 0:
                scope = page.locator("body")
        except PlaywrightError:
            scope = page.locator("body")
        return await self._visible_text_exists(
            scope,
            re.compile(
                r"Keine (Dokumente|Nachrichten|Einträge)|Postfach ist leer|"
                r"keine ungelesenen Dokumente",
                re.I,
            ),
        )

    async def _wait_mailbox_ready(self, page: Page) -> list[tuple[Locator, _MailboxRow]]:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_page_location()
            if await self._challenge_visible() or await self._login_form_visible():
                raise ReauthenticationRequired("portal session requires reauthentication")
            rows = await self._mailbox_rows(page)
            if rows:
                return rows
            if await self._mailbox_empty_state(page):
                return []
            await asyncio.sleep(0.05)
        raise ProviderChanged("mailbox listing did not become ready")

    async def _mailbox_older_control(self, page: Page) -> Locator | None:
        return await self._find_visible_by_pattern(
            page,
            re.compile(r"Ältere Dokumente anzeigen|Weitere Dokumente anzeigen|Mehr laden", re.I),
        )

    async def _collect_mailbox(self, page: Page) -> list[tuple[Locator, _MailboxRow]]:
        collected: list[tuple[Locator, _MailboxRow]] = []
        seen_keys: set[tuple[str, ...]] = set()
        previous_signature: tuple[tuple[str, ...], ...] | None = None
        for _iteration in range(_MAX_PAGES):
            rows = await self._wait_mailbox_ready(page)
            if not rows:
                return collected
            keys: list[tuple[str, ...]] = []
            for _locator, row in rows:
                key = row.identity_paragraphs
                if not key:
                    key = (_normalize_text(" ".join(row.paragraphs)),)
                if key in keys:
                    raise ProviderChanged("mailbox listing contains duplicate document identity")
                keys.append(key)
            signature = tuple(sorted(keys))
            if signature == previous_signature and previous_signature is not None:
                raise ProviderChanged("mailbox pagination repeated the same page")
            previous_signature = signature
            previous_count = len(collected)
            new_count = 0
            for locator, row in rows:
                key = row.identity_paragraphs
                if not key:
                    key = (_normalize_text(" ".join(row.paragraphs)),)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                collected.append((locator, row))
                new_count += 1
            if new_count == 0 and len(collected) > previous_count:
                raise ProviderChanged("mailbox pagination did not add unique documents")
            older = await self._mailbox_older_control(page)
            if older is None:
                return collected
            try:
                if not await older.is_enabled():
                    return collected
            except PlaywrightError:
                return collected
            before = len(rows)
            await self._click_control(older)
            deadline = time.monotonic() + self._timeout_seconds
            grew = False
            while time.monotonic() < deadline:
                current_rows = await self._mailbox_rows(page)
                if len(current_rows) > before:
                    grew = True
                    break
                newer = await self._mailbox_older_control(page)
                if newer is None:
                    grew = True
                    break
                try:
                    if not await newer.is_enabled():
                        grew = True
                        break
                except PlaywrightError:
                    grew = True
                    break
                await asyncio.sleep(0.05)
            if not grew:
                raise ProviderChanged("older document navigation did not load more rows")
        raise ProviderChanged("mailbox pagination exceeded the page limit")

    def _record_mailbox_issue(self, counts: dict[str, int], reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    async def _enumerate_mailbox_documents(self) -> list[PortalDocument]:
        page = await self._open_mailbox()
        rows = await self._collect_mailbox(page)
        documents: list[PortalDocument] = []
        seen_ids: set[str] = set()
        deferred: dict[str, int] = {}
        for _locator, row in rows:
            if row.unread or row.ambiguous:
                self._record_mailbox_issue(deferred, row.reason or "ambiguous_row")
                continue
            identity_parts = row.identity_paragraphs
            if len(identity_parts) < 2:
                self._record_mailbox_issue(deferred, "ambiguous_row")
                continue
            remote_id = self._opaque_id("mailbox", identity_parts)
            if remote_id in seen_ids:
                raise ProviderChanged("mailbox document identity collision")
            seen_ids.add(remote_id)
            self._handles[remote_id] = _RetrievalHandle(
                source="mailbox",
                parts=identity_parts,
                file_name=self._safe_filename(remote_id),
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
            self._issues.append(ListingIssue(source="mailbox", reason=reason, count=count))
        return documents

    async def _open_contracts_list(self) -> Page:
        page = await self._open_dashboard()
        expand = await self._find_visible_by_pattern(
            page, re.compile(r"Alle Verträge anzeigen", re.I)
        )
        if expand is not None:
            await self._click_control(expand)
            deadline = time.monotonic() + self._timeout_seconds
            while time.monotonic() < deadline:
                if await self._contract_links(page):
                    break
                await asyncio.sleep(0.05)
        return page

    async def _contract_links_from_page(self, page: Page) -> list[_ContractLink]:
        locator = page.locator("a, button")
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("contract list could not be inspected") from exc
        links: list[_ContractLink] = []
        for index in range(min(count, 200)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text() or "").strip()
                if not re.search(r"Vertrag anzeigen", text, re.I):
                    continue
                raw = await item.evaluate(
                    """
                    el => {
                      const linkText = (el.innerText || '').trim();
                      let node = el.parentElement;
                      let best = null;
                      while (node && node !== document.body) {
                        const text = (node.innerText || '').trim();
                        if (text.length > linkText.length + 1) {
                          best = node;
                          if (node.matches('li, article, section, [role="listitem"], .card')) break;
                        }
                        node = node.parentElement;
                      }
                      return {
                        containerText: best ? (best.innerText || '') : '',
                        href: el.getAttribute('href') || ''
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            if not isinstance(raw, dict):
                continue
            container_text = str(raw.get("containerText") or "")
            href = str(raw.get("href") or "")
            cleaned_lines = [
                _normalize_text(line)
                for line in container_text.splitlines()
                if _normalize_text(line) and _normalize_text(line) != "vertrag anzeigen"
            ]
            if not cleaned_lines:
                raise ProviderChanged("contract identity metadata is missing")
            path = urlsplit(href).path if href else ""
            key = tuple(cleaned_lines + ([path] if path else []))
            links.append(_ContractLink(key=key, href=href))
        return links

    async def _contract_links(self, page: Page) -> list[_ContractLink]:
        links = await self._contract_links_from_page(page)
        if not links:
            if await self._visible_text_exists(
                page,
                re.compile(r"Keine Verträge|Keine Vertragsdaten", re.I),
                limit=10,
            ):
                return []
            await self._wait_maybe_loading(page)
            links = await self._contract_links_from_page(page)
            if not links and not await self._visible_text_exists(
                page, re.compile(r"Keine Verträge|Keine Vertragsdaten", re.I), limit=10
            ):
                raise ProviderChanged("contract list is missing")
        return links

    async def _wait_maybe_loading(self, page: Page) -> None:
        deadline = time.monotonic() + min(2.0, self._timeout_seconds)
        while time.monotonic() < deadline:
            try:
                loading = page.locator(
                    '[aria-busy="true"], .s-spinner, .spinner, [data-loading="true"]'
                )
                count = await loading.count()
                visible = False
                for index in range(min(count, 5)):
                    if await loading.nth(index).is_visible():
                        visible = True
                        break
                if not visible:
                    await asyncio.sleep(0.05)
                    return
            except PlaywrightError:
                return
            await asyncio.sleep(0.05)

    async def _find_contract_link(self, page: Page, key: tuple[str, ...]) -> Locator | None:
        links_locator = page.locator("a, button")
        try:
            count = await links_locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("contract list could not be inspected") from exc
        matches: list[Locator] = []
        for index in range(min(count, 200)):
            item = links_locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text() or "").strip()
                if not re.search(r"Vertrag anzeigen", text, re.I):
                    continue
                raw = await item.evaluate(
                    """
                    el => {
                      const linkText = (el.innerText || '').trim();
                      let node = el.parentElement;
                      let best = null;
                      while (node && node !== document.body) {
                        const text = (node.innerText || '').trim();
                        if (text.length > linkText.length + 1) {
                          best = node;
                          if (node.matches('li, article, section, [role="listitem"], .card')) break;
                        }
                        node = node.parentElement;
                      }
                      return {
                        containerText: best ? (best.innerText || '') : '',
                        href: el.getAttribute('href') || ''
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            if not isinstance(raw, dict):
                continue
            container_text = str(raw.get("containerText") or "")
            href = str(raw.get("href") or "")
            cleaned_lines = [
                _normalize_text(line)
                for line in container_text.splitlines()
                if _normalize_text(line) and _normalize_text(line) != "vertrag anzeigen"
            ]
            path = urlsplit(href).path if href else ""
            candidate_key = tuple(cleaned_lines + ([path] if path else []))
            if candidate_key == key:
                matches.append(item)
        if not matches:
            return None
        if len(matches) > 1:
            raise ProviderChanged("contract identity is ambiguous")
        return matches[0]

    async def _select_documents_tab(self, page: Page) -> None:
        tab: Locator | None = None
        try:
            tab_candidates = page.get_by_role("tab", name=re.compile(r"^\s*Dokumente\s*$", re.I))
            count = await tab_candidates.count()
            for index in range(min(count, 10)):
                candidate = tab_candidates.nth(index)
                if await candidate.is_visible():
                    tab = candidate
                    break
        except PlaywrightError:
            tab = None
        if tab is None:
            controls = page.locator("button, a, [role='tab']")
            try:
                count = await controls.count()
            except PlaywrightError as exc:
                raise ProviderChanged("document tab could not be inspected") from exc
            for index in range(min(count, 50)):
                candidate = controls.nth(index)
                try:
                    if not await candidate.is_visible():
                        continue
                    text = (await candidate.inner_text() or "").strip()
                    if _normalize_text(text) == "dokumente":
                        tab = candidate
                        break
                except PlaywrightError:
                    continue
        if tab is None:
            raise ProviderChanged("document tab is missing")
        await self._click_control(tab)
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            try:
                selected = await tab.get_attribute("aria-selected")
                pressed = await tab.get_attribute("aria-pressed")
                current = await tab.get_attribute("aria-current")
                classes = (await tab.get_attribute("class") or "").lower()
                if selected == "true" or pressed == "true" or current in {"page", "true"}:
                    return
                if (
                    selected is None
                    and pressed is None
                    and current is None
                    and any(token in classes for token in ("selected", "active", "current"))
                ):
                    return
            except PlaywrightError:
                wait_state = await self._wait_for_auth_state(page)
                if wait_state in {"login", "challenge"}:
                    raise ReauthenticationRequired(
                        "portal session requires reauthentication"
                    ) from None
            await asyncio.sleep(0.05)
        raise ProviderChanged("document tab did not become selected")

    async def _find_labeled_scope(
        self, page: Page, label_pattern: re.Pattern[str]
    ) -> Locator | None:
        scopes = page.locator("section, article, [role='tabpanel']")
        try:
            count = await scopes.count()
        except PlaywrightError:
            return None
        best: tuple[int, Locator] | None = None
        for index in range(min(count, 100)):
            candidate = scopes.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                text = await candidate.inner_text()
            except PlaywrightError:
                continue
            if label_pattern.search(text):
                length = len(text)
                if best is None or length < best[0]:
                    best = (length, candidate)
        return best[1] if best is not None else None

    async def _collect_controls(self, scope: Locator) -> list[tuple[Locator, _Control]]:
        locator = scope.locator("button, a")
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("document controls could not be inspected") from exc
        result: list[tuple[Locator, _Control]] = []
        for index in range(min(count, 1000)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = re.sub(r"\s+", " ", await item.inner_text()).strip()
                aria = (await item.get_attribute("aria-label") or "").strip()
                title = (await item.get_attribute("title") or "").strip()
                href = await item.get_attribute("href") or ""
                tag = (await item.evaluate("el => el.tagName.toLowerCase()") or "").lower()
            except PlaywrightError:
                continue
            combined = " ".join(part for part in (text, aria, title) if part)
            if not combined:
                continue
            label = _normalize_text(combined)
            result.append(
                (
                    item,
                    _Control(
                        label=label,
                        text=text,
                        aria=aria,
                        href=href,
                        tag=str(tag),
                    ),
                )
            )
        return result

    @staticmethod
    def _is_excluded_control(label: str) -> bool:
        excluded = (
            "bedingungen",
            "ratgeber",
            "formular",
            "formulare",
            "service",
            "anfordern",
            "bescheinigung",
            "übersicht",
            "uebersicht",
            "hochladen",
            "hochfaden",
            "melden",
            "nachricht",
            "einreichen",
            "ändern",
            "aendern",
            "widerrufen",
            "kündigen",
            "kuendigen",
        )
        return any(term in label for term in excluded)

    async def _expand_older_documents(self, page: Page, scope: Locator) -> None:
        for _iteration in range(_MAX_PAGES):
            older = await self._find_visible_by_pattern(
                scope,
                re.compile(
                    r"Ältere Dokumente anzeigen|Weitere Dokumente anzeigen|Mehr laden",
                    re.I,
                ),
            )
            if older is None:
                return
            try:
                if not await older.is_enabled():
                    return
            except PlaywrightError:
                return
            before = len(await self._collect_controls(scope))
            await self._click_control(older)
            deadline = time.monotonic() + self._timeout_seconds
            grew = False
            while time.monotonic() < deadline:
                current_scope = await self._find_labeled_scope(
                    page, re.compile(r"Ihre Dokumente|Dokumente zum Schaden", re.I)
                )
                if current_scope is None:
                    current_scope = scope
                current_count = len(await self._collect_controls(current_scope))
                if current_count > before:
                    grew = True
                    break
                newer = await self._find_visible_by_pattern(
                    current_scope,
                    re.compile(
                        r"Ältere Dokumente anzeigen|Weitere Dokumente anzeigen|Mehr laden",
                        re.I,
                    ),
                )
                if newer is None:
                    grew = True
                    break
                try:
                    if not await newer.is_enabled():
                        grew = True
                        break
                except PlaywrightError:
                    grew = True
                    break
                await asyncio.sleep(0.05)
            if not grew:
                raise ProviderChanged("older document navigation did not load more controls")
        raise ProviderChanged("older document navigation exceeded the page limit")

    async def _enumerate_contract_documents(self) -> list[PortalDocument]:
        page = await self._open_contracts_list()
        contract_links = await self._contract_links(page)
        documents: list[PortalDocument] = []
        seen_ids: set[str] = set()
        for link_key in [link.key for link in contract_links]:
            list_page = await self._open_contracts_list()
            contract_link = await self._find_contract_link(list_page, link_key)
            if contract_link is None:
                raise ProviderChanged("contract link disappeared during enumeration")
            await self._click_control(contract_link)
            page = self._require_page()
            await self._select_documents_tab(page)
            scope = await self._find_labeled_scope(page, re.compile(r"Ihre Dokumente", re.I))
            if scope is None:
                raise ProviderChanged("Ihre Dokumente section is missing")
            await self._expand_older_documents(page, scope)
            scope = await self._find_labeled_scope(page, re.compile(r"Ihre Dokumente", re.I))
            if scope is None:
                raise ProviderChanged("Ihre Dokumente section disappeared")
            for _locator, control in await self._collect_controls(scope):
                if self._is_excluded_control(control.label):
                    continue
                has_date = re.search(
                    r"\b\d{1,2}\.\d{1,2}\.\d{4}\b|\b\d{4}-\d{2}-\d{2}\b",
                    control.text or control.aria or control.label,
                )
                if not has_date:
                    continue
                identity_key = (*link_key, control.label)
                remote_id = self._opaque_id("contract", identity_key)
                if remote_id in seen_ids:
                    raise ProviderChanged("contract document identity collision")
                seen_ids.add(remote_id)
                self._handles[remote_id] = _RetrievalHandle(
                    source="contracts",
                    parts=identity_key,
                    file_name=self._safe_filename(remote_id),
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
        return documents

    async def _open_claims_overview(self) -> Page:
        page = await self._open_mailbox()
        link = await self._find_visible_by_pattern(page, re.compile(r"Zu den Schadendetails", re.I))
        if link is None:
            raise ProviderChanged("Zu den Schadendetails link is missing from the mailbox")
        await self._click_control(link)
        page = self._require_page()
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            await self._ensure_verified_page_location()
            parsed = urlsplit(page.url)
            if self._origin_for(page.url) == PORTAL_ORIGIN and parsed.path.startswith(
                CLAIMS_OVERVIEW_PATH
            ):
                break
            if await self._login_form_visible() or await self._challenge_visible():
                raise ReauthenticationRequired("claims portal requires reauthentication")
            await asyncio.sleep(0.05)
        else:
            raise ProviderChanged("claims overview did not open")
        expand = await self._find_visible_by_pattern(
            page, re.compile(r"Alle Schadenvorgänge anzeigen|Alle Schadenfaelle anzeigen", re.I)
        )
        if expand is not None:
            await self._click_control(expand)
            await self._wait_maybe_loading(page)
        return page

    async def _claim_links_from_page(self, page: Page) -> list[_ClaimLink]:
        locator = page.locator("a, button")
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("claims overview could not be inspected") from exc
        links: list[_ClaimLink] = []
        for index in range(min(count, 200)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text() or "").strip()
                if not re.search(r"Details anzeigen", text, re.I):
                    continue
                raw = await item.evaluate(
                    """
                    el => {
                      const linkText = (el.innerText || '').trim();
                      let node = el.parentElement;
                      let best = null;
                      while (node && node !== document.body) {
                        const text = (node.innerText || '').trim();
                        if (text.length > linkText.length + 1) {
                          best = node;
                          if (node.matches('li, article, section, [role="listitem"], .card')) break;
                        }
                        node = node.parentElement;
                      }
                      return {
                        containerText: best ? (best.innerText || '') : '',
                        href: el.getAttribute('href') || ''
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            if not isinstance(raw, dict):
                continue
            container_text = str(raw.get("containerText") or "")
            href = str(raw.get("href") or "")
            lines = [
                _normalize_text(line)
                for line in container_text.splitlines()
                if _normalize_text(line) and _normalize_text(line) != "details anzeigen"
            ]
            if not lines:
                raise ProviderChanged("claim case identity metadata is missing")
            path = urlsplit(href).path if href else ""
            key = tuple(lines + ([path] if path else []))
            links.append(_ClaimLink(key=key, href=href))
        return links

    async def _claim_links(self, page: Page) -> list[_ClaimLink]:
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            links = await self._claim_links_from_page(page)
            if links:
                return links
            if await self._visible_text_exists(
                page,
                re.compile(
                    r"Keine Schadenfälle|Keine Schadenfaelle|Keine Vorgänge|Keine Vorgaenge", re.I
                ),
                limit=10,
            ):
                return []
            await asyncio.sleep(0.05)
        raise ProviderChanged("claims overview did not reach a recognized state")

    async def _find_claim_link(self, page: Page, key: tuple[str, ...]) -> Locator | None:
        locator = page.locator("a, button")
        try:
            count = await locator.count()
        except PlaywrightError as exc:
            raise ProviderChanged("claims overview could not be inspected") from exc
        matches: list[Locator] = []
        for index in range(min(count, 200)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                text = (await item.inner_text() or "").strip()
                if not re.search(r"Details anzeigen", text, re.I):
                    continue
                raw = await item.evaluate(
                    """
                    el => {
                      const linkText = (el.innerText || '').trim();
                      let node = el.parentElement;
                      let best = null;
                      while (node && node !== document.body) {
                        const text = (node.innerText || '').trim();
                        if (text.length > linkText.length + 1) {
                          best = node;
                          if (node.matches('li, article, section, [role="listitem"], .card')) break;
                        }
                        node = node.parentElement;
                      }
                      return {
                        containerText: best ? (best.innerText || '') : '',
                        href: el.getAttribute('href') || ''
                      };
                    }
                    """
                )
            except PlaywrightError:
                continue
            if not isinstance(raw, dict):
                continue
            container_text = str(raw.get("containerText") or "")
            href = str(raw.get("href") or "")
            lines = [
                _normalize_text(line)
                for line in container_text.splitlines()
                if _normalize_text(line) and _normalize_text(line) != "details anzeigen"
            ]
            path = urlsplit(href).path if href else ""
            candidate_key = tuple(lines + ([path] if path else []))
            if candidate_key == key:
                matches.append(item)
        if not matches:
            return None
        if len(matches) > 1:
            raise ProviderChanged("claim case identity is ambiguous")
        return matches[0]

    async def _claims_documents_scope(self, page: Page) -> Locator | None:
        return await self._find_labeled_scope(page, re.compile(r"Dokumente zum Schaden", re.I))

    async def _enumerate_claim_documents(self) -> list[PortalDocument]:
        page = await self._open_claims_overview()
        case_links = await self._claim_links(page)
        documents: list[PortalDocument] = []
        seen_ids: set[str] = set()
        for case_key in [link.key for link in case_links]:
            overview = await self._open_claims_overview()
            case_link = await self._find_claim_link(overview, case_key)
            if case_link is None:
                raise ProviderChanged("claim case link disappeared during enumeration")
            await self._click_control(case_link)
            page = self._require_page()
            await self._select_documents_tab(page)
            scope = await self._claims_documents_scope(page)
            if scope is None:
                raise ProviderChanged("Dokumente zum Schaden section is missing")
            if await self._visible_text_exists(
                scope, re.compile(r"Keine Dokumente", re.I), limit=10
            ):
                continue
            await self._expand_older_documents(page, scope)
            scope = await self._claims_documents_scope(page)
            if scope is None:
                raise ProviderChanged("Dokumente zum Schaden section disappeared")
            for _locator, control in await self._collect_controls(scope):
                if self._is_excluded_control(control.label):
                    continue
                if "herunterladen" not in control.label:
                    continue
                identity_key = (*case_key, control.label)
                remote_id = self._opaque_id("claim", identity_key)
                if remote_id in seen_ids:
                    raise ProviderChanged("claim document identity collision")
                seen_ids.add(remote_id)
                self._handles[remote_id] = _RetrievalHandle(
                    source="claims",
                    parts=identity_key,
                    file_name=self._safe_filename(remote_id),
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
        return documents

    async def _list_documents_impl(self) -> AsyncIterator[PortalDocument]:
        if not self._authenticated:
            raise ReauthenticationRequired("VRK session is not authenticated")
        self._handles.clear()
        self._issues.clear()
        try:
            for source in self._sources:
                if source == "mailbox":
                    documents = await self._enumerate_mailbox_documents()
                elif source == "contracts":
                    documents = await self._enumerate_contract_documents()
                else:
                    documents = await self._enumerate_claim_documents()
                for document in documents:
                    yield document
        finally:
            await self._save_storage_state_if_valid()

    def list_documents(self) -> AsyncIterator[PortalDocument]:
        return self._list_documents_impl()

    async def _save_storage_state_if_valid(self) -> None:
        if self._session_valid and self._browser_context is not None:
            with contextlib.suppress(FetcherError):
                await self._save_storage_state()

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

    async def _capture_click_download(
        self, click: Callable[[], Awaitable[None]]
    ) -> AsyncGenerator[bytes, None]:
        page = self._require_page()
        context = self._require_context()
        loop = asyncio.get_running_loop()
        download_future: asyncio.Future[Download] = loop.create_future()
        responses: list[Response] = []
        popup_pages: list[Page] = []

        def on_download(download: Download) -> None:
            if not download_future.done():
                download_future.set_result(download)

        def on_response(response: Response) -> None:
            try:
                request = response.request
                resource_type = request.resource_type
            except PlaywrightError:
                return
            if resource_type not in {"document", "xhr", "fetch", "other"}:
                return
            if request.method not in {"GET", "POST"}:
                return
            responses.append(response)

        def on_page(new_page: Page) -> None:
            popup_pages.append(new_page)
            new_page.on("response", on_response)

        page.on("download", on_download)
        context.on("page", on_page)
        page.on("response", on_response)
        temp_path: Path | None = None
        try:
            await click()
            deadline = time.monotonic() + self._timeout_seconds
            outcome: _DownloadOutcome | None = None
            while time.monotonic() < deadline:
                if download_future.done():
                    outcome = _DownloadOutcome(kind="download", download=download_future.result())
                    break
                if responses:
                    response = responses[-1]
                    content_type = (response.headers.get("content-type") or "").lower()
                    disposition = (response.headers.get("content-disposition") or "").lower()
                    if "attachment" not in disposition and (
                        "pdf" in content_type or response.request.resource_type == "document"
                    ):
                        outcome = _DownloadOutcome(kind="response", response=response)
                        break
                if not self._is_allowed_url(page.url):
                    raise ProviderChanged("download navigation left approved origins")
                if await self._login_form_visible() or await self._challenge_visible():
                    raise ReauthenticationRequired("portal session requires reauthentication")
                await asyncio.sleep(0.02)
            if outcome is None:
                state = await self._wait_for_auth_state(page)
                if state in {"login", "challenge"}:
                    raise ReauthenticationRequired("portal session requires reauthentication")
                if responses:
                    outcome = _DownloadOutcome(kind="response", response=responses[-1])
                else:
                    raise DocumentUnavailable("document download did not produce a response")
            if outcome.kind == "download":
                assert outcome.download is not None
                download = outcome.download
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

            assert outcome.response is not None
            response = outcome.response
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
                state = await self._wait_for_auth_state(page)
                if state in {"login", "challenge"}:
                    raise ReauthenticationRequired("portal session requires reauthentication")
                raise InvalidDocument("download response was an HTML page")
            if not (
                "pdf" in content_type
                or "octet-stream" in content_type
                or "attachment" in disposition
            ):
                raise InvalidDocument("download response has an unsupported content type")
            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > self._max_bytes:
                        raise InvalidDocument("document exceeds configured maximum size")
                except ValueError:
                    pass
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
            with contextlib.suppress(Exception):
                page.remove_listener("download", on_download)
            with contextlib.suppress(Exception):
                page.remove_listener("response", on_response)
            with contextlib.suppress(Exception):
                context.remove_listener("page", on_page)
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()

    async def _resolve_mailbox_download(self, handle: _RetrievalHandle) -> Locator:
        page = await self._open_mailbox()
        for _iteration in range(_MAX_PAGES):
            rows = await self._wait_mailbox_ready(page)
            matches: list[Locator] = []
            for locator, row in rows:
                if row.identity_paragraphs == handle.parts:
                    matches.append(locator)
            if len(matches) > 1:
                raise ProviderChanged("mailbox document identity is ambiguous")
            if len(matches) == 1:
                return matches[0]
            older = await self._mailbox_older_control(page)
            if older is None or not await older.is_enabled():
                raise DocumentUnavailable("mailbox document is no longer listed")
            before = len(rows)
            await self._click_control(older)
            deadline = time.monotonic() + self._timeout_seconds
            grew = False
            while time.monotonic() < deadline:
                current_rows = await self._mailbox_rows(page)
                if len(current_rows) > before:
                    grew = True
                    break
                await asyncio.sleep(0.05)
            if not grew:
                raise ProviderChanged("older mailbox navigation did not load more rows")
        raise DocumentUnavailable("mailbox document is no longer listed")

    async def _resolve_contract_download(self, handle: _RetrievalHandle) -> Locator:
        contract_key = handle.parts[:-1]
        document_label = handle.parts[-1]
        list_page = await self._open_contracts_list()
        contract_link = await self._find_contract_link(list_page, contract_key)
        if contract_link is None:
            raise DocumentUnavailable("contract is no longer listed")
        await self._click_control(contract_link)
        page = self._require_page()
        await self._select_documents_tab(page)
        scope = await self._find_labeled_scope(page, re.compile(r"Ihre Dokumente", re.I))
        if scope is None:
            raise ProviderChanged("Ihre Dokumente section is missing")
        await self._expand_older_documents(page, scope)
        scope = await self._find_labeled_scope(page, re.compile(r"Ihre Dokumente", re.I))
        if scope is None:
            raise ProviderChanged("Ihre Dokumente section disappeared")
        matches: list[Locator] = []
        for locator, control in await self._collect_controls(scope):
            if control.label == document_label and not self._is_excluded_control(control.label):
                matches.append(locator)
        if not matches:
            raise DocumentUnavailable("contract document is no longer listed")
        if len(matches) > 1:
            raise ProviderChanged("contract document identity is ambiguous")
        return matches[0]

    async def _resolve_claim_download(self, handle: _RetrievalHandle) -> Locator:
        case_key = handle.parts[:-1]
        document_label = handle.parts[-1]
        overview = await self._open_claims_overview()
        case_link = await self._find_claim_link(overview, case_key)
        if case_link is None:
            raise DocumentUnavailable("claim case is no longer listed")
        await self._click_control(case_link)
        page = self._require_page()
        await self._select_documents_tab(page)
        scope = await self._claims_documents_scope(page)
        if scope is None:
            raise ProviderChanged("Dokumente zum Schaden section is missing")
        await self._expand_older_documents(page, scope)
        scope = await self._claims_documents_scope(page)
        if scope is None:
            raise ProviderChanged("Dokumente zum Schaden section disappeared")
        matches: list[Locator] = []
        for locator, control in await self._collect_controls(scope):
            if control.label == document_label and not self._is_excluded_control(control.label):
                matches.append(locator)
        if not matches:
            raise DocumentUnavailable("claim document is no longer listed")
        if len(matches) > 1:
            raise ProviderChanged("claim document identity is ambiguous")
        return matches[0]

    async def _stream_control(self, control: Locator) -> AsyncGenerator[bytes, None]:
        async with contextlib.aclosing(
            self._capture_click_download(lambda: self._click_control(control))
        ) as stream:
            async for chunk in stream:
                yield chunk

    async def _download_document_impl(self, document: PortalDocument) -> AsyncIterator[bytes]:
        if not self._authenticated:
            raise ReauthenticationRequired("VRK session is not authenticated")
        handle = self._handles.get(document.remote_id)
        if handle is None:
            raise DocumentUnavailable("document retrieval handle is not available")
        if handle.source == "mailbox":
            row = await self._resolve_mailbox_download(handle)
            await self._click_control(row)
            page = self._require_page()
            download_control = await self._find_visible_by_pattern(
                page, re.compile(r"Herunterladen", re.I)
            )
            if download_control is None:
                raise ProviderChanged("document viewer download control is missing")
            async with contextlib.aclosing(self._stream_control(download_control)) as stream:
                async for chunk in stream:
                    yield chunk
            return
        if handle.source == "contracts":
            control = await self._resolve_contract_download(handle)
        else:
            control = await self._resolve_claim_download(handle)
        async with contextlib.aclosing(self._stream_control(control)) as stream:
            async for chunk in stream:
                yield chunk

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
