"""Tests for the notify entity of a conversation."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.notify import (
    ATTR_MESSAGE,
    ATTR_TITLE,
    SERVICE_SEND_MESSAGE,
    NotifyEntityFeature,
)
from homeassistant.components.notify import DOMAIN as NOTIFY_DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, ConfigSubentryDataWithId
from homeassistant.const import ATTR_ENTITY_ID, CONF_TOKEN, STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from yarl import URL

from custom_components.nextcloud_talk.const import DOMAIN

from .conftest import (
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_TITLE,
    SUBENTRY_ID,
    TALK_CHAT,
    TOKEN,
    TOKEN_SAM,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    setup_integration,
)
from .ha_testing import AiohttpClientMocker, AiohttpClientMockResponse, MockConfigEntry

ENTITY_ID = "notify.alex"


async def _send(
    hass: HomeAssistant, *, context: Context | None = None, **data: Any
) -> None:
    await hass.services.async_call(
        NOTIFY_DOMAIN,
        SERVICE_SEND_MESSAGE,
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
        context=context,
    )


@pytest.mark.parametrize(
    ("data", "sent"),
    [
        ({ATTR_MESSAGE: "The door is open."}, "The door is open."),
        (
            {ATTR_MESSAGE: "The door is open.", ATTR_TITLE: "Front door"},
            "**Front door**\nThe door is open.",
        ),
        ({ATTR_MESSAGE: "", ATTR_TITLE: "Doorbell"}, "**Doorbell**"),
    ],
    ids=["message", "with_title", "title_only"],
)
async def test_send_message(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    data: dict[str, str],
    sent: str,
) -> None:
    """A title becomes a bold first line, as Talk has no titles."""
    mock_account(aioclient_mock)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )
    await setup_integration(hass, mock_config_entry)

    await _send(hass, **data)

    method, url, body, _headers = aioclient_mock.mock_calls[-1]
    assert method == "POST"
    assert str(url) == f"{TALK_CHAT}/{TOKEN}"
    assert body["message"] == sent
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state != STATE_UNKNOWN


async def test_send_message_slow_keeps_context(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a slow send the new state still carries the caller's context."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)

    async def _slow(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        freezer.tick(timedelta(seconds=6))
        return AiohttpClientMockResponse(
            method, url, status=201, json=load_fixture("chat_message_sent.json")
        )

    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", side_effect=_slow)
    context = Context()

    await _send(hass, context=context, **{ATTR_MESSAGE: "Hi"})

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.context is context


async def test_send_message_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An error of Nextcloud becomes a translated error of the action."""
    mock_account(aioclient_mock)
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", exc=aiohttp.ClientConnectionError())
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass, **{ATTR_MESSAGE: "Hi"})

    assert err.value.translation_key == "cannot_connect"
    assert not list(mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_send_message_auth_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A rejected app password fails the action and asks to sign in again."""
    mock_account(aioclient_mock)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=401, json=ocs([], 401, "Unauthorised")
    )
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass, **{ATTR_MESSAGE: "Hi"})
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert len(list(mock_config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})))


async def test_entity_and_device(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """One entity per conversation, on its own device under the account.

    Subentries of other types get no entity.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[
            conversation_subentry(),
            ConfigSubentryDataWithId(
                data={CONF_TOKEN: TOKEN_SAM},
                subentry_id="01JNCTALKTESTSUBENTRYOTHER",
                subentry_type="something_else",
                title="Something else",
                unique_id="other",
            ),
        ],
    )
    mock_account(aioclient_mock)
    await setup_integration(hass, entry)

    entities = er.async_entries_for_config_entry(entity_registry, ENTRY_ID)
    assert [entity.entity_id for entity in entities] == [ENTITY_ID]
    entity = entities[0]
    assert entity.unique_id == f"{ENTRY_ID}_{SUBENTRY_ID}"
    assert entity.config_subentry_id == SUBENTRY_ID
    assert entity.translation_key == "conversation"

    device = device_registry.async_get(entity.device_id or "")
    assert device is not None
    assert device.name == "Alex"
    assert device.entry_type is dr.DeviceEntryType.SERVICE
    account_id = dr.async_get_device_id_by_identifier(
        hass, (DOMAIN, ENTRY_ID), config_entry_id=ENTRY_ID
    )
    assert account_id is not None
    assert device.via_device_id == account_id

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes["friendly_name"] == "Alex"
    # Only with this feature does the action dialog offer the title field.
    assert state.attributes["supported_features"] == NotifyEntityFeature.TITLE


async def test_send_message_too_long(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Input Talk cannot take is an input error, without a stack trace."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()

    with pytest.raises(ServiceValidationError) as err:
        await _send(hass, **{ATTR_MESSAGE: "x" * 32001})

    assert err.value.translation_key == "message_too_long"
    assert aioclient_mock.call_count == 0
