"""Tests for the config flow, reauthentication, reconfigure and subentries."""

from __future__ import annotations

import base64
import logging
import ssl
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntryState,
    FlowType,
    SubentryFlowResult,
)
from homeassistant.const import CONF_TOKEN, CONF_URL, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.nextcloud_talk.api import (
    NextcloudTalkBruteForceError,
    NextcloudTalkConnectionError,
    NextcloudTalkError,
    NextcloudTalkForbiddenError,
    NextcloudTalkInvalidResponseError,
    Room,
)
from custom_components.nextcloud_talk.config_flow import (
    _entry_title,
    _error_key,
    _kind,
)
from custom_components.nextcloud_talk.const import (
    CONF_APP_PASSWORD,
    CONF_APP_PASSWORD_CREATED,
    CONF_ASSISTANT,
    CONF_FEDERATED,
    CONF_MESSAGES,
    CONF_PERSON,
    CONF_PICTURE_AI,
    CONF_USER_ID,
    DOMAIN,
    LOGIN_FLOW_DEVICE_NAME,
    MESSAGES_ASSIST,
    MESSAGES_EVENTS,
    MESSAGES_SEND_ONLY,
    SECTION_MANUAL,
    SUBENTRY_TYPE_CONVERSATION,
)

from .conftest import (
    APP_PASSWORD,
    APP_PASSWORD_URL,
    AUTOCOMPLETE,
    CAPABILITIES,
    CLOUD_USER,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_MINOR_VERSION,
    ENTRY_TITLE,
    GET_APP_PASSWORD,
    LOGIN_FLOW,
    LOGIN_FLOW_POLL,
    LOGIN_NAME,
    STATUS,
    SUBENTRY_ID,
    TALK_ROOM,
    TOKEN,
    TOKEN_GROUP,
    TOKEN_SAM,
    URL_BASE,
    USER_ID,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    responses,
    setup_integration,
    talk_too_old_capabilities,
)
from .ha_testing import AiohttpClientMocker, MockConfigEntry

FLOW = "custom_components.nextcloud_talk.config_flow"

LOGIN_URL: str = load_fixture("login_flow_init.json")["login"]
BROWSER_PASSWORD: str = load_fixture("login_flow_poll.json")["appPassword"]
NOT_YET: dict[str, Any] = {"status": 404, "json": []}
GRANTED: dict[str, Any] = {"status": 200, "json": load_fixture("login_flow_poll.json")}

# What Nextcloud hands out for a typed-in account password.
SWAPPED_PASSWORD = "swapped-app-password"

OTHER_BASE = "https://talk.example.com"
OTHER_OCS = f"{OTHER_BASE}/ocs/v2.php"
# The same host as URL_BASE on another port: a second Nextcloud.
PORT_BASE = "https://cloud.example.com:8443"

USER_INPUT: dict[str, Any] = {CONF_URL: "cloud.example.com", CONF_VERIFY_SSL: True}
MANUAL_INPUT: dict[str, Any] = {
    **USER_INPUT,
    SECTION_MANUAL: {CONF_USERNAME: LOGIN_NAME, CONF_APP_PASSWORD: APP_PASSWORD},
}

# Choices in the menu of the confirm step.
USE_ACCOUNT: dict[str, Any] = {"next_step_id": "use_account"}
OTHER_ACCOUNT: dict[str, Any] = {"next_step_id": "other_account"}


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    """Keep a created entry from setting itself up.

    Its stand-in client knows no conversations, which is enough for the
    dialog that opens after the setup.
    """

    async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
        client = MagicMock()
        client.async_get_rooms = AsyncMock(return_value=[])
        entry.runtime_data = MagicMock(client=client)
        return True

    with patch(
        "custom_components.nextcloud_talk.async_setup_entry", side_effect=setup
    ) as mock:
        yield mock


@pytest.fixture
def fast_poll() -> Generator[None]:
    """Poll the browser sign-in without waiting between attempts."""
    with patch(f"{FLOW}.LOGIN_POLL_INTERVAL", 0):
        yield


@pytest.fixture
def no_background_poll() -> Generator[None]:
    """Let the background poll wait an hour, so only the frontend asks."""
    with patch(f"{FLOW}.LOGIN_POLL_INTERVAL", 3600):
        yield


def _calls(aioclient_mock: AiohttpClientMocker, method: str, url: str) -> int:
    """How often ``url`` was requested with ``method``."""
    return sum(
        1
        for call in aioclient_mock.mock_calls
        if call[0] == method and str(call[1]).split("?")[0] == url
    )


def _revoked(aioclient_mock: AiohttpClientMocker) -> int:
    """How often an app password was deleted."""
    return _calls(aioclient_mock, "DELETE", APP_PASSWORD_URL)


def _logged(caplog: pytest.LogCaptureFixture, level: int, text: str) -> bool:
    """Whether the config flow logged ``text`` at ``level``."""
    return any(
        record.name == FLOW and record.levelno == level and text in record.getMessage()
        for record in caplog.records
    )


def _basic_auth(password: str) -> str:
    return "Basic " + base64.b64encode(f"{LOGIN_NAME}:{password}".encode()).decode()


def _granted(password: str) -> dict[str, Any]:
    """Browser sign-in answer with ``password``.

    In the browser, "Alternative log in using app password" hands back an
    existing app password instead of a new one.
    """
    return {
        "status": 200,
        "json": {**load_fixture("login_flow_poll.json"), "appPassword": password},
    }


def mock_swap(aioclient_mock: AiohttpClientMocker, **answer: Any) -> None:
    """Hand out a new app password for the typed-in account password.

    Registered before ``mock_account``, whose 403 would answer otherwise.
    """
    if not answer:
        answer = {"json": ocs({"apppassword": SWAPPED_PASSWORD})}
    aioclient_mock.get(GET_APP_PASSWORD, **answer)


def mock_status(aioclient_mock: AiohttpClientMocker, base: str = URL_BASE) -> None:
    """Answer status.php like a healthy server at ``base``."""
    aioclient_mock.get(f"{base}/status.php", json=load_fixture("status.json"))


def mock_login(aioclient_mock: AiohttpClientMocker, *answers: dict[str, Any]) -> None:
    """Start the browser sign-in and answer its polls with ``answers``."""
    aioclient_mock.post(LOGIN_FLOW, json=load_fixture("login_flow_init.json"))
    aioclient_mock.post(LOGIN_FLOW_POLL, side_effect=responses(*answers))
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))


def mock_other_server(
    aioclient_mock: AiohttpClientMocker,
    *,
    base: str = OTHER_BASE,
    user: dict[str, Any] | None = None,
    capabilities: dict[str, Any] | None = None,
) -> None:
    """The same account on a second address, for reconfigure.

    The room list is for the setup after the change, which checks that the
    conversations still exist.
    """
    ocs_base = f"{base}/ocs/v2.php"
    mock_status(aioclient_mock, base)
    aioclient_mock.get(f"{ocs_base}/cloud/user", json=user or load_fixture("user.json"))
    aioclient_mock.get(
        f"{ocs_base}/cloud/capabilities",
        json=capabilities or load_fixture("capabilities.json"),
    )
    aioclient_mock.get(
        f"{ocs_base}/apps/spreed/api/v4/room", json=load_fixture("rooms.json")
    )


async def _start(hass: HomeAssistant) -> FlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


async def _browser_sign_in(
    hass: HomeAssistant, user_input: dict[str, Any] | None = None
) -> FlowResult:
    """Start the flow and sign in in the browser; return the next result."""
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input or USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    await hass.async_block_till_done(wait_background_tasks=True)
    return await hass.config_entries.flow.async_configure(result["flow_id"])


async def _finish_manual(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, flow_id: str
) -> FlowResult:
    """With the cause fixed, sign in by hand on the start form and finish."""
    aioclient_mock.clear_requests()
    mock_status(aioclient_mock)
    mock_account(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(flow_id, MANUAL_INPUT)
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(flow_id, USE_ACCOUNT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**ENTRY_DATA, CONF_APP_PASSWORD_CREATED: False}
    return result


# ---------------------------------------------------------------------------
# First setup
# ---------------------------------------------------------------------------


async def test_user_form(hass: HomeAssistant) -> None:
    """The flow starts with the address, the manual sign-in collapsed."""
    result = await _start(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] is None
    assert SECTION_MANUAL in result["data_schema"].schema


async def test_browser_sign_in(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    fast_poll: None,
) -> None:
    """Sign in in the browser, confirm the account, create the entry."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, NOT_YET, NOT_YET, GRANTED)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    assert result["step_id"] == "login"
    assert result["url"] == LOGIN_URL
    assert result["description_placeholders"] == {"login_url": LOGIN_URL}

    await hass.async_block_till_done(wait_background_tasks=True)
    assert _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL) == 3

    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "confirm"
    assert result["menu_options"] == ["use_account", "other_account"]
    assert result["description_placeholders"] == {
        "display_name": "Home Assistant",
        "user_id": USER_ID,
        "host": "cloud.example.com",
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == ENTRY_TITLE
    assert result["data"] == {
        CONF_URL: URL_BASE,
        CONF_VERIFY_SSL: True,
        CONF_USERNAME: LOGIN_NAME,
        CONF_APP_PASSWORD: BROWSER_PASSWORD,
        CONF_USER_ID: USER_ID,
        # The browser may hand back an app password used elsewhere too.
        CONF_APP_PASSWORD_CREATED: False,
    }
    assert result["result"].unique_id is None
    assert result["result"].minor_version == 2
    assert len(mock_setup_entry.mock_calls) == 1
    assert _revoked(aioclient_mock) == 0
    # The dialog to add the first conversation opens right away.
    flow_type, flow_id = result["next_flow"]
    assert flow_type is FlowType.CONFIG_SUBENTRIES_FLOW
    assert hass.config_entries.subentries.async_get(flow_id)["step_id"] == "person_only"


async def test_setup_opens_add_conversation(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The dialog to add a conversation follows the setup.

    The account is in conversations already, so both ways are offered.
    """
    mock_status(aioclient_mock)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    flow_type, flow_id = result["next_flow"]
    assert flow_type is FlowType.CONFIG_SUBENTRIES_FLOW
    flow = hass.config_entries.subentries.async_get(flow_id)
    assert flow["handler"] == (entry.entry_id, SUBENTRY_TYPE_CONVERSATION)
    assert flow["step_id"] == "user"


@pytest.mark.parametrize(
    ("rooms", "loaded", "logged"),
    [
        (NextcloudTalkConnectionError("no answer"), True, False),
        (RuntimeError("unexpected"), True, True),
        ([], False, False),
    ],
    ids=["offline", "unexpected_error", "not_loaded"],
)
async def test_setup_without_add_conversation(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
    rooms: Exception | list[Room],
    loaded: bool,
    logged: bool,
) -> None:
    """When no conversation can be added yet, the setup simply ends."""

    async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
        client = MagicMock()
        if isinstance(rooms, Exception):
            client.async_get_rooms = AsyncMock(side_effect=rooms)
        else:
            client.async_get_rooms = AsyncMock(return_value=rooms)
        entry.runtime_data = MagicMock(client=client)
        return loaded

    mock_status(aioclient_mock)
    mock_account(aioclient_mock)
    with patch("custom_components.nextcloud_talk.async_setup_entry", side_effect=setup):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], MANUAL_INPUT
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USE_ACCOUNT
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result.get("next_flow") is None
    assert hass.config_entries.subentries.async_progress() == []
    assert (
        _logged(
            caplog, logging.ERROR, "Could not open the dialog to add a conversation"
        )
        is logged
    )


async def test_confirm_other_account(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    fast_poll: None,
) -> None:
    """The wrong account: back to the start, its browser password kept."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass, {**USER_INPUT, CONF_VERIFY_SSL: False})
    assert result["step_id"] == "confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], OTHER_ACCOUNT
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested == {CONF_URL: "cloud.example.com", CONF_VERIFY_SSL: False}
    assert _revoked(aioclient_mock) == 0
    assert not hass.config_entries.async_entries(DOMAIN)

    # Signing in again starts a new browser sign-in.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _revoked(aioclient_mock) == 0


async def test_confirm_other_account_after_manual_sign_in(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """The swapped password goes, and the typed-in one is not suggested."""
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], OTHER_ACCOUNT
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    manual = next(
        key for key in result["data_schema"].schema if str(key) == SECTION_MANUAL
    )
    assert not (manual.description or {}).get("suggested_value")
    [revoke] = [call for call in aioclient_mock.mock_calls if call[0] == "DELETE"]
    assert revoke[3]["Authorization"] == _basic_auth(SWAPPED_PASSWORD)


async def test_confirm_other_account_keeps_typed_app_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """An app password typed in by hand belongs to the person: it stays."""
    mock_status(aioclient_mock)
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], OTHER_ACCOUNT
    )
    await hass.async_block_till_done()

    assert result["step_id"] == "user"
    assert _revoked(aioclient_mock) == 0


async def test_browser_sign_in_back_in_home_assistant(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    no_background_poll: None,
) -> None:
    """Coming back to Home Assistant asks Nextcloud right away."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, NOT_YET, GRANTED)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    # The frontend fetches the step before the background poll asks.
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    assert result["url"] == LOGIN_URL

    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.EXTERNAL_STEP_DONE
    assert result["step_id"] == "check"

    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL) == 2


async def test_browser_sign_in_short_outage(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    fast_poll: None,
) -> None:
    """A poll without answer does not end the sign-in."""
    mock_status(aioclient_mock)
    mock_login(
        aioclient_mock,
        {"exc": aiohttp.ClientConnectionError()},
        {"status": 502, "text": "Bad gateway"},
        GRANTED,
    )
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)

    assert result["step_id"] == "confirm"


async def test_browser_sign_in_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    fast_poll: None,
) -> None:
    """A broken poll answer ends the sign-in with a hint to the manual way."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, {"status": 403, "json": []})

    result = await _browser_sign_in(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "login_failed"}


async def test_browser_sign_in_unexpected_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """An unexpected error while polling ends the sign-in, it does not hang."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, NOT_YET)

    with patch(f"{FLOW}.async_poll_login_flow", side_effect=RuntimeError):
        result = await _browser_sign_in(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "unknown"}


async def test_browser_sign_in_timeout(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """After 20 minutes the sign-in is over."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)

    with patch(f"{FLOW}.LOGIN_FLOW_TIMEOUT", 0):
        result = await _browser_sign_in(hass)

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "login_timeout"}
    assert _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL) == 0


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"status": 200, "json": {"poll": {"token": "x"}}}, "login_failed"),
    ],
    ids=["connection", "invalid"],
)
async def test_browser_sign_in_does_not_start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    answer: dict[str, Any],
    error: str,
) -> None:
    """When the sign-in cannot start, the address form shows why."""
    mock_status(aioclient_mock)
    aioclient_mock.post(LOGIN_FLOW, **answer)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}


async def test_browser_sign_in_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    fast_poll: None,
) -> None:
    """After a failed attempt the next one starts from scratch."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, {"status": 403, "json": []}, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)
    assert result["errors"] == {"base": "login_failed"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["step_id"] == "confirm"


async def test_manual_sign_in(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """A typed-in app password skips the browser and is never deleted."""
    mock_status(aioclient_mock)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            **USER_INPUT,
            SECTION_MANUAL: {
                CONF_USERNAME: f" {LOGIN_NAME} ",
                CONF_APP_PASSWORD: APP_PASSWORD,
            },
        },
    )
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**ENTRY_DATA, CONF_APP_PASSWORD_CREATED: False}
    assert _calls(aioclient_mock, "POST", LOGIN_FLOW) == 0


async def test_manual_account_password_swapped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """A typed-in account password is swapped for an app password of our own.

    Home Assistant then never stores the account password. The new app
    password is named after the integration in Nextcloud and is deleted
    with the entry.
    """
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        **ENTRY_DATA,
        CONF_APP_PASSWORD: SWAPPED_PASSWORD,
        CONF_APP_PASSWORD_CREATED: True,
    }
    [swap] = [
        call
        for call in aioclient_mock.mock_calls
        if call[0] == "GET" and str(call[1]) == GET_APP_PASSWORD
    ]
    assert swap[3]["User-Agent"] == LOGIN_FLOW_DEVICE_NAME
    assert swap[3]["Authorization"] == _basic_auth(APP_PASSWORD)
    assert _revoked(aioclient_mock) == 0


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"status": 500, "text": ""}, "server_error"),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"status": 200, "json": ocs({"apppassword": ""})}, "invalid_response"),
    ],
    ids=["server_error", "connection", "no_password"],
)
async def test_manual_swap_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    answer: dict[str, Any],
    error: str,
) -> None:
    """Without an app password of its own, nothing is stored."""
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock, **answer)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}
    assert _revoked(aioclient_mock) == 0


async def test_manual_swap_cancelled(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Closing the dialog deletes the app password made for the entry."""
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    assert result["step_id"] == "confirm"

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)

    [revoke] = [
        call
        for call in aioclient_mock.mock_calls
        if call[0] == "DELETE" and str(call[1]) == APP_PASSWORD_URL
    ]
    assert revoke[3]["Authorization"] == _basic_auth(SWAPPED_PASSWORD)


async def test_manual_already_configured_no_swap(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """No new app password for an account that is set up already."""
    mock_config_entry.add_to_hass(hass)
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _calls(aioclient_mock, "GET", GET_APP_PASSWORD) == 0


@pytest.mark.parametrize(
    "manual",
    [{CONF_USERNAME: LOGIN_NAME}, {CONF_USERNAME: " ", CONF_APP_PASSWORD: "x"}],
    ids=["no_password", "blank_name"],
)
async def test_manual_sign_in_incomplete(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, manual: dict[str, str]
) -> None:
    """Only one of the two fields is not enough."""
    mock_status(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, SECTION_MANUAL: manual}
    )

    assert result["step_id"] == "user"
    assert result["errors"] == {SECTION_MANUAL: "manual_incomplete"}
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 0


async def test_manual_sign_in_rejected(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """A wrong app password shows up at the section it was typed into."""
    mock_status(aioclient_mock)
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )

    assert result["step_id"] == "user"
    assert result["errors"] == {SECTION_MANUAL: "invalid_auth"}
    # Typed-in passwords are never deleted.
    assert _revoked(aioclient_mock) == 0

    await _finish_manual(hass, aioclient_mock, result["flow_id"])


@pytest.mark.parametrize(
    ("url", "answer", "error"),
    [
        ("ftp://cloud.example.com", None, {CONF_URL: "invalid_url"}),
        ("keine adresse", None, {CONF_URL: "invalid_url"}),
        (
            "cloud.example.com",
            {"exc": aiohttp.ClientConnectionError()},
            {"base": "cannot_connect"},
        ),
        ("cloud.example.com", {"exc": TimeoutError()}, {"base": "timeout"}),
        (
            "cloud.example.com",
            {
                "exc": aiohttp.ClientConnectorCertificateError(
                    MagicMock(), ssl.SSLCertVerificationError(1, "self-signed")
                )
            },
            {"base": "ssl_error"},
        ),
        (
            "cloud.example.com",
            {
                "exc": aiohttp.ClientConnectorSSLError(
                    MagicMock(), ssl.SSLError(1, "[SSL] record layer failure")
                )
            },
            {"base": "no_https"},
        ),
        (
            "cloud.example.com",
            {"status": 200, "text": "<html>Router</html>"},
            {"base": "not_nextcloud"},
        ),
        (
            "cloud.example.com",
            {"status": 502, "text": "Bad gateway"},
            {"base": "server_error"},
        ),
        (
            "cloud.example.com",
            {"status": 503, "headers": {"X-Nextcloud-Maintenance-Mode": "1"}},
            {"base": "maintenance"},
        ),
        (
            "cloud.example.com",
            {"json": {**load_fixture("status.json"), "installed": False}},
            {"base": "not_installed"},
        ),
        (
            "cloud.example.com",
            {"json": {**load_fixture("status.json"), "maintenance": True}},
            {"base": "maintenance"},
        ),
        (
            "cloud.example.com",
            {"json": {**load_fixture("status.json"), "needsDbUpgrade": True}},
            {"base": "maintenance"},
        ),
    ],
    ids=[
        "invalid_url",
        "invalid_host",
        "connection",
        "timeout",
        "ssl",
        "no_https",
        "not_nextcloud",
        "server_error",
        "maintenance_header",
        "not_installed",
        "maintenance",
        "db_upgrade",
    ],
)
async def test_address_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    url: str,
    answer: dict[str, Any] | None,
    error: dict[str, str],
) -> None:
    """Problems with the address are shown before anything is signed in."""
    if answer is not None:
        aioclient_mock.get(STATUS, **answer)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_URL: url}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == error
    assert _calls(aioclient_mock, "POST", LOGIN_FLOW) == 0
    if answer is None:
        # Refused before any request.
        assert aioclient_mock.call_count == 0

    await _finish_manual(hass, aioclient_mock, result["flow_id"])


async def test_address_redirects_elsewhere(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A redirect to another server is shown, not followed silently."""
    aioclient_mock.get(
        STATUS, status=301, headers={"Location": "https://other.example.net/"}
    )

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "redirected_elsewhere"}
    assert result["description_placeholders"] == {"url": "https://other.example.net"}
    assert aioclient_mock.call_count == 1


async def test_address_unexpected_error(hass: HomeAssistant) -> None:
    """An unexpected error is logged and shown as such."""
    result = await _start(hass)
    with patch(f"{FLOW}.async_get_server_status", side_effect=RuntimeError):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

    assert result["errors"] == {"base": "unknown"}


@pytest.mark.parametrize("verify_ssl", [True, False])
async def test_session_settings(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    create_clientsession: MagicMock,
    verify_ssl: bool,
) -> None:
    """The flow uses the certificate setting of the form and keeps no cookie."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, NOT_YET)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "cloud.example.com", CONF_VERIFY_SSL: verify_ssl}
    )

    assert result["type"] is FlowResultType.EXTERNAL_STEP
    create_clientsession.assert_called_once()
    options = create_clientsession.call_args.kwargs
    assert options["verify_ssl"] is verify_ssl
    assert isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)


async def test_address_suggested_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """After an error the form keeps what was entered."""
    aioclient_mock.get(STATUS, exc=aiohttp.ClientConnectionError())

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "cloud.example.com", CONF_VERIFY_SSL: False}
    )

    schema = result["data_schema"].schema
    suggested = {
        str(key): key.description.get("suggested_value")
        for key in schema
        if key.description
    }
    assert suggested[CONF_URL] == "cloud.example.com"
    assert suggested[CONF_VERIFY_SSL] is False


@pytest.mark.parametrize(
    ("capabilities", "room_status", "error", "placeholders"),
    [
        (load_fixture("capabilities_no_talk.json"), 404, "talk_missing", None),
        (load_fixture("capabilities_no_talk.json"), 403, "talk_disabled", None),
        (talk_too_old_capabilities(), 200, "talk_too_old", "18.0.7"),
    ],
    ids=["missing", "disabled", "too_old"],
)
async def test_talk_unavailable_keeps_browser_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    fast_poll: None,
    capabilities: dict[str, Any],
    room_status: int,
    error: str,
    placeholders: str | None,
) -> None:
    """Without Talk the form asks again; the browser password stays."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=capabilities)
    aioclient_mock.get(TALK_ROOM, status=room_status, json=ocs([], room_status))

    result = await _browser_sign_in(hass)

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}
    if placeholders is not None:
        assert result["description_placeholders"] == {"talk_version": placeholders}
    assert _revoked(aioclient_mock) == 0


async def test_browser_password_rejected(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """A rejected browser password is shown at the form, not the section."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))

    result = await _browser_sign_in(hass)

    assert result["errors"] == {"base": "invalid_auth"}
    # A rejected password is not sent again, not even to delete it.
    assert _revoked(aioclient_mock) == 0


async def test_account_unexpected_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """An unexpected error while reading the account shows a form error."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)

    with patch(f"{FLOW}.NextcloudTalkClient.async_get_user", side_effect=RuntimeError):
        result = await _browser_sign_in(hass)

    assert result["errors"] == {"base": "unknown"}
    assert _revoked(aioclient_mock) == 0


async def test_delete_unused_password_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """When deleting the unused password fails, the flow goes on anyway."""
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, exc=aiohttp.ClientConnectionError())

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], OTHER_ACCOUNT
    )

    assert result["step_id"] == "user"
    assert result["errors"] == {}
    assert _revoked(aioclient_mock) == 1


async def test_already_configured(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """The same account on the same server is set up once."""
    mock_config_entry.add_to_hass(hass)
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _revoked(aioclient_mock) == 0


async def test_already_configured_while_confirming(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """Another flow finishing the same account first wins."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)
    assert result["step_id"] == "confirm"
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _revoked(aioclient_mock) == 0


async def test_already_configured_while_confirming_manual(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The app password swapped for the account password goes again."""
    mock_status(aioclient_mock)
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )
    assert result["step_id"] == "confirm"
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USE_ACCOUNT
    )

    assert result["reason"] == "already_configured"
    [revoke] = [call for call in aioclient_mock.mock_calls if call[0] == "DELETE"]
    assert revoke[3]["Authorization"] == _basic_auth(SWAPPED_PASSWORD)


async def test_other_account_on_same_server(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    """A second account on the same server is a second entry."""
    MockConfigEntry(
        domain=DOMAIN, data={**ENTRY_DATA, CONF_USER_ID: "sam"}, title="Sam"
    ).add_to_hass(hass)
    mock_status(aioclient_mock)
    mock_account(aioclient_mock)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], MANUAL_INPUT
    )

    assert result["step_id"] == "confirm"


async def test_cancel_keeps_browser_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """Closing the dialog leaves the browser password alone.

    The alternative sign-in in the browser hands back an app password that
    already exists. Home Assistant cannot tell it from a new one, and it may
    be in use elsewhere.
    """
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)
    assert result["step_id"] == "confirm"

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _revoked(aioclient_mock) == 0


async def test_already_configured_keeps_shared_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """The app password of the existing entry is not deleted.

    With the alternative sign-in in the browser, Nextcloud hands back the
    app password that was typed in there, here the one the entry uses.
    """
    mock_config_entry.add_to_hass(hass)
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, _granted(APP_PASSWORD))
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _revoked(aioclient_mock) == 0


async def test_cancel_keeps_shared_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    fast_poll: None,
) -> None:
    """Cancelling keeps an app password another entry signs in with.

    Here the same account is set up under a second address of the server.
    """
    MockConfigEntry(
        domain=DOMAIN, data={**ENTRY_DATA, CONF_URL: OTHER_BASE}, title="Other"
    ).add_to_hass(hass)
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, _granted(APP_PASSWORD))
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)
    assert result["step_id"] == "confirm"

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _revoked(aioclient_mock) == 0


async def test_reauth_wrong_account_keeps_shared_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """The password of the other account's entry survives a wrong reauth."""
    mock_config_entry.add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_USER_ID: "sam", CONF_APP_PASSWORD: "sam-password"},
        title="Sam",
    ).add_to_hass(hass)
    mock_login(aioclient_mock, _granted("sam-password"))
    aioclient_mock.get(CLOUD_USER, json=ocs({"id": "sam", "displayname": "Sam"}))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))

    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["errors"] == {"base": "wrong_account"}
    assert _revoked(aioclient_mock) == 0


async def test_cancel_right_after_browser_approval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """Closing the dialog before the account check deletes nothing either."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.config_entries.flow.async_get(result["flow_id"])["step_id"] == "check"

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _revoked(aioclient_mock) == 0
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 0


async def test_cancel_while_waiting_for_browser(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Closing the dialog during the sign-in stops asking Nextcloud."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, NOT_YET)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL) == 0
    assert _revoked(aioclient_mock) == 0


async def test_poll_result_after_flow_closed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, fast_poll: None
) -> None:
    """A late poll result for a closed flow is dropped without errors."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    # Ends the poll as if a result had come in, then closes the flow first.
    flow._login_error = "login_failed"
    hass.config_entries.flow.async_abort(result["flow_id"])
    await flow._async_advance_flow()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not hass.config_entries.flow.async_progress()


# ---------------------------------------------------------------------------
# Reauthentication
# ---------------------------------------------------------------------------


async def test_reauth_browser(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """Signing in again in the browser updates the password and reloads."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    mock_login(aioclient_mock, GRANTED)

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {"name": ENTRY_TITLE}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # The integration's own text, not Home Assistant's default.
    assert result.get("translation_domain") is None
    assert mock_config_entry.data == {
        **ENTRY_DATA,
        CONF_APP_PASSWORD: BROWSER_PASSWORD,
        CONF_APP_PASSWORD_CREATED: False,
    }
    assert mock_config_entry.state is ConfigEntryState.LOADED
    # Setup, account check, setup after the reload.
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 3
    assert _revoked(aioclient_mock) == 0


async def test_reauth_manual_after_failed_setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The reauth Home Assistant starts itself brings the entry back."""
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))
    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            SECTION_MANUAL: {
                CONF_USERNAME: LOGIN_NAME,
                CONF_APP_PASSWORD: "new-app-password",
            }
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert result.get("translation_domain") is None
    assert mock_config_entry.data[CONF_APP_PASSWORD] == "new-app-password"
    assert mock_config_entry.data[CONF_APP_PASSWORD_CREATED] is False
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def test_reauth_account_password_swapped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Signing in again with the account password stores an app password."""
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))
    await setup_integration(hass, mock_config_entry)
    [flow] = mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    aioclient_mock.clear_requests()
    mock_swap(aioclient_mock)
    mock_account(aioclient_mock)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {SECTION_MANUAL: {CONF_USERNAME: LOGIN_NAME, CONF_APP_PASSWORD: "secret"}},
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_APP_PASSWORD] == SWAPPED_PASSWORD
    assert mock_config_entry.data[CONF_APP_PASSWORD_CREATED] is True
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def test_reauth_same_password_reloads(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Typing in the same password still restarts the stopped entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data={**ENTRY_DATA, CONF_APP_PASSWORD_CREATED: False},
        entry_id=ENTRY_ID,
    )
    mock_account(aioclient_mock)
    await setup_integration(hass, entry)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {SECTION_MANUAL: MANUAL_INPUT[SECTION_MANUAL]}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"

    assert result.get("translation_domain") is None
    assert entry.state is ConfigEntryState.LOADED
    # Setup, account check, setup after the reload.
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 3


async def test_reauth_wrong_account(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    fast_poll: None,
) -> None:
    """Another account would lose the conversations: the form asks again.

    The browser password of the other account stays. The flow stays open,
    so signing in again is still offered.
    """
    mock_config_entry.add_to_hass(hass)
    mock_login(aioclient_mock, GRANTED)
    aioclient_mock.get(CLOUD_USER, json=ocs({"id": "sam", "displayname": "Sam"}))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))

    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "wrong_account"}
    assert result["description_placeholders"] == {
        "user_id": USER_ID,
        "name": ENTRY_TITLE,
    }
    assert mock_config_entry.data == ENTRY_DATA
    assert _revoked(aioclient_mock) == 0

    # Signing in with the right account then works.
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {SECTION_MANUAL: MANUAL_INPUT[SECTION_MANUAL]}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def test_reauth_wrong_account_after_failed_setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """After a failed setup, a wrong account must not end the reauth.

    Home Assistant starts a reauth only during setup and drops its repair
    message as soon as the flow ends; signing in would then no longer be
    offered. The typed-in password of the other account is not deleted and
    not suggested again.
    """
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))
    await setup_integration(hass, mock_config_entry)
    [flow] = mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    aioclient_mock.clear_requests()
    aioclient_mock.get(CLOUD_USER, json=ocs({"id": "sam", "displayname": "Sam"}))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {SECTION_MANUAL: {CONF_USERNAME: "sam", CONF_APP_PASSWORD: "sams-password"}},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "wrong_account"}
    assert _revoked(aioclient_mock) == 0
    [manual] = [
        value
        for key, value in result["data_schema"].schema.items()
        if str(key) == SECTION_MANUAL
    ]
    assert all(key.description is None for key in manual.schema.schema)
    issue_id = f"config_entry_reauth_{DOMAIN}_{ENTRY_ID}"
    assert ir.async_get(hass).async_get_issue(HOMEASSISTANT_DOMAIN, issue_id)
    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR


async def test_remove_entry_during_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Removing the entry while the browser sign-in waits ends the sign-in.

    The entry's app password is deleted once. A poll left running would
    fail the test at clean-up, as a lingering task.
    """
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    mock_login(aioclient_mock, NOT_YET)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.EXTERNAL_STEP

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.config_entries.flow.async_progress() == []
    assert _revoked(aioclient_mock) == 1


async def test_reauth_errors_on_reauth_form(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Errors during reauth show the reauth form again, keeping the input."""
    mock_config_entry.add_to_hass(hass)
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))

    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {SECTION_MANUAL: MANUAL_INPUT[SECTION_MANUAL]}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {SECTION_MANUAL: "invalid_auth"}

    # A new app password then works.
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {SECTION_MANUAL: {CONF_USERNAME: LOGIN_NAME, CONF_APP_PASSWORD: "new-one"}},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_APP_PASSWORD] == "new-one"


# ---------------------------------------------------------------------------
# Reconfigure
# ---------------------------------------------------------------------------


async def test_reconfigure(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A new address keeps the sign-in; the generated title follows it."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    mock_other_server(aioclient_mock)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "talk.example.com", CONF_VERIFY_SSL: False}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert result.get("translation_domain") is None
    assert mock_config_entry.data == {
        **ENTRY_DATA,
        CONF_URL: OTHER_BASE,
        CONF_VERIFY_SSL: False,
    }
    assert mock_config_entry.title == "Home Assistant (talk.example.com)"
    assert mock_config_entry.state is ConfigEntryState.LOADED
    # Checked by the flow, then used by the reloaded entry; the old address
    # only by the first setup.
    assert _calls(aioclient_mock, "GET", f"{OTHER_OCS}/cloud/user") == 2
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 1


async def test_reconfigure_title_with_port(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The generated title follows to another port on the same host."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    mock_other_server(aioclient_mock, base=PORT_BASE)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "cloud.example.com:8443", CONF_VERIFY_SSL: True}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data[CONF_URL] == PORT_BASE
    assert mock_config_entry.title == "Home Assistant (cloud.example.com:8443)"


async def test_reconfigure_invalid_address(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An address that cannot be one is refused at the field, unasked."""
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "keine adresse", CONF_VERIFY_SSL: True}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_URL: "invalid_url"}
    assert aioclient_mock.call_count == 0


async def test_reconfigure_keeps_own_title(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A title someone gave the entry stays."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Family cloud", data=dict(ENTRY_DATA), entry_id=ENTRY_ID
    )
    entry.add_to_hass(hass)
    mock_other_server(aioclient_mock)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["reason"] == "reconfigure_successful"

    assert result.get("translation_domain") is None
    assert entry.title == "Family cloud"
    assert entry.data[CONF_URL] == OTHER_BASE


async def test_reconfigure_unchanged_reloads(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Saving the same address still reloads the entry once."""
    mock_account(aioclient_mock)
    mock_status(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL_BASE, CONF_VERIFY_SSL: True}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"

    assert result.get("translation_domain") is None
    assert mock_config_entry.state is ConfigEntryState.LOADED
    # Setup, account check, setup after the reload.
    assert _calls(aioclient_mock, "GET", CLOUD_USER) == 3


@pytest.mark.parametrize(
    ("user_answer", "capabilities", "error", "placeholders"),
    [
        (
            {"status": 401, "json": ocs([], 401, "Unauthorised")},
            None,
            "reconfigure_auth",
            None,
        ),
        (
            {"json": load_fixture("user.json")},
            talk_too_old_capabilities(),
            "talk_too_old",
            {"talk_version": "18.0.7"},
        ),
        ({"exc": aiohttp.ClientConnectionError()}, None, "cannot_connect", None),
    ],
    ids=["auth", "too_old", "connection"],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    user_answer: dict[str, Any],
    capabilities: dict[str, Any] | None,
    error: str,
    placeholders: dict[str, str] | None,
) -> None:
    """Problems at the new address are shown on the form."""
    mock_config_entry.add_to_hass(hass)
    mock_status(aioclient_mock, OTHER_BASE)
    aioclient_mock.get(f"{OTHER_OCS}/cloud/user", **user_answer)
    if capabilities is not None:
        aioclient_mock.get(f"{OTHER_OCS}/cloud/capabilities", json=capabilities)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": error}
    if placeholders is not None:
        assert result["description_placeholders"] == placeholders
    assert mock_config_entry.data == ENTRY_DATA

    # Once the new address works, the change goes through.
    aioclient_mock.clear_requests()
    mock_other_server(aioclient_mock)
    mock_account(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == {**ENTRY_DATA, CONF_URL: OTHER_BASE}


async def test_reconfigure_redirects_elsewhere(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The saved password never goes to a server the address redirects to."""
    mock_config_entry.add_to_hass(hass)
    aioclient_mock.get(
        f"{OTHER_BASE}/status.php",
        status=302,
        headers={"Location": "http://talk.example.com/status.php"},
    )

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["errors"] == {"base": "redirected_elsewhere"}
    assert result["description_placeholders"] == {"url": "http://talk.example.com"}
    assert aioclient_mock.call_count == 1


async def test_reconfigure_address_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An address without Nextcloud is refused before signing in."""
    mock_config_entry.add_to_hass(hass)
    aioclient_mock.get(f"{OTHER_BASE}/status.php", status=404, text="Not found")

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["errors"] == {"base": "not_nextcloud"}
    assert _calls(aioclient_mock, "GET", f"{OTHER_OCS}/cloud/user") == 0


async def test_reconfigure_unexpected_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An unexpected error is logged and shown as such."""
    mock_config_entry.add_to_hass(hass)
    mock_status(aioclient_mock, OTHER_BASE)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    with patch(f"{FLOW}.NextcloudTalkClient.async_get_user", side_effect=RuntimeError):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
        )

    assert result["errors"] == {"base": "unknown"}


async def test_reconfigure_wrong_account(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The saved sign-in belongs to another account at the new address."""
    mock_config_entry.add_to_hass(hass)
    mock_other_server(aioclient_mock, user=ocs({"id": "sam", "displayname": "Sam"}))

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert result["description_placeholders"] == {"user_id": USER_ID}


async def test_reconfigure_already_configured(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The new address must not lead to an account that is already set up."""
    mock_config_entry.add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN, title="Other", data={**ENTRY_DATA, CONF_URL: OTHER_BASE}
    ).add_to_hass(hass)
    mock_other_server(aioclient_mock)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_BASE, CONF_VERIFY_SSL: True}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# ---------------------------------------------------------------------------
# Conversations (subentries)
# ---------------------------------------------------------------------------


async def _init_subentry(hass: HomeAssistant) -> SubentryFlowResult:
    """Open the subentry flow."""
    return await hass.config_entries.subentries.async_init(
        (ENTRY_ID, SUBENTRY_TYPE_CONVERSATION), context={"source": SOURCE_USER}
    )


async def _start_subentry(hass: HomeAssistant, step: str) -> FlowResult:
    """Open the subentry flow and choose ``step`` in its menu."""
    result = await _init_subentry(hass)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "user"
    # The one-to-one chat first: it is the usual way for a new account.
    assert result["menu_options"] == ["person", "conversation"]
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def _answer_messages(
    hass: HomeAssistant,
    result: SubentryFlowResult,
    mode: str = MESSAGES_SEND_ONLY,
    *,
    offered: list[str] | None = None,
) -> SubentryFlowResult:
    """Answer the question what to do with messages in the conversation.

    With ``offered``, also check the choices the step shows.
    """
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "messages"
    if offered is not None:
        selector = result["data_schema"].schema[CONF_MESSAGES]
        assert selector.config["options"] == offered
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_MESSAGES: mode}
    )


def _room(token: str, name: str, **changes: Any) -> dict[str, Any]:
    """A group chat the account may write to, as Talk lists it."""
    group = next(
        room
        for room in load_fixture("rooms.json")["ocs"]["data"]
        if room["token"] == TOKEN_GROUP
    )
    return {**group, "token": token, "displayName": name, "name": name, **changes}


async def test_subentry_entry_not_loaded(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Adding a conversation needs the account to be connected."""
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.subentries.async_init(
        (ENTRY_ID, SUBENTRY_TYPE_CONVERSATION), context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"


async def test_subentry_choose_conversation(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Only conversations to write to are offered; the chosen one is added."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "conversation")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "conversation"
    selector = result["data_schema"].schema["conversation"]
    assert selector.config["options"] == [
        {"value": TOKEN_GROUP, "label": "Home (group chat)"},
        {"value": "fedr1111", "label": "Partner team (on another server)"},
        {"value": TOKEN_SAM, "label": "Sam (one-to-one chat)"},
    ]

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"conversation": TOKEN_GROUP}
    )
    # Assist is not set up here, so it is not offered.
    result = await _answer_messages(
        hass, result, offered=[MESSAGES_SEND_ONLY, MESSAGES_EVENTS]
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Home"
    assert result["data"] == {
        CONF_TOKEN: TOKEN_GROUP,
        CONF_FEDERATED: False,
        CONF_MESSAGES: MESSAGES_SEND_ONLY,
    }
    assert result["unique_id"] == TOKEN_GROUP
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("notify.home") is not None


async def test_subentry_federated_conversation(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A conversation on another server is marked, as it takes no files."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "conversation")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"conversation": "fedr1111"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TOKEN: "fedr1111", CONF_FEDERATED: True}


async def test_subentry_no_conversations(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Nothing to choose: the menu offers only the one-to-one chat.

    A new account for Home Assistant is in no group chat yet; choosing a
    conversation would only end the flow.
    """
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    alex = load_fixture("rooms.json")["ocs"]["data"][0]
    aioclient_mock.get(TALK_ROOM, json=ocs([alex]))
    await setup_integration(hass, mock_config_entry)

    result = await _init_subentry(hass)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "person_only"
    assert result["menu_options"] == ["person"]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "person"}
    )
    assert result["step_id"] == "person"


async def test_subentry_conversations_read_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The menu reads the conversations; the list step uses them."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    before = _calls(aioclient_mock, "GET", TALK_ROOM)

    result = await _start_subentry(hass, "conversation")

    assert result["step_id"] == "conversation"
    assert _calls(aioclient_mock, "GET", TALK_ROOM) == before + 1


async def test_subentry_hides_temporary_conversations(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Conversations Talk makes for a purpose, and often deletes, are left out.

    Calendar events, instant meetings, phone calls and classified calls
    are deleted by Talk after a while; breakout rooms, the sample, file
    and video verification chats are no place for messages either.
    """
    temporary = [
        _room(f"temp{number:04d}", f"Temporary {object_type}", objectType=object_type)
        for number, object_type in enumerate(
            (
                "event",
                "instant_meeting",
                "phone_temporary",
                "classified",
                "room",
                "sample",
                "file",
                "share:password",
            )
        )
    ]
    kept = [
        _room("keep0001", "Kept extended", objectType="extended_conversation"),
        _room("keep0002", "Kept phone", objectType="phone_persist"),
        _room("keep0003", "Kept classified", objectType="classified_persist"),
    ]
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(TALK_ROOM, json=ocs([*temporary, *kept]))
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "conversation")

    selector = result["data_schema"].schema["conversation"]
    assert [option["value"] for option in selector.config["options"]] == [
        "keep0003",
        "keep0001",
        "keep0002",
    ]


async def test_subentry_only_temporary_conversations(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Only temporary conversations count as nothing to choose."""
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(
        TALK_ROOM, json=ocs([_room("temp0001", "Meeting", objectType="event")])
    )
    await setup_integration(hass, mock_config_entry)

    result = await _init_subentry(hass)

    assert result["step_id"] == "person_only"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"status": 403, "json": ocs([], 403)}, "api_error"),
        ({"status": 401, "json": ocs([], 401, "Unauthorised")}, "auth_failed"),
    ],
    ids=["connection", "forbidden", "auth"],
)
async def test_subentry_conversation_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    reason: str,
) -> None:
    """Errors while reading the conversations end the flow with a reason.

    The technical reason goes to the log, not into the text.
    """
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(TALK_ROOM, **answer)
    await setup_integration(hass, mock_config_entry)

    result = await _init_subentry(hass)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert not result["description_placeholders"]
    if reason == "api_error":
        assert _logged(caplog, logging.WARNING, "read conversations: not allowed")
    reauth = list(mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    assert len(reauth) == (1 if reason == "auth_failed" else 0)


async def test_subentry_offline_since_start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Loaded without Nextcloud: the flow says so instead of failing."""
    aioclient_mock.get(CLOUD_USER, exc=aiohttp.ClientConnectionError())
    aioclient_mock.get(TALK_ROOM, exc=aiohttp.ClientConnectionError())
    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data.user is None

    result = await _init_subentry(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_subentry_back_after_offline_start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Nextcloud is back, the account not read yet: adding works."""
    aioclient_mock.get(CLOUD_USER, exc=aiohttp.ClientConnectionError())
    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.runtime_data.user is None
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)

    result = await _start_subentry(hass, "conversation")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"conversation": TOKEN_GROUP}
    )
    result = await _answer_messages(hass, result)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("notify.home") is not None


async def test_subentry_start_chat_with_person(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Search a person, pick them, and the new one-to-one chat is added."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))
    aioclient_mock.post(
        TALK_ROOM, status=201, json=load_fixture("room_one_to_one_created.json")
    )
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "person"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "a"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_person"
    selector = result["data_schema"].schema["person"]
    # Own account and groups are left out.
    assert selector.config["options"] == [
        {"value": "alex", "label": "Alex (alex@example.com)"},
        {"value": "sam", "label": "Sam"},
    ]

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"person": "sam"}
    )
    result = await _answer_messages(hass, result)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Sam"
    assert result["data"] == {
        CONF_TOKEN: "newr9876",
        CONF_FEDERATED: False,
        CONF_MESSAGES: MESSAGES_SEND_ONLY,
    }
    assert result["unique_id"] == "newr9876"
    post = next(call for call in aioclient_mock.mock_calls if call[0] == "POST")
    assert post[2] == {"roomType": 1, "invite": "sam"}


async def test_subentry_person_already_added(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Talk returns the chat that exists; if it is added, the flow says so."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))
    existing = load_fixture("room_one_to_one_created.json")
    existing["ocs"]["data"]["token"] = TOKEN
    aioclient_mock.post(TALK_ROOM, json=existing)
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "alex"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"person": "alex"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def _finish_pick_person(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    result: SubentryFlowResult,
    *,
    search: str | None = None,
) -> None:
    """With the cause fixed, start the chat with Sam and check the subentry.

    With ``search`` the flow is still on the search form.
    """
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))
    aioclient_mock.post(
        TALK_ROOM, status=201, json=load_fixture("room_one_to_one_created.json")
    )
    flow_id = result["flow_id"]
    if search is not None:
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {"search": search}
        )
        assert result["step_id"] == "pick_person"
    result = await hass.config_entries.subentries.async_configure(
        flow_id, {"person": "sam"}
    )
    result = await _answer_messages(hass, result)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Sam"
    assert result["unique_id"] == "newr9876"


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"json": ocs([])}, "nobody_found"),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"status": 403, "json": ocs([], 403)}, "api_error"),
    ],
    ids=["nobody", "connection", "forbidden"],
)
async def test_subentry_search_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    error: str,
) -> None:
    """Search problems are shown on the search form, keeping the text."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, **answer)
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "zoe"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "person"
    assert result["errors"] == {"base": error}
    assert not result["description_placeholders"]
    if error == "api_error":
        assert _logged(caplog, logging.WARNING, "search users: not allowed")

    await _finish_pick_person(hass, aioclient_mock, result, search="sam")


async def test_subentry_search_auth_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A rejected password during the search starts a reauth."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, status=401, json=ocs([], 401, "Unauthorised"))
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "sam"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "auth_failed"
    assert len(list(mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})))


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"status": 404, "json": ocs([], 404)}, "person_not_found"),
        ({"status": 403, "json": ocs([], 403)}, "chat_not_allowed"),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"status": 400, "json": ocs({"error": "invite"}, 400)}, "api_error"),
    ],
    ids=["not_found", "forbidden", "connection", "bad_request"],
)
async def test_subentry_pick_person_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    error: str,
) -> None:
    """Problems starting the chat are shown on the list of people."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))
    aioclient_mock.post(TALK_ROOM, **answer)
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "sam"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"person": "sam"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_person"
    assert result["errors"] == {"base": error}
    assert not result["description_placeholders"]
    if error == "api_error":
        assert _logged(caplog, logging.WARNING, "invite")

    await _finish_pick_person(hass, aioclient_mock, result)


async def test_subentry_pick_person_auth_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A rejected password while starting the chat starts a reauth."""
    mock_account(aioclient_mock)
    aioclient_mock.get(AUTOCOMPLETE, json=load_fixture("autocomplete.json"))
    aioclient_mock.post(TALK_ROOM, status=401, json=ocs([], 401, "Unauthorised"))
    await setup_integration(hass, mock_config_entry)

    result = await _start_subentry(hass, "person")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"search": "sam"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"person": "sam"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "auth_failed"


# -- what Home Assistant does with messages --------------------------------


@pytest.fixture
def receiver_start() -> Generator[MagicMock]:
    """Receivers do not start, so no test waits for messages."""
    with patch(
        "custom_components.nextcloud_talk.receiver.ConversationReceiver.async_start"
    ) as start:
        yield start


@pytest.fixture
def assist(hass: HomeAssistant) -> None:
    """Assist is set up, as far as the flow can tell."""
    hass.config.components.update({"assist_pipeline", "conversation"})


async def _choose(hass: HomeAssistant, token: str) -> SubentryFlowResult:
    """Choose the conversation ``token`` in the list."""
    result = await _start_subentry(hass, "conversation")
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"conversation": token}
    )


def _fields(result: SubentryFlowResult) -> dict[str, Any]:
    """The fields of a form, with their suggested values."""
    return {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }


async def test_subentry_events(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    receiver_start: MagicMock,
) -> None:
    """Reporting messages is saved, and the reload starts a receiver."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    assert not receiver_start.called

    result = await _choose(hass, TOKEN_GROUP)
    assert result["description_placeholders"] == {"conversation": "Home"}
    result = await _answer_messages(hass, result, MESSAGES_EVENTS)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_TOKEN: TOKEN_GROUP,
        CONF_FEDERATED: False,
        CONF_MESSAGES: MESSAGES_EVENTS,
    }
    assert receiver_start.call_count == 1


@pytest.mark.usefixtures("assist", "receiver_start")
async def test_subentry_assist_one_to_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """In a one-to-one chat, Assist can answer as a chosen person."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    result = await _choose(hass, TOKEN_SAM)
    result = await _answer_messages(
        hass,
        result,
        MESSAGES_ASSIST,
        offered=[MESSAGES_SEND_ONLY, MESSAGES_EVENTS, MESSAGES_ASSIST],
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "assistant"
    assert result["description_placeholders"] == {"conversation": "Sam"}
    assert _fields(result) == {CONF_ASSISTANT: None, CONF_PERSON: None}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {CONF_ASSISTANT: "01JPIPELINELOCAL0000000000", CONF_PERSON: "person.sam"},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_TOKEN: TOKEN_SAM,
        CONF_FEDERATED: False,
        CONF_MESSAGES: MESSAGES_ASSIST,
        CONF_ASSISTANT: "01JPIPELINELOCAL0000000000",
        CONF_PERSON: "person.sam",
    }


@pytest.mark.parametrize(
    "answer",
    [{}, {CONF_ASSISTANT: "preferred"}],
    ids=["empty", "preferred"],
)
@pytest.mark.usefixtures("assist", "receiver_start")
async def test_subentry_assist_group(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    answer: dict[str, Any],
) -> None:
    """A group chat has no person to choose; the preferred assistant is not saved.

    Saved, the preferred assistant would stay fixed when someone chooses
    another one in the settings of Assist.
    """
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    result = await _choose(hass, TOKEN_GROUP)
    result = await _answer_messages(hass, result, MESSAGES_ASSIST)
    assert _fields(result) == {CONF_ASSISTANT: None}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], answer
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_TOKEN: TOKEN_GROUP,
        CONF_FEDERATED: False,
        CONF_MESSAGES: MESSAGES_ASSIST,
    }


@pytest.mark.usefixtures("assist")
async def test_subentry_no_assist_in_public_conversations(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Anyone with the link can write in a public conversation: no Assist there."""
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(TALK_ROOM, json=ocs([_room("publ0001", "Open house", type=3)]))
    await setup_integration(hass, mock_config_entry)

    result = await _choose(hass, "publ0001")

    await _answer_messages(hass, result, offered=[MESSAGES_SEND_ONLY, MESSAGES_EVENTS])


async def _reconfigure_entry(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    settings: dict[str, Any] | None = None,
    **subentry: Any,
) -> MockConfigEntry:
    """Set up the account with one conversation and the given settings."""
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        minor_version=ENTRY_MINOR_VERSION,
        subentries_data=[conversation_subentry(settings=settings, **subentry)],
    )
    await setup_integration(hass, entry)
    return entry


@pytest.mark.usefixtures("assist", "receiver_start")
async def test_subentry_reconfigure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The current choice is preselected; without Assist its settings go."""
    entry = await _reconfigure_entry(
        hass,
        aioclient_mock,
        {
            CONF_MESSAGES: MESSAGES_ASSIST,
            CONF_ASSISTANT: "01JPIPELINELOCAL0000000000",
            CONF_PERSON: "person.alex",
        },
    )

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    assert result["step_id"] == "messages"
    assert result["description_placeholders"] == {"conversation": "Alex"}
    key = next(iter(result["data_schema"].schema))
    assert key.default() == MESSAGES_ASSIST
    result = await _answer_messages(hass, result, MESSAGES_EVENTS)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[SUBENTRY_ID].data == {
        CONF_TOKEN: TOKEN,
        CONF_MESSAGES: MESSAGES_EVENTS,
    }


@pytest.mark.usefixtures("assist", "receiver_start")
async def test_subentry_reconfigure_assistant(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Changing the assistant shows the saved one and keeps the rest."""
    entry = await _reconfigure_entry(
        hass,
        aioclient_mock,
        {
            CONF_MESSAGES: MESSAGES_ASSIST,
            CONF_ASSISTANT: "01JPIPELINELOCAL0000000000",
            CONF_PERSON: "person.alex",
        },
    )

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)
    result = await _answer_messages(hass, result, MESSAGES_ASSIST)
    assert _fields(result) == {
        CONF_ASSISTANT: "01JPIPELINELOCAL0000000000",
        CONF_PERSON: "person.alex",
    }
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_ASSISTANT: "01JPIPELINECLOUD0000000000"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[SUBENTRY_ID].data == {
        CONF_TOKEN: TOKEN,
        CONF_MESSAGES: MESSAGES_ASSIST,
        CONF_ASSISTANT: "01JPIPELINECLOUD0000000000",
    }


@pytest.mark.usefixtures("assist", "receiver_start")
async def test_subentry_picture_ai(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The AI for pictures is offered where one takes attachments, and kept.

    Once chosen it stays visible, also while AI Task is not loaded: saving
    would otherwise drop it without a word.
    """
    entry = await _reconfigure_entry(
        hass, aioclient_mock, {CONF_MESSAGES: MESSAGES_ASSIST}
    )

    async def _open() -> dict[str, Any]:
        result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)
        result = await _answer_messages(hass, result, MESSAGES_ASSIST)
        return dict(result)

    # An AI without attachments is of no use for pictures.
    hass.config.components.add("ai_task")
    hass.states.async_set("ai_task.text", "unknown", {"supported_features": 1})
    result = await _open()
    assert CONF_PICTURE_AI not in _fields(result)
    hass.config_entries.subentries.async_abort(result["flow_id"])

    # One that only rates its attachments is left out of the list.
    hass.states.async_set("ai_task.judge", "unknown", {"supported_features": 10})
    hass.states.async_set("ai_task.looker", "unknown", {"supported_features": 3})
    result = await _open()
    assert _fields(result)[CONF_PICTURE_AI] is None
    selector = result["data_schema"].schema[CONF_PICTURE_AI]
    assert set(selector.config["exclude_entities"]) == {"ai_task.text", "ai_task.judge"}
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_PICTURE_AI: "ai_task.looker"}
    )
    await hass.async_block_till_done()
    assert entry.subentries[SUBENTRY_ID].data == {
        CONF_TOKEN: TOKEN,
        CONF_MESSAGES: MESSAGES_ASSIST,
        CONF_PICTURE_AI: "ai_task.looker",
    }

    hass.config.components.remove("ai_task")
    result = await _open()
    assert _fields(result)[CONF_PICTURE_AI] == "ai_task.looker"
    hass.config_entries.subentries.async_abort(result["flow_id"])

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)
    await _answer_messages(hass, result, MESSAGES_EVENTS)
    await hass.async_block_till_done()
    assert CONF_PICTURE_AI not in entry.subentries[SUBENTRY_ID].data


@pytest.mark.usefixtures("receiver_start")
async def test_subentry_reconfigure_keeps_assist(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Assist stays offered while it is not loaded, so the choice is kept."""
    entry = await _reconfigure_entry(
        hass, aioclient_mock, {CONF_MESSAGES: MESSAGES_ASSIST}
    )

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    await _answer_messages(
        hass,
        result,
        MESSAGES_ASSIST,
        offered=[MESSAGES_SEND_ONLY, MESSAGES_EVENTS, MESSAGES_ASSIST],
    )


async def test_subentry_reconfigure_federated(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A conversation on another server only sends: nothing to change."""
    entry = await _reconfigure_entry(
        hass, aioclient_mock, token="fedr1111", title="Partner team", federated=True
    )

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "federated_send_only"


async def test_subentry_reconfigure_conversation_gone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A conversation that Talk no longer lists cannot be changed."""
    entry = await _reconfigure_entry(
        hass, aioclient_mock, token="gone0000", title="Old"
    )

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "conversation_gone"


async def test_subentry_reconfigure_entry_not_loaded(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Changing a conversation needs the account to be connected."""
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"


async def test_subentry_reconfigure_cannot_connect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Nextcloud is not reachable: the flow ends with the reason."""
    entry = await _reconfigure_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(TALK_ROOM, exc=aiohttp.ClientConnectionError())

    result = await entry.start_subentry_reconfigure_flow(hass, SUBENTRY_ID)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def test_late_poll_results_ignored(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    fast_poll: None,
) -> None:
    """A poll or a wake-up after the browser step changes nothing."""
    mock_status(aioclient_mock)
    mock_login(aioclient_mock, GRANTED)
    mock_account(aioclient_mock)

    result = await _browser_sign_in(hass)
    assert result["step_id"] == "confirm"
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    polls = _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL)

    await flow._async_poll_once()
    await flow._async_advance_flow()

    assert _calls(aioclient_mock, "POST", LOGIN_FLOW_POLL) == polls
    assert flow.cur_step["step_id"] == "confirm"
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("err", "key"),
    [
        (NextcloudTalkBruteForceError("blocked", status=429), "brute_force"),
        (NextcloudTalkInvalidResponseError("no JSON"), "invalid_response"),
        (NextcloudTalkForbiddenError("no", status=403), "unknown"),
    ],
)
def test_error_key(err: NextcloudTalkError, key: str) -> None:
    """Every API error has a form error, unknown ones included."""
    assert _error_key(err) == key


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        ({"type": 1}, "one_to_one"),
        ({"type": 2}, "group"),
        ({"type": 3}, "public"),
        ({"type": 4}, "other"),
        ({"type": 99}, "other"),
        ({"type": 2, "remoteServer": "https://other.example.org"}, "federated"),
    ],
)
def test_conversation_kind(data: dict[str, Any], kind: str) -> None:
    """The label tells the kinds of conversation apart."""
    room = Room.from_api({"token": TOKEN, "displayName": "Chat", **data})
    assert room is not None
    assert _kind(room) == kind


@pytest.mark.parametrize(
    ("url", "title"),
    [
        ("https://cloud.example.com", "Home Assistant (cloud.example.com)"),
        ("https://cloud.example.com/nextcloud", "Home Assistant (cloud.example.com)"),
        ("http://cloud.example.com", "Home Assistant (cloud.example.com)"),
        ("https://cloud.example.com:8443", "Home Assistant (cloud.example.com:8443)"),
        ("http://cloud.example.com:8080", "Home Assistant (cloud.example.com:8080)"),
        # Port 443 is not the default for http, nor 80 for https.
        ("http://cloud.example.com:443", "Home Assistant (cloud.example.com:443)"),
        ("https://cloud.example.com:80", "Home Assistant (cloud.example.com:80)"),
        ("http://[2001:db8::1]:8443/nc", "Home Assistant ([2001:db8::1]:8443)"),
        ("https://xn--bcher-kva.example", "Home Assistant (bücher.example)"),
    ],
)
def test_entry_title(url: str, title: str) -> None:
    """The title names a port that is not the default one.

    Otherwise two Nextcloud servers on one host would get the same title.
    """
    assert _entry_title("Home Assistant", url) == title
