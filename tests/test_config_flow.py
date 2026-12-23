"""Tests of the configuration flow."""

from __future__ import annotations

import asyncio
import ssl

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    start_reauth_flow,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import trustme

from custom_components.runsten.const import (
    CONF_CA_CERT,
    CONF_HOSTED,
    CONF_TRACK_LOCATION,
    DOMAIN,
    SECTION_ADVANCED,
)

from .conftest import (
    HOSTED,
    TOKEN,
    URL,
    account as hosted_account,
    hosted_entry,
    mock_hosted,
    setup,
)


def _input(token: str = TOKEN, url: str = URL) -> dict:
    return {CONF_TOKEN: token, SECTION_ADVANCED: {CONF_URL: url}}


async def _start(hass: HomeAssistant) -> str:
    """Start a flow, and choose the access token in its menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["oauth", "token"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "token"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "token"
    return result["flow_id"]


async def test_hosted(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """A token of my.runsten.app, the default URL, makes an entry of the hosted offer."""
    mock_hosted(aioclient_mock)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, _input(f" {TOKEN} ")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "my.runsten.app"
    assert result["data"] == {CONF_URL: URL, CONF_TOKEN: TOKEN, CONF_HOSTED: True}
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {TOKEN}"


async def test_custom_instance(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An instance that does not know the hosted API is read through the core's."""
    base = "https://runsten.example.org"
    aioclient_mock.get(base + "/api/cloud/homeassistant/account", status=404)
    aioclient_mock.get(base + "/api/v1/vehicles", json={"items": []})
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, _input(url="runsten.example.org/")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "runsten.example.org"
    assert result["data"] == {CONF_URL: base, CONF_TOKEN: TOKEN, CONF_HOSTED: False}


async def test_errors_then_success(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Each error is told on the form, which can be sent again."""
    flow_id = await _start(hass)

    result = await hass.config_entries.flow.async_configure(flow_id, _input("abc"))
    assert result["errors"] == {CONF_TOKEN: "invalid_token"}

    result = await hass.config_entries.flow.async_configure(
        flow_id, _input(url="ftp://example.org")
    )
    assert result["errors"] == {"base": "invalid_url"}

    aioclient_mock.get(HOSTED + "account", status=401)
    result = await hass.config_entries.flow.async_configure(flow_id, _input())
    assert result["errors"] == {"base": "invalid_auth"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(HOSTED + "account", exc=aiohttp.ClientConnectionError())
    result = await hass.config_entries.flow.async_configure(flow_id, _input())
    assert result["errors"] == {"base": "cannot_connect"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(HOSTED + "account", status=404)
    aioclient_mock.get(URL + "/api/v1/vehicles", status=404)
    result = await hass.config_entries.flow.async_configure(flow_id, _input())
    assert result["errors"] == {"base": "cannot_connect"}

    aioclient_mock.clear_requests()
    mock_hosted(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(flow_id, _input())
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_already_configured(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The same token of the same instance is connected once."""
    hosted_entry().add_to_hass(hass)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, _input())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """A new token replaces the one refused."""
    mock_hosted(aioclient_mock)
    entry = hosted_entry()
    await setup(hass, entry)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: "rst_new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == "rst_new"
    assert entry.data[CONF_URL] == URL


async def test_options(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The position can be turned off."""
    mock_hosted(aioclient_mock)
    entry = hosted_entry()
    await setup(hass, entry)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_TRACK_LOCATION: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_TRACK_LOCATION: False}


async def test_private_ca(hass: HomeAssistant, socket_enabled: None) -> None:
    """Verify a local HTTPS server during detection, setup and reauthentication."""
    ca = trustme.CA()
    pem = ca.cert_pem.bytes().decode().strip()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    valid = ca.issue_cert("127.0.0.1")
    valid.configure_cert(tls)
    app = web.Application()

    # Only loopback exercises certificate verification. API mocks skip TLS.
    async def vehicles(request):
        return web.json_response({"items": []})

    app.router.add_get("/api/v1/vehicles", vehicles)
    server = TestServer(app)
    await server.start_server(ssl=tls)
    # Debug mode reports expected client handshake refusals as server errors.
    loop = asyncio.get_running_loop()
    debug = loop.get_debug()
    loop.set_debug(False)
    try:
        url = str(server.make_url("/"))
        flow = await _start(hass)
        data = _input(url=url)
        result = await hass.config_entries.flow.async_configure(flow, data)
        assert result["errors"] == {"base": "invalid_certificate"}
        data[SECTION_ADVANCED][CONF_CA_CERT] = pem
        result = await hass.config_entries.flow.async_configure(flow, data)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_CA_CERT] == pem

        ca.issue_cert("wrong.example.org").configure_cert(tls)
        result = await start_reauth_flow(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: "rst_new", CONF_CA_CERT: pem}
        )
        assert result["errors"] == {"base": "invalid_certificate"}
    finally:
        await server.close()
        loop.set_debug(debug)


async def test_invalid_ca(hass: HomeAssistant) -> None:
    flow = await _start(hass)
    for url, error in [
        (URL, "ca_requires_self_hosted"),
        ("http://example.org", "ca_requires_self_hosted"),
        ("https://example.org", "invalid_ca"),
    ]:
        data = _input(url=url)
        data[SECTION_ADVANCED][CONF_CA_CERT] = "bad certificate"
        result = await hass.config_entries.flow.async_configure(flow, data)
        assert result["errors"] == {"base": error}


async def test_rotate_ca(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    base = "https://runsten.example.org"
    old = trustme.CA().cert_pem.bytes().decode().strip()
    new = trustme.CA().cert_pem.bytes().decode().strip()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: base, CONF_TOKEN: TOKEN, CONF_HOSTED: False, CONF_CA_CERT: old},
        options={CONF_TRACK_LOCATION: False},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    account = base + "/api/cloud/homeassistant/account"
    aioclient_mock.get(account, exc=aiohttp.ClientConnectionError())
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CA_CERT: new}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_CA_CERT] == old
    aioclient_mock.clear_requests()
    aioclient_mock.get(account, status=404)
    aioclient_mock.get(base + "/api/v1/vehicles", json={"items": []})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CA_CERT: new}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_CA_CERT] == new
    assert entry.options == {CONF_TRACK_LOCATION: False}
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {TOKEN}"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert CONF_CA_CERT not in entry.data
    assert entry.state is ConfigEntryState.LOADED


async def test_custom_hosted_api_rejects_ca(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    base = "https://runsten.example.org"
    aioclient_mock.get(
        base + "/api/cloud/homeassistant/account", json=hosted_account("plus")
    )
    data = _input(url=base)
    data[SECTION_ADVANCED][CONF_CA_CERT] = trustme.CA().cert_pem.bytes().decode()
    result = await hass.config_entries.flow.async_configure(await _start(hass), data)
    assert result["errors"] == {"base": "ca_requires_self_hosted"}


async def test_rotate_ca_and_token(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    base = "https://runsten.example.org"
    old = trustme.CA().cert_pem.bytes().decode().strip()
    new = trustme.CA().cert_pem.bytes().decode().strip()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: base, CONF_TOKEN: TOKEN, CONF_HOSTED: False, CONF_CA_CERT: old},
        options={CONF_TRACK_LOCATION: False, "share_power": True},
    )
    entry.add_to_hass(hass)
    endpoint = base + "/api/cloud/homeassistant/account"
    aioclient_mock.get(endpoint, status=401)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CA_CERT: new}
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["data_schema"].schema[CONF_CA_CERT].config["multiline"]
    data = {CONF_TOKEN: "rst_new", CONF_CA_CERT: new}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_CA_CERT] == old
    assert entry.data[CONF_TOKEN] == TOKEN
    assert entry.options["share_power"]
    aioclient_mock.clear_requests()
    aioclient_mock.get(endpoint, status=404)
    aioclient_mock.get(base + "/api/v1/vehicles", json={"items": []})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_CA_CERT] == new
    assert entry.data[CONF_TOKEN] == "rst_new"
    assert entry.options == {CONF_TRACK_LOCATION: False}
