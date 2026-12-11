"""Async client for the ANWB Laadpas (Deftpower) API.

Has no Home Assistant dependencies apart from the session model, so it can be
tested in isolation. Pass in the aiohttp ClientSession from Home Assistant.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import hashlib
from html.parser import HTMLParser
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

import aiohttp

from .const import (
    APP_CONFIG_PATH,
    INVOICE_DOWNLOAD_PATH,
    INVOICE_PAGE_SIZE,
    INVOICES_PATH,
    OIDC_PROVIDER_NAME,
    PORTAL_URL,
    PROVIDERS_PATH,
    REDIRECT_PATH,
    SESSION_DETAIL_PATH,
    SESSIONS_PATH,
    TEMP_FILE_PATH,
    TENANT_PATH,
)
from .models import ChargingSession, Invoice, SessionDetails, SessionPage

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
# Refresh the access token this many seconds before it actually expires.
EXPIRY_MARGIN = 120


class AnwbLaadpasError(Exception):
    """Base error for this integration."""


class AuthError(AnwbLaadpasError):
    """Authentication failed: the refresh token is invalid or revoked."""


class ApiError(AnwbLaadpasError):
    """The API returned an unexpected response or could not be reached."""


class InvalidRedirectUrl(AnwbLaadpasError):
    """The pasted redirect URL does not contain a usable authorization code."""


class InvalidCredentials(AnwbLaadpasError):
    """The e-mail address or password was not accepted."""


class InvalidTwoFactorCode(AnwbLaadpasError):
    """The verification code from the e-mail was not accepted."""


@dataclass(frozen=True, slots=True)
class AuthConfig:
    """OAuth and API settings discovered from the ANWB Laadpas web app."""

    api_base: str
    client_id: str
    authorize_url: str
    token_url: str
    scope: str
    tenant_id: str | None
    redirect_uri: str

    def as_dict(self) -> dict[str, Any]:
        """Serialize for the config entry."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthConfig:
        """Deserialize from the config entry."""
        return cls(**data)


@dataclass(frozen=True, slots=True)
class PkceLogin:
    """State of one authorization code + PKCE login attempt."""

    verifier: str
    challenge: str
    state: str
    nonce: str

    @classmethod
    def generate(cls) -> PkceLogin:
        """Create a fresh verifier, S256 challenge, state and nonce."""
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return cls(
            verifier=verifier,
            challenge=challenge,
            state=secrets.token_urlsafe(24),
            nonce=secrets.token_urlsafe(24),
        )


def _portal_headers() -> dict[str, str]:
    # The API resolves the ANWB tenant from the Referer of the web app.
    return {
        "Origin": PORTAL_URL,
        "Referer": f"{PORTAL_URL}/",
        "Accept": "application/json",
    }


async def _get_json(session: aiohttp.ClientSession, url: str) -> Any:
    try:
        async with session.get(
            url, headers=_portal_headers(), timeout=REQUEST_TIMEOUT
        ) as resp:
            if resp.status != 200:
                raise ApiError(f"GET {url} returned HTTP {resp.status}")
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise ApiError(f"GET {url} failed: {err}") from err


async def async_discover_auth_config(session: aiohttp.ClientSession) -> AuthConfig:
    """Discover the API base, OAuth client and tenant from the web app."""
    app_config = await _get_json(session, f"{PORTAL_URL}{APP_CONFIG_PATH}")
    api_base = str(app_config.get("remoteServiceBaseUrl") or "").rstrip("/")
    if not api_base.startswith("https://"):
        raise ApiError("No remoteServiceBaseUrl in app config")

    providers = await _get_json(session, f"{api_base}{PROVIDERS_PATH}")
    provider = next(
        (
            p
            for p in (providers or {}).get("result") or []
            if p.get("name") == OIDC_PROVIDER_NAME
        ),
        None,
    )
    if not provider or not provider.get("clientId"):
        raise ApiError("No OpenIdConnect provider found")
    params = provider.get("additionalParams") or {}
    scope = str(params.get("Scope") or "openid")
    if "offline_access" not in scope.split():
        # The web app adds this too; it is what gives us a refresh token.
        scope = f"{scope} offline_access"

    tenant = await _get_json(session, f"{api_base}{TENANT_PATH}")
    tenant_id = (tenant or {}).get("result") or None

    authority = str(params.get("Authority") or "").rstrip("/")
    return AuthConfig(
        api_base=api_base,
        client_id=provider["clientId"],
        authorize_url=params.get("LoginUrl") or f"{authority}/connect/authorize",
        token_url=params.get("TokenEndpoint") or f"{authority}/connect/token",
        scope=scope,
        tenant_id=tenant_id,
        redirect_uri=f"{PORTAL_URL}{REDIRECT_PATH}",
    )


def build_authorize_url(config: AuthConfig, login: PkceLogin) -> str:
    """Return the URL the user opens to log in."""
    params = {
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "response_type": "code",
        "response_mode": "query",
        "scope": config.scope,
        "state": login.state,
        "nonce": login.nonce,
        "code_challenge": login.challenge,
        "code_challenge_method": "S256",
    }
    if config.tenant_id:
        params["acr_values"] = f"tenant:{config.tenant_id} autoRedirect:true"
    return f"{config.authorize_url}?{urlencode(params, quote_via=quote)}"


def parse_redirect_url(url: str, expected_state: str) -> str:
    """Extract the authorization code from the URL the user landed on."""
    query = parse_qs(urlparse(url.strip()).query)
    if "error" in query:
        raise InvalidRedirectUrl(query["error"][0])
    if query.get("state", [None])[0] != expected_state:
        raise InvalidRedirectUrl("state mismatch")
    code = query.get("code", [None])[0]
    if not code:
        raise InvalidRedirectUrl("no code in URL")
    return code


def jwt_claims(token: str) -> dict[str, Any]:
    """Decode the payload of a JWT without verifying it."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}


async def _token_request(
    session: aiohttp.ClientSession, config: AuthConfig, data: dict[str, str]
) -> dict[str, Any]:
    data = {**data, "client_id": config.client_id}
    try:
        async with session.post(
            config.token_url,
            data=data,
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            body = await resp.json(content_type=None)
            status = resp.status
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise ApiError(f"Token request failed: {err}") from err

    if status == 200 and isinstance(body, dict) and body.get("access_token"):
        return body
    error = body.get("error") if isinstance(body, dict) else None
    if status in (400, 401) and error in (
        "invalid_grant",
        "invalid_client",
        "unauthorized_client",
    ):
        raise AuthError(error)
    raise ApiError(f"Token endpoint returned HTTP {status} ({error})")


async def async_exchange_code(
    session: aiohttp.ClientSession, config: AuthConfig, code: str, verifier: str
) -> dict[str, Any]:
    """Exchange an authorization code for tokens."""
    return await _token_request(
        session,
        config,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.redirect_uri,
            "code_verifier": verifier,
        },
    )


class AnwbLaadpasClient:
    """Client for the charging sessions API with automatic token refresh."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        config: AuthConfig,
        refresh_token: str,
        on_refresh_token: Callable[[str], None] | None = None,
        access_token: str | None = None,
    ) -> None:
        """Initialize the client.

        on_refresh_token is called with every new refresh token, because the
        identity server rotates them and the old one stops working.
        """
        self._session = session
        self._config = config
        self._refresh_token = refresh_token
        self._on_refresh_token = on_refresh_token
        self._access_token = access_token
        self._expires_at = (
            float(jwt_claims(access_token).get("exp", 0)) if access_token else 0.0
        )
        self._lock = asyncio.Lock()

    @property
    def config(self) -> AuthConfig:
        """Return the auth configuration in use."""
        return self._config

    @property
    def refresh_token(self) -> str:
        """Return the current refresh token."""
        return self._refresh_token

    async def async_refresh_access_token(self) -> None:
        """Get a new access token using the refresh token."""
        async with self._lock:
            await self._refresh_locked()

    async def _refresh_locked(self) -> None:
        tokens = await _token_request(
            self._session,
            self._config,
            {"grant_type": "refresh_token", "refresh_token": self._refresh_token},
        )
        self._access_token = tokens["access_token"]
        self._expires_at = time.time() + float(tokens.get("expires_in", 3600))
        new_refresh = tokens.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            if self._on_refresh_token:
                self._on_refresh_token(new_refresh)

    async def _async_access_token(self, force_refresh: bool = False) -> str:
        async with self._lock:
            if (
                force_refresh
                or not self._access_token
                or time.time() > self._expires_at - EXPIRY_MARGIN
            ):
                await self._refresh_locked()
            assert self._access_token is not None
            return self._access_token

    async def async_get_user_id(self) -> str:
        """Return a stable id for the account (the 'sub' claim)."""
        claims = jwt_claims(await self._async_access_token())
        user_id = claims.get("sub") or claims.get("user_id")
        if not user_id:
            raise ApiError("Access token has no subject")
        return str(user_id)

    async def _async_request(
        self, method: str, path: str, params: dict[str, Any], *, raw: bool = False
    ) -> Any:
        """Call the API, refreshing the access token once on 401.

        Returns the ABP 'result', or the response bytes when raw is True.
        """
        url = f"{self._config.api_base}{path}"
        for attempt in range(2):
            token = await self._async_access_token(force_refresh=attempt > 0)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            try:
                async with self._session.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    allow_redirects=False,
                    timeout=REQUEST_TIMEOUT,
                ) as resp:
                    status = resp.status
                    location = resp.headers.get("Location", "")
                    body: Any = None
                    if status == 200:
                        body = (
                            await resp.read()
                            if raw
                            else await resp.json(content_type=None)
                        )
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                raise ApiError(f"{method} {path} failed: {err}") from err

            # Without a valid token the API redirects to /Error?statusCode=401
            # instead of answering 401 itself.
            unauthorized = status in (401, 403) or (
                300 <= status < 400 and "401" in location
            )
            if status == 200 and raw:
                return body
            if status == 200 and isinstance(body, dict):
                if body.get("unAuthorizedRequest"):
                    unauthorized = True
                elif not body.get("success", True):
                    message = (body.get("error") or {}).get("message")
                    raise ApiError(f"{method} {path} failed: {message}")
                else:
                    return body.get("result")
            if not unauthorized:
                raise ApiError(f"{method} {path} returned HTTP {status}")
            _LOGGER.debug("Unauthorized on %s, refreshing token", path)
        raise AuthError("Unauthorized after refreshing the access token")

    async def _async_get(self, path: str, params: dict[str, Any]) -> Any:
        return await self._async_request("GET", path, params)

    async def async_get_sessions(self, offset: int = 0, limit: int = 50) -> SessionPage:
        """Fetch one page of completed sessions, newest first."""
        result = await self._async_get(
            SESSIONS_PATH,
            {
                "SessionStatusFilter": "COMPLETED",
                "IncludeTotalCount": "true",
                "Sorting": "startDateTime DESC",
                "SkipCount": offset,
                "MaxResultCount": limit,
            },
        )
        if not isinstance(result, dict):
            raise ApiError("Unexpected sessions response")
        sessions: list[ChargingSession] = []
        for item in result.get("result") or []:
            try:
                sessions.append(ChargingSession.from_api(item))
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("Skipping session that could not be parsed: %s", err)
        total = (result.get("meta") or {}).get("totalCount")
        return SessionPage(
            total_count=int(total) if total is not None else len(sessions),
            sessions=sessions,
        )

    async def async_get_session_details(self, session_id: str) -> SessionDetails:
        """Fetch the extra fields of one session."""
        result = await self._async_get(SESSION_DETAIL_PATH, {"id": session_id})
        if not isinstance(result, dict):
            raise ApiError("Unexpected session detail response")
        return SessionDetails.from_api(result)

    async def async_get_invoices(self) -> list[Invoice]:
        """Fetch all invoices."""
        invoices: list[Invoice] = []
        offset = 0
        while True:
            result = await self._async_get(
                INVOICES_PATH,
                {"SkipCount": offset, "MaxResultCount": INVOICE_PAGE_SIZE},
            )
            if not isinstance(result, dict):
                raise ApiError("Unexpected invoices response")
            items = result.get("items") or []
            for item in items:
                try:
                    invoices.append(Invoice.from_api(item))
                except (KeyError, TypeError, ValueError) as err:
                    _LOGGER.warning(
                        "Skipping invoice that could not be parsed: %s", err
                    )
            offset += INVOICE_PAGE_SIZE
            if not items or offset >= int(result.get("totalCount") or 0):
                return invoices

    async def async_download_invoice(
        self, invoice: Invoice, specification: bool = False
    ) -> tuple[str, bytes]:
        """Download the invoice or its specification as PDF.

        Returns the file name suggested by the server and the content.
        """
        params: dict[str, Any] = {"id": invoice.id, "invoiceNumber": invoice.number}
        if specification:
            params["type"] = "specification"
        meta = await self._async_request("POST", INVOICE_DOWNLOAD_PATH, params)
        if not isinstance(meta, dict) or not meta.get("fileToken"):
            raise ApiError("Unexpected download response")
        content = await self._async_request(
            "GET",
            TEMP_FILE_PATH,
            {
                "fileType": meta.get("fileType", ""),
                "fileToken": meta["fileToken"],
                "fileName": meta.get("fileName", ""),
            },
            raw=True,
        )
        if not content.startswith(b"%PDF"):
            raise ApiError("Downloaded file is not a PDF")
        kind = "specification" if specification else "invoice"
        return str(meta.get("fileName") or f"{kind}-{invoice.number}.pdf"), content


# Headless login: the identity server shows plain HTML forms for the e-mail and
# password and for the verification code it e-mails. Posting those forms with
# the cookies they set is all the browser does.

LOGIN_TIMEZONE = "Europe/Amsterdam"
MAX_REDIRECTS = 10
FIELD_EMAIL = "EmailAddress"
FIELD_PASSWORD = "Password"
FIELD_CODE = "TwoFactorCode"


_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "hr", "img", "input", "link", "meta"}
)


@dataclass(slots=True)
class _Form:
    """A form on a login page: where it posts to and its hidden fields."""

    action: str | None
    fields: dict[str, str] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)


class _LoginPageParser(HTMLParser):
    """Collect the forms, a meta refresh and error messages from a page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_Form] = []
        self.refresh: str | None = None
        self.errors: list[str] = []
        self._error_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "form":
            self.forms.append(_Form(action=attr.get("action")))
        elif tag == "input" and self.forms:
            form = self.forms[-1]
            name = attr.get("name")
            if not name:
                return
            form.names.add(name)
            # Checkboxes are set by the caller; ASP.NET adds a hidden twin.
            if attr.get("type", "text").lower() == "hidden" and name not in (
                form.fields
            ):
                form.fields[name] = attr.get("value", "")
        elif tag == "meta" and attr.get("http-equiv", "").lower() == "refresh":
            content = attr.get("content", "")
            start = content.lower().find("url=")
            if start >= 0:
                self.refresh = content[start + 4 :].strip().strip("'\"") or None
        if tag in _VOID_TAGS:
            return
        css = attr.get("class", "")
        if self._error_depth:
            self._error_depth += 1
        elif "error" in css or "validation-summary" in css:
            self._error_depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self._error_depth and tag not in _VOID_TAGS:
            self._error_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._error_depth and data.strip():
            self.errors.append(data.strip())


@dataclass(slots=True)
class _Page:
    """A parsed HTML page and the URL it was served from."""

    url: str
    forms: list[_Form]
    refresh: str | None
    errors: list[str]

    @classmethod
    def parse(cls, url: str, html: str) -> _Page:
        parser = _LoginPageParser()
        parser.feed(html)
        return cls(url, parser.forms, parser.refresh, parser.errors)

    def form_with(self, name: str) -> _Form | None:
        """Return the form that has an input with this name."""
        return next((f for f in self.forms if name in f.names), None)


class PasswordLogin:
    """Log in with e-mail, password and the code the identity server e-mails.

    Use a session of its own (cookies are kept here, not in the session) and
    one instance per login attempt:

        login = PasswordLogin(session, config)
        if await login.async_submit_credentials(email, password):
            await login.async_submit_code(code)
        tokens = await login.async_exchange_code()
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        config: AuthConfig,
        timezone: str = LOGIN_TIMEZONE,
    ) -> None:
        """Initialize a login attempt."""
        self._session = session
        self._config = config
        self._timezone = timezone
        self._pkce = PkceLogin.generate()
        self._cookies: dict[str, str] = {}
        self._code_page: _Page | None = None
        self._auth_code: str | None = None

    @property
    def needs_code(self) -> bool:
        """Return True while the login waits for the e-mailed code."""
        return self._code_page is not None and self._auth_code is None

    async def async_submit_credentials(self, email: str, password: str) -> bool:
        """Post the e-mail address and password.

        Returns True when a verification code was e-mailed and must be passed to
        async_submit_code, False when the login finished without one.
        """
        page = await self._follow("GET", build_authorize_url(self._config, self._pkce))
        if page is None:
            return False
        form = page.form_with(FIELD_PASSWORD)
        if form is None:
            raise ApiError("No login form on the login page")
        data = {
            **form.fields,
            FIELD_EMAIL: email,
            FIELD_PASSWORD: password,
            "UserTimezone": self._timezone,
            "button": "login",
        }
        page = await self._follow("POST", self._action(page, form), data)
        if page is None:
            return False
        if page.form_with(FIELD_CODE) is not None:
            self._code_page = page
            return True
        if page.form_with(FIELD_PASSWORD) is not None:
            _LOGGER.debug("Login rejected: %s", "; ".join(page.errors))
            raise InvalidCredentials("; ".join(page.errors) or "login rejected")
        raise ApiError("Unexpected page after posting the login form")

    async def async_submit_code(self, code: str) -> None:
        """Post the verification code from the e-mail."""
        if self._code_page is None:
            raise ApiError("No verification code was requested")
        page = self._code_page
        form = page.form_with(FIELD_CODE)
        assert form is not None
        data = {
            **form.fields,
            FIELD_CODE: code.strip().replace(" ", ""),
            "RememberMachine": "true",
            "UserTimezone": self._timezone,
            "button": "login",
        }
        result = await self._follow("POST", self._action(page, form), data)
        if result is None:
            return
        if result.form_with(FIELD_CODE) is not None:
            # The page comes back with a fresh anti-forgery token.
            self._code_page = result
            _LOGGER.debug("Code rejected: %s", "; ".join(result.errors))
            raise InvalidTwoFactorCode("; ".join(result.errors) or "code rejected")
        raise ApiError("Unexpected page after posting the verification code")

    async def async_resend_code(self) -> None:
        """Ask the identity server to e-mail a new code."""
        if self._code_page is None:
            raise ApiError("No verification code was requested")
        page = await self._follow("GET", self._code_page.url)
        if page is None or page.form_with(FIELD_CODE) is None:
            raise ApiError("Unexpected page when asking for a new code")
        self._code_page = page

    async def async_exchange_code(self) -> dict[str, Any]:
        """Exchange the authorization code from the finished login for tokens."""
        if self._auth_code is None:
            raise ApiError("The login has not finished")
        return await async_exchange_code(
            self._session, self._config, self._auth_code, self._pkce.verifier
        )

    @staticmethod
    def _action(page: _Page, form: _Form) -> str:
        # An empty action posts back to the page itself, query string included.
        return urljoin(page.url, form.action) if form.action else page.url

    async def _follow(
        self, method: str, url: str, data: dict[str, str] | None = None
    ) -> _Page | None:
        """Request a URL and follow redirects and meta refreshes.

        Returns the page it ends on, or None when it reached the redirect URI
        with an authorization code (kept for async_exchange_code).
        """
        for _ in range(MAX_REDIRECTS):
            if url.startswith(self._config.redirect_uri):
                self._auth_code = parse_redirect_url(url, self._pkce.state)
                return None
            status, location, html = await self._request(method, url, data)
            if 300 <= status < 400 and location:
                url, method, data = urljoin(url, location), "GET", None
                continue
            if status != 200:
                raise ApiError(
                    f"Login page {urlparse(url).path} returned HTTP {status}"
                )
            page = _Page.parse(url, html)
            if page.refresh and not (
                page.form_with(FIELD_PASSWORD) or page.form_with(FIELD_CODE)
            ):
                url, method, data = urljoin(url, page.refresh), "GET", None
                continue
            return page
        raise ApiError("Too many redirects during login")

    async def _request(
        self, method: str, url: str, data: dict[str, str] | None
    ) -> tuple[int, str, str]:
        headers = {"Accept": "text/html,application/xhtml+xml"}
        if self._cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        try:
            async with self._session.request(
                method,
                url,
                data=data,
                headers=headers,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                for name, morsel in resp.cookies.items():
                    if morsel.value:
                        self._cookies[name] = morsel.value
                    else:
                        self._cookies.pop(name, None)
                html = await resp.text() if resp.status == 200 else ""
                return resp.status, resp.headers.get("Location", ""), html
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ApiError(f"Login request failed: {err}") from err
