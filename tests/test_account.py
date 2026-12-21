"""Tests for the connection state of an account.

When Nextcloud does not answer during setup, the entry loads anyway, so
messages fail with an error instead of being skipped without notice. A
check in the background notices when Nextcloud is back; while the outage
lasts, a repair issue says so.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.notify import ATTR_MESSAGE, SERVICE_SEND_MESSAGE
from homeassistant.components.notify import DOMAIN as NOTIFY_DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from yarl import URL

from custom_components.nextcloud_talk.const import CONNECTION_CHECK_INTERVAL, DOMAIN

from .conftest import (
    CAPABILITIES,
    CLOUD_USER,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_TITLE,
    TALK_CHAT,
    TALK_ROOM,
    TOKEN,
    TOKEN_SAM,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    setup_integration,
)
from .ha_testing import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
    MockConfigEntry,
    async_fire_time_changed,
)

ENTITY_ID = "notify.alex"
ISSUE_ID = f"unreachable_{ENTRY_ID}"
CONNECTION_ERROR: dict[str, Any] = {"exc": aiohttp.ClientConnectionError()}
CERTIFICATE_ERROR: dict[str, Any] = {
    "exc": aiohttp.ClientConnectorCertificateError(
        MagicMock(), ssl.SSLCertVerificationError(1, "certificate has expired")
    )
}


def _offline(aioclient_mock: AiohttpClientMocker, **answer: Any) -> None:
    """Nextcloud gives no usable answer to anything."""
    aioclient_mock.clear_requests()
    for url in (CLOUD_USER, CAPABILITIES, TALK_ROOM, f"{TALK_CHAT}/{TOKEN}"):
        aioclient_mock.request("GET", url, **(answer or CONNECTION_ERROR))
        aioclient_mock.request("POST", url, **(answer or CONNECTION_ERROR))


def _back(aioclient_mock: AiohttpClientMocker) -> None:
    """Nextcloud answers again."""
    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )


async def _next_check(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let the time pass until the background check runs."""
    freezer.tick(timedelta(seconds=CONNECTION_CHECK_INTERVAL + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _send(hass: HomeAssistant, entity_id: str | list[str] = ENTITY_ID) -> None:
    await hass.services.async_call(
        NOTIFY_DOMAIN,
        SERVICE_SEND_MESSAGE,
        {ATTR_ENTITY_ID: entity_id, ATTR_MESSAGE: "The door is open."},
        blocking=True,
    )


def _issue(hass: HomeAssistant, issue_id: str = ISSUE_ID) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _requests(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, str]]:
    return [(call[0], str(call[1]).split("?")[0]) for call in aioclient_mock.mock_calls]


@pytest.fixture
async def offline(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> MockConfigEntry:
    """The entry, set up while Nextcloud could not be reached."""
    _offline(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    return mock_config_entry


# ---------------------------------------------------------------------------
# Setup without Nextcloud
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        CONNECTION_ERROR,
        {"exc": TimeoutError()},
        {"status": 502, "text": "Bad gateway"},
        {"status": 503, "headers": {"X-Nextcloud-Maintenance-Mode": "1"}},
    ],
    ids=["connection", "timeout", "server_error", "maintenance"],
)
async def test_setup_offline(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    answer: dict[str, Any],
) -> None:
    """The entry loads anyway, with its entities available.

    An entity that is missing or unavailable makes Home Assistant skip the
    action without an error, so the message would be lost without notice.
    """
    _offline(aioclient_mock, **answer)

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state != STATE_UNAVAILABLE
    account = mock_config_entry.runtime_data.account
    assert not account.online
    assert account.user is None
    assert account.capabilities is None
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, ENTRY_ID), ENTRY_ID
    )
    assert device is not None
    assert device.sw_version is None
    # A single failed attempt is no repair issue yet.
    assert _issue(hass) is None


async def test_send_while_offline(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, offline: MockConfigEntry
) -> None:
    """Sending tries Nextcloud and fails with a clear error.

    Nothing was posted, so the text does not say that it may have worked.
    """
    _offline(aioclient_mock, exc=TimeoutError())

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass)

    assert err.value.translation_key == "unreachable"
    assert _requests(aioclient_mock) == [("GET", CLOUD_USER)]


async def test_send_when_back(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """As soon as Nextcloud answers, sending works, without waiting.

    The account is read first, then the message goes out.
    """
    _back(aioclient_mock)

    await _send(hass)

    assert _requests(aioclient_mock) == [
        ("GET", CLOUD_USER),
        ("GET", CAPABILITIES),
        ("GET", TALK_ROOM),
        ("POST", f"{TALK_CHAT}/{TOKEN}"),
    ]
    account = offline.runtime_data.account
    assert account.online
    assert account.capabilities is not None
    assert account.capabilities.talk_version == "25.0.10"
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, ENTRY_ID), ENTRY_ID
    )
    assert device is not None
    assert device.sw_version == "25.0.10"


async def test_account_read_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Messages to several conversations at once read the account once.

    With an app password revoked in the meantime, a second sign-in at the
    same time would count as one more failed login.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[
            conversation_subentry(),
            conversation_subentry(
                token=TOKEN_SAM, title="Sam", subentry_id="01JNCTALKTESTSUBENTRYSAM00"
            ),
        ],
    )
    _offline(aioclient_mock)
    await setup_integration(hass, entry)
    aioclient_mock.clear_requests()

    async def _rejected(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        await asyncio.sleep(0.01)
        return AiohttpClientMockResponse(method, url, status=401, json=ocs([], 401))

    aioclient_mock.get(CLOUD_USER, side_effect=_rejected)

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass, [ENTITY_ID, "notify.sam"])
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert aioclient_mock.call_count == 1
    assert list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_auth_failed_when_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, offline: MockConfigEntry
) -> None:
    """A password rejected after the outage asks to sign in again."""
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401))

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass)
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert list(offline.async_get_active_flows(hass, {SOURCE_REAUTH}))
    assert aioclient_mock.call_count == 1


async def test_talk_missing_when_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, offline: MockConfigEntry
) -> None:
    """Talk gone after the outage: the entry shows the setup error.

    The setup would have stopped there, so the entry is loaded again.
    """
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities_no_talk.json"))
    aioclient_mock.get(TALK_ROOM, status=404, json=ocs([], 404))

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass)
    await hass.async_block_till_done()

    assert err.value.translation_key == "talk_missing"
    assert offline.state is ConfigEntryState.SETUP_ERROR
    assert offline.error_reason_translation_key == "talk_missing"


# ---------------------------------------------------------------------------
# Background check and repair issue
# ---------------------------------------------------------------------------


async def test_outage_at_start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lasting outage shows a repair issue, which goes when Nextcloud is back.

    The check reads the account then, without a message being sent.
    """
    caplog.set_level(logging.INFO)
    offline = mock_config_entry
    _offline(aioclient_mock)
    await setup_integration(hass, offline)
    _offline(aioclient_mock)
    await _next_check(hass, freezer)

    issue = _issue(hass)
    assert issue is not None
    assert issue.translation_key == "unreachable"
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_fixable
    assert issue.config_entry_id == ENTRY_ID
    assert issue.translation_placeholders == {"title": ENTRY_TITLE}
    assert _requests(aioclient_mock) == [("GET", CLOUD_USER)]
    assert offline.runtime_data.account.failed_checks == 1

    # Still down: one check a minute, nothing else.
    await _next_check(hass, freezer)
    assert _requests(aioclient_mock) == [("GET", CLOUD_USER)] * 2

    _back(aioclient_mock)
    await _next_check(hass, freezer)

    assert _issue(hass) is None
    account = offline.runtime_data.account
    assert account.online
    assert account.failed_checks == 0
    assert account.capabilities is not None
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, ENTRY_ID), ENTRY_ID
    )
    assert device is not None
    assert device.sw_version == "25.0.10"
    # Logged once when the outage began and once when it ended.
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.nextcloud_talk")
        and record.levelno == logging.INFO
    ]
    assert len(messages) == 2
    assert "cannot be reached" in messages[0]
    assert "again" in messages[1]

    # No more checks once it answers.
    aioclient_mock.clear_requests()
    await _next_check(hass, freezer)
    assert aioclient_mock.call_count == 0


async def test_short_outage(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Nextcloud back by the first check: no repair issue at all."""
    _back(aioclient_mock)

    await _next_check(hass, freezer)

    assert _issue(hass) is None
    assert offline.runtime_data.account.online


async def test_outage_while_running(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A failed message starts the checks; a sent one ends the outage."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    _offline(aioclient_mock)

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass)

    assert err.value.translation_key == "cannot_connect"
    assert _issue(hass) is None
    assert not mock_config_entry.runtime_data.account.online

    await _next_check(hass, freezer)
    assert _issue(hass) is not None

    _back(aioclient_mock)
    await _send(hass)

    assert _issue(hass) is None
    assert mock_config_entry.runtime_data.account.online
    aioclient_mock.clear_requests()
    await _next_check(hass, freezer)
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize(
    ("answer", "key"),
    [
        ({"status": 429, "json": ocs([], 429)}, "unreachable_blocked"),
        ({"status": 503, "text": ""}, "unreachable"),
    ],
    ids=["blocked", "server_error"],
)
async def test_issue_says_why(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    answer: dict[str, Any],
    key: str,
) -> None:
    """Blocked sign-ins get their own text."""
    _offline(aioclient_mock, **answer)

    await _next_check(hass, freezer)

    issue = _issue(hass)
    assert issue is not None
    assert issue.translation_key == key


async def test_certificate_error_at_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A rejected certificate rarely fixes itself: the issue shows right away."""
    _offline(aioclient_mock, **CERTIFICATE_ERROR)

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    issue = _issue(hass)
    assert issue is not None
    assert issue.translation_key == "unreachable_certificate"

    # Fixed on the server: the next check notices.
    _back(aioclient_mock)
    await _next_check(hass, freezer)
    assert _issue(hass) is None


async def test_check_stops_on_rejected_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A rejected password asks to sign in again and ends the checks.

    Nextcloud answers, so the outage is over; each further try would count
    as a failed login.
    """
    _offline(aioclient_mock)
    await _next_check(hass, freezer)
    assert _issue(hass) is not None
    aioclient_mock.clear_requests()
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401))

    await _next_check(hass, freezer)
    await _next_check(hass, freezer)

    assert aioclient_mock.call_count == 1
    assert list(offline.async_get_active_flows(hass, {SOURCE_REAUTH}))
    assert _issue(hass) is None


async def test_check_during_message(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A check due while a message reads the account waits, then stops.

    The message reads the account itself, so the check signs in no second
    time.
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_user(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        started.set()
        await release.wait()
        return AiohttpClientMockResponse(method, url, json=load_fixture("user.json"))

    # Registered first, so it answers instead of the mock in mock_account.
    aioclient_mock.get(CLOUD_USER, side_effect=_slow_user)
    mock_account(aioclient_mock)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )
    sending = hass.async_create_task(_send(hass))
    await started.wait()
    freezer.tick(timedelta(seconds=CONNECTION_CHECK_INTERVAL + 1))
    async_fire_time_changed(hass)
    await asyncio.sleep(0)

    release.set()
    await sending
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _requests(aioclient_mock) == [
        ("GET", CLOUD_USER),
        ("GET", CAPABILITIES),
        ("GET", TALK_ROOM),
        ("POST", f"{TALK_CHAT}/{TOKEN}"),
    ]
    assert offline.runtime_data.account.online


async def test_unload_stops_check(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Nothing keeps checking once the entry is unloaded."""
    assert await hass.config_entries.async_unload(offline.entry_id)
    await hass.async_block_till_done()

    await _next_check(hass, freezer)

    assert aioclient_mock.call_count == 0


async def test_unload_cancels_running_check(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A check still waiting for Nextcloud ends with the entry."""
    started = asyncio.Event()

    async def _hang(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("never answered")

    aioclient_mock.get(CLOUD_USER, side_effect=_hang)
    freezer.tick(timedelta(seconds=CONNECTION_CHECK_INTERVAL + 1))
    async_fire_time_changed(hass)
    await started.wait()

    assert await hass.config_entries.async_unload(offline.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert offline.state is ConfigEntryState.NOT_LOADED


async def test_issue_kept_over_reload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    offline: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A reload during the outage keeps the issue, and an ignore with it.

    Deleting and creating it again would show it as new.
    """
    _offline(aioclient_mock)
    await _next_check(hass, freezer)
    ir.async_ignore_issue(hass, DOMAIN, ISSUE_ID, True)

    assert await hass.config_entries.async_reload(offline.entry_id)
    await hass.async_block_till_done()

    issue = _issue(hass)
    assert issue is not None
    assert issue.dismissed_version is not None

    # Gone once a reload finds Nextcloud again.
    _back(aioclient_mock)
    assert await hass.config_entries.async_reload(offline.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass) is None
