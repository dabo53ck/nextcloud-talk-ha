"""Tests for the Nextcloud Talk API client (``api.py``)."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import re
import socket
import ssl
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from custom_components.nextcloud_talk import api
from custom_components.nextcloud_talk.api import (
    TRANSIENT_ERRORS,
    ChatMessage,
    LoginCredentials,
    LoginFlow,
    NextcloudTalkAuthError,
    NextcloudTalkBadRequestError,
    NextcloudTalkBruteForceError,
    NextcloudTalkClient,
    NextcloudTalkConnectFailedError,
    NextcloudTalkConnectionError,
    NextcloudTalkEditTooOldError,
    NextcloudTalkError,
    NextcloudTalkFileTooLargeError,
    NextcloudTalkForbiddenError,
    NextcloudTalkInvalidResponseError,
    NextcloudTalkMaintenanceError,
    NextcloudTalkMessageTooLongError,
    NextcloudTalkNoHttpsError,
    NextcloudTalkNotAllowedError,
    NextcloudTalkNotFoundError,
    NextcloudTalkNotNextcloudError,
    NextcloudTalkNotSupportedError,
    NextcloudTalkPreconditionError,
    NextcloudTalkRedirectError,
    NextcloudTalkServerError,
    NextcloudTalkShareLimitError,
    NextcloudTalkSSLError,
    NextcloudTalkStorageFullError,
    NextcloudTalkTimeoutError,
    NextcloudTalkUnavailableError,
    Permission,
    Room,
    RoomType,
    SendResult,
    TalkCapabilities,
    UnavailableReason,
    UnsupportedFeature,
    UserMatch,
    async_get_server_status,
    async_poll_login_flow,
    async_start_login_flow,
    caption_length,
    is_valid_token,
    message_length,
    normalize_url,
    safe_file_name,
)
from custom_components.nextcloud_talk.const import (
    LOGIN_FLOW_DEVICE_NAME,
    USER_AGENT,
    VERSION,
)

from .conftest import (
    APP_PASSWORD,
    APP_PASSWORD_URL,
    AUTOCOMPLETE,
    CAPABILITIES,
    CLOUD_USER,
    DAV,
    DISPLAY_NAME,
    GET_APP_PASSWORD,
    LOGIN_FLOW,
    LOGIN_FLOW_POLL,
    LOGIN_NAME,
    REFERENCE_FILE,
    REFERENCE_TEXT,
    SHARES,
    STATUS,
    TALK_CHAT,
    TALK_REACTION,
    TALK_ROOM,
    TOKEN,
    URL_BASE,
    USER_ID,
    load_fixture,
    ocs,
    responses,
)
from .ha_testing import AiohttpClientMocker

DRAFT = "Talk/Alex-abcd1234/Draft"
DRAFT_UPLOAD = re.compile(rf"^{re.escape(DAV)}/{DRAFT}/[0-9a-f]{{32}}\.jpg$")
# "snapshot 2026-01-01 00-00-00 a1b2c3.jpg", percent-encoded
CLASSIC_NAME = r"snapshot%20\d{4}-\d\d-\d\d%20\d\d-\d\d-\d\d%20[0-9a-f]{6}\.jpg"
CLASSIC_UPLOAD = re.compile(rf"^{re.escape(DAV)}/Talk/{CLASSIC_NAME}$")
IMAGE = b"\xff\xd8\xff\xe0 fake jpeg"


@pytest.fixture(autouse=True)
def _no_lookup_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The message ID lookup waits between tries; not in tests."""
    monkeypatch.setattr(api, "REFERENCE_LOOKUP_DELAY", 0)


@pytest.fixture
def session(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> aiohttp.ClientSession:
    """Home Assistant's (mocked) session."""
    return async_get_clientsession(hass)


@pytest.fixture
def client(session: aiohttp.ClientSession) -> NextcloudTalkClient:
    """A client for the test account, user id known."""
    return NextcloudTalkClient(session, URL_BASE, LOGIN_NAME, APP_PASSWORD, USER_ID)


async def _load_capabilities(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    fixture: str = "capabilities.json",
) -> TalkCapabilities:
    aioclient_mock.get(CAPABILITIES, json=load_fixture(fixture))
    capabilities = await client.async_get_capabilities()
    aioclient_mock.clear_requests()
    return capabilities


@pytest.fixture
async def ready_client(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> NextcloudTalkClient:
    """A client with the capabilities of Talk 25 loaded."""
    await _load_capabilities(client, aioclient_mock)
    return client


@pytest.fixture
async def old_client(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> NextcloudTalkClient:
    """A client for a Talk without attachment endpoint (classic shares)."""
    await _load_capabilities(client, aioclient_mock, "capabilities_old_talk.json")
    return client


def _call(aioclient_mock: AiohttpClientMocker, index: int = -1) -> Any:
    return aioclient_mock.mock_calls[index]


def _history(reference: str = REFERENCE_FILE) -> dict[str, Any]:
    history = load_fixture("chat_history.json")
    history["ocs"]["data"][0]["referenceId"] = reference
    return history


def _room_data(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = dict(load_fixture("rooms.json")["ocs"]["data"][0])
    data.update(changes)
    return data


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://cloud.example.com", "https://cloud.example.com"),
        ("cloud.example.com", "https://cloud.example.com"),
        ("  HTTPS://Cloud.Example.com:443/  ", "https://cloud.example.com"),
        ("http://cloud.example.com:8080/", "http://cloud.example.com:8080"),
        ("https://cloud.example.com/index.php", "https://cloud.example.com"),
        (
            "https://cloud.example.com/index.php/apps/spreed/?x=1#y",
            "https://cloud.example.com",
        ),
        ("https://cloud.example.com/call/abcd1234", "https://cloud.example.com"),
        ("https://example.com/nextcloud/", "https://example.com/nextcloud"),
        ("https://example.com/nextcloud/apps/files", "https://example.com/nextcloud"),
        ("https://user:secret@cloud.example.com/", "https://cloud.example.com"),
        ("http://[2001:db8::1]:8443/nc/", "http://[2001:db8::1]:8443/nc"),
        ("192.0.2.10/status.php", "https://192.0.2.10"),
        # Names without a dot, and container names with an underscore.
        ("http://nextcloud_app:8080", "http://nextcloud_app:8080"),
        ("localhost:8080", "https://localhost:8080"),
        ("cloud.example.com.", "https://cloud.example.com"),
        ("https://bücher.example", "https://xn--bcher-kva.example"),
    ],
)
def test_normalize_url(raw: str, expected: str) -> None:
    """Typed and pasted addresses become one base address."""
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://cloud.example.com",
        "https://",
        "https://host:abc",
        "keine adresse",
        "https://cloud example.com",
        "cloud..example.com",
        "-cloud.example.com",
        "cloud-.example.com",
        "cloud.example!.com",
        "192.0.2.300",
        f"{'a' * 64}.example.com",
    ],
)
def test_normalize_url_rejects(raw: str) -> None:
    """Anything that is not an http(s) address with a valid host is refused.

    Without this, an address with a space fails only when connecting, and
    the form then says that Nextcloud cannot be reached.
    """
    with pytest.raises(ValueError):
        normalize_url(raw)


@pytest.mark.parametrize(
    ("token", "valid"),
    [
        ("abcd1234", True),
        ("abcd", True),
        ("a" * 30, True),
        ("abc", False),
        ("a" * 31, False),
        ("ABCD1234", False),
        ("abcd/../x", False),
        ("", False),
    ],
)
def test_is_valid_token(token: str, valid: bool) -> None:
    """Only tokens of Talk's form are accepted."""
    assert is_valid_token(token) is valid


def test_message_length() -> None:
    """Text is counted after PHP's trim, in characters."""
    assert message_length("  Hello\n") == 5
    assert message_length("Grüße 👋") == 7
    assert message_length(" \t\n") == 0


def test_caption_length() -> None:
    """Captions count as Talk's JSON: umlaut 6, emoji 12, slash 2."""
    assert caption_length("abc") == 3
    assert caption_length("ä") == 6
    assert caption_length("👋") == 12
    assert caption_length("a/b") == 4
    assert caption_length('"\\') == 4
    assert caption_length("  x  ") == 1


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("snapshot.jpg", "snapshot.jpg"),
        ("/media/local/garden/snapshot.jpg", "snapshot.jpg"),
        ("C:\\Users\\x\\photo.png", "photo.png"),
        ('bad:name*?"<>|.gif', "bad_name______.gif"),
        ("  .hidden  ", "hidden"),
        ("", "file"),
        ("...", "file"),
        ("line\nbreak.txt", "line_break.txt"),
    ],
)
def test_safe_file_name(name: str, expected: str) -> None:
    """File names are cleaned but keep their extension."""
    assert safe_file_name(name) == expected


def test_safe_file_name_shortens_long_names() -> None:
    """Long names are cut to 200 bytes, the extension stays."""
    name = safe_file_name("ü" * 300 + ".jpeg")
    assert name.endswith(".jpeg")
    assert len(name.encode()) <= 200

    assert safe_file_name("x" * 300) == "x" * 200


def test_user_agent_is_not_a_talk_app() -> None:
    """Talk checks the version of its own apps; we must not look like one."""
    assert USER_AGENT == f"Nextcloud Talk HA/{VERSION} (Home Assistant)"
    for agent in (USER_AGENT, LOGIN_FLOW_DEVICE_NAME):
        assert "Nextcloud-Talk" not in agent
        assert not agent.startswith("Mozilla/")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_error_text_and_translation() -> None:
    """Errors carry status, reason, translation key and placeholders."""
    err = NextcloudTalkForbiddenError("send message: not allowed", status=403)
    assert str(err) == "send message: not allowed (HTTP 403)"
    assert err.status == 403
    assert err.translation_key == "forbidden"
    assert err.translation_placeholders == {"reason": "send message: not allowed"}

    plain = NextcloudTalkError("Something")
    assert str(plain) == "Something"
    assert plain.translation_key == "api_error"


def test_error_placeholders() -> None:
    """Errors with details pass them on as placeholders."""
    too_long = NextcloudTalkMessageTooLongError(32001, 32000)
    assert too_long.translation_placeholders["length"] == "32001"
    assert too_long.translation_placeholders["max_length"] == "32000"
    assert too_long.translation_key == "message_too_long"
    unknown = NextcloudTalkMessageTooLongError(None, None, status=413)
    assert unknown.translation_key == "message_too_long_server"
    assert unknown.translation_placeholders["length"] == "?"
    assert str(unknown) == "Message too long (HTTP 413)"

    bad = NextcloudTalkBadRequestError("reply-to", status=400)
    assert bad.translation_placeholders["error"] == "reply-to"
    assert NextcloudTalkEditTooOldError().error == "age"
    assert NextcloudTalkEditTooOldError().translation_key == "edit_too_old"

    unsupported = NextcloudTalkNotSupportedError(UnsupportedFeature.REACTIONS)
    assert unsupported.translation_key == "reactions_unsupported"

    unavailable = NextcloudTalkUnavailableError(
        UnavailableReason.TALK_TOO_OLD, talk_version="18.0.0"
    )
    assert unavailable.translation_key == "talk_too_old"
    assert unavailable.translation_placeholders["talk_version"] == "18.0.0"
    assert (
        NextcloudTalkUnavailableError(
            UnavailableReason.TALK_MISSING
        ).translation_placeholders["talk_version"]
        == "?"
    )


def test_transient_errors() -> None:
    """Network, server and brute-force errors are the temporary ones."""
    assert issubclass(NextcloudTalkTimeoutError, TRANSIENT_ERRORS)
    assert issubclass(NextcloudTalkMaintenanceError, TRANSIENT_ERRORS)
    assert issubclass(NextcloudTalkBruteForceError, TRANSIENT_ERRORS)
    assert not issubclass(NextcloudTalkAuthError, TRANSIENT_ERRORS)
    assert not issubclass(NextcloudTalkShareLimitError, TRANSIENT_ERRORS)


# ---------------------------------------------------------------------------
# Before signing in
# ---------------------------------------------------------------------------


async def test_server_status(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """status.php shows that the address leads to Nextcloud."""
    aioclient_mock.get(STATUS, json=load_fixture("status.json"))

    status = await async_get_server_status(session, "cloud.example.com/")

    assert status.base_url == URL_BASE
    assert status.installed
    assert not status.maintenance
    assert not status.needs_db_upgrade
    assert status.version == "35.0.4.1"
    assert status.version_string == "35.0.4"
    assert status.product_name == "Nextcloud"
    headers = _call(aioclient_mock)[3]
    assert "Authorization" not in headers
    assert headers["User-Agent"] == USER_AGENT


@pytest.mark.parametrize(
    ("location", "base_url"),
    [
        (f"{URL_BASE}/status.php", URL_BASE),
        (
            "https://cloud.example.com:8443/nc/status.php",
            "https://cloud.example.com:8443/nc",
        ),
        ("/nc/status.php", "http://cloud.example.com/nc"),
    ],
    ids=["https", "port_and_path", "relative"],
)
async def test_server_status_after_redirect(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    location: str,
    base_url: str,
) -> None:
    """Redirects on the same host are followed; the last address counts."""
    aioclient_mock.get(
        "http://cloud.example.com/status.php",
        status=301,
        headers={"Location": location},
    )
    aioclient_mock.get(
        URL("http://cloud.example.com/status.php").join(URL(location)),
        json=load_fixture("status.json"),
    )

    status = await async_get_server_status(session, "http://cloud.example.com")

    assert status.base_url == base_url
    assert aioclient_mock.call_count == 2


@pytest.mark.parametrize(
    ("start", "location", "target"),
    [
        (URL_BASE, "https://other.example.net/status.php", "https://other.example.net"),
        (URL_BASE, "http://cloud.example.com/status.php", "http://cloud.example.com"),
        (URL_BASE, "ftp://cloud.example.com/status.php", "ftp://cloud.example.com"),
    ],
    ids=["other_host", "https_to_http", "other_scheme"],
)
async def test_server_status_redirect_elsewhere(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    start: str,
    location: str,
    target: str,
) -> None:
    """A redirect to another host or from https to http is not followed.

    The sign-in that follows would send the app password there.
    """
    aioclient_mock.get(
        f"{start}/status.php", status=302, headers={"Location": location}
    )

    with pytest.raises(NextcloudTalkRedirectError) as err:
        await async_get_server_status(session, start)

    assert err.value.target == target
    assert err.value.translation_placeholders["url"] == target
    # Logs get the reason only, never the address.
    assert target not in str(err.value)
    assert aioclient_mock.call_count == 1


async def test_server_status_too_many_redirects(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """A redirect loop ends after a few hops."""
    aioclient_mock.get(STATUS, status=307, headers={"Location": STATUS})

    with pytest.raises(NextcloudTalkInvalidResponseError, match="redirects"):
        await async_get_server_status(session, URL_BASE)

    assert aioclient_mock.call_count == api._MAX_STATUS_REDIRECTS + 1


@pytest.mark.parametrize(
    "location",
    ["http://[::1", "https://cloud.example.com:99999/"],
    ids=["ipv6", "port"],
)
async def test_server_status_broken_redirect(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker, location: str
) -> None:
    """A redirect to an address that is not one is an unexpected answer."""
    aioclient_mock.get(STATUS, status=301, headers={"Location": location})

    with pytest.raises(NextcloudTalkInvalidResponseError, match="broken redirect"):
        await async_get_server_status(session, URL_BASE)

    assert aioclient_mock.call_count == 1


async def test_requests_never_follow_redirects(
    hass: HomeAssistant,
    client: NextcloudTalkClient,
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """aiohttp must not follow redirects on its own.

    Signed-in requests would take the credentials along, and the address
    check of status.php would be skipped. The mocked session ignores
    ``allow_redirects``, so the spy looks at the arguments.
    """
    aioclient_mock.get(STATUS, json=load_fixture("status.json"))
    aioclient_mock.post(LOGIN_FLOW, json=load_fixture("login_flow_init.json"))
    aioclient_mock.post(LOGIN_FLOW_POLL, status=404, json=[])
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))

    with patch.object(session, "request", wraps=session.request) as spy:
        await async_get_server_status(session, URL_BASE)
        await async_start_login_flow(session, URL_BASE)
        await async_poll_login_flow(session, URL_BASE, "token")
        await client.async_get_user()

    assert len(spy.call_args_list) == 4
    assert all(call.kwargs["allow_redirects"] is False for call in spy.call_args_list)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            {"status": 200, "text": "<html>Router login</html>"},
            NextcloudTalkNotNextcloudError,
        ),
        ({"status": 200, "json": {"installed": "yes"}}, NextcloudTalkNotNextcloudError),
        ({"status": 404, "text": "Not found"}, NextcloudTalkNotNextcloudError),
        ({"status": 502, "text": "Bad gateway"}, NextcloudTalkServerError),
        (
            {"status": 503, "headers": {"X-Nextcloud-Maintenance-Mode": "1"}},
            NextcloudTalkMaintenanceError,
        ),
    ],
)
async def test_server_status_errors(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """Other servers and broken answers are told apart."""
    aioclient_mock.get(STATUS, **answer)

    with pytest.raises(error):
        await async_get_server_status(session, URL_BASE)


async def test_start_login_flow(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """The browser sign-in starts with the device name as User-Agent."""
    aioclient_mock.post(LOGIN_FLOW, json=load_fixture("login_flow_init.json"))

    flow = await async_start_login_flow(session, f"{URL_BASE}/index.php")

    assert flow.login_url.startswith(f"{URL_BASE}/index.php/login/v2/flow/")
    assert flow.poll_token == "p" * 128
    assert "p" * 128 not in repr(flow)
    assert _call(aioclient_mock)[3]["User-Agent"] == LOGIN_FLOW_DEVICE_NAME


@pytest.mark.parametrize(
    "body",
    [
        {"poll": {"token": "x"}},
        {"poll": {"token": "x"}, "login": "javascript:alert(1)"},
        {"login": "https://cloud.example.com/index.php/login/v2/flow/x"},
        [],
    ],
)
async def test_start_login_flow_invalid(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    body: Any,
) -> None:
    """Only a complete answer with a web link starts the sign-in."""
    aioclient_mock.post(LOGIN_FLOW, json=body)

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await async_start_login_flow(session, URL_BASE)


async def test_start_login_flow_error(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """Server errors are mapped as usual."""
    aioclient_mock.post(LOGIN_FLOW, status=500, text="Internal Server Error")

    with pytest.raises(NextcloudTalkServerError):
        await async_start_login_flow(session, URL_BASE)


async def test_poll_login_flow(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """Polling gives None until approval, then the credentials once."""
    aioclient_mock.post(
        LOGIN_FLOW_POLL,
        side_effect=responses(
            {"status": 404, "json": []},
            {"status": 200, "json": load_fixture("login_flow_poll.json")},
        ),
    )

    assert await async_poll_login_flow(session, URL_BASE, "p" * 128) is None
    credentials = await async_poll_login_flow(session, URL_BASE, "p" * 128)

    assert credentials == LoginCredentials(
        login_name="homeassistant", app_password="test-app-password-" + "x" * 54
    )
    assert "test-app-password" not in repr(credentials)
    method, url, data, _headers = _call(aioclient_mock)
    assert method == "POST"
    # Always the address that was entered, never the endpoint from the answer.
    assert str(url) == LOGIN_FLOW_POLL
    assert data == {"token": "p" * 128}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            {"status": 200, "json": {"loginName": "x"}},
            NextcloudTalkInvalidResponseError,
        ),
        ({"status": 200, "text": "<html></html>"}, NextcloudTalkInvalidResponseError),
        ({"status": 403, "json": []}, NextcloudTalkForbiddenError),
    ],
)
async def test_poll_login_flow_errors(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """Broken answers raise instead of looking like "not yet"."""
    aioclient_mock.post(LOGIN_FLOW_POLL, **answer)

    with pytest.raises(error):
        await async_poll_login_flow(session, URL_BASE, "token")


def test_login_flow_repr_hides_token() -> None:
    """The poll token is a secret for 20 minutes."""
    assert "secret" not in repr(LoginFlow(login_url="https://x", poll_token="secret"))


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


async def test_headers(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """Basic auth with the login name (UTF-8), OCS header, own User-Agent."""
    client = NextcloudTalkClient(session, "cloud.example.com", "jürgen", "pw")
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))

    await client.async_get_user()

    headers = _call(aioclient_mock)[3]
    expected = base64.b64encode("jürgen:pw".encode()).decode()
    assert headers["Authorization"] == f"Basic {expected}"
    assert headers["OCS-APIRequest"] == "true"
    assert headers["Accept"] == "application/json"
    assert headers["User-Agent"] == USER_AGENT
    assert client.base_url == URL_BASE


def test_client_rejects_bad_address(session: aiohttp.ClientSession) -> None:
    """A stored address that is not an address is a programming error."""
    with pytest.raises(ValueError):
        NextcloudTalkClient(session, "ftp://x", LOGIN_NAME, APP_PASSWORD)


@pytest.mark.parametrize(
    ("exc", "connect_failed"),
    [
        (
            aiohttp.ClientConnectorError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                socket.gaierror(-3, "Temporary failure in name resolution"),
            ),
            True,
        ),
        (
            aiohttp.ClientConnectorError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                OSError(111, "Connect call failed"),
            ),
            True,
        ),
        (aiohttp.ServerDisconnectedError(), False),
        (aiohttp.ClientPayloadError("cut off"), False),
        (TimeoutError(), False),
    ],
    ids=["dns", "refused", "disconnected", "payload", "timeout"],
)
async def test_connect_failed(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    exc: Exception,
    connect_failed: bool,
) -> None:
    """Only a connection that never opened says the request was not sent."""
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", exc=exc)

    with pytest.raises(NextcloudTalkConnectionError) as err:
        await client.async_send_message(TOKEN, "Hi")

    assert isinstance(err.value, NextcloudTalkConnectFailedError) is connect_failed
    timeout = isinstance(exc, TimeoutError)
    assert err.value.translation_key == ("timeout" if timeout else "cannot_connect")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            aiohttp.ClientConnectorError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                OSError(111, "Connect call failed ('192.0.2.10', 443)"),
            ),
            NextcloudTalkConnectionError,
        ),
        (
            aiohttp.ClientConnectorCertificateError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                ssl.SSLCertVerificationError(
                    1,
                    "Hostname mismatch, certificate is not valid for 'cloud.example.com'.",
                ),
            ),
            NextcloudTalkSSLError,
        ),
        (
            aiohttp.ClientConnectorError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                socket.gaierror(-2, "Name or service not known"),
            ),
            NextcloudTalkConnectionError,
        ),
        (aiohttp.ServerDisconnectedError(), NextcloudTalkConnectionError),
    ],
)
async def test_error_text_without_address(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    expected: type[Exception],
) -> None:
    """aiohttp names host and address in its messages; we do not."""
    caplog.set_level(logging.DEBUG, logger="custom_components.nextcloud_talk")
    aioclient_mock.get(CLOUD_USER, exc=exc)

    with pytest.raises(expected) as err:
        await client.async_get_user()

    assert str(err.value).startswith(type(exc).__name__)
    for text in (str(err.value), caplog.text):
        assert "cloud.example.com" not in text
        assert "192.0.2.10" not in text
        assert APP_PASSWORD not in text


def test_describe_os_error() -> None:
    """Plain OS errors are described by their number, not their text."""
    assert api._describe(OSError(113, "No route to 192.0.2.10")) == (
        "OSError (No route to host)"
    )
    assert api._describe(ValueError("x")) == "ValueError"


@pytest.mark.parametrize(
    ("exc", "key"),
    [
        (
            aiohttp.ClientConnectorCertificateError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                ssl.SSLCertVerificationError(1, "self-signed certificate"),
            ),
            "ssl_error",
        ),
        (
            aiohttp.ClientConnectorSSLError(
                MagicMock(host="cloud.example.com", port=443, ssl=True),
                ssl.SSLError(1, "[SSL: RECORD_LAYER_FAILURE] record layer failure"),
            ),
            "no_https",
        ),
        (aiohttp.ClientSSLError(MagicMock(), OSError("handshake")), "no_https"),
    ],
    ids=["certificate", "no_https", "other_tls"],
)
async def test_ssl_error(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    exc: Exception,
    key: str,
) -> None:
    """Only a rejected certificate is a certificate error.

    Any other TLS failure usually means there is no https at the address,
    for example a Nextcloud that only speaks http on port 8080. Turning off
    the certificate check would not help there.
    """
    aioclient_mock.get(CLOUD_USER, exc=exc)

    with pytest.raises(NextcloudTalkSSLError) as err:
        await client.async_get_user()

    assert err.value.translation_key == key
    assert isinstance(err.value, NextcloudTalkNoHttpsError) is (key == "no_https")


async def test_timeout(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """No answer in time is a timeout, and nothing is retried."""
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", exc=TimeoutError())

    with pytest.raises(NextcloudTalkTimeoutError):
        await client.async_send_message(TOKEN, "Hello")

    assert aioclient_mock.call_count == 1


async def test_auth_failure_stops_all_requests(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """After a 401 the client sends nothing more (brute-force protection)."""
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))

    with pytest.raises(NextcloudTalkAuthError) as err:
        await client.async_get_user()
    assert err.value.status == 401
    assert client.auth_failed

    with pytest.raises(NextcloudTalkAuthError) as err:
        await client.async_send_message(TOKEN, "Hello")
    assert err.value.status is None
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    "headers", [{"Content-Length": "99"}, {}], ids=["announced", "streamed"]
)
async def test_answer_too_large(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    """An answer far larger than any real one is refused while reading."""
    monkeypatch.setattr(api, "_MAX_ANSWER_SIZE", 16)
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"), headers=headers)

    with pytest.raises(NextcloudTalkInvalidResponseError, match="too large"):
        await client.async_get_user()


async def test_answer_before_sign_in_limited(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status.php and the browser sign-in have a smaller limit of their own.

    They are asked before anything shows that the address is Nextcloud.
    """
    status = load_fixture("status.json")
    monkeypatch.setattr(api, "_MAX_PUBLIC_ANSWER_SIZE", 16)
    aioclient_mock.get(STATUS, json=status)
    aioclient_mock.post(LOGIN_FLOW, json=status)
    aioclient_mock.post(LOGIN_FLOW_POLL, json=status)

    with pytest.raises(NextcloudTalkInvalidResponseError, match="too large"):
        await async_get_server_status(session, URL_BASE)
    with pytest.raises(NextcloudTalkInvalidResponseError, match="too large"):
        await async_start_login_flow(session, URL_BASE)
    with pytest.raises(NextcloudTalkInvalidResponseError, match="too large"):
        await async_poll_login_flow(session, URL_BASE, "token")


@pytest.mark.parametrize(
    ("answer", "error", "reason"),
    [
        (
            {"status": 302, "headers": {"Location": "https://x"}},
            NextcloudTalkInvalidResponseError,
            "redirected",
        ),
        (
            {"status": 400, "json": ocs({"error": "reply-to"}, 400)},
            NextcloudTalkBadRequestError,
            "reply-to",
        ),
        ({"status": 400, "text": ""}, NextcloudTalkBadRequestError, "bad_request"),
        (
            {"status": 403, "json": ocs([], 403)},
            NextcloudTalkForbiddenError,
            "not allowed",
        ),
        (
            {"status": 404, "json": ocs([], 404)},
            NextcloudTalkNotFoundError,
            "not found",
        ),
        (
            {"status": 412, "json": ocs([], 412)},
            NextcloudTalkPreconditionError,
            "Lobby",
        ),
        (
            {
                "status": 412,
                "json": ocs({"message": "CSRF check failed"}, 412, "CSRF check failed"),
            },
            NextcloudTalkPreconditionError,
            "CSRF",
        ),
        (
            {"status": 429, "json": ocs([], 429, "Reached maximum delay")},
            NextcloudTalkBruteForceError,
            "failed logins",
        ),
        (
            {"status": 503, "headers": {"X-Nextcloud-Maintenance-Mode": "1"}},
            NextcloudTalkMaintenanceError,
            "Maintenance",
        ),
        (
            {"status": 503, "text": "Service Unavailable"},
            NextcloudTalkServerError,
            "server error",
        ),
        (
            {"status": 507, "json": ocs([], 507)},
            NextcloudTalkStorageFullError,
            "Storage",
        ),
        (
            {"status": 418, "text": "teapot"},
            NextcloudTalkInvalidResponseError,
            "unexpected",
        ),
    ],
)
async def test_status_mapping(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[NextcloudTalkError],
    reason: str,
) -> None:
    """Every documented status becomes its own error."""
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", **answer)

    with pytest.raises(error, match=reason) as err:
        await client.async_send_message(TOKEN, "Hello")

    assert err.value.status == answer["status"]
    assert aioclient_mock.call_count == 1


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


async def test_get_user(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """The account is read and its user id remembered."""
    client = NextcloudTalkClient(session, URL_BASE, LOGIN_NAME, APP_PASSWORD)
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    assert client.user_id is None

    user = await client.async_get_user()

    assert user.id == USER_ID
    assert user.display_name == DISPLAY_NAME
    assert client.user_id == USER_ID


@pytest.mark.parametrize(
    ("data", "display_name"),
    [
        ({"id": "alex", "display-name": "Alex"}, "Alex"),
        ({"id": "alex"}, "alex"),
    ],
)
async def test_get_user_display_name_fallback(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    data: dict[str, Any],
    display_name: str,
) -> None:
    """Older servers name the field differently; the id is the last resort."""
    aioclient_mock.get(CLOUD_USER, json=ocs(data))

    assert (await client.async_get_user()).display_name == display_name


@pytest.mark.parametrize(
    "body", [ocs({"displayname": "x"}), ocs([]), {"no": "ocs"}, None]
)
async def test_get_user_invalid(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker, body: Any
) -> None:
    """An answer without user id is refused."""
    if body is None:
        aioclient_mock.get(CLOUD_USER, text="<html>login</html>")
    else:
        aioclient_mock.get(CLOUD_USER, json=body)

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_get_user()


async def test_get_capabilities(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Versions, features and limits of Talk 25 are read and cached."""
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    assert client.capabilities is None
    assert client.max_length == 32000

    capabilities = await client.async_get_capabilities()

    assert client.capabilities is capabilities
    assert capabilities.nextcloud_version == "35.0.4"
    assert capabilities.nextcloud_major == 35
    assert capabilities.talk_version == "25.0.10"
    assert capabilities.is_supported
    assert capabilities.has_feature("edit-messages")
    assert capabilities.has_feature("note-to-self")  # a local feature
    assert capabilities.supports_reactions
    assert capabilities.react_permission
    assert capabilities.max_length == 32000
    assert capabilities.caption_max_length == 31000
    assert capabilities.attachments_allowed
    assert capabilities.attachments_folder == "/Talk"
    assert capabilities.conversation_subfolders


async def test_get_capabilities_old_talk(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Before Talk 24 there is no attachment endpoint and no react bit."""
    capabilities = await _load_capabilities(
        client, aioclient_mock, "capabilities_old_talk.json"
    )

    assert capabilities.talk_version == "21.1.4"
    assert capabilities.is_supported
    assert not capabilities.conversation_subfolders
    assert not capabilities.react_permission


def test_capabilities_defaults() -> None:
    """Missing or odd values fall back to Talk's defaults."""
    capabilities = TalkCapabilities.from_api(
        {
            "version": "x",
            "capabilities": {
                "spreed": {
                    "features": ["edit-messages", 7],
                    "config": {"chat": {"max-length": "0"}, "attachments": []},
                }
            },
        }
    )

    assert capabilities.max_length == 32000
    assert capabilities.attachments_folder == "/Talk"
    assert capabilities.attachments_allowed
    assert capabilities.features == {"edit-messages"}
    assert not capabilities.is_supported
    assert capabilities.nextcloud_major == 0
    assert TalkCapabilities.from_api({}).talk_version == ""


async def test_get_capabilities_talk_too_old(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk without message editing or captions is too old."""
    data = load_fixture("capabilities_old_talk.json")
    spreed = data["ocs"]["data"]["capabilities"]["spreed"]
    spreed["features"].remove("media-caption")
    spreed["version"] = "18.0.7"
    aioclient_mock.get(CAPABILITIES, json=data)

    with pytest.raises(NextcloudTalkUnavailableError) as err:
        await client.async_get_capabilities()

    assert err.value.unavailable is UnavailableReason.TALK_TOO_OLD
    assert err.value.talk_version == "18.0.7"
    assert client.capabilities is None


@pytest.mark.parametrize(
    ("probe_status", "reason"),
    [
        (403, UnavailableReason.TALK_DISABLED),
        (404, UnavailableReason.TALK_MISSING),
        (200, UnavailableReason.TALK_MISSING),
    ],
)
async def test_get_capabilities_without_talk(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    probe_status: int,
    reason: UnavailableReason,
) -> None:
    """Without Talk in the capabilities, the room list shows why."""
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities_no_talk.json"))
    aioclient_mock.get(TALK_ROOM, status=probe_status, json=ocs([], probe_status))

    with pytest.raises(NextcloudTalkUnavailableError) as err:
        await client.async_get_capabilities()

    assert err.value.unavailable is reason
    assert err.value.translation_key == reason.value


async def test_get_capabilities_probe_fails(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A broken server while probing is reported as such."""
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities_no_talk.json"))
    aioclient_mock.get(TALK_ROOM, status=500, text="error")

    with pytest.raises(NextcloudTalkServerError):
        await client.async_get_capabilities()


async def test_get_capabilities_invalid(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Capabilities that are not an object are refused."""
    aioclient_mock.get(CAPABILITIES, json=ocs([]))

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_get_capabilities()


async def test_revoke_app_password(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Revoking is the last request; afterwards nothing is sent."""
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))

    await client.async_revoke_app_password()

    assert client.auth_failed
    with pytest.raises(NextcloudTalkAuthError):
        await client.async_get_user()
    assert aioclient_mock.call_count == 1


async def test_revoke_app_password_refused(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A normal password cannot be revoked (403)."""
    aioclient_mock.delete(APP_PASSWORD_URL, status=403, json=ocs([], 403))

    with pytest.raises(NextcloudTalkForbiddenError):
        await client.async_revoke_app_password()
    assert not client.auth_failed


async def test_create_app_password(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An account password gets an app password named after the integration."""
    aioclient_mock.get(GET_APP_PASSWORD, json=ocs({"apppassword": "new-password"}))

    assert await client.async_create_app_password() == "new-password"

    headers = _call(aioclient_mock)[3]
    assert headers["User-Agent"] == LOGIN_FLOW_DEVICE_NAME
    assert headers["OCS-APIRequest"] == "true"


async def test_create_app_password_from_app_password(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Signed in with an app password, Nextcloud makes no second one (403)."""
    aioclient_mock.get(
        GET_APP_PASSWORD,
        status=403,
        json=ocs([], 403, "You cannot request an new apppassword with an apppassword"),
    )

    assert await client.async_create_app_password() is None
    assert not client.auth_failed


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"json": ocs({"apppassword": ""})}, NextcloudTalkInvalidResponseError),
        ({"json": ocs([])}, NextcloudTalkInvalidResponseError),
        ({"status": 500, "text": ""}, NextcloudTalkServerError),
        ({"status": 401, "json": ocs([], 401)}, NextcloudTalkAuthError),
    ],
    ids=["empty", "no_data", "server_error", "rejected"],
)
async def test_create_app_password_fails(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[NextcloudTalkError],
) -> None:
    """Anything but a password or a 403 is an error."""
    aioclient_mock.get(GET_APP_PASSWORD, **answer)

    with pytest.raises(error):
        await client.async_create_app_password()


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


async def test_get_rooms(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """All conversations are read with the light list parameters."""
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))

    rooms = await client.async_get_rooms()

    assert [room.token for room in rooms] == [
        "abcd1234",
        "efgh5678",
        "home2468",
        "chlg0000",
        "note1357",
        "arch9753",
        "lobby864",
        "read4321",
        "fedr1111",
        "nochat22",
    ]
    alex = rooms[0]
    assert alex == Room(
        token="abcd1234",
        type=1,
        name="alex",
        display_name="Alex",
        read_only=False,
        permissions=510,
        participant_type=1,
        lobby_state=0,
        is_archived=False,
        remote_server=None,
        object_type="",
    )
    assert alex.room_type is RoomType.ONE_TO_ONE
    assert alex.is_moderator
    query = _call(aioclient_mock)[1].query
    assert query["includeLastMessage"] == "false"
    assert query["noStatusUpdate"] == "1"


async def test_rooms_who_can_post(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Posting follows Talk's checks: read-only, changelog, lobby, chat bit."""
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))

    rooms = {room.token: room for room in await client.async_get_rooms()}

    can_post = {token for token, room in rooms.items() if room.can_post}
    assert can_post == {
        "abcd1234",
        "efgh5678",
        "home2468",
        "note1357",
        "arch9753",
        "fedr1111",
    }
    assert rooms["arch9753"].is_archived
    assert rooms["fedr1111"].is_federated
    assert rooms["fedr1111"].remote_server == "https://other.example.org"
    assert not rooms["abcd1234"].is_federated
    assert rooms["note1357"].room_type is RoomType.NOTE_TO_SELF


@pytest.mark.parametrize(
    ("changes", "can_post"),
    [
        ({"lobbyState": 1, "participantType": 2}, True),
        ({"lobbyState": 1, "participantType": 3, "permissions": 510}, True),
        ({"lobbyState": 1, "participantType": 3, "permissions": 502}, False),
        ({"type": 5, "readOnly": 1}, False),
        ({"type": 99}, True),
    ],
)
def test_room_can_post(changes: dict[str, Any], can_post: bool) -> None:
    """Moderators and the "ignore lobby" permission pass the lobby."""
    room = Room.from_api(_room_data(**changes))
    assert room is not None
    assert room.can_post is can_post


def test_room_unknown_type() -> None:
    """A future conversation type does not break parsing."""
    room = Room.from_api(_room_data(type=99))
    assert room is not None
    assert room.type == 99
    assert room.room_type is None


@pytest.mark.parametrize(
    "data",
    [None, [], {"token": "NOT VALID"}, {"token": ""}, {"type": 1}],
)
def test_room_without_token(data: Any) -> None:
    """Entries without a usable token are skipped."""
    assert Room.from_api(data) is None


def test_room_fallback_names() -> None:
    """Display name falls back to name, then to the token."""
    room = Room.from_api({"token": "abcd1234", "name": "Kitchen"})
    assert room is not None
    assert room.display_name == "Kitchen"
    bare = Room.from_api({"token": "abcd1234"})
    assert bare is not None
    assert bare.display_name == "abcd1234"
    assert bare.permissions == 0
    assert not bare.can_post


async def test_room_can_react(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk 24+ needs the react bit; before, the chat bit was enough."""
    new = await _load_capabilities(client, aioclient_mock)
    old = await _load_capabilities(client, aioclient_mock, "capabilities_old_talk.json")
    no_reactions = dataclasses.replace(new, features=new.features - {"reactions"})

    with_react = Room.from_api(_room_data(permissions=502))
    chat_only = Room.from_api(_room_data(permissions=254))
    lobby = Room.from_api(_room_data(lobbyState=1, participantType=3, permissions=502))
    assert with_react is not None
    assert chat_only is not None
    assert lobby is not None

    assert with_react.can_react(new)
    assert not chat_only.can_react(new)
    assert chat_only.can_react(old)
    assert not with_react.can_react(no_reactions)
    assert not lobby.can_react(new)
    assert Permission.REACT == 256


async def test_get_rooms_skips_broken_entries(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Broken entries are left out, the rest is kept."""
    aioclient_mock.get(TALK_ROOM, json=ocs([_room_data(), {"token": "X"}, "junk"]))

    rooms = await client.async_get_rooms()

    assert [room.token for room in rooms] == [TOKEN]


async def test_get_rooms_invalid(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A room list that is not a list is refused."""
    aioclient_mock.get(TALK_ROOM, json=ocs({}))

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_get_rooms()


async def test_find_room(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Rooms are found through the list, never through GET /room/{token}."""
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))

    room = await client.async_find_room("home2468")
    missing = await client.async_find_room("gone0000")

    assert room is not None
    assert room.display_name == "Home"
    assert missing is None
    assert all(str(call[1]).startswith(TALK_ROOM) for call in aioclient_mock.mock_calls)
    assert all(call[1].path.endswith("/room") for call in aioclient_mock.mock_calls)


async def test_find_room_invalid_token(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An invalid token is refused before any request."""
    with pytest.raises(NextcloudTalkNotFoundError):
        await client.async_find_room("../etc")
    assert aioclient_mock.call_count == 0


async def test_search_users(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Users are searched like Talk does; groups and the own account are out."""
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))

    matches = await client.async_search_users("  a ")

    assert matches == [
        UserMatch(id="alex", display_name="Alex", unique_name="alex@example.com"),
        UserMatch(id="sam", display_name="Sam", unique_name=""),
    ]
    url = _call(aioclient_mock)[1]
    assert url.query["search"] == "a"
    assert url.query["itemType"] == "call"
    assert url.query["itemId"] == "new"
    assert url.query.getall("shareTypes[]") == ["0"]
    assert url.query["limit"] == "20"


async def test_search_users_own_account_unknown(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without a known user id, the own account cannot be left out."""
    client = NextcloudTalkClient(session, URL_BASE, LOGIN_NAME, APP_PASSWORD)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))

    matches = await client.async_search_users("a", limit=0)

    assert [match.id for match in matches] == ["alex", "homeassistant", "sam"]
    assert _call(aioclient_mock)[1].query["limit"] == "1"


def test_user_match_parsing() -> None:
    """Results without id are skipped, the label falls back to the id."""
    assert UserMatch.from_api({"source": "users"}) is None
    assert UserMatch.from_api("x") is None
    match = UserMatch.from_api({"source": "users", "id": "kim"})
    assert match == UserMatch(id="kim", display_name="kim", unique_name="")


async def test_search_users_invalid(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A result that is not a list is refused."""
    aioclient_mock.get(AUTOCOMPLETE, json=ocs({}))

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_search_users("a")


@pytest.mark.parametrize("status", [200, 201])
async def test_create_one_to_one(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """The one-to-one chat is created, or the existing one returned."""
    aioclient_mock.post(
        TALK_ROOM, status=status, json=load_fixture("room_one_to_one_created.json")
    )

    room = await client.async_create_one_to_one("sam")

    assert room.token == "newr9876"
    assert room.room_type is RoomType.ONE_TO_ONE
    assert room.can_post
    assert _call(aioclient_mock)[2] == {"roomType": 1, "invite": "sam"}


async def test_create_one_to_one_unknown_user(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An unknown user is "not found"."""
    aioclient_mock.post(TALK_ROOM, status=404, json=ocs([], 404))

    with pytest.raises(NextcloudTalkNotFoundError):
        await client.async_create_one_to_one("nobody")


async def test_create_one_to_one_invalid(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An answer without a conversation is refused."""
    aioclient_mock.post(TALK_ROOM, status=201, json=ocs({"token": ""}, 201))

    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_create_one_to_one("sam")


# ---------------------------------------------------------------------------
# Text messages
# ---------------------------------------------------------------------------


async def test_send_message(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A text message gets a random reference ID and returns its message ID."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )

    result = await client.async_send_message(TOKEN, "**Front door**\nThe door is open.")

    assert result.message_id == 101
    assert re.fullmatch(r"[0-9a-f]{64}", result.reference_id)
    assert result.as_dict() == {
        "message_id": 101,
        "reference_id": result.reference_id,
    }
    method, _url, data, _headers = _call(aioclient_mock)
    assert method == "POST"
    assert data == {
        "message": "**Front door**\nThe door is open.",
        "referenceId": result.reference_id,
    }


async def test_send_message_options(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Silent, reply and an own reference ID are passed on."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )

    result = await client.async_send_message(
        TOKEN, "Hi", silent=True, reply_to=7, reference_id=REFERENCE_TEXT
    )

    assert result == SendResult(reference_id=REFERENCE_TEXT, message_id=101)
    assert _call(aioclient_mock)[2] == {
        "message": "Hi",
        "referenceId": REFERENCE_TEXT,
        "silent": True,
        "replyTo": 7,
    }


async def test_send_message_hidden_answer(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk answers with null when the sender cannot see the message."""
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", status=201, json=ocs(None, 201))

    result = await client.async_send_message(TOKEN, "Hello")

    assert result.message_id is None


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"message": "  \n "}, NextcloudTalkBadRequestError),
        ({"message": "x" * 32001}, NextcloudTalkMessageTooLongError),
        ({"message": "Hi", "token": "BAD TOKEN"}, NextcloudTalkNotFoundError),
        ({"message": "Hi", "reply_to": 0}, NextcloudTalkBadRequestError),
        ({"message": "Hi", "reply_to": True}, NextcloudTalkBadRequestError),
        ({"message": "Hi", "reference_id": ""}, ValueError),
        ({"message": "Hi", "reference_id": "x" * 65}, ValueError),
        ({"message": "Hi", "reference_id": "äöü"}, ValueError),
        ({"message": "Hi", "reference_id": " x"}, ValueError),
    ],
)
async def test_send_message_checked_before_sending(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    kwargs: dict[str, Any],
    error: type[Exception],
) -> None:
    """Wrong input is refused before anything goes out."""
    kwargs.setdefault("token", TOKEN)

    with pytest.raises(error):
        await client.async_send_message(**kwargs)

    assert aioclient_mock.call_count == 0


async def test_send_message_length_from_capabilities(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The limit comes from the server's capabilities once they are known."""
    data = load_fixture("capabilities.json")
    data["ocs"]["data"]["capabilities"]["spreed"]["config"]["chat"]["max-length"] = 10
    aioclient_mock.get(CAPABILITIES, json=data)
    await client.async_get_capabilities()

    with pytest.raises(NextcloudTalkMessageTooLongError) as err:
        await client.async_send_message(TOKEN, "Hello world!")

    assert err.value.length == 12
    assert err.value.max_length == 10
    assert client.max_length == 10


async def test_send_message_too_long_on_server(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 413 of the server is "too long" with the measured length."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=413, json=ocs({"error": "message"}, 413)
    )

    with pytest.raises(NextcloudTalkMessageTooLongError) as err:
        await client.async_send_message(TOKEN, "Hello")

    assert err.value.status == 413
    assert err.value.length == 5


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _mock_attachment(aioclient_mock: AiohttpClientMocker, token: str = TOKEN) -> None:
    aioclient_mock.post(
        f"{TALK_CHAT}/{token}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=201)
    aioclient_mock.post(
        f"{TALK_CHAT}/{token}/attachment", json=load_fixture("attachment_posted.json")
    )


def _mock_history(
    aioclient_mock: AiohttpClientMocker, reference: str = REFERENCE_FILE
) -> None:
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", json=_history(reference))


async def test_send_file_attachment_endpoint(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk 24+: Draft folder, upload under a random name, post, look up ID."""
    _mock_attachment(aioclient_mock)
    _mock_history(aioclient_mock)

    result = await ready_client.async_send_file(
        TOKEN,
        IMAGE,
        "/media/snapshot.jpg",
        mime_type="image/jpeg",
        caption="  **Garden**\nMotion  ",
        silent=True,
        reply_to=104,
        reference_id=REFERENCE_FILE,
    )

    assert result == SendResult(reference_id=REFERENCE_FILE, message_id=105)
    folder_call, put_call, post_call, history_call = aioclient_mock.mock_calls
    assert folder_call[2] == {"fileNames": ["snapshot.jpg"]}

    assert put_call[0] == "PUT"
    assert put_call[2] == IMAGE
    assert put_call[3]["If-None-Match"] == "*"
    assert put_call[3]["Content-Type"] == "image/jpeg"
    assert put_call[3]["OCS-APIRequest"] == "true"
    assert put_call[3]["Authorization"].startswith("Basic ")

    uploaded = unquote(put_call[1].path).removeprefix(
        "/remote.php/dav/files/homeassistant/"
    )
    body = post_call[2]
    assert body["filePath"] == uploaded
    assert body["filePath"].startswith(f"{DRAFT}/")
    assert body["fileName"] == "snapshot.jpg"
    assert body["referenceId"] == REFERENCE_FILE
    assert isinstance(body["talkMetaData"], str)
    assert json.loads(body["talkMetaData"]) == {
        "caption": "**Garden**\nMotion",
        "silent": True,
        "replyTo": 104,
    }

    query = history_call[1].query
    assert query["lookIntoFuture"] == "0"
    assert query["setReadMarker"] == "0"
    assert query["noStatusUpdate"] == "1"
    assert query["markNotificationsAsRead"] == "0"


async def test_send_file_fetches_what_it_needs(
    session: aiohttp.ClientSession, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without capabilities and user id, both are read first."""
    client = NextcloudTalkClient(session, URL_BASE, LOGIN_NAME, APP_PASSWORD)
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    _mock_attachment(aioclient_mock)
    _mock_history(aioclient_mock)

    result = await client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105
    assert client.user_id == USER_ID
    put_call = aioclient_mock.mock_calls[3]
    assert put_call[3]["Content-Type"] == "application/octet-stream"
    assert json.loads(aioclient_mock.mock_calls[4][2]["talkMetaData"]) == {}


async def test_send_file_message_id_not_found(
    ready_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the message does not show up, the ID is None and a warning logged."""
    _mock_attachment(aioclient_mock)
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}",
        side_effect=responses(
            {"status": 304},
            {"status": 200, "json": _history("0" * 64)},
        ),
    )

    result = await ready_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert result.message_id is None
    history_calls = [c for c in aioclient_mock.mock_calls if c[0] == "GET"]
    assert len(history_calls) == api.REFERENCE_LOOKUP_ATTEMPTS
    assert "message ID was not found" in caplog.text


async def test_send_file_message_id_found_on_retry(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The lookup tries again when the message is not there yet."""
    _mock_attachment(aioclient_mock)
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}",
        side_effect=responses({"status": 304}, {"status": 200, "json": _history()}),
    )

    result = await ready_client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105


async def test_send_file_lookup_fails(
    ready_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing lookup does not turn a sent file into an error."""
    _mock_attachment(aioclient_mock)
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", status=500, text="error")

    result = await ready_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert result.message_id is None
    assert "message ID could not be read" in caplog.text


@pytest.mark.parametrize("step", ["folder", "attachment"])
async def test_send_file_subfolders_disabled(
    ready_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    step: str,
) -> None:
    """501 from the attachment endpoint falls back to a classic share."""
    disabled = {"status": 501, "json": ocs({"error": "disabled"}, 501)}
    if step == "folder":
        aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}/attachment/folder", **disabled)
    else:
        aioclient_mock.post(
            f"{TALK_CHAT}/{TOKEN}/attachment/folder",
            json=load_fixture("attachment_folder.json"),
        )
        aioclient_mock.put(DRAFT_UPLOAD, status=201)
        aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}/attachment", **disabled)
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, json=load_fixture("share_created.json"))
    _mock_history(aioclient_mock)

    result = await ready_client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105
    share_call = next(c for c in aioclient_mock.mock_calls if str(c[1]) == SHARES)
    assert share_call[2]["shareType"] == 10
    assert share_call[2]["shareWith"] == TOKEN


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"status": 406, "json": ocs([], 406)}, NextcloudTalkNotSupportedError),
        (
            {"status": 507, "json": ocs({"error": "quota"}, 507)},
            NextcloudTalkStorageFullError,
        ),
        ({"status": 412, "json": ocs([], 412)}, NextcloudTalkPreconditionError),
        (
            {"status": 200, "json": ocs({"folder": "../../etc"})},
            NextcloudTalkInvalidResponseError,
        ),
        (
            {"status": 200, "json": ocs({"renames": []})},
            NextcloudTalkInvalidResponseError,
        ),
        ({"status": 200, "text": "<html></html>"}, NextcloudTalkInvalidResponseError),
    ],
)
async def test_send_file_folder_errors(
    ready_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """Errors while preparing the Draft folder stop before the upload."""
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}/attachment/folder", **answer)

    with pytest.raises(error) as err:
        await ready_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    if isinstance(err.value, NextcloudTalkNotSupportedError):
        assert err.value.feature is UnsupportedFeature.FEDERATED_FILES
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (413, NextcloudTalkFileTooLargeError),
        (507, NextcloudTalkStorageFullError),
        (412, NextcloudTalkInvalidResponseError),
        (409, NextcloudTalkInvalidResponseError),
        (423, NextcloudTalkInvalidResponseError),
    ],
)
async def test_send_file_upload_errors(
    ready_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[Exception],
) -> None:
    """WebDAV errors of the upload are reported, nothing is posted."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=status, text="<d:error/>")

    with pytest.raises(error):
        await ready_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert [c[0] for c in aioclient_mock.mock_calls] == ["POST", "PUT"]


async def test_send_file_caption_too_long(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Captions are measured like Talk does, before uploading anything."""
    with pytest.raises(NextcloudTalkMessageTooLongError) as err:
        await ready_client.async_send_file(
            TOKEN, IMAGE, "snapshot.jpg", caption="ä" * 6000
        )

    assert err.value.length == 36000
    assert err.value.max_length == 31000
    assert aioclient_mock.call_count == 0


async def test_send_file_not_allowed_for_account(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Accounts that may not share files are told so."""
    data = load_fixture("capabilities.json")
    data["ocs"]["data"]["capabilities"]["spreed"]["config"]["attachments"][
        "allowed"
    ] = False
    aioclient_mock.get(CAPABILITIES, json=data)

    with pytest.raises(NextcloudTalkNotSupportedError) as err:
        await client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert err.value.feature is UnsupportedFeature.ATTACHMENTS
    assert err.value.translation_key == "attachments_not_allowed"


async def test_send_file_invalid_token(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An invalid token is refused before any request."""
    with pytest.raises(NextcloudTalkNotFoundError):
        await ready_client.async_send_file("x", IMAGE, "snapshot.jpg")
    assert aioclient_mock.call_count == 0


async def test_send_file_federated(
    old_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A conversation on another server takes no files: nothing is uploaded.

    Without the attachment endpoint Talk would only refuse the share after
    the upload, as "conversation not found".
    """
    with pytest.raises(NextcloudTalkNotSupportedError) as err:
        await old_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg", federated=True)

    assert err.value.feature is UnsupportedFeature.FEDERATED_FILES
    assert aioclient_mock.call_count == 0


async def test_send_file_classic_share(
    old_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Before Talk 24: upload to /Talk under a unique name, then share."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, json=load_fixture("share_created.json"))
    _mock_history(aioclient_mock)

    result = await old_client.async_send_file(
        TOKEN,
        IMAGE,
        "snapshot.jpg",
        mime_type="image/jpeg",
        caption="Motion",
        reference_id=REFERENCE_FILE,
    )

    assert result.message_id == 105
    put_call, share_call, history_call = aioclient_mock.mock_calls
    assert put_call[3]["If-None-Match"] == "*"
    path = unquote(put_call[1].path).removeprefix("/remote.php/dav/files/homeassistant")
    assert share_call[2] == {
        "path": path,
        "shareType": 10,
        "shareWith": TOKEN,
        "permissions": 1,
        "referenceId": REFERENCE_FILE,
        "talkMetaData": json.dumps({"caption": "Motion"}),
    }
    assert history_call[0] == "GET"


async def test_send_file_classic_creates_folder(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A missing attachment folder (409) is created level by level."""
    data = load_fixture("capabilities_old_talk.json")
    data["ocs"]["data"]["capabilities"]["spreed"]["config"]["attachments"]["folder"] = (
        "/Shared files/Talk"
    )
    aioclient_mock.get(CAPABILITIES, json=data)
    upload = re.compile(rf"^{re.escape(DAV)}/Shared%20files/Talk/{CLASSIC_NAME}$")
    aioclient_mock.put(upload, side_effect=responses({"status": 409}, {"status": 201}))
    aioclient_mock.request("mkcol", f"{DAV}/Shared%20files", status=405)
    aioclient_mock.request("mkcol", f"{DAV}/Shared%20files/Talk", status=201)
    aioclient_mock.post(SHARES, json=load_fixture("share_created.json"))
    _mock_history(aioclient_mock)

    result = await client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105
    assert [c[0] for c in aioclient_mock.mock_calls] == [
        "GET",
        "PUT",
        "MKCOL",
        "MKCOL",
        "PUT",
        "POST",
        "GET",
    ]


async def test_send_file_classic_folder_refused(
    old_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """When the folder cannot be created, the error is passed on."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=409)
    aioclient_mock.request("mkcol", f"{DAV}/Talk", status=403)

    with pytest.raises(NextcloudTalkForbiddenError):
        await old_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")


async def test_send_file_classic_root_folder(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """An attachment folder "/" means the root of the account's files."""
    data = load_fixture("capabilities_old_talk.json")
    data["ocs"]["data"]["capabilities"]["spreed"]["config"]["attachments"]["folder"] = (
        "/"
    )
    aioclient_mock.get(CAPABILITIES, json=data)
    aioclient_mock.put(re.compile(rf"^{re.escape(DAV)}/{CLASSIC_NAME}$"), status=201)
    aioclient_mock.post(SHARES, json=load_fixture("share_created.json"))
    _mock_history(aioclient_mock)

    result = await client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        # The rate limit answers before Talk, with an empty body.
        ({}, NextcloudTalkShareLimitError),
        ({"json": ocs([], 429, "Reached maximum delay")}, NextcloudTalkBruteForceError),
    ],
    ids=["share_limit", "brute_force"],
)
async def test_send_file_classic_rate_limits(
    old_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """429 on sharing is the share limit, unless logins are blocked."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, status=429, **answer)

    with pytest.raises(error) as err:
        await old_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert err.value.status == 429
    assert aioclient_mock.call_count == 2  # no retry


async def test_send_file_classic_already_shared(
    old_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """403 "already shared" still posts the message: it counts as sent."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(
        SHARES,
        status=403,
        json=ocs([], 403, "Path is already shared with this conversation"),
    )
    _mock_history(aioclient_mock)

    result = await old_client.async_send_file(
        TOKEN, IMAGE, "snapshot.jpg", reference_id=REFERENCE_FILE
    )

    assert result.message_id == 105
    assert [c[0] for c in aioclient_mock.mock_calls] == ["PUT", "POST", "GET"]


async def test_send_file_classic_forbidden(
    old_client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """403 without a message in the chat is an error (without lookup warning)."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, status=403, json=ocs([], 403))
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", status=304)

    with pytest.raises(NextcloudTalkForbiddenError):
        await old_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")

    assert "message ID" not in caplog.text


async def test_send_file_classic_not_found(
    old_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk answers 404 for read-only, lobby or unknown conversations."""
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, status=404, json=ocs([], 404))

    with pytest.raises(NextcloudTalkNotFoundError):
        await old_client.async_send_file(TOKEN, IMAGE, "snapshot.jpg")


# ---------------------------------------------------------------------------
# Reading, editing, deleting, reactions
# ---------------------------------------------------------------------------


async def test_get_messages(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The newest messages are read without touching read state."""
    history = load_fixture("chat_history.json")
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", json=history)

    messages = await ready_client.async_get_messages(TOKEN, limit=500)

    assert [m.id for m in messages] == [105, 104, 103]
    first = messages[0]
    assert first == ChatMessage(
        id=105,
        token=TOKEN,
        actor_type="users",
        actor_id="homeassistant",
        actor_display_name="Home Assistant",
        timestamp=1767225705,
        message="Motion in the garden",
        message_type="comment",
        system_message="",
        reference_id=REFERENCE_FILE,
        parameters=history["ocs"]["data"][0]["messageParameters"],
    )
    assert messages[2].system_message == "conversation_created"
    assert _call(aioclient_mock)[1].query["limit"] == "200"


async def test_get_messages_empty_and_broken(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """304 means no messages; entries without id are skipped."""
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}",
        side_effect=responses(
            {"status": 304},
            {"status": 200, "json": ocs([{"id": "7", "referenceId": ""}, {"x": 1}, 3])},
            {"status": 200, "json": ocs({})},
        ),
    )

    assert await client.async_get_messages(TOKEN) == []
    # Unknown capabilities: "chat-keep-notifications" cannot be relied on.
    assert "markNotificationsAsRead" not in _call(aioclient_mock)[1].query
    messages = await client.async_get_messages(TOKEN)
    assert [m.id for m in messages] == [7]
    assert messages[0].reference_id is None
    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_get_messages(TOKEN)


async def test_wait_for_messages(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Long polling: new messages oldest first, and the ID to go on from.

    Talk can name a newer last message than the newest it returned.
    """
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}",
        side_effect=responses(
            {
                "status": 200,
                "json": ocs([{"id": 9, "message": "b"}, {"id": 8, "message": "a"}]),
                "headers": {"X-Chat-Last-Given": "12"},
            },
            {"status": 304},
            {"status": 200, "json": ocs({})},
        ),
    )

    messages, next_id = await client.async_wait_for_messages(TOKEN, 7, wait=99)

    assert [m.id for m in messages] == [8, 9]
    assert next_id == 12
    query = _call(aioclient_mock)[1].query
    assert query["lookIntoFuture"] == "1"
    assert query["lastKnownMessageId"] == "7"
    assert query["timeout"] == "30"
    assert query["noStatusUpdate"] == "1"
    assert await client.async_wait_for_messages(TOKEN, 12) == ([], 12)
    with pytest.raises(NextcloudTalkInvalidResponseError):
        await client.async_wait_for_messages(TOKEN, 12)


async def test_newest_message_id(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk names the newest message also when it shows none of them.

    Some messages are hidden from the account, so the list can be empty
    although the conversation has messages. Starting from 0 would report
    old messages as new.
    """
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}",
        side_effect=responses(
            {"status": 200, "json": ocs([{"id": 41}])},
            {"status": 200, "json": ocs([]), "headers": {"X-Chat-Last-Given": "42"}},
            {"status": 304},
        ),
    )

    assert await client.async_get_newest_message_id(TOKEN) == 41
    assert await client.async_get_newest_message_id(TOKEN) == 42
    assert await client.async_get_newest_message_id(TOKEN) == 0


def test_message_text() -> None:
    """Placeholders are filled in; a mention of the account can be left out."""
    chat_message = ChatMessage.from_api(
        {
            "id": 1,
            "message": "{mention-user1} see {file} and {unknown}, {mention-user2}",
            "messageParameters": {
                "mention-user1": {"type": "user", "id": "homeassistant", "name": "HA"},
                "mention-user2": {"type": "user", "id": "sam"},
                "file": {"type": "file", "name": "photo.jpg"},
            },
        }
    )
    assert chat_message is not None

    assert chat_message.text() == "@HA see photo.jpg and {unknown}, "
    assert chat_message.text(leave_out_user="homeassistant") == (
        "see photo.jpg and {unknown},"
    )
    assert chat_message.mentions_user("homeassistant")
    assert not chat_message.mentions_user("alex")


async def test_get_message(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """One message is read from its context, the messages around it."""
    aioclient_mock.get(
        f"{TALK_CHAT}/{TOKEN}/102/context",
        json=load_fixture("chat_message_context.json"),
    )

    message = await client.async_get_message(TOKEN, 102)

    assert message.id == 102
    assert (message.actor_type, message.actor_id) == ("users", "alex")
    assert _call(aioclient_mock)[1].query == {"limit": "1"}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            {"json": load_fixture("chat_message_context.json")},
            NextcloudTalkNotFoundError,
        ),
        ({"status": 304}, NextcloudTalkNotFoundError),
        ({"status": 404, "json": ocs([], 404)}, NextcloudTalkNotFoundError),
        ({"json": ocs({})}, NextcloudTalkInvalidResponseError),
    ],
    ids=["not_in_answer", "no_messages", "not_found", "not_a_list"],
)
async def test_get_message_fails(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[NextcloudTalkError],
) -> None:
    """A message that is not in the answer is not found."""
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}/150/context", **answer)

    with pytest.raises(error):
        await client.async_get_message(TOKEN, 150)


@pytest.mark.parametrize("status", [200, 202])
async def test_edit_message(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """Editing succeeds with 200, and with 202 when a bot gets a copy."""
    aioclient_mock.put(
        f"{TALK_CHAT}/{TOKEN}/101",
        status=status,
        json=load_fixture("chat_message_edited.json"),
    )

    await client.async_edit_message(TOKEN, 101, "The door is closed again.")

    assert _call(aioclient_mock)[2] == {"message": "The door is closed again."}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            {"status": 400, "json": ocs({"error": "age"}, 400)},
            NextcloudTalkEditTooOldError,
        ),
        (
            {"status": 400, "json": ocs({"error": "message"}, 400)},
            NextcloudTalkBadRequestError,
        ),
        (
            {"status": 403, "json": ocs({"error": "permission"}, 403)},
            NextcloudTalkForbiddenError,
        ),
        (
            {"status": 404, "json": ocs({"error": "message"}, 404)},
            NextcloudTalkNotFoundError,
        ),
        (
            {"status": 405, "json": ocs({"error": "message"}, 405)},
            NextcloudTalkNotAllowedError,
        ),
        (
            {"status": 413, "json": ocs({"error": "message"}, 413)},
            NextcloudTalkMessageTooLongError,
        ),
    ],
)
async def test_edit_message_errors(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """Too old, not own, gone, system message, too long."""
    aioclient_mock.put(f"{TALK_CHAT}/{TOKEN}/101", **answer)

    with pytest.raises(error):
        await client.async_edit_message(TOKEN, 101, "New text")


async def test_edit_message_too_long_on_server(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 413 on editing names no numbers.

    For a file message Talk counts the caption as JSON, so the length the
    client measured does not explain why it was refused.
    """
    aioclient_mock.put(
        f"{TALK_CHAT}/{TOKEN}/105", status=413, json=ocs({"error": "message"}, 413)
    )

    with pytest.raises(NextcloudTalkMessageTooLongError) as err:
        await client.async_edit_message(TOKEN, 105, "ä" * 6000)

    assert err.value.status == 413
    assert err.value.length is None
    assert err.value.translation_key == "message_too_long_server"


async def test_edit_message_checked_before_sending(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Empty text and invalid IDs never reach the server."""
    with pytest.raises(NextcloudTalkBadRequestError, match="message"):
        await client.async_edit_message(TOKEN, 101, " ")
    with pytest.raises(NextcloudTalkBadRequestError, match="message_id"):
        await client.async_edit_message(TOKEN, -1, "x")
    with pytest.raises(NextcloudTalkBadRequestError, match="message_id"):
        await client.async_edit_message(TOKEN, "101", "x")  # type: ignore[arg-type]
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize("status", [200, 202])
async def test_delete_message(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """Deleting succeeds with 200 or 202."""
    aioclient_mock.delete(
        f"{TALK_CHAT}/{TOKEN}/101",
        status=status,
        json=load_fixture("chat_message_deleted.json"),
    )

    await client.async_delete_message(TOKEN, 101)

    assert _call(aioclient_mock)[0] == "DELETE"


async def test_delete_system_message(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """System messages cannot be deleted (405)."""
    aioclient_mock.delete(f"{TALK_CHAT}/{TOKEN}/103", status=405, json=ocs([], 405))

    with pytest.raises(NextcloudTalkNotAllowedError):
        await client.async_delete_message(TOKEN, 103)


@pytest.mark.parametrize("status", [200, 201])
async def test_add_reaction(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    """A reaction is added (201) or was there already (200)."""
    aioclient_mock.post(
        f"{TALK_REACTION}/{TOKEN}/101",
        status=status,
        json=load_fixture("reactions.json"),
    )

    await ready_client.async_add_reaction(TOKEN, 101, " 👍 ")

    assert _call(aioclient_mock)[2] == {"reaction": "👍"}


async def test_add_reaction_not_an_emoji(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk refuses anything but one emoji with 400."""
    aioclient_mock.post(f"{TALK_REACTION}/{TOKEN}/101", status=400, json=ocs(None, 400))

    with pytest.raises(NextcloudTalkBadRequestError) as err:
        await client.async_add_reaction(TOKEN, 101, "ok")

    assert err.value.error == "reaction"


async def test_reaction_checked_before_sending(
    client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """Empty reactions and servers without reactions stop early."""
    with pytest.raises(NextcloudTalkBadRequestError):
        await client.async_add_reaction(TOKEN, 101, "  ")

    data = load_fixture("capabilities.json")
    data["ocs"]["data"]["capabilities"]["spreed"]["features"].remove("reactions")
    aioclient_mock.get(CAPABILITIES, json=data)
    await client.async_get_capabilities()
    aioclient_mock.clear_requests()

    for method in (client.async_add_reaction, client.async_remove_reaction):
        with pytest.raises(NextcloudTalkNotSupportedError) as err:
            await method(TOKEN, 101, "👍")
        assert err.value.feature is UnsupportedFeature.REACTIONS
    assert aioclient_mock.call_count == 0


async def test_remove_reaction(
    ready_client: NextcloudTalkClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """The reaction goes as query parameter on DELETE."""
    aioclient_mock.delete(f"{TALK_REACTION}/{TOKEN}/101", json=ocs({}))

    await ready_client.async_remove_reaction(TOKEN, 101, "👍")

    method, url, _data, _headers = _call(aioclient_mock)
    assert method == "DELETE"
    assert url.query["reaction"] == "👍"


@pytest.mark.parametrize(
    ("status", "error", "key"),
    [
        (404, NextcloudTalkNotFoundError, "reaction_not_found"),
        (400, NextcloudTalkBadRequestError, "bad_request"),
    ],
)
async def test_remove_reaction_errors(
    client: NextcloudTalkClient,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[NextcloudTalkError],
    key: str,
) -> None:
    """No such reaction (404) or another problem (400)."""
    aioclient_mock.delete(
        f"{TALK_REACTION}/{TOKEN}/101", status=status, json=ocs(None, status)
    )

    with pytest.raises(error) as err:
        await client.async_remove_reaction(TOKEN, 101, "👍")

    assert err.value.translation_key == key


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"status": 401, "text": ""}, NextcloudTalkAuthError),
        ({"status": 413, "text": ""}, NextcloudTalkMessageTooLongError),
        (
            {"status": 412, "text": "<html>Precondition failed</html>"},
            NextcloudTalkPreconditionError,
        ),
    ],
)
async def test_login_flow_status_mapping(
    session: aiohttp.ClientSession,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: type[Exception],
) -> None:
    """Unusual answers before signing in are mapped like all others."""
    aioclient_mock.post(LOGIN_FLOW, **answer)

    with pytest.raises(error):
        await async_start_login_flow(session, URL_BASE)


def test_parsing_ignores_bools_as_numbers() -> None:
    """JSON true is not a number, even where Talk sends ints."""
    room = Room.from_api({"token": "abcd1234", "type": True, "readOnly": "1"})
    assert room is not None
    assert room.type == 0
    assert room.read_only
