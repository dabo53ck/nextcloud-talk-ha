"""Tests for setting up, unloading and removing a Nextcloud Talk entry."""

from __future__ import annotations

import logging
from collections.abc import Generator
from typing import Any
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState, ConfigSubentry
from homeassistant.const import CONF_TOKEN, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.nextcloud_talk import models
from custom_components.nextcloud_talk.const import (
    CONF_APP_PASSWORD_CREATED,
    DOMAIN,
    SUBENTRY_TYPE_CONVERSATION,
)

from .conftest import (
    APP_PASSWORD_URL,
    CAPABILITIES,
    CLOUD_USER,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_MINOR_VERSION,
    ENTRY_TITLE,
    SUBENTRY_ID,
    TALK_ROOM,
    TOKEN_GROUP,
    URL_BASE,
    USER_ID,
    load_fixture,
    mock_account,
    ocs,
    setup_integration,
    talk_too_old_capabilities,
)
from .ha_testing import AiohttpClientMocker, MockConfigEntry


def _calls(aioclient_mock: AiohttpClientMocker, method: str) -> list[Any]:
    """The mocked requests with ``method``."""
    return [call for call in aioclient_mock.mock_calls if call[0] == method]


def _entry_data(**changes: Any) -> dict[str, Any]:
    """The entry data of the test account with ``changes``."""
    return {**ENTRY_DATA, **changes}


@pytest.fixture
def removal_sessions() -> Generator[tuple[list[aiohttp.ClientSession], MagicMock]]:
    """The sessions created while removing, and a spy on ``detach``.

    ``detach`` leaves Home Assistant's shared connector open; ``close``
    would close it for every other integration.
    """
    sessions: list[aiohttp.ClientSession] = []

    def create(*args: Any, **kwargs: Any) -> aiohttp.ClientSession:
        session = models.async_create_session(*args, **kwargs)
        sessions.append(session)
        return session

    real_detach = aiohttp.ClientSession.detach
    with (
        patch("custom_components.nextcloud_talk.async_create_session", create),
        patch.object(
            aiohttp.ClientSession, "detach", autospec=True, side_effect=real_detach
        ) as detach,
    ):
        yield sessions, detach


def _detached(session: aiohttp.ClientSession, detach: MagicMock) -> int:
    """How often ``detach`` was called on ``session``."""
    return [call.args[0] for call in detach.call_args_list].count(session)


@pytest.mark.parametrize("verify_ssl", [True, False])
async def test_session_settings(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    create_clientsession: MagicMock,
    verify_ssl: bool,
) -> None:
    """The entry's certificate setting counts, and no cookie is ever kept.

    A Nextcloud session cookie would override the app password.
    """
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=_entry_data(**{CONF_VERIFY_SSL: verify_ssl}),
        entry_id=ENTRY_ID,
    )

    await setup_integration(hass, entry)

    create_clientsession.assert_called_once()
    options = create_clientsession.call_args.kwargs
    assert options["verify_ssl"] is verify_ssl
    assert isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)


async def test_setup_and_unload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The account becomes a device, each conversation a device with an entity."""
    mock_account(aioclient_mock)

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data.user.id == USER_ID
    assert mock_config_entry.runtime_data.capabilities.talk_version == "25.0.10"

    account = device_registry.async_get_device_by_identifier(
        (DOMAIN, ENTRY_ID), ENTRY_ID
    )
    assert account is not None
    assert account.name == ENTRY_TITLE
    assert account.entry_type is dr.DeviceEntryType.SERVICE
    assert account.manufacturer == "Nextcloud"
    assert account.model == "Talk"
    assert account.sw_version == "25.0.10"
    assert account.configuration_url == URL_BASE

    unique_id = f"{ENTRY_ID}_{SUBENTRY_ID}"
    conversation = device_registry.async_get_device_by_identifier(
        (DOMAIN, unique_id), ENTRY_ID
    )
    assert conversation is not None
    assert conversation.name == "Alex"
    assert conversation.via_device_id == account.id
    assert conversation.config_entry_id == ENTRY_ID
    assert conversation.config_subentry_id == SUBENTRY_ID

    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, unique_id)
    assert entity_id == "notify.alex"
    entity = entity_registry.async_get(entity_id)
    assert entity is not None
    assert entity.config_subentry_id == SUBENTRY_ID
    assert entity.device_id == conversation.id
    assert hass.states.get(entity_id) is not None

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


async def test_setup_without_conversations(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """An account without conversations loads without entities."""
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=_entry_data(),
        entry_id=ENTRY_ID,
    )

    await setup_integration(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert er.async_entries_for_config_entry(entity_registry, ENTRY_ID) == []


async def test_setup_auth_failed_starts_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A rejected app password stops the entry and asks to sign in again."""
    aioclient_mock.get(CLOUD_USER, status=401, json=ocs([], 401, "Unauthorised"))

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    assert len(list(flows)) == 1
    # Never a second request with a rejected password (brute-force protection).
    assert len(aioclient_mock.mock_calls) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 200, "text": "<html>Starting</html>"},
        {"status": 302, "headers": {"Location": f"{URL_BASE}/login"}},
        {"status": 404, "text": "Not found"},
    ],
    ids=["not_ocs", "redirect", "not_found"],
)
async def test_setup_retry(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    answer: dict[str, Any],
) -> None:
    """An answer that is not from Nextcloud's API retries the setup.

    A proxy can send such answers while Nextcloud starts. Errors that go
    away by themselves load the entry without Nextcloud instead
    (``test_account.py``).
    """
    aioclient_mock.get(CLOUD_USER, **answer)

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    ("capabilities", "room_status", "reason", "placeholders"),
    [
        (load_fixture("capabilities_no_talk.json"), 404, "talk_missing", {}),
        (load_fixture("capabilities_no_talk.json"), 403, "talk_disabled", {}),
        (talk_too_old_capabilities(), 200, "talk_too_old", {"talk_version": "18.0.7"}),
    ],
    ids=["missing", "disabled", "too_old"],
)
async def test_setup_talk_unavailable(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    capabilities: dict[str, Any],
    room_status: int,
    reason: str,
    placeholders: dict[str, str],
) -> None:
    """Without a usable Talk the entry fails until Nextcloud changes."""
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=capabilities)
    aioclient_mock.get(TALK_ROOM, status=room_status, json=ocs([], room_status))

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert mock_config_entry.error_reason_translation_key == reason
    assert (
        mock_config_entry.error_reason_translation_placeholders.items()
        >= placeholders.items()
    )


async def test_new_conversation_reloads(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Adding a conversation reloads the entry, which adds its entity."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    hass.config_entries.async_add_subentry(
        mock_config_entry,
        ConfigSubentry(
            data={CONF_TOKEN: TOKEN_GROUP},
            subentry_type=SUBENTRY_TYPE_CONVERSATION,
            title="Home",
            unique_id=TOKEN_GROUP,
        ),
    )
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    entities = er.async_entries_for_config_entry(entity_registry, ENTRY_ID)
    assert sorted(entity.entity_id for entity in entities) == [
        "notify.alex",
        "notify.home",
    ]
    assert hass.states.get("notify.home") is not None


async def test_remove_conversation(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Removing a conversation removes its device and entity; the account stays."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    unique_id = f"{ENTRY_ID}_{SUBENTRY_ID}"

    assert hass.config_entries.async_remove_subentry(mock_config_entry, SUBENTRY_ID)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, unique_id), ENTRY_ID)
        is None
    )
    assert entity_registry.async_get_entity_id("notify", DOMAIN, unique_id) is None
    assert hass.states.get("notify.alex") is None
    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, ENTRY_ID), ENTRY_ID)
        is not None
    )


async def test_remove_revokes_app_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    removal_sessions: tuple[list[aiohttp.ClientSession], MagicMock],
) -> None:
    """Removing the entry deletes the app password the browser sign-in made."""
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, json=ocs([]))
    await setup_integration(hass, mock_config_entry)
    sessions, detach = removal_sessions
    sessions.clear()  # only the sessions of the removal

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    deletes = _calls(aioclient_mock, "DELETE")
    assert len(deletes) == 1
    assert str(deletes[0][1]) == APP_PASSWORD_URL
    # The session for this last request is let go again.
    assert len(sessions) == 1
    assert _detached(sessions[0], detach) == 1


async def test_remove_keeps_typed_in_password(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """An app password someone typed in may be used elsewhere: it stays."""
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=_entry_data(**{CONF_APP_PASSWORD_CREATED: False}),
        entry_id=ENTRY_ID,
    )
    await setup_integration(hass, entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _calls(aioclient_mock, "DELETE") == []


@pytest.mark.parametrize("created", [True, False])
async def test_migrate_keeps_browser_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, created: bool
) -> None:
    """Entries of version 1.1 no longer delete their app password.

    They marked a browser password as made by Home Assistant, though the
    browser may hand back one that is also used elsewhere.
    """
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=_entry_data(**{CONF_APP_PASSWORD_CREATED: created}),
        entry_id=ENTRY_ID,
        minor_version=1,
    )
    await setup_integration(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 1
    assert entry.minor_version == ENTRY_MINOR_VERSION
    assert entry.data == _entry_data(**{CONF_APP_PASSWORD_CREATED: False})

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _calls(aioclient_mock, "DELETE") == []


async def test_remove_revoke_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    removal_sessions: tuple[list[aiohttp.ClientSession], MagicMock],
) -> None:
    """A failed delete only logs a warning; the entry is removed anyway."""
    mock_account(aioclient_mock)
    aioclient_mock.delete(APP_PASSWORD_URL, exc=aiohttp.ClientConnectionError())
    await setup_integration(hass, mock_config_entry)
    sessions, detach = removal_sessions
    sessions.clear()  # only the sessions of the removal

    with caplog.at_level(logging.WARNING):
        await hass.config_entries.async_remove(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert hass.config_entries.async_get_entry(ENTRY_ID) is None
    assert "Could not delete the app password" in caplog.text
    assert "test-app-password" not in caplog.text
    assert len(sessions) == 1
    assert _detached(sessions[0], detach) == 1
