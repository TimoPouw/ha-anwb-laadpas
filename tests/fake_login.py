"""A fake of the identity server's login pages (e-mail, password and code).

The HTML is a trimmed copy of the real pages: the same form fields, hidden
inputs and meta refresh, with fictional values.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, quote

from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from .conftest import IDP, PORTAL, TENANT_ID, FakeDeftpower

EMAIL = "driver@example.com"
PASSWORD = "correct horse"
CODE = "123456"
AUTH_CODE = "password-login-code"

LOGIN_PAGE = """<!DOCTYPE html>
<html><head><title>Deftpower</title></head><body>
<div class="language-selector"><input type="checkbox" id="language-selector__toggle" /></div>
{error}
<form class="form" data-action="disable-submit-button-on-submit" action="" method="post">
  <input type="hidden" id="ReturnUrl" name="ReturnUrl" value="{return_url}" />
  <input type="hidden" id="UserTimezone" name="UserTimezone" value="" />
  <input class="form__text" type="email" id="EmailAddress" name="EmailAddress" value="">
  <input class="form__text" type="password" id="Password" name="Password">
  <button class="form__button form__button--primary" name="button" value="login">Inloggen</button>
<input name="__RequestVerificationToken" type="hidden" value="{token}" /></form>
</body></html>"""

CODE_PAGE = """<!DOCTYPE html>
<html><head><title>Deftpower</title></head><body>
{error}
<form method="post" class="form" action="/account/two-factor-authentication?returnUrl={return_url_q}">
  <input type="hidden" id="UserTimezone" name="UserTimezone" value="" />
  <input type="hidden" class="form__switch-checkbox" id="TenantId" name="TenantId" value="{tenant}" />
  <div class="form__label-group">
    <input type="text" maxlength="6" data-type="two-factor-code" class="form__text" id="TwoFactorCode" name="TwoFactorCode" value="" />
  </div>
  <label class="form__switch">
    <input type="checkbox" class="form__switch-checkbox" id="RememberMachine" name="RememberMachine" value="true" />
    <span class="form__switch-label">Dit apparaat onthouden</span>
  </label>
  <button class="form__button form__button--primary" name="button" value="login">Verifi&#xEB;ren</button>
  <a class="form__button form__button--tertiary" href="/account/two-factor-authentication?returnUrl={return_url_q}">Nieuwe code</a>
<input name="__RequestVerificationToken" type="hidden" value="{token}" /><input name="RememberMachine" type="hidden" value="false" /></form>
</body></html>"""

DONE_PAGE = """<!DOCTYPE html>
<html><head><meta http-equiv="refresh" content="2;url={callback}" /></head>
<body><p>Je wordt doorgestuurd.</p></body></html>"""

ERROR = '<div class="validation-summary-errors"><ul><li>{message}</li></ul></div>'


class FakeLoginPages:
    """Serve the login pages and check what the client posts."""

    def __init__(self, mocker: AiohttpClientMocker, api: FakeDeftpower) -> None:
        """Register the login endpoints."""
        self.api = api
        self.mocker = mocker
        self.redirect_uris: dict[str, str] = {}
        self.sso_logins = 0
        self.require_code = True
        self.codes_sent = 0
        self.state: str | None = None
        self.posts: list[dict[str, Any]] = []
        self.token_counter = 0
        mocker.get(f"{IDP}/connect/authorize/callback", side_effect=self._callback)
        mocker.get(f"{IDP}/connect/authorize", side_effect=self._authorize)
        mocker.get(f"{IDP}/Account/Login", side_effect=self._login_page)
        mocker.post(f"{IDP}/Account/Login", side_effect=self._login_post)
        mocker.get(
            f"{IDP}/account/two-factor-authentication", side_effect=self._code_page
        )
        mocker.post(
            f"{IDP}/account/two-factor-authentication", side_effect=self._code_post
        )

    @property
    def return_url(self) -> str:
        return f"/connect/authorize/callback?state={self.state}&amp;nonce=n"

    def _token(self) -> str:
        self.token_counter += 1
        return f"antiforgery-{self.token_counter}"

    def _html(self, method: str, url: Any, html: str, **kwargs: Any) -> Any:
        return AiohttpClientMockResponse(
            method,
            url,
            text=html,
            headers={"Content-Type": "text/html; charset=utf-8"},
            **kwargs,
        )

    def _redirect(self, method: str, url: Any, location: str, **kwargs: Any) -> Any:
        return AiohttpClientMockResponse(
            method, url, status=302, headers={"Location": location}, **kwargs
        )

    async def _authorize(self, method: str, url: Any, data: Any) -> Any:
        query = parse_qs(url.query_string)
        state = query["state"][0]
        self.redirect_uris[state] = query["redirect_uri"][0]
        cookies = (self.mocker.mock_calls[-1][3] or {}).get("Cookie", "")
        if "idsrv.session=" in cookies:
            # Already logged in: straight back with a code, as for the app.
            self.sso_logins += 1
            return self._redirect(
                method, url, f"/connect/authorize/callback?state={state}"
            )
        self.state = state
        return_url = quote(f"/connect/authorize/callback?state={self.state}", safe="")
        return self._redirect(method, url, f"/Account/Login?ReturnUrl={return_url}")

    async def _login_page(self, method: str, url: Any, data: Any) -> Any:
        return self._html(
            method,
            url,
            LOGIN_PAGE.format(
                error="", return_url=self.return_url, token=self._token()
            ),
            cookies={"deftpower-antiforgery": "af-cookie"},
        )

    async def _login_post(self, method: str, url: Any, data: Any) -> Any:
        form = dict(data)
        self.posts.append(form)
        if form.get("EmailAddress") != EMAIL or form.get("Password") != PASSWORD:
            error = ERROR.format(message="Ongeldige inlogpoging.")
            return self._html(
                method,
                url,
                LOGIN_PAGE.format(
                    error=error, return_url=self.return_url, token=self._token()
                ),
            )
        if not self.require_code:
            return self._redirect(
                method,
                url,
                f"/connect/authorize/callback?state={self.state}",
                cookies={"idsrv.session": "session-cookie"},
            )
        return self._redirect(
            method,
            url,
            "/account/two-factor-authentication?ReturnUrl=x",
            cookies={"Identity.TwoFactorUserId": "two-factor-user"},
        )

    def _code_html(self, method: str, url: Any, error: str = "") -> Any:
        return self._html(
            method,
            url,
            CODE_PAGE.format(
                error=error,
                return_url_q=quote(f"/connect/authorize/callback?state={self.state}"),
                tenant=TENANT_ID,
                token=self._token(),
            ),
        )

    async def _code_page(self, method: str, url: Any, data: Any) -> Any:
        self.codes_sent += 1
        return self._code_html(method, url)

    async def _code_post(self, method: str, url: Any, data: Any) -> Any:
        form = dict(data)
        self.posts.append(form)
        if form.get("TwoFactorCode") != CODE:
            return self._code_html(method, url, ERROR.format(message="Ongeldige code."))
        callback = f"/connect/authorize/callback?state={self.state}&amp;nonce=n"
        return self._html(
            method,
            url,
            DONE_PAGE.format(callback=callback),
            cookies={"Identity.TwoFactorUserId": "", "idsrv.session": "session"},
        )

    async def _callback(self, method: str, url: Any, data: Any) -> Any:
        state = parse_qs(url.query_string)["state"][0]
        code = f"{AUTH_CODE}-{len(self.api.issued_codes) + self.sso_logins}"
        self.api.issued_codes[code] = state
        redirect_uri = self.redirect_uris.get(state, f"{PORTAL}/account/login")
        return AiohttpClientMockResponse(
            method,
            url,
            status=303,
            headers={
                "Location": f"{redirect_uri}?code={code}&state={state}"
                "&iss=https%3A%2F%2Faccount.example.test"
            },
        )
