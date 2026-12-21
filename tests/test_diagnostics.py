"""Tests for the diagnostics of a Nextcloud Talk entry."""

from __future__ import annotations

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from syrupy.assertion import SnapshotAssertion

from custom_components.nextcloud_talk.const import DOMAIN

from .conftest import (
    APP_PASSWORD,
    CAPABILITIES,
    CLOUD_USER,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_MINOR_VERSION,
    ENTRY_TITLE,
    LOGIN_NAME,
    TALK_ROOM,
    TOKEN,
    TOKEN_GROUP,
    conversation_subentry,
    load_fixture,
    setup_integration,
)
from .ha_testing import (
    AiohttpClientMocker,
    ClientSessionGenerator,
    MockConfigEntry,
    get_diagnostics_for_config_entry,
)

SUBFOLDER_BASE = "https://cloud.example.com:8443/nextcloud"


def _entry(url: str = ENTRY_DATA["url"]) -> MockConfigEntry:
    """Entry with two conversations: one that exists, one deleted in Talk."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data={**ENTRY_DATA, "url": url},
        entry_id=ENTRY_ID,
        minor_version=ENTRY_MINOR_VERSION,
        subentries_data=[
            conversation_subentry(),
            conversation_subentry(
                token="gone0000",
                title="Deleted",
                subentry_id="01JNCTALKTESTSUBENTRY00001",
            ),
            conversation_subentry(
                token=TOKEN_GROUP,
                title="Home",
                subentry_id="01JNCTALKTESTSUBENTRY00002",
            ),
        ],
    )


def _assert_no_secrets(diagnostics: object) -> None:
    """Nothing that identifies the account, server or a conversation."""
    text = str(diagnostics)
    for secret in (
        APP_PASSWORD,
        LOGIN_NAME,
        "cloud.example.com",
        TOKEN,
        TOKEN_GROUP,
        "gone0000",
        "Alex",
        "Home Assistant",
    ):
        assert secret not in text


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    snapshot: SnapshotAssertion,
) -> None:
    """A loaded entry shows versions, features and the conversations' state."""
    # A port and a subfolder show up only as yes or no.
    ocs = f"{SUBFOLDER_BASE}/ocs/v2.php"
    aioclient_mock.get(f"{ocs}/cloud/user", json=load_fixture("user.json"))
    aioclient_mock.get(
        f"{ocs}/cloud/capabilities", json=load_fixture("capabilities.json")
    )
    aioclient_mock.get(
        f"{ocs}/apps/spreed/api/v4/room", json=load_fixture("rooms.json")
    )
    entry = _entry(SUBFOLDER_BASE)
    await setup_integration(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics == snapshot
    _assert_no_secrets(diagnostics)


async def test_diagnostics_rooms_unavailable(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    snapshot: SnapshotAssertion,
) -> None:
    """When the conversations cannot be read, the error is shown instead."""
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture("capabilities.json"))
    aioclient_mock.get(TALK_ROOM, exc=aiohttp.ClientConnectionError())
    entry = _entry()
    await setup_integration(hass, entry)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics == snapshot
    _assert_no_secrets(diagnostics)


async def test_diagnostics_not_loaded(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    snapshot: SnapshotAssertion,
) -> None:
    """An entry that did not load shows only what is stored."""
    aioclient_mock.get(CLOUD_USER, status=200, text="<html>Starting</html>")
    entry = _entry()
    await setup_integration(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics == snapshot
    _assert_no_secrets(diagnostics)


async def test_diagnostics_offline(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    snapshot: SnapshotAssertion,
) -> None:
    """Loaded without Nextcloud: the connection state, no server data."""
    aioclient_mock.get(CLOUD_USER, exc=aiohttp.ClientConnectionError())
    entry = _entry()
    await setup_integration(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics == snapshot
    assert diagnostics["connection"] == {
        "online": False,
        "account_loaded": False,
        "failed_checks": 0,
        "last_error": "cannot_connect",
    }
    assert "server" not in diagnostics
    _assert_no_secrets(diagnostics)
