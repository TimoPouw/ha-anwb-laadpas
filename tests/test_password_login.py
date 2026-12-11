"""Tests for logging in with e-mail, password and the e-mailed code."""

from __future__ import annotations

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.anwb_laadpas.api import _find_form
from custom_components.anwb_laadpas.const import CONF_REFRESH_TOKEN, DOMAIN

from .conftest import IDP, USER_ID, FakeDeftpower
from .fake_login import CODE, EMAIL, PASSWORD, FakeLoginPages


@pytest.fixture
def login_pages(
    aioclient_mock: AiohttpClientMocker, fake_api: FakeDeftpower
) -> FakeLoginPages:
    """Return the fake login pages."""
    return FakeLoginPages(aioclient_mock, fake_api)


async def _start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "password"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    return result["flow_id"]


def _cookie_header(aioclient_mock: AiohttpClientMocker, method: str, path: str) -> str:
    calls = [
        c
        for c in aioclient_mock.mock_calls
        if c[0].upper() == method and c[1].path == path
    ]
    return (calls[-1][3] or {}).get("Cookie", "")


async def test_password_login_with_code(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    login_pages: FakeLoginPages,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "code"
    assert result["description_placeholders"] == {"email": EMAIL}
    assert login_pages.codes_sent == 1

    # The login form was posted with its hidden fields and the anti-forgery
    # cookie it set.
    login_post = login_pages.posts[0]
    assert login_post["__RequestVerificationToken"] == "antiforgery-1"
    assert login_post["ReturnUrl"].startswith("/connect/authorize/callback?state=")
    assert "&nonce=n" in login_post["ReturnUrl"]
    assert login_post["UserTimezone"] == hass.config.time_zone
    assert "deftpower-antiforgery=af-cookie" in _cookie_header(
        aioclient_mock, "POST", "/Account/Login"
    )

    result = await hass.config_entries.flow.async_configure(
        flow_id, {"code": f" {CODE[:3]} {CODE[3:]} "}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == USER_ID
    assert result["result"].data[CONF_REFRESH_TOKEN] == fake_api.valid_refresh_token

    code_post = login_pages.posts[1]
    assert code_post["TwoFactorCode"] == CODE
    assert code_post["RememberMachine"] == "true"
    assert code_post["TenantId"]
    assert code_post["__RequestVerificationToken"] == "antiforgery-2"
    assert "Identity.TwoFactorUserId=two-factor-user" in _cookie_header(
        aioclient_mock, "POST", "/account/two-factor-authentication"
    )
    # The cleared cookie is not sent to the callback any more.
    callback_cookies = _cookie_header(
        aioclient_mock, "GET", "/connect/authorize/callback"
    )
    assert "Identity.TwoFactorUserId" not in callback_cookies
    assert "idsrv.session=session" in callback_cookies


async def test_password_login_without_code(
    hass: HomeAssistant, fake_api: FakeDeftpower, login_pages: FakeLoginPages
) -> None:
    login_pages.require_code = False
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert login_pages.codes_sent == 0


async def test_password_login_wrong_password(
    hass: HomeAssistant, fake_api: FakeDeftpower, login_pages: FakeLoginPages
) -> None:
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "invalid_credentials"}

    # A second attempt starts a new login and works.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": PASSWORD}
    )
    assert result["step_id"] == "code"


async def test_password_login_wrong_code_then_resend(
    hass: HomeAssistant, fake_api: FakeDeftpower, login_pages: FakeLoginPages
) -> None:
    flow_id = await _start(hass)
    await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(flow_id, {"code": "000000"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "code"
    assert result["errors"] == {"base": "invalid_two_factor_code"}

    # An empty code asks for a new one.
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["step_id"] == "code_resent"
    assert result["errors"] == {}
    assert login_pages.codes_sent == 2

    result = await hass.config_entries.flow.async_configure(flow_id, {"code": CODE})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Every post uses the anti-forgery token of the page it came from.
    assert login_pages.posts[-1]["__RequestVerificationToken"] == "antiforgery-4"


async def test_password_login_cannot_connect(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.get(f"{IDP}/connect/authorize", status=500)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"email": EMAIL, "password": PASSWORD}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reauth_with_password(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    login_pages: FakeLoginPages,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "password"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_REFRESH_TOKEN] == fake_api.valid_refresh_token


def test_find_form_reads_hidden_fields() -> None:
    html = (
        '<input name="outside" type="hidden" value="1">'
        '<form action="/post?a=1&amp;b=2">'
        '<input type="hidden" name="Token" value="t1">'
        '<input type="checkbox" name="Remember" value="true">'
        '<input type="hidden" name="Remember" value="false">'
        '<input type="text" name="TwoFactorCode">'
        "</form>"
    )
    assert _find_form("https://idp.test/page", html, "TwoFactorCode") == (
        "https://idp.test/post?a=1&b=2",
        {"Token": "t1", "Remember": "false"},
    )
    assert _find_form("https://idp.test/page", html, "Password") is None
