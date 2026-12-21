"""Tests for the repair issue of a conversation that is gone from Talk."""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.nextcloud_talk.const import DOMAIN

from .conftest import (
    CLOUD_USER,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_TITLE,
    SUBENTRY_ID,
    TALK_CHAT,
    TALK_ROOM,
    TOKEN,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    setup_integration,
)
from .ha_testing import (
    AiohttpClientMocker,
    ClientSessionGenerator,
    MockConfigEntry,
    process_repair_fix_flow,
    start_repair_fix_flow,
)

GONE_TOKEN = "gone0000"
GONE_SUBENTRY_ID = "01JNCTALKTESTSUBENTRYGONE0"
GONE_ISSUE = f"conversation_gone_{GONE_SUBENTRY_ID}"
ALEX_ISSUE = f"conversation_gone_{SUBENTRY_ID}"


def _entry() -> MockConfigEntry:
    """Alex, who exists, and a conversation deleted in Talk."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[
            conversation_subentry(),
            conversation_subentry(
                token=GONE_TOKEN, title="Old chat", subentry_id=GONE_SUBENTRY_ID
            ),
        ],
    )


def _rooms_without(*tokens: str) -> dict[str, Any]:
    rooms = load_fixture("rooms.json")
    rooms["ocs"]["data"] = [
        room for room in rooms["ocs"]["data"] if room["token"] not in tokens
    ]
    return rooms


async def _setup_added(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up an entry that is already added (for issues linked to it)."""
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _issue(hass: HomeAssistant, issue_id: str = GONE_ISSUE) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _create_issue(hass: HomeAssistant, subentry_id: str = GONE_SUBENTRY_ID) -> None:
    """An issue left from an earlier check."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"conversation_gone_{subentry_id}",
        config_entry_id=ENTRY_ID,
        data={"entry_id": ENTRY_ID, "subentry_id": subentry_id},
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="conversation_gone",
        translation_placeholders={"name": "Old chat"},
    )


async def test_issue_at_setup(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A conversation missing from the account's list gets a repair issue."""
    mock_account(aioclient_mock)
    entry = _entry()

    await setup_integration(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    issue = _issue(hass)
    assert issue is not None
    assert issue.is_fixable
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_key == "conversation_gone"
    assert issue.translation_placeholders == {"name": "Old chat"}
    assert issue.config_entry_id == ENTRY_ID
    assert issue.data == {"entry_id": ENTRY_ID, "subentry_id": GONE_SUBENTRY_ID}
    # Alex is still there; the entity of the old chat stays until removed.
    assert _issue(hass, ALEX_ISSUE) is None
    assert hass.states.get("notify.old_chat") is not None


async def test_repair_removes_conversation(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """The repair removes the conversation with its entity."""
    mock_account(aioclient_mock)
    entry = _entry()
    await setup_integration(hass, entry)
    client = await hass_client()

    result = await start_repair_fix_flow(client, DOMAIN, GONE_ISSUE)
    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {"name": "Old chat"}

    result = await process_repair_fix_flow(client, result["flow_id"])
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert GONE_SUBENTRY_ID not in entry.subentries
    assert SUBENTRY_ID in entry.subentries
    assert hass.states.get("notify.old_chat") is None
    assert (
        entity_registry.async_get_entity_id(
            "notify", DOMAIN, f"{ENTRY_ID}_{GONE_SUBENTRY_ID}"
        )
        is None
    )
    assert _issue(hass) is None
    assert entry.state is ConfigEntryState.LOADED


async def test_repair_after_conversation_removed(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Removed meanwhile in another way: the repair just ends."""
    mock_account(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[conversation_subentry()],
    )
    await setup_integration(hass, entry)
    _create_issue(hass)
    client = await hass_client()

    result = await start_repair_fix_flow(client, DOMAIN, GONE_ISSUE)
    result = await process_repair_fix_flow(client, result["flow_id"])

    assert result["type"] == "create_entry"
    assert list(entry.subentries) == [SUBENTRY_ID]
    assert _issue(hass) is None


async def test_issue_gone_when_conversation_is_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The account was added to the conversation again: no more issue."""
    mock_account(aioclient_mock)
    entry = _entry()
    entry.add_to_hass(hass)
    _create_issue(hass, SUBENTRY_ID)

    await _setup_added(hass, entry)

    assert _issue(hass, ALEX_ISSUE) is None
    assert _issue(hass) is not None


async def test_issue_gone_with_subentry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Removing the conversation by hand deletes its issue too."""
    mock_account(aioclient_mock)
    entry = _entry()
    await setup_integration(hass, entry)
    assert _issue(hass) is not None

    assert hass.config_entries.async_remove_subentry(entry, GONE_SUBENTRY_ID)
    await hass.async_block_till_done()

    assert _issue(hass) is None


async def test_issue_kept_while_offline(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without the list of conversations, nothing is decided.

    The issue of a conversation that was removed goes anyway.
    """
    aioclient_mock.get(CLOUD_USER, exc=aiohttp.ClientConnectionError())
    entry = _entry()
    entry.add_to_hass(hass)
    _create_issue(hass)
    _create_issue(hass, "01JNCTALKTESTSUBENTRYREMOVED")

    await _setup_added(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass) is not None
    assert _issue(hass, "conversation_gone_01JNCTALKTESTSUBENTRYREMOVED") is None


async def test_issue_kept_when_list_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A failed list of conversations does not delete the issue either."""
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(
        CLOUD_USER.replace("cloud/user", "cloud/capabilities"),
        json=load_fixture("capabilities.json"),
    )
    aioclient_mock.get(TALK_ROOM, status=500, text="")
    entry = _entry()
    entry.add_to_hass(hass)
    _create_issue(hass)

    await _setup_added(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass) is not None


async def _send(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        DOMAIN,
        "send_message",
        {ATTR_ENTITY_ID: "notify.alex", "message": "Hi"},
        blocking=True,
    )


async def test_issue_when_sending_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Not found while sending: the list shows the conversation is gone."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", status=404, json=ocs([], 404))
    aioclient_mock.get(TALK_ROOM, json=_rooms_without(TOKEN))

    with pytest.raises(HomeAssistantError) as err:
        await _send(hass)

    assert err.value.translation_key == "not_found"
    issue = _issue(hass, ALEX_ISSUE)
    assert issue is not None
    assert issue.translation_placeholders == {"name": "Alex"}


async def test_no_issue_when_conversation_exists(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Not found, but the conversation is in the list: no issue."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", status=404, json=ocs([], 404))
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))

    with pytest.raises(HomeAssistantError):
        await _send(hass)

    assert _issue(hass, ALEX_ISSUE) is None


async def test_issue_gone_after_sending(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A message that gets through shows the conversation is back."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    _create_issue(hass, SUBENTRY_ID)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}", status=201, json=load_fixture("chat_message_sent.json")
    )

    await _send(hass)

    assert _issue(hass, ALEX_ISSUE) is None
