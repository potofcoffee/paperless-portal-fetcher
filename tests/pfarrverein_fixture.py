# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline synthetic EVPV Pfarrverein portal served through Playwright routes."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Request, Route

from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf

_ALLOWED_HOSTS = {"portal.pfarrverein-wuerttemberg.de"}


@dataclass
class SyntheticResponse:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class SyntheticPfarrvereinSite:
    """Deterministic synthetic pages, delayed rendering and download endpoint."""

    def __init__(
        self,
        *,
        username: str = "synthetic@example.invalid",
        password: str = "synthetic-password",
    ) -> None:
        self.username = username
        self.password = password
        self.accept_session = True
        self.challenge_on_login = False
        self.mfa_after_credentials = False
        self.redirect_to_external = False
        self.login_posts = 0
        self.remember_selected = False
        self.recovery_hits = 0
        self.register_hits = 0
        self.mutation_hits: list[str] = []
        self.generation_hits: list[str] = []
        self.message_opens: list[str] = []
        self.attachment_downloads: list[str] = []
        self.annual_downloads: list[str] = []
        self.disease_downloads: list[str] = []
        self.disease_detail_opens: list[str] = []
        self.document_center_downloads: list[str] = []
        self.archive_hits = 0
        self.mail_delay_ms = 60
        self.personal_delay_ms = 50
        self.applications_delay_ms = 60
        self.document_center_delay_ms = 60
        self.include_unread_rows = True
        self.include_ambiguous_rows = True
        self.include_unresolved_message = False
        self.badge_override: int | None = None
        self.mailbox_pagination_mode = "filter"
        self.mailbox_layout_drift = False
        self.applications_pagination_mode = "filter"
        self.applications_layout_drift = False
        self.applications_empty = False
        self.app2_has_decision = False
        self.document_center_layout_drift = False
        self.document_center_empty = False
        self.document_center_include_unresolved = True
        self.document_center_include_excluded = True
        self.missing_annual_section = False
        self.missing_expense_section = False
        self.annual_documents: dict[str, list[str]] = {
            "2024": ["parish_aid", "parish_soc_disease_aid"],
            "2023": ["parish_aid"],
            "2022": [],
        }
        self.expense_documents: dict[str, list[str]] = {
            "2024": ["benev_soc"],
            "2023": ["benev_soc"],
        }
        self.detail_certificate_types: set[str] = set()
        self.download_overrides: dict[str, SyntheticResponse] = {}
        self.inline_downloads: set[str] = set()
        self.document_bytes: dict[str, bytes] = {
            "inbox-ATT-1": make_pdf("Synthetic inbox attachment one (original bytes)"),
            "inbox-ATT-2": make_pdf("Synthetic inbox attachment two (original bytes)"),
            "inbox-UNREAD-ATT": make_pdf("Synthetic unread attachment"),
            "inbox-AMBIG-ATT": make_pdf("Synthetic ambiguous attachment"),
            "inbox-UNRESOLVED-ATT": make_pdf("Synthetic unresolved attachment"),
            "annual-2024-parish_aid": make_pdf("Synthetic 2024 parish aid certificate"),
            "annual-2024-parish_soc_disease_aid": make_pdf(
                "Synthetic 2024 parish social disease aid certificate"
            ),
            "annual-2023-parish_aid": make_pdf("Synthetic 2023 parish aid certificate"),
            "annual-2024-benev_soc": make_pdf("Synthetic 2024 Vorsorgeaufwendungen certificate"),
            "annual-2023-benev_soc": make_pdf("Synthetic 2023 Vorsorgeaufwendungen certificate"),
            "disease-APP-1-bescheid": make_pdf("Synthetic APP-1 Bescheid"),
            "disease-APP-1-WA-1": make_pdf("Synthetic APP-1 Widerspruchsbescheid"),
            "disease-APP-2-bescheid": make_pdf("Synthetic APP-2 late Bescheid"),
            "disease-APP-1-UPLOAD-1": make_pdf("Synthetic user upload"),
            "docfile-PROV-FILE-123": make_pdf("Synthetic document center provider file"),
            "docfile-Vorlage-Antrag.pdf": make_pdf("Synthetic template"),
            "docfile-upload-123": make_pdf("Synthetic uploaded original"),
            "docfile-Unbekannt.pdf": make_pdf("Synthetic unresolved file"),
        }

    async def handle_route(self, route: Route) -> None:
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
            await route.abort("blockedbyclient")
            return
        path = parsed.path
        query = parse_qs(parsed.query)
        await self._dispatch(route, request, path, query)

    @staticmethod
    def _cookie(request: Request, name: str) -> bool:
        header = request.headers.get("cookie", "")
        return any(part.strip().startswith(f"{name}=") for part in header.split(";"))

    @staticmethod
    def _redirect_html(location: str) -> str:
        return (
            "<!doctype html><html><body><script>"
            f"window.location.replace({json.dumps(location)});"
            "</script></body></html>"
        )

    async def _fulfill(
        self,
        route: Route,
        *,
        status: int = 200,
        html: str | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        response_headers = dict(headers or {})
        if html is not None:
            response_headers.setdefault("Content-Type", "text/html; charset=utf-8")
            payload = html.encode("utf-8")
        else:
            payload = body or b""
        await route.fulfill(status=status, headers=response_headers, body=payload)

    def _login_page(self, *, error: str | None = None, challenge: bool = False) -> str:
        if challenge:
            return (
                "<!doctype html><html><body><main>"
                '<iframe title="CAPTCHA"></iframe><p>Sicherheitscode erforderlich</p>'
                "</main></body></html>"
            )
        alert = f'<div role="alert">{error}</div>' if error else ""
        return f"""<!doctype html>
<html><head><title>Anmeldung</title></head><body>
<main>
<h1>Anmelden</h1>
{alert}
<form method="post" action="/login">
  <input id="email" name="email" type="email" autocomplete="username">
  <input id="password" name="password" type="password" autocomplete="current-password">
  <label><input id="remember_me" name="remember_me" type="checkbox"> Angemeldet bleiben</label>
  <button type="submit">Anmelden</button>
</form>
<p><a href="/register">Registrieren</a> <a href="/forgot">Passwort vergessen</a></p>
</main></body></html>"""

    def _messages(self) -> list[dict[str, object]]:
        messages: list[dict[str, object]] = [
            {
                "id": "MSG-READ",
                "title": "Synthetische Nachricht eins",
                "weight": 500,
                "status": "gelesen",
            },
        ]
        if self.include_unread_rows:
            messages.append(
                {
                    "id": "MSG-UNREAD",
                    "title": "Synthetische Nachricht zwei",
                    "weight": 700,
                    "status": "",
                }
            )
        if self.include_ambiguous_rows:
            messages.append(
                {
                    "id": "MSG-AMBIG",
                    "title": "Synthetische Nachricht drei",
                    "weight": 700,
                    "status": "gelesen",
                }
            )
        if self.include_unresolved_message:
            messages.append(
                {
                    "id": "MSG-UNRESOLVED",
                    "title": "Synthetische Nachricht vier",
                    "weight": 500,
                    "status": "gelesen",
                }
            )
        return messages

    def _badge_count(self) -> int:
        if self.badge_override is not None:
            return self.badge_override
        count = 0
        if self.include_unread_rows:
            count += 1
        if self.include_ambiguous_rows:
            count += 1
        return count

    def _dashboard_html(self) -> str:
        return f"""<!doctype html>
<html><head><title>Mitglieder-Portal</title></head><body>
<nav>
  <a href="/mailbox/messages">Postfach <span id="mailbox-badge">{self._badge_count()}</span></a>
  <a href="/myData">Meine Daten</a>
  <a href="/diseaseAid">Krankheitshilfe</a>
  <a href="/documentCenter">Dokumentenablage</a>
  <a href="/mailbox/archived">Archiv</a>
</nav>
<main><h1>Mitglieder-Portal</h1></main>
</body></html>"""

    def _mailbox_rows_html(self, messages: list[dict[str, object]]) -> str:
        rows: list[str] = []
        for message in messages:
            message_id = str(message["id"])
            raw_weight = message["weight"]
            weight = raw_weight if isinstance(raw_weight, int) else 500
            status = str(message["status"])
            extra = ""
            if message_id == "MSG-READ":
                extra = (
                    ' <a href="/diseaseAid/diseaseAidApplications/APP-1">Antrag ansehen</a>'
                    ' <a href="/myData/personalDownloads">Persönliche Downloads</a>'
                )
            rows.append(
                f"""<div class="message-row" style="font-weight:{weight}">
  <a href="/mailbox/messages/{message_id}">{message["title"]}</a>
  <span>{status}</span>{extra}
</div>"""
            )
        return "\n".join(rows)

    def _mailbox_page(self, query: dict[str, list[str]]) -> str:
        if self.mailbox_layout_drift:
            return (
                '<!doctype html><html><body><main><div class="spinner"></div></main></body></html>'
            )
        messages = self._messages()
        page_number = int(query.get("page", ["1"])[0]) if query.get("page") else 1
        size_all = query.get("size") == ["all"]
        mode = self.mailbox_pagination_mode
        nav = ""
        if mode == "filter":
            shown = messages if size_all else messages[:1]
            nav = (
                '<nav class="page-size">'
                '<a href="/mailbox/messages?size=10">10</a>'
                '<a href="/mailbox/messages?size=25">25</a>'
                '<a href="/mailbox/messages?size=50">50</a>'
                '<a href="/mailbox/messages?size=100">100</a>'
                f'<a href="/mailbox/messages?size=all" '
                f'aria-current="{"true" if size_all else "false"}">Alle</a>'
                "</nav>"
            )
        else:
            page_count = max(1, len(messages))
            if page_number < 1 or page_number > page_count:
                page_number = 1
            shown = [messages[page_number - 1]]
            next_page: int | None
            if mode == "cycle":
                next_page = page_number + 1 if page_number < page_count else 1
            else:
                next_page = page_number + 1 if page_number < page_count else None
            if next_page is not None:
                nav = (
                    f'<nav class="pager"><a href="/mailbox/messages?page={next_page}">'
                    "Weiter</a></nav>"
                )
        rows_html = self._mailbox_rows_html(shown)
        delay = max(0, self.mail_delay_ms)
        return f"""<!doctype html>
<html><head><title>Postfach</title></head><body>
<main>
<h1>Postfach <span id="mailbox-badge">{self._badge_count()}</span></h1>
{nav}
<div id="mail-root"><div class="spinner"></div></div>
</main>
<script>
setTimeout(function() {{
  document.getElementById('mail-root').innerHTML = {json.dumps(rows_html)};
}}, {delay});
</script>
</body></html>"""

    def _message_detail(self, message_id: str) -> str:
        if message_id == "MSG-READ":
            attachments = (
                '<a href="/mailbox/messages/MSG-READ/attachments/ATT-1/download">Anhang eins</a>'
                '<a href="/mailbox/messages/MSG-READ/attachments/ATT-2/download">Anhang zwei</a>'
                '<a href="/diseaseAid/diseaseAidApplications/APP-1">Antrag anzeigen</a>'
                '<a href="/myData/personalDownloads">Persönliche Downloads</a>'
            )
        elif message_id == "MSG-UNREAD":
            attachments = (
                '<a href="/mailbox/messages/MSG-UNREAD/attachments/UNREAD-ATT/download">'
                "Anhang ungelesen</a>"
            )
        elif message_id == "MSG-AMBIG":
            attachments = (
                '<a href="/mailbox/messages/MSG-AMBIG/attachments/AMBIG-ATT/download">'
                "Anhang unklar</a>"
            )
        else:
            attachments = (
                '<a href="/mailbox/messages/MSG-UNRESOLVED/download?name=datei">Unklarer Anhang</a>'
            )
        return f"""<!doctype html>
<html><head><title>Nachricht</title></head><body>
<main class="message-detail">
<h1>Nachricht</h1>
<p>Synthetischer Inhalt</p>
{attachments}
</main></body></html>"""

    def _personal_page(self) -> str:
        annual_years = list(self.annual_documents)
        expense_years = list(self.expense_documents)

        def select_html(label: str, years: list[str]) -> str:
            options = "".join(
                f'<option value="{year}"{" selected" if index == 0 else ""}>{year}</option>'
                for index, year in enumerate(years)
            )
            return f'<select class="year-selector" onchange="refreshSection(\'{label}\', this.value)">{options}</select>'

        annual_section = ""
        if not self.missing_annual_section:
            annual_section = f"""<section class="download-section" id="annual-section">
<h2>Jahresbescheinigungen</h2>
{select_html("annual", annual_years)}
<div class="section-docs" id="annual-docs"><div class="spinner"></div></div>
<button type="button" onclick="requestGeneration('annual')">Bescheinigung anfordern</button>
</section>"""
        expense_section = ""
        if not self.missing_expense_section:
            expense_section = f"""<section class="download-section" id="expense-section">
<h2>Bescheinigungen Vorsorgeaufwendungen</h2>
{select_html("expense", expense_years)}
<div class="section-docs" id="expense-docs"><div class="spinner"></div></div>
<button type="button" onclick="requestGeneration('expense')">Bescheinigung anfordern</button>
</section>"""
        data = {
            "annual": self.annual_documents,
            "expense": self.expense_documents,
        }
        detail_types = sorted(self.detail_certificate_types)
        delay = max(0, self.personal_delay_ms)
        return f"""<!doctype html>
<html><head><title>Persönliche Downloads</title></head><body>
<main>
<h1>Persönliche Downloads</h1>
{annual_section}
{expense_section}
</main>
<script>
var SECTIONS = {json.dumps(data)};
var DETAIL_TYPES = {json.dumps(detail_types)};
var DELAY = {delay};
function docsHtml(kind, year) {{
  var types = (SECTIONS[kind] || {{}})[year] || [];
  if (!types.length) return '<p>Keine Bescheinigungen</p>';
  return types.map(function(t) {{
    var href = '/myData/personalDownloads/yearlyAttestations/' + year + '/' + t;
    return '<a href="' + href + '">Bescheinigung ' + year + ' ' + t + '</a>';
  }}).join(' ');
}}
function refreshSection(kind, year) {{
  var target = document.getElementById(kind + '-docs');
  if (!target) return;
  target.innerHTML = '<div class="spinner"></div>';
  setTimeout(function() {{ target.innerHTML = docsHtml(kind, year); }}, DELAY);
}}
function requestGeneration(kind) {{
  fetch('/generation?kind=' + encodeURIComponent(kind));
}}
(function() {{
  var annual = document.getElementById('annual-section');
  var expense = document.getElementById('expense-section');
  if (annual) {{
    var annualSelect = annual.querySelector('select');
    refreshSection('annual', annualSelect ? annualSelect.value : '{annual_years[0] if annual_years else ""}');
  }}
  if (expense) {{
    var expenseSelect = expense.querySelector('select');
    refreshSection('expense', expenseSelect ? expenseSelect.value : '{expense_years[0] if expense_years else ""}');
  }}
}})();
</script>
</body></html>"""

    def _certificate_detail_page(self, year: str, certificate_type: str) -> str:
        return f"""<!doctype html>
<html><head><title>Bescheinigung</title></head><body>
<main>
<h1>Bescheinigung {year} {certificate_type}</h1>
<a href="/myData/personalDownloads/yearlyAttestations/{year}/{certificate_type}/download">PDF herunterladen</a>
<button type="button" onclick="fetch('/generation?kind=annual-detail')">Bescheinigung anfordern</button>
</main></body></html>"""

    def _applications_page(self, query: dict[str, list[str]]) -> str:
        if self.applications_layout_drift:
            return (
                '<!doctype html><html><body><main><div class="spinner"></div></main></body></html>'
            )
        if self.applications_empty:
            return (
                "<!doctype html><html><body><main><h1>Antragsübersicht</h1>"
                "<p>Keine Anträge</p></main></body></html>"
            )
        apps = ["APP-1", "APP-2"]
        mode = self.applications_pagination_mode
        page_number = int(query.get("page", ["1"])[0]) if query.get("page") else 1
        size_all = query.get("size") == ["all"]
        nav = ""
        if mode == "filter":
            shown = apps if size_all else apps[:1]
            nav = (
                '<nav class="page-size">'
                '<a href="/diseaseAid/diseaseAidApplications?size=10">10</a>'
                '<a href="/diseaseAid/diseaseAidApplications?size=25">25</a>'
                '<a href="/diseaseAid/diseaseAidApplications?size=50">50</a>'
                '<a href="/diseaseAid/diseaseAidApplications?size=100">100</a>'
                f'<a href="/diseaseAid/diseaseAidApplications?size=all" '
                f'aria-current="{"true" if size_all else "false"}">Alle</a>'
                "</nav>"
            )
        else:
            page_count = len(apps)
            if page_number < 1 or page_number > page_count:
                page_number = 1
            shown = [apps[page_number - 1]]
            next_page: int | None
            if mode == "cycle":
                next_page = page_number + 1 if page_number < page_count else 1
            else:
                next_page = page_number + 1 if page_number < page_count else None
            if next_page is not None:
                nav = (
                    f'<nav class="pager"><a href="/diseaseAid/diseaseAidApplications?page={next_page}">'
                    "Weiter</a></nav>"
                )
        rows = []
        for app in shown:
            download = ""
            if app == "APP-1":
                download = (
                    f' <a href="/diseaseAid/diseaseAidApplications/{app}/download">Bescheid</a>'
                )
            rows.append(
                f'<div class="application-row">'
                f'<a href="/diseaseAid/diseaseAidApplications/{app}">Details</a>{download}'
                "</div>"
            )
        rows_html = (
            "<main><h1>Antragsübersicht</h1>"
            + nav
            + "<div id='apps-root'>"
            + "\n".join(rows)
            + "</div></main>"
        )
        delay = max(0, self.applications_delay_ms)
        return f"""<!doctype html>
<html><head><title>Antragsübersicht</title></head><body>
<div id="apps-holder"></div>
<script>
setTimeout(function() {{
  document.getElementById('apps-holder').innerHTML = {json.dumps(rows_html)};
}}, {delay});
</script>
</body></html>"""

    def _application_detail(self, application_id: str) -> str:
        decisions = ""
        if application_id == "APP-1":
            decisions = (
                '<a href="/diseaseAid/diseaseAidApplications/APP-1/download">Bescheid</a>'
                '<a href="/diseaseAid/diseaseAidApplications/APP-1/download/WA-1">'
                "Widerspruchsbescheid</a>"
            )
        elif application_id == "APP-2" and self.app2_has_decision:
            decisions = '<a href="/diseaseAid/diseaseAidApplications/APP-2/download">Bescheid</a>'
        uploads = (
            "<section><h2>Ihre Unterlagen</h2>"
            '<a href="/diseaseAid/diseaseAidApplications/APP-1/download/UPLOAD-1">'
            "Original Rechnung</a></section>"
            if application_id == "APP-1"
            else "<section><h2>Ihre Unterlagen</h2><p>Keine Dateien</p></section>"
        )
        mutations = (
            '<button type="button" onclick="fetch(\'/mutation?action=submit\')">Antrag einreichen</button>'
            '<button type="button" onclick="fetch(\'/mutation?action=edit\')">Bearbeiten</button>'
            '<button type="button" onclick="fetch(\'/mutation?action=withdraw\')">Zurückziehen</button>'
        )
        return f"""<!doctype html>
<html><head><title>Antrag {application_id}</title></head><body>
<main>
<h1>Antrag {application_id}</h1>
<section><h2>Bescheide</h2>{decisions}</section>
{uploads}
{mutations}
</main></body></html>"""

    def _document_center_page(self) -> str:
        if self.document_center_layout_drift:
            return (
                '<!doctype html><html><body><main><div class="spinner"></div></main></body></html>'
            )
        if self.document_center_empty:
            return (
                "<!doctype html><html><body><main><h1>Dokumentenablage</h1>"
                "<p>Keine Dokumente</p></main></body></html>"
            )
        page_shell = """<main>
<h1>Dokumentenablage</h1>
<div id="doc-root"><div class="spinner"></div></div>
<div class="toolbar">
  <button type="button" onclick="fetch('/mutation?action=upload')">Hochladen</button>
  <button type="button" onclick="fetch('/mutation?action=move')">Verschieben</button>
  <button type="button" onclick="fetch('/mutation?action=delete')">Löschen</button>
</div>
</main>"""
        file_rows = [
            '<tr><td><a href="/downloadFile/Mitglieder-Portal/PROV-FILE-123">Mitgliedsbescheinigung</a></td></tr>'
        ]
        if self.document_center_include_excluded:
            file_rows.extend(
                [
                    '<tr><td><a href="/downloadFile/Mitglieder-Portal/Vorlage-Antrag.pdf">Vorlage Antrag</a></td></tr>',
                    '<tr><td><a href="/downloadFile/Mitglieder-Portal/upload-123">Hochgeladene Rechnung</a></td></tr>',
                ]
            )
        if self.document_center_include_unresolved:
            file_rows.append(
                '<tr><td><a href="/downloadFile/Mitglieder-Portal/Unbekannt.pdf">Unbekannt</a></td></tr>'
            )
        content = "<table>" + "".join(file_rows) + "</table>"
        delay = max(0, self.document_center_delay_ms)
        return f"""<!doctype html>
<html><head><title>Dokumentenablage</title></head><body>
{page_shell}
<script>
setTimeout(function() {{
  document.getElementById('doc-root').innerHTML = {json.dumps(content)};
}}, {delay});
</script>
</body></html>"""

    async def _dispatch(
        self,
        route: Route,
        request: Request,
        path: str,
        query: dict[str, list[str]],
    ) -> None:
        if path in {"/register", "/forgot"}:
            if path == "/register":
                self.register_hits += 1
            else:
                self.recovery_hits += 1
            await self._fulfill(route, html="<main>Nicht verwendet</main>")
            return
        if path == "/generation":
            kind = query.get("kind", ["unknown"])[0]
            self.generation_hits.append(kind)
            await self._fulfill(route, html="<main>generation not allowed</main>")
            return
        if path == "/mutation":
            action = query.get("action", ["unknown"])[0]
            self.mutation_hits.append(action)
            await self._fulfill(route, html="<main>mutation not allowed</main>")
            return
        if path == "/login":
            if request.method == "POST":
                self.login_posts += 1
                form = parse_qs(request.post_data or "")
                email = form.get("email", [""])[0]
                password = form.get("password", [""])[0]
                self.remember_selected = "remember_me" in form
                if email != self.username or password != self.password:
                    await self._fulfill(
                        route,
                        html=self._login_page(error="E-Mail-Adresse oder Passwort ist falsch."),
                    )
                    return
                if self.mfa_after_credentials:
                    await self._fulfill(
                        route,
                        html=self._login_page(challenge=True),
                    )
                    return
                await self._fulfill(
                    route,
                    headers={"Set-Cookie": "pfarr_session=valid; Path=/; Secure; HttpOnly"},
                    html=self._dashboard_html(),
                )
                return
            if self.challenge_on_login:
                await self._fulfill(route, html=self._login_page(challenge=True))
                return
            if self.accept_session and self._cookie(request, "pfarr_session"):
                await self._fulfill(route, html=self._redirect_html(f"{_portal_origin()}/"))
                return
            await self._fulfill(route, html=self._login_page())
            return
        authenticated = self.accept_session and self._cookie(request, "pfarr_session")
        if not authenticated:
            await self._fulfill(route, html=self._login_page())
            return
        if path == "/":
            if self.redirect_to_external:
                await self._fulfill(
                    route,
                    html=self._redirect_html("https://unexpected.example.invalid/"),
                )
                return
            await self._fulfill(route, html=self._dashboard_html())
            return
        if path == "/myData":
            await self._fulfill(
                route,
                html=(
                    "<!doctype html><html><body><main><h1>Meine Daten</h1>"
                    '<a href="/myData/personalDownloads">Persönliche Downloads</a>'
                    "</main></body></html>"
                ),
            )
            return
        if path == "/myData/personalDownloads":
            await self._fulfill(route, html=self._personal_page())
            return
        if path.startswith("/myData/personalDownloads/yearlyAttestations/"):
            parts = path.split("/")
            # /myData/personalDownloads/yearlyAttestations/{year}/{type}[/download]
            year = parts[4] if len(parts) > 4 else ""
            certificate_type = parts[5] if len(parts) > 5 else ""
            if len(parts) == 6 and certificate_type in self.detail_certificate_types:
                await self._fulfill(
                    route, html=self._certificate_detail_page(year, certificate_type)
                )
                return
            key = f"annual-{year}-{certificate_type}"
            await self._serve_download(route, key, self.annual_downloads.append)
            return
        if path == "/diseaseAid":
            await self._fulfill(
                route,
                html=(
                    "<!doctype html><html><body><main><h1>Krankheitshilfe</h1>"
                    '<a href="/diseaseAid/diseaseAidApplications">Antragsübersicht</a>'
                    "</main></body></html>"
                ),
            )
            return
        if path == "/diseaseAid/diseaseAidApplications":
            await self._fulfill(route, html=self._applications_page(query))
            return
        if path.startswith("/diseaseAid/diseaseAidApplications/"):
            parts = path.split("/")
            app_id = parts[3] if len(parts) > 3 else ""
            if len(parts) == 4:
                self.disease_detail_opens.append(app_id)
                await self._fulfill(route, html=self._application_detail(app_id))
                return
            if len(parts) >= 5 and parts[4] == "download":
                file_id = parts[5] if len(parts) > 5 else ""
                if not file_id:
                    key = f"disease-{app_id}-bescheid"
                elif file_id == "UPLOAD-1":
                    key = f"disease-{app_id}-{file_id}"
                else:
                    key = f"disease-{app_id}-{file_id}"
                await self._serve_download(route, key, self.disease_downloads.append)
                return
        if path == "/mailbox/archived":
            self.archive_hits += 1
            await self._fulfill(route, html="<main>Archiv</main>")
            return
        if path == "/mailbox/messages":
            await self._fulfill(route, html=self._mailbox_page(query))
            return
        if path.startswith("/mailbox/messages/"):
            parts = path.split("/")
            # /mailbox/messages/{id}[/attachments/{att}/download]
            message_id = parts[3] if len(parts) > 3 else ""
            if len(parts) == 4:
                self.message_opens.append(message_id)
                await self._fulfill(route, html=self._message_detail(message_id))
                return
            if len(parts) >= 6 and parts[4] == "attachments":
                attachment_id = parts[5]
                key = f"inbox-{attachment_id}"
                await self._serve_download(route, key, self.attachment_downloads.append)
                return
        if path == "/documentCenter":
            await self._fulfill(route, html=self._document_center_page())
            return
        if path.startswith("/downloadFile/Mitglieder-Portal/"):
            token = path.removeprefix("/downloadFile/Mitglieder-Portal/")
            key = f"docfile-{token}"
            await self._serve_download(route, key, self.document_center_downloads.append)
            return
        await self._fulfill(route, status=404, html="<main>not found</main>")

    async def _serve_download(
        self, route: Route, key: str, recorder: Callable[[str], None]
    ) -> None:
        recorder(key)
        override = self.download_overrides.get(key)
        if override is not None:
            await self._fulfill(
                route,
                status=override.status,
                headers=override.headers,
                body=override.body,
            )
            return
        body = self.document_bytes.get(key)
        if body is None:
            await self._fulfill(route, status=404, html="<main>missing document</main>")
            return
        headers = {"Content-Type": "application/pdf"}
        if key not in self.inline_downloads:
            headers["Content-Disposition"] = 'attachment; filename="synthetic.pdf"'
        await self._fulfill(route, headers=headers, body=body)


def _portal_origin() -> str:
    return "https://portal.pfarrverein-wuerttemberg.de"
