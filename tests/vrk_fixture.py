# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline synthetic Mein VRK site served through Playwright route interception."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Request, Route

from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf

_ALLOWED_HOSTS = {"www.vrk.de", "portal.schaden.c.vrk.de"}


@dataclass
class SyntheticResponse:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class SyntheticVrkSite:
    """Deterministic synthetic portal pages and download endpoint."""

    def __init__(
        self,
        *,
        username: str = "synthetic-user",
        password: str = "synthetic-password",
        sms_code: str = "123456",
    ) -> None:
        self.username = username
        self.password = password
        self.sms_code = sms_code
        self.username_posts = 0
        self.password_posts = 0
        self.pin_posts = 0
        self.recovery_hits = 0
        self.row_clicks: list[str] = []
        self.detail_tokens: list[str] = []
        self.download_requests: list[str] = []
        self.contract_visits: list[str] = []
        self.claim_visits: list[str] = []
        self.other_action_hits: list[str] = []
        self.sso_hits = 0
        self.trust_selected = False
        self.claims_requires_login = False
        self.mail_delay_ms = 100
        self.include_deferred_rows = True
        self.mailbox_has_older = True
        self.mailbox_older_rows = True
        self.mailbox_layout_drift = False
        self.contract_tab_broken = False
        self.contract_older_docs = True
        self.redirect_to_external = False
        self.challenge_on_login = False
        self.challenge_after_username = False
        self.accept_session = True
        self.contract_inline_doc = False
        self.download_overrides: dict[str, SyntheticResponse] = {}
        self.inline_downloads: set[str] = set()
        self.document_bytes: dict[str, bytes] = {
            "mailbox-doc1": make_pdf("Synthetic mailbox document one (original bytes)"),
            "mailbox-doc4": make_pdf("Synthetic mailbox older document four"),
            "contract-H100-police": make_pdf("Synthetic contract H-100 police"),
            "contract-H100-invoice": make_pdf("Synthetic contract H-100 invoice"),
            "contract-H100-amendment": make_pdf("Synthetic contract H-100 amendment"),
            "contract-H200-police": make_pdf("Synthetic contract H-200 police"),
            "contract-H200-inline": make_pdf("Synthetic contract H-200 inline police"),
            "claim-FA100-report": make_pdf("Synthetic claim FA-100 report"),
        }
        self._active_case = ""
        self._mailbox_older_loaded = False

    async def handle_route(self, route: Route) -> None:
        await self._handle(route)

    @staticmethod
    def _redirect_html(location: str) -> str:
        return (
            "<!doctype html><html><body><script>"
            f"window.location.replace({json.dumps(location)});"
            "</script></body></html>"
        )

    @staticmethod
    def _cookie(request: Request, name: str) -> bool:
        header = request.headers.get("cookie", "")
        return any(part.strip().startswith(f"{name}=") for part in header.split(";"))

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

    async def _handle(self, route: Route) -> None:
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
            await route.abort("blockedbyclient")
            return
        path = parsed.path
        query = parse_qs(parsed.query)
        if parsed.hostname == "www.vrk.de":
            await self._handle_www(route, request, path, query)
        else:
            await self._handle_portal(route, request, path, query)

    def _login_username_page(self, *, error: str | None = None, challenge: bool = False) -> str:
        if self.challenge_on_login:
            return (
                "<!doctype html><html><body><main>"
                '<iframe title="CAPTCHA"></iframe><p>Sicherheitsüberprüfung</p>'
                "</main></body></html>"
            )
        alert = f'<div role="alert">{error}</div>' if error else ""
        return f"""<!doctype html>
<html><head><title>VRK Anmeldung</title></head><body>
<main>
<h1>Anmelden</h1>
{alert}
<form method="post" action="/zugang/anmelden/username">
  <input name="username" autocomplete="username">
  <button type="submit">Weiter</button>
</form>
<p><a href="/konto-suchen">Benutzerkonto suchen</a></p>
</main></body></html>"""

    def _login_password_page(self, username: str, *, error: str | None = None) -> str:
        alert = f'<div role="alert">{error}</div>' if error else ""
        return f"""<!doctype html>
<html><head><title>VRK Passwort</title></head><body>
<main>
<h1>Passwort</h1>
{alert}
<form method="post" action="/zugang/anmelden/password">
  <input type="hidden" name="username" value="{username}">
  <input name="password" type="password" autocomplete="current-password">
  <button type="submit">Weiter</button>
</form>
<p><a href="/konto-suchen">Benutzerkonto suchen</a></p>
</main></body></html>"""

    def _login_pin_page(self, *, error: str | None = None, challenge: str = "") -> str:
        if challenge:
            return (
                "<!doctype html><html><body><main>"
                f"<p>{challenge}</p><div>Passkey erforderlich</div>"
                "</main></body></html>"
            )
        alert = f'<div role="alert">{error}</div>' if error else ""
        return f"""<!doctype html>
<html><head><title>VRK SMS</title></head><body>
<main>
<h1>SMS bestätigen</h1>
{alert}
<form method="post" action="/zugang/anmelden/pin">
  <input name="pin" autocomplete="one-time-code">
  <label><input type="checkbox" name="trust"> Dieses Gerät merken</label>
  <button type="submit">Jetzt bestätigen</button>
</form>
<p><a href="/konto-suchen">Benutzerkonto suchen</a></p>
</main></body></html>"""

    def _dashboard_html(self) -> str:
        return """<!doctype html>
<html><head><title>Mein VRK</title></head><body>
<main>
<h1>Mein VRK</h1>
<nav><a href="/mein-vrk/postfach/">Mein Postfach</a></nav>
<button type="button" onclick="document.getElementById('contracts').hidden=false">Alle Verträge anzeigen</button>
<div id="contracts" hidden>
  <div class="card">
    Vertrag H-100 Haftpflicht
    <a href="/mein-vrk/vertrag/haftpflicht?contract=H-100">Vertrag anzeigen</a>
  </div>
  <div class="card">
    Vertrag H-200 Haftpflicht
    <a href="/mein-vrk/vertrag/haftpflicht?contract=H-200">Vertrag anzeigen</a>
  </div>
</div>
</main></body></html>"""

    def _older_mailbox_row(self) -> str:
        if not self.mailbox_older_rows:
            return ""
        return """
<s-list-item>
  <button class="s-list-item__wrapper" onclick="openDetail('mailbox-doc4')">
    <p>Absender: Beispiel Versicherung</p>
    <p>Betreff: Ältere Police 2019</p>
    <p>Datum: 05.05.2019</p>
  </button>
</s-list-item>"""

    def _mailbox_rows_html(self) -> str:
        if self.mailbox_layout_drift:
            return "<main><div>Unerwartete Oberfläche</div></main>"
        older = ""
        if self.mailbox_has_older:
            older = (
                '<div id="older-mail">'
                '<button type="button" onclick="loadOlderMail()">Ältere Dokumente anzeigen</button>'
                "</div>"
            )
        deferred = ""
        if self.include_deferred_rows:
            deferred = """
  <s-list-item>
    <s-badge></s-badge>
    <button class="s-list-item__wrapper" onclick="openDetail('mailbox-doc2')">
      <p>Absender: Beispiel Versicherung</p>
      <p>Betreff: Ungelesene Nachricht</p>
      <p>Datum: 02.02.2025</p>
    </button>
  </s-list-item>
  <s-list-item>
    <button class="s-list-item__wrapper" onclick="openDetail('mailbox-doc3')">
      <p>Nur ein Absatz</p>
    </button>
  </s-list-item>"""
        return f"""<main>
<s-list>
  <s-list-item>
    <button class="s-list-item__wrapper" onclick="openDetail('mailbox-doc1')">
      <p>Absender: Beispiel Versicherung</p>
      <p>Betreff: Police 2025</p>
      <p>Datum: 01.01.2025</p>
    </button>
  </s-list-item>
{deferred}
</s-list>
{older}
<a href="/sso/schaden">Zu den Schadendetails</a>
</main>"""

    def _mailbox_page(self) -> str:
        delay = max(0, self.mail_delay_ms)
        rows_json = json.dumps(self._mailbox_rows_html())
        older_json = json.dumps(self._older_mailbox_row())
        return f"""<!doctype html>
<html><head><title>Mein Postfach</title></head><body>
<div class="s-spinner">Lädt…</div>
<div id="mail-root"></div>
<script>
var OLDER_ROW = {older_json};
function openDetail(doc) {{
  var token = Math.random().toString(36).slice(2);
  window.location.href = '/mein-vrk/postfach/detail/' + token + '?doc=' + doc;
}}
function loadOlderMail() {{
  var list = document.querySelector('main s-list');
  if (list) {{ list.insertAdjacentHTML('beforeend', OLDER_ROW); }}
  var older = document.getElementById('older-mail');
  if (older) {{ older.remove(); }}
}}
setTimeout(function() {{
  document.getElementById('mail-root').innerHTML = {rows_json};
}}, {delay});
</script>
</body></html>"""

    def _viewer_page(self, doc: str) -> str:
        return f"""<!doctype html>
<html><head><title>Dokument</title></head><body>
<div style="display:none"><button type="button">Herunterladen</button></div>
<div class="viewer">
  <h1>Dokument</h1>
  <p>Synthetische Ansicht</p>
  <button type="button" onclick="triggerDownload('/downloads/{doc}.pdf')">Herunterladen</button>
</div>
<script>
function triggerDownload(url) {{
  var a = document.createElement('a');
  a.href = url;
  document.body.appendChild(a);
  a.click();
  a.remove();
}}
</script>
</body></html>"""

    def _contract_page(self, contract: str) -> str:
        if contract == "H-200":
            inline = ""
            if self.contract_inline_doc:
                inline = (
                    '<a href="/downloads/contract-H200-inline.pdf">03.03.2024 Police Inline</a>'
                )
            docs = (
                '<button type="button" onclick="triggerDownload(\'/downloads/contract-H200-police.pdf\')">'
                "02.03.2024 Police</button>"
                f"{inline}"
            )
        else:
            extra = ""
            if self.contract_older_docs:
                extra = (
                    '<div id="older-contract"><button type="button" onclick="loadOlderContract()">'
                    "Ältere Dokumente anzeigen</button></div>"
                )
            docs = (
                '<button type="button" onclick="triggerDownload(\'/downloads/contract-H100-police.pdf\')">'
                "01.02.2025 Police</button>"
                '<button type="button" onclick="triggerDownload(\'/downloads/contract-H100-invoice.pdf\')">'
                "15.03.2024 Rechnung</button>"
                '<button type="button" onclick="triggerDownload(\'/downloads/forbidden-bedingungen.pdf\')">'
                "01.01.2025 Bedingungen</button>"
                f"{extra}"
            )
        if self.contract_tab_broken:
            tab_broken_js = (
                "document.getElementById('docs-tab').setAttribute('aria-selected', 'false');"
                "document.getElementById('overview-tab').setAttribute('aria-selected', 'false');"
                "document.getElementById('contract-docs').hidden = false;"
            )
        else:
            tab_broken_js = (
                "document.getElementById('docs-tab').setAttribute('aria-selected', 'true');"
                "document.getElementById('overview-tab').setAttribute('aria-selected', 'false');"
                "document.getElementById('contract-docs').hidden = false;"
            )
        return f"""<!doctype html>
<html><head><title>Vertrag {contract}</title></head><body>
<main>
<h1>Vertrag {contract}</h1>
<div role="tablist">
  <button id="overview-tab" role="tab" aria-selected="true">Übersicht</button>
  <button id="docs-tab" role="tab" aria-selected="false" onclick="{tab_broken_js}">Dokumente</button>
</div>
<section id="overview"><h2>Übersicht</h2></section>
<section id="contract-docs" role="tabpanel" hidden>
  <h2>Ihre Dokumente</h2>
  <div id="contract-doc-list">{docs}</div>
</section>
<a href="/downloads/generic-bedingungen.pdf">Bedingungen</a>
<script>
function triggerDownload(url) {{
  var a = document.createElement('a');
  a.href = url;
  document.body.appendChild(a);
  a.click();
  a.remove();
}}
function loadOlderContract() {{
  var list = document.getElementById('contract-doc-list');
  var b = document.createElement('button');
  b.type = 'button';
  b.textContent = '01.01.2020 Nachtrag';
  b.onclick = function() {{ triggerDownload('/downloads/contract-H100-amendment.pdf'); }};
  list.appendChild(b);
  var older = document.getElementById('older-contract');
  if (older) {{ older.remove(); }}
}}
</script>
</main></body></html>"""

    def _claims_overview(self) -> str:
        return """<!doctype html>
<html><head><title>Mein Schadenservice</title></head><body>
<main>
<h1>Mein Schadenservice</h1>
<button type="button" onclick="document.getElementById('claim-cases').hidden=false">Alle Schadenvorgänge anzeigen</button>
<div id="claim-cases" hidden>
  <div class="card">
    Schadenfall S-100 Brandschaden
    <a href="/schadenservice/mein-schadenservice/fall/FA-100">Details anzeigen</a>
  </div>
  <div class="card">
    Schadenfall S-200 Wasserschaden
    <a href="/schadenservice/mein-schadenservice/fall/FA-200">Details anzeigen</a>
  </div>
</div>
</main></body></html>"""

    def _claim_case_page(self, case_id: str) -> str:
        if case_id == "FA-100":
            docs = (
                '<button type="button" onclick="triggerDownload(\'/downloads/claim-FA100-report.pdf\')">'
                "Schadenbericht Herunterladen</button>"
                '<button type="button" onclick="triggerDownload(\'/downloads/claim-overview.pdf\')">'
                "Schadenübersicht Herunterladen</button>"
                '<button type="button" onclick="triggerDownload(\'/downloads/forbidden-upload.pdf\')">'
                "Schaden melden</button>"
            )
        else:
            docs = "<p>Keine Dokumente</p>"
        return f"""<!doctype html>
<html><head><title>{case_id}</title></head><body>
<main>
<h1>Schaden {case_id}</h1>
<div role="tablist">
  <button id="overview-tab" role="tab" aria-selected="true">Übersicht</button>
  <button id="docs-tab" role="tab" aria-selected="false" onclick="
    document.getElementById('docs-tab').setAttribute('aria-selected', 'true');
    document.getElementById('overview-tab').setAttribute('aria-selected', 'false');
    document.getElementById('claim-docs').hidden = false;">Dokumente</button>
</div>
<section id="claim-docs" role="tabpanel" hidden>
  <h2>Dokumente zum Schaden</h2>
  <div id="claim-doc-list">{docs}</div>
</section>
</main>
<script>
function triggerDownload(url) {{
  var a = document.createElement('a');
  a.href = url;
  document.body.appendChild(a);
  a.click();
  a.remove();
}}
</script>
</body></html>"""

    async def _handle_www(
        self, route: Route, request: Request, path: str, query: dict[str, list[str]]
    ) -> None:
        if path == "/konto-suchen":
            self.recovery_hits += 1
            await self._fulfill(route, html="<main>Konto suchen</main>")
            return
        if path == "/zugang/anmelden/":
            if self.accept_session and self._cookie(request, "vrk_session"):
                await self._fulfill(
                    route,
                    html=self._redirect_html("https://www.vrk.de/mein-vrk/startseite"),
                )
                return
            await self._fulfill(route, html=self._login_username_page())
            return
        if path == "/zugang/anmelden/username" and request.method == "POST":
            self.username_posts += 1
            form = parse_qs(request.post_data or "")
            username = form.get("username", [""])[0]
            if username != self.username:
                await self._fulfill(
                    route,
                    html=self._login_username_page(error="Benutzername ist ungültig."),
                )
                return
            if self.challenge_after_username:
                await self._fulfill(
                    route,
                    html=self._login_pin_page(challenge="Bestätigung erforderlich"),
                )
                return
            await self._fulfill(route, html=self._login_password_page(username))
            return
        if path == "/zugang/anmelden/password" and request.method == "POST":
            self.password_posts += 1
            form = parse_qs(request.post_data or "")
            username = form.get("username", [""])[0]
            password = form.get("password", [""])[0]
            if username != self.username or password != self.password:
                await self._fulfill(
                    route,
                    html=self._login_password_page(
                        username, error="Benutzername oder Passwort ist ungültig."
                    ),
                )
                return
            await self._fulfill(route, html=self._login_pin_page())
            return
        if path == "/zugang/anmelden/pin" and request.method == "POST":
            self.pin_posts += 1
            form = parse_qs(request.post_data or "")
            pin = form.get("pin", [""])[0]
            self.trust_selected = "trust" in form
            if pin != self.sms_code:
                await self._fulfill(
                    route,
                    html=self._login_pin_page(error="Bestätigungscode ist ungültig."),
                )
                return
            await self._fulfill(
                route,
                status=200,
                headers={
                    "Set-Cookie": "vrk_session=valid; Path=/; Secure; HttpOnly",
                },
                html=self._dashboard_html(),
            )
            return
        if path.startswith("/mein-vrk/") and not (
            self.accept_session and self._cookie(request, "vrk_session")
        ):
            await self._fulfill(route, html=self._login_username_page())
            return
        if path in {"/mein-vrk/startseite", "/mein-vrk/startseite/"}:
            if self.redirect_to_external:
                await self._fulfill(
                    route,
                    html=self._redirect_html("https://unexpected.example.invalid/"),
                )
                return
            await self._fulfill(route, html=self._dashboard_html())
            return
        if path == "/mein-vrk/postfach/":
            await self._fulfill(route, html=self._mailbox_page())
            return
        if path.startswith("/mein-vrk/postfach/detail/"):
            doc = query.get("doc", [""])[0]
            self.row_clicks.append(doc)
            self.detail_tokens.append(path.rsplit("/", 1)[-1])
            await self._fulfill(route, html=self._viewer_page(doc))
            return
        if path == "/mein-vrk/vertrag/haftpflicht":
            contract = query.get("contract", [""])[0]
            self.contract_visits.append(contract)
            await self._fulfill(route, html=self._contract_page(contract))
            return
        if path.startswith("/downloads/"):
            await self._handle_download(route, path.removeprefix("/downloads/"))
            return
        if path == "/sso/schaden":
            self.sso_hits += 1
            location = (
                "https://portal.schaden.c.vrk.de/anmelden/"
                if self.claims_requires_login
                else "https://portal.schaden.c.vrk.de/schadenservice/mein-schadenservice/uebersicht?sso=ok"
            )
            await self._fulfill(route, html=self._redirect_html(location))
            return
        if path.startswith("/downloads/forbidden") or path.startswith("/unexpected"):
            self.other_action_hits.append(path)
            await self._fulfill(route, html="<main>forbidden action</main>")
            return
        await self._fulfill(route, status=404, html="<main>not found</main>")

    async def _handle_portal(
        self, route: Route, request: Request, path: str, query: dict[str, list[str]]
    ) -> None:
        if path == "/anmelden/":
            await self._fulfill(route, html=self._login_username_page())
            return
        if path.startswith("/downloads/"):
            await self._handle_download(route, path.removeprefix("/downloads/"))
            return
        authenticated = self._cookie(request, "portal_session") or query.get("sso") == ["ok"]
        if path == "/schadenservice/mein-schadenservice/uebersicht":
            if not authenticated:
                await self._fulfill(route, html=self._login_username_page())
                return
            headers = {}
            if query.get("sso") == ["ok"]:
                headers["Set-Cookie"] = "portal_session=valid; Path=/; Secure; HttpOnly"
            await self._fulfill(route, html=self._claims_overview(), headers=headers)
            return
        if path.startswith("/schadenservice/mein-schadenservice/fall/"):
            if not authenticated:
                await self._fulfill(route, html=self._login_username_page())
                return
            case_id = path.rsplit("/", 1)[-1]
            self.claim_visits.append(case_id)
            await self._fulfill(route, html=self._claim_case_page(case_id))
            return
        await self._fulfill(route, status=404, html="<main>not found</main>")

    async def _handle_download(self, route: Route, name: str) -> None:
        self.download_requests.append(name)
        override = self.download_overrides.get(name)
        if override is not None:
            await self._fulfill(
                route,
                status=override.status,
                headers=override.headers,
                body=override.body,
            )
            return
        doc_key = name.removesuffix(".pdf")
        body = self.document_bytes.get(doc_key)
        if body is None:
            await self._fulfill(route, status=404, html="<main>missing document</main>")
            return
        headers = {"Content-Type": "application/pdf"}
        if name not in self.inline_downloads:
            headers["Content-Disposition"] = 'attachment; filename="synthetic.pdf"'
        await self._fulfill(route, headers=headers, body=body)
