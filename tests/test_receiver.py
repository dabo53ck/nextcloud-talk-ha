"""Tests for receiving messages: long polling, events and Assist answers.

``FakeChat`` plays Talk's chat of one conversation. Every long poll of the
receiver waits until the test answers it, so a test decides exactly what
arrives and when. Once the receiver polls again, it has handled the
answer before.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncGenerator, Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.components import conversation
from homeassistant.components.assist_pipeline import PipelineNotFound
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.entity_component import DATA_INSTANCES
from yarl import URL

from custom_components.nextcloud_talk import receiver
from custom_components.nextcloud_talk.api import (
    NextcloudTalkInvalidResponseError,
    NextcloudTalkUnavailableError,
    UnavailableReason,
)
from custom_components.nextcloud_talk.const import (
    CONF_ASSISTANT,
    CONF_MESSAGES,
    CONF_PERSON,
    DOMAIN,
    EVENT_NEXTCLOUD_TALK,
    MESSAGES_ASSIST,
    MESSAGES_EVENTS,
    MESSAGES_SEND_ONLY,
)

from .conftest import (
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_MINOR_VERSION,
    ENTRY_TITLE,
    SUBENTRY_ID,
    TALK_CHAT,
    TALK_ROOM,
    TOKEN,
    TOKEN_GROUP,
    USER_ID,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    responses,
    setup_integration,
)
from .ha_testing import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
    MockConfigEntry,
    async_capture_events,
)

EVENT_ENTITY = "event.alex_message"
NOTIFY_ENTITY = "notify.alex"
NEWEST = 100  # newest message in the conversation when the receiver starts
AI_AGENT = "conversation.ai"
FAILED = "I cannot answer right now."
REAL_RETRY_DELAYS = receiver.RETRY_DELAYS  # the tests run without pauses


class FakeChat:
    """Talk's chat of one conversation, with long polls the test answers."""

    def __init__(self, aioclient_mock: AiohttpClientMocker, token: str) -> None:
        self._waiting: asyncio.Queue[asyncio.Future[AiohttpClientMockResponse]] = (
            asyncio.Queue()
        )
        self._held: asyncio.Future[AiohttpClientMockResponse] | None = None
        self.polls: list[URL] = []
        self.sent: list[dict[str, Any]] = []
        self.send_status = 201
        self.send_errors: list[Exception] = []  # raised by the next posts
        # The long poll first: the history below matches any query.
        aioclient_mock.get(
            f"{TALK_CHAT}/{token}?lookIntoFuture=1", side_effect=self._poll
        )
        aioclient_mock.get(
            f"{TALK_CHAT}/{token}", json=ocs([message(NEWEST, "Earlier", token=token)])
        )
        aioclient_mock.post(f"{TALK_CHAT}/{token}", side_effect=self._send)

    async def _poll(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        self.polls.append(url)
        future: asyncio.Future[AiohttpClientMockResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self._waiting.put_nowait(future)
        return await future

    async def _send(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        self.sent.append(data)
        if self.send_errors:
            return AiohttpClientMockResponse(
                method=method, url=url, exc=self.send_errors.pop(0)
            )
        if self.send_status != 201:
            return AiohttpClientMockResponse(
                method=method,
                url=url,
                status=self.send_status,
                json=ocs([], self.send_status),
            )
        return AiohttpClientMockResponse(
            method=method,
            url=url,
            status=201,
            json=load_fixture("chat_message_sent.json"),
        )

    async def wait_for_poll(self) -> None:
        """Wait until the receiver waits for messages."""
        if self._held is None:
            self._held = await asyncio.wait_for(self._waiting.get(), 5)

    async def answer(
        self,
        *messages: Mapping[str, Any],
        status: int = 200,
        last_given: int | None = None,
    ) -> None:
        """Answer the waiting poll; returns once the receiver polls again."""
        await self.wait_for_poll()
        assert self._held is not None
        future, self._held = self._held, None
        headers = {} if last_given is None else {"X-Chat-Last-Given": str(last_given)}
        future.set_result(
            AiohttpClientMockResponse(
                method="GET",
                url=URL(TALK_CHAT),
                status=status,
                json=ocs(list(messages)) if status == 200 else None,
                headers=headers,
            )
        )
        await self.wait_for_poll()

    @property
    def last_known_ids(self) -> list[str]:
        """``lastKnownMessageId`` of every poll so far."""
        return [url.query["lastKnownMessageId"] for url in self.polls]


def message(
    message_id: int,
    text: str = "Hello",
    *,
    token: str = TOKEN,
    actor: str = "alex",
    name: str = "Alex",
    actor_type: str = "users",
    message_type: str = "comment",
    system: str = "",
    parameters: Mapping[str, Any] | None = None,
    parent: Mapping[str, Any] | None = None,
    reactions: Mapping[str, int] | None = None,
    age: float = 0,
) -> dict[str, Any]:
    """A chat message as Talk sends it."""
    data: dict[str, Any] = {
        "id": message_id,
        "token": token,
        "actorType": actor_type,
        "actorId": actor,
        "actorDisplayName": name,
        "timestamp": int(time.time() - age),
        "message": text,
        "messageParameters": dict(parameters) if parameters else [],
        "messageType": message_type,
        "systemMessage": system,
        "referenceId": "",
        "reactions": dict(reactions) if reactions else [],
    }
    if parent is not None:
        data["parent"] = parent
    return data


def from_home_assistant(
    message_id: int, text: str = "Motion in the garden", **kwargs: Any
) -> dict[str, Any]:
    """A message the account of Home Assistant sent."""
    return message(message_id, text, actor=USER_ID, name="Home Assistant", **kwargs)


def entry_with(
    settings: Mapping[str, Any],
    *,
    token: str = TOKEN,
    title: str = "Alex",
) -> MockConfigEntry:
    """The account entry with one conversation that receives messages."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        minor_version=ENTRY_MINOR_VERSION,
        subentries_data=[conversation_subentry(token, title, settings=dict(settings))],
    )


def answer_of(speech: str) -> conversation.ConversationResult:
    """What an agent answers."""
    response = intent.IntentResponse(language="en")
    response.async_set_speech(speech)
    return conversation.ConversationResult(response=response)


def not_understood() -> conversation.ConversationResult:
    """What Home Assistant's own agent answers when it does not understand."""
    response = intent.IntentResponse(language="en")
    response.async_set_error(
        intent.IntentResponseErrorCode.NO_INTENT_MATCH, "Sorry, I didn't understand"
    )
    return conversation.ConversationResult(response=response)


@pytest.fixture(autouse=True)
def _no_pauses() -> Any:
    """No pause after fast answers and errors, so tests do not wait."""
    with (
        patch.object(receiver, "MIN_POLL_SECONDS", 0),
        patch.object(receiver, "RETRY_DELAYS", (0,)),
    ):
        yield


@pytest.fixture
def pipeline() -> SimpleNamespace:
    """The assistant that answers: an AI agent, without local first."""
    return SimpleNamespace(
        conversation_engine=AI_AGENT,
        conversation_language="en",
        language="en",
        prefer_local_intents=False,
    )


@pytest.fixture
def converse() -> AsyncGenerator[AsyncMock]:
    """Assist's conversation call; answers "Done." by default."""
    with patch(
        "homeassistant.components.conversation.async_converse",
        AsyncMock(return_value=answer_of("Done.")),
    ) as mock:
        yield mock


@pytest.fixture
def get_pipeline(pipeline: SimpleNamespace) -> AsyncGenerator[Any]:
    """The pipeline lookup, without setting up Assist itself."""
    with patch(
        "homeassistant.components.assist_pipeline.async_get_pipeline",
        return_value=pipeline,
    ) as mock:
        yield mock


@pytest.fixture
def assist(hass: HomeAssistant, converse: AsyncMock, get_pipeline: Any) -> AsyncMock:
    """Assist is set up (as far as the integration can tell)."""
    hass.config.components.update({"assist_pipeline", "conversation"})
    return converse


async def answers_done(entry: MockConfigEntry) -> None:
    """Wait until Assist has answered every question it got.

    Answers run as background tasks, which async_block_till_done does not
    wait for.
    """
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]
    async with asyncio.timeout(5):
        while receiver_._questions:
            await asyncio.sleep(0.01)


async def start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entry: MockConfigEntry,
    token: str = TOKEN,
) -> FakeChat:
    """Set the entry up and wait for the first poll."""
    mock_account(aioclient_mock)
    chat = FakeChat(aioclient_mock, token)
    await setup_integration(hass, entry)
    await chat.wait_for_poll()
    return chat


# -- events ------------------------------------------------------------------


async def test_send_only_does_not_receive(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Conversations that only send have no event entity and no polling."""
    mock_account(aioclient_mock)
    chat = FakeChat(aioclient_mock, TOKEN)
    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(EVENT_ENTITY) is None
    assert chat.polls == []
    assert mock_config_entry.runtime_data.receivers == {}


async def test_message_fires_event(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A new message fires the bus event and updates the event entity."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Is the door locked?"), last_given=103)

    # Polling starts after the newest message and goes on from what Talk
    # looked at last.
    assert chat.last_known_ids == [str(NEWEST), "103"]
    assert chat.polls[0].query["lookIntoFuture"] == "1"
    assert len(events) == 1
    data = events[0].data
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{ENTRY_ID}_{SUBENTRY_ID}"), ENTRY_ID
    )
    assert device is not None
    assert data == {
        "type": "message",
        "message_id": 101,
        "message": "Is the door locked?",
        "from_home_assistant": False,
        "reply_to": None,
        "reply_to_message": None,
        "file_type": None,
        "file_name": None,
        "media_content_id": None,
        "media_content_type": None,
        "reaction": None,
        "user_id": "alex",
        "user_name": "Alex",
        "timestamp": data["timestamp"],
        "entity_id": NOTIFY_ENTITY,
        "device_id": device.id,
    }
    state = hass.states.get(EVENT_ENTITY)
    assert state is not None
    assert state.attributes["event_type"] == "message"
    assert state.attributes["message"] == "Is the door locked?"
    assert "type" not in state.attributes
    assert "entity_id" not in state.attributes
    entity = er.async_get(hass).async_get(EVENT_ENTITY)
    assert entity is not None
    assert entity.device_id == device.id


async def test_entities_are_not_polled(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Nothing to ask: messages come in, and sending is an action."""
    await start(hass, aioclient_mock, entry_with({CONF_MESSAGES: MESSAGES_EVENTS}))

    components = hass.data[DATA_INSTANCES]
    for entity_id in (EVENT_ENTITY, NOTIFY_ENTITY):
        entity = components[entity_id.partition(".")[0]].get_entity(entity_id)
        assert entity is not None
        assert not entity.should_poll


async def test_event_entity_goes_with_receiving(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Back to only sending, the event entity is removed, not left unavailable."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    registry = er.async_get(hass)
    assert registry.async_get(EVENT_ENTITY) is not None
    assert chat.polls

    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[SUBENTRY_ID],
        data={**entry.subentries[SUBENTRY_ID].data, CONF_MESSAGES: MESSAGES_SEND_ONLY},
    )
    await hass.async_block_till_done()

    assert registry.async_get(EVENT_ENTITY) is None
    assert hass.states.get(EVENT_ENTITY) is None
    assert hass.states.get(NOTIFY_ENTITY) is not None
    assert entry.runtime_data.receivers == {}


async def test_reply_and_mentions_in_event(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Replies name the quoted message; placeholders become names."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(
        message(
            102,
            "{mention-user1} thanks",
            parameters={"mention-user1": {"type": "user", "id": "sam", "name": "Sam"}},
            parent=from_home_assistant(99),
        )
    )

    assert events[0].data["message"] == "@Sam thanks"
    assert events[0].data["reply_to"] == 99
    assert events[0].data["reply_to_message"] == "Motion in the garden"


async def test_skipped_messages(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Own messages, bots, system messages and commands fire nothing."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(
        from_home_assistant(101),
        message(102, "Beep", actor="bot-1", actor_type="bots"),
        message(
            103, "You renamed it", message_type="system", system="conversation_renamed"
        ),
        message(104, "", message_type="comment_deleted"),
        message(105, "/help", message_type="command"),
        # A system message about a message, but not a reaction.
        message(
            106, "", message_type="system", system="message_edited", parent=message(105)
        ),
    )
    await chat.answer(status=304)

    assert events == []
    assert chat.last_known_ids == [str(NEWEST), "106", "106"]


async def test_reactions(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Reactions to a message fire events, a removed one names its emoji."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(from_home_assistant(101))
    await chat.answer(
        message(
            102,
            "🔕",
            message_type="system",
            system="reaction",
            parent=from_home_assistant(101, reactions={"🔕": 1}),
        )
    )
    await chat.answer(
        message(
            103,
            "{actor} removed a reaction",
            message_type="system",
            system="reaction_revoked",
            parent=from_home_assistant(101),
        )
    )
    # Talk does not say which one; unknown without an earlier count.
    await chat.answer(
        message(
            104,
            "{actor} removed a reaction",
            message_type="system",
            system="reaction_revoked",
            parent=message(50, "Old"),
        )
    )

    assert [
        (
            e.data["type"],
            e.data["message_id"],
            e.data["reaction"],
            e.data["from_home_assistant"],
        )
        for e in events
    ] == [
        ("reaction", 101, "🔕", True),
        ("reaction_removed", 101, "🔕", True),
        ("reaction_removed", 50, None, False),
    ]
    assert events[0].data["message"] == "Motion in the garden"
    assert events[0].data["user_name"] == "Alex"
    state = hass.states.get(EVENT_ENTITY)
    assert state is not None
    assert state.attributes["event_type"] == "reaction_removed"


async def test_reaction_memory_is_limited(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Only the newest messages are remembered for removed reactions."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    with patch.object(receiver, "REACTION_MEMORY", 1):
        chat = await start(hass, aioclient_mock, entry)
        await chat.answer(from_home_assistant(101, reactions={"👍": 1}))
        await chat.answer(from_home_assistant(102))
        await chat.answer(
            message(
                103,
                "",
                message_type="system",
                system="reaction_revoked",
                parent=from_home_assistant(101),
            )
        )

    assert events[-1].data["reaction"] is None


# -- errors while waiting ------------------------------------------------------


async def test_outage_keeps_position(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """After an outage, waiting goes on from the last message seen."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    await chat.answer(message(101))

    await chat.answer(status=503)
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]
    assert receiver_.last_error is not None
    await chat.answer(status=304)

    assert chat.last_known_ids == [str(NEWEST), "101", "101", "101"]
    assert receiver_.last_error is None
    assert receiver_.running


async def test_sign_in_refused_stops(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """When Nextcloud refuses the sign-in, the receiver stops."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]

    await chat.wait_for_poll()
    assert chat._held is not None
    chat._held.set_result(
        AiohttpClientMockResponse(method="GET", url=URL(TALK_CHAT), status=401)
    )
    chat._held = None
    await hass.async_block_till_done()
    for _ in range(10):
        if not receiver_.running:
            break
        await asyncio.sleep(0)

    assert not receiver_.running
    assert receiver_.last_error == "invalid_auth"


@pytest.mark.parametrize(
    ("status", "error", "known_after"),
    [(412, "precondition_failed", str(NEWEST)), (429, "brute_force", "101")],
    ids=["lobby", "rate_limited"],
)
async def test_waits_after_refusal(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: str,
    known_after: str,
) -> None:
    """A lobby or a block for this address makes the receiver wait longer.

    After a lobby it starts again from the newest message, as Talk shows
    nothing of the time in between.
    """
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    with (
        patch.object(receiver, "LOBBY_DELAY", 0),
        patch.object(receiver, "RATE_LIMIT_DELAY", 0),
    ):
        chat = await start(hass, aioclient_mock, entry)
        await chat.answer(message(101))
        await chat.answer(status=status)

    assert chat.last_known_ids == [str(NEWEST), "101", known_after]
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]
    assert receiver_.last_error == error
    assert receiver_.running


async def test_talk_unavailable_stops(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Talk turned off for the account: the receiver stops, the entry says why."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]

    with patch.object(
        entry.runtime_data.account,
        "async_ready",
        AsyncMock(
            side_effect=NextcloudTalkUnavailableError(UnavailableReason.TALK_DISABLED)
        ),
    ):
        assert chat._held is not None
        chat._held.set_result(
            AiohttpClientMockResponse(method="GET", url=URL(TALK_CHAT), status=304)
        )
        chat._held = None
        for _ in range(10):
            if not receiver_.running:
                break
            await asyncio.sleep(0)

    assert not receiver_.running
    assert len(chat.polls) == 1


async def test_pause_after_quick_empty_answer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An empty answer that comes at once is followed by a pause.

    Some proxies end a long poll early; without the pause the receiver
    would ask Nextcloud again and again.
    """
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    with patch.object(receiver, "MIN_POLL_SECONDS", 3600):
        chat = await start(hass, aioclient_mock, entry)
        assert chat._held is not None
        chat._held.set_result(
            AiohttpClientMockResponse(method="GET", url=URL(TALK_CHAT), status=304)
        )
        chat._held = None
        for _ in range(10):
            await asyncio.sleep(0)

    assert len(chat.polls) == 1
    assert entry.runtime_data.receivers[SUBENTRY_ID].running


async def test_conversation_gone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A conversation the account is no longer in pauses the receiver."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS}, token="gone0000", title="Gone")
    mock_account(aioclient_mock)
    chat = FakeChat(aioclient_mock, "gone0000")
    with patch.object(receiver, "GONE_DELAY", 3600):
        await setup_integration(hass, entry)
        await asyncio.sleep(0)
        await hass.async_block_till_done()

    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]
    assert chat.polls == []
    assert receiver_.running
    assert receiver_.last_error is not None


async def test_room_list_fails_at_start(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A room list that cannot be read is an outage, not a deleted conversation.

    The receiver tries again soon instead of pausing for minutes.
    """
    aioclient_mock.get(
        TALK_ROOM,
        side_effect=responses(
            {"exc": aiohttp.ClientConnectionError()},
            {"exc": aiohttp.ClientConnectionError()},
            {"json": load_fixture("rooms.json")},
        ),
    )
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)

    assert chat.last_known_ids == [str(NEWEST)]
    assert entry.runtime_data.receivers[SUBENTRY_ID].running


async def test_conversation_gone_while_receiving(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """After a 404, the conversation is not asked for again until listed.

    Asking for an unknown conversation counts as a brute-force attempt in
    Nextcloud, also when the room list cannot be read right then.
    """
    rooms_readable = True

    async def _rooms(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        if rooms_readable:
            return AiohttpClientMockResponse(
                method=method, url=url, json=load_fixture("rooms.json")
            )
        return AiohttpClientMockResponse(
            method=method, url=url, exc=aiohttp.ClientConnectionError()
        )

    aioclient_mock.get(TALK_ROOM, side_effect=_rooms)
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    account = entry.runtime_data.account
    assert TOKEN in account.rooms
    rooms_readable = False

    with (
        patch.object(receiver, "GONE_DELAY", 0),
        patch.object(receiver, "RETRY_DELAYS", (3600,)),
    ):
        assert chat._held is not None
        chat._held.set_result(
            AiohttpClientMockResponse(method="GET", url=URL(TALK_CHAT), status=404)
        )
        chat._held = None
        for _ in range(20):
            await asyncio.sleep(0)

    assert TOKEN not in account.rooms
    assert len(chat.polls) == 1
    assert entry.runtime_data.receivers[SUBENTRY_ID].running


async def test_bug_does_not_stop_receiving(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error is logged, and receiving goes on."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)
    account = entry.runtime_data.account
    ready = account.async_ready
    calls = 0

    async def _once_broken() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("bug")
        return await ready()

    with patch.object(account, "async_ready", _once_broken):
        await chat.answer(message(101))

    assert "Receiving in Alex failed" in caplog.text
    assert chat.last_known_ids == [str(NEWEST), "101"]
    receiver_ = entry.runtime_data.receivers[SUBENTRY_ID]
    assert receiver_.running
    # Shown in the diagnostics until the next wait works.
    assert receiver_.last_error == "unknown"
    await chat.answer(status=304)
    assert receiver_.last_error is None


async def test_broken_message_is_skipped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A message that cannot be handled is logged and skipped; receiving goes on."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    # A time far beyond what dates can hold.
    await chat.answer(message(101, "Broken", age=-1e15), message(102, "Fine"))

    assert [event.data["message_id"] for event in events] == [102]
    assert "Could not handle message 101" in caplog.text
    assert chat.last_known_ids == [str(NEWEST), "102"]


async def test_unload_cancels_answer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """Unloading does not wait for Assist; the answer is dropped."""
    started = asyncio.Event()

    async def _forever(*args: Any, **kwargs: Any) -> conversation.ConversationResult:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover

    assist.side_effect = _forever
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)
    await chat.answer(message(101, "Hi"))
    await asyncio.wait_for(started.wait(), 5)

    async with asyncio.timeout(2):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert chat.sent == []


# -- Assist --------------------------------------------------------------------


async def test_assist_answers_one_to_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """In a one-to-one chat, Assist answers the other person with a reply."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Turn on the kitchen light"))
    await answers_done(entry)

    assist.assert_awaited_once()
    args, kwargs = assist.call_args
    assert args[1] == "Turn on the kitchen light"
    assert args[2].startswith(f"{DOMAIN}_{SUBENTRY_ID}_")
    assert args[3].user_id is None
    assert kwargs["agent_id"] == AI_AGENT
    assert kwargs["language"] == "en"
    assert kwargs.get("extra_system_prompt") is None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{ENTRY_ID}_{SUBENTRY_ID}"), ENTRY_ID
    )
    assert device is not None
    assert kwargs["device_id"] == device.id
    assert len(chat.sent) == 1
    assert chat.sent[0]["message"] == "Done."
    assert chat.sent[0]["replyTo"] == 101


@pytest.mark.parametrize(
    "chat_message",
    [
        pytest.param(message(101, "Too late", age=300), id="old"),
        pytest.param(message(101, "{file}"), id="file_only"),
        pytest.param(
            message(101, "Hi", actor="guest-1", actor_type="guests"), id="guest"
        ),
        pytest.param(message(101, "Hi", actor="sam", name="Sam"), id="someone_else"),
        pytest.param(from_home_assistant(101), id="own"),
    ],
)
async def test_assist_does_not_answer(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    chat_message: dict[str, Any],
) -> None:
    """Old messages, bare files and other senders get no answer."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(chat_message)
    await answers_done(entry)

    assist.assert_not_awaited()
    assert chat.sent == []


@pytest.mark.parametrize(
    ("chat_message", "question"),
    [
        pytest.param(
            message(
                101,
                "{mention-user1}  what is the temperature?",
                token=TOKEN_GROUP,
                parameters={
                    "mention-user1": {
                        "type": "user",
                        "id": USER_ID,
                        "name": "Home Assistant",
                    }
                },
            ),
            "what is the temperature?",
            id="mentioned",
        ),
        pytest.param(
            message(101, "what is the temperature?", token=TOKEN_GROUP),
            None,
            id="not_mentioned",
        ),
        pytest.param(
            message(
                101,
                "{mention-call1} what is the temperature?",
                token=TOKEN_GROUP,
                parameters={
                    "mention-call1": {"type": "call", "id": TOKEN_GROUP, "name": "Home"}
                },
            ),
            None,
            id="everyone",
        ),
    ],
)
async def test_assist_in_group_needs_mention(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    chat_message: dict[str, Any],
    question: str | None,
) -> None:
    """In group chats, Assist answers only when the account is mentioned."""
    entry = entry_with(
        {CONF_MESSAGES: MESSAGES_ASSIST}, token=TOKEN_GROUP, title="Home"
    )
    chat = await start(hass, aioclient_mock, entry, TOKEN_GROUP)

    await chat.answer(chat_message)
    await answers_done(entry)

    if question is None:
        assist.assert_not_awaited()
    else:
        assert assist.call_args.args[1] == question
        assert len(chat.sent) == 1


async def test_assist_prefers_local(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    pipeline: SimpleNamespace,
) -> None:
    """Home Assistant's own agent tries first; the AI gets what it misses."""
    pipeline.prefer_local_intents = True
    pipeline.conversation_language = "*"
    pipeline.language = "de"
    assist.side_effect = [
        answer_of("Turned on the light"),
        not_understood(),
        answer_of("It is sunny."),
    ]
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Turn on the light"))
    await answers_done(entry)
    await chat.answer(message(102, "How is the weather?"))
    await answers_done(entry)

    calls = assist.call_args_list
    assert [call.kwargs["agent_id"] for call in calls] == [
        conversation.HOME_ASSISTANT_AGENT,
        conversation.HOME_ASSISTANT_AGENT,
        AI_AGENT,
    ]
    # Separate conversations, so the AI never sees the failed attempts.
    assert calls[0].args[2] == calls[2].args[2] + "_local"
    # An agent for every language talks in the pipeline's language.
    assert calls[2].kwargs["language"] == "de"
    assert [sent["message"] for sent in chat.sent] == [
        "Turned on the light",
        "It is sunny.",
    ]


async def test_assist_gets_quote(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    pipeline: SimpleNamespace,
) -> None:
    """The AI reads the quoted message in the text of a reply.

    Only in that one message: Home Assistant would keep an extra system
    prompt for the rest of the conversation. The local agent gets the
    question alone, which it can match.
    """
    pipeline.prefer_local_intents = True
    assist.side_effect = [not_understood(), answer_of("Alex."), answer_of("Yes.")]
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)
    quoted = from_home_assistant(99)

    await chat.answer(message(101, "Who is it?", parent=quoted))
    await answers_done(entry)
    pipeline.prefer_local_intents = False
    await chat.answer(message(102, "Still there?"))
    await answers_done(entry)

    local, ai, follow_up = assist.call_args_list
    assert local.args[1] == "Who is it?"
    assert (
        ai.args[1]
        == f'[Reply to this message from Home Assistant: "{quoted["message"]}"]\nWho is it?'
    )
    assert follow_up.args[1] == "Still there?"
    for call in assist.call_args_list:
        assert call.kwargs.get("extra_system_prompt") is None


@pytest.mark.parametrize(
    ("reply", "kind", "answer"),
    [
        (True, intent.IntentResponseType.QUERY_ANSWER, "From the AI"),
        (True, intent.IntentResponseType.ACTION_DONE, "None"),
        (False, intent.IntentResponseType.QUERY_ANSWER, "None"),
    ],
    ids=["question_in_reply", "command_in_reply", "question_alone"],
)
async def test_questions_in_replies_go_to_the_ai(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    pipeline: SimpleNamespace,
    reply: bool,
    kind: intent.IntentResponseType,
    answer: str,
) -> None:
    """The local agent does not know the quote, so its answer would be off."""
    pipeline.prefer_local_intents = True
    local = answer_of("None")
    local.response.response_type = kind
    assist.side_effect = [local, answer_of("From the AI")]
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(
        message(101, "Who is that?", parent=from_home_assistant(99) if reply else None)
    )
    await answers_done(entry)

    assert [sent["message"] for sent in chat.sent] == [answer]


async def test_local_assistant_gets_question_only(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    pipeline: SimpleNamespace,
) -> None:
    """When Home Assistant's own agent is the assistant, it gets no quote."""
    pipeline.conversation_engine = conversation.HOME_ASSISTANT_AGENT
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Turn it off", parent=from_home_assistant(99)))
    await answers_done(entry)

    assist.assert_awaited_once()
    assert assist.call_args.args[1] == "Turn it off"


async def test_assist_person_and_assistant(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    get_pipeline: Any,
) -> None:
    """The chosen assistant answers, for the user of the chosen person."""
    hass.states.async_set("person.alex", "home", {"user_id": "user-alex"})
    entry = entry_with(
        {
            CONF_MESSAGES: MESSAGES_ASSIST,
            CONF_ASSISTANT: "pipeline-1",
            CONF_PERSON: "person.alex",
        }
    )
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Add milk to my list"))
    await answers_done(entry)

    assert get_pipeline.call_args.args[1] == "pipeline-1"
    assert assist.call_args.args[3].user_id == "user-alex"


async def test_assist_chosen_assistant_gone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    get_pipeline: Any,
    pipeline: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A deleted assistant falls back to the preferred one."""
    get_pipeline.side_effect = [PipelineNotFound("x", "gone"), pipeline]
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST, CONF_ASSISTANT: "deleted"})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    assert get_pipeline.call_args_list[1].args[1] is None
    assert "no longer exists" in caplog.text
    assert len(chat.sent) == 1


@pytest.mark.parametrize(
    ("failure", "logged", "posted"),
    [
        pytest.param(
            HomeAssistantError("agent broke"), "could not answer", [FAILED], id="error"
        ),
        # The agent of the assistant is not loaded, for example after an error.
        pytest.param(
            ValueError("Agent conversation.ai not found"),
            "could not answer",
            [FAILED],
            id="agent_missing",
        ),
        pytest.param(answer_of(""), None, [], id="empty"),
    ],
)
async def test_assist_without_answer(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    failure: Any,
    logged: str | None,
    posted: list[str],
) -> None:
    """When Assist fails, a sentence says so; if it says nothing, nothing."""
    if isinstance(failure, Exception):
        assist.side_effect = failure
    else:
        assist.return_value = failure
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    assist.assert_awaited_once()
    assert [sent["message"] for sent in chat.sent] == posted
    if logged is not None:
        assert logged in caplog.text
    assert "Traceback" not in caplog.text


async def test_assist_too_slow(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An answer that takes too long is given up."""

    async def _slow(*args: Any, **kwargs: Any) -> conversation.ConversationResult:
        await asyncio.sleep(1)
        return answer_of("Late")

    assist.side_effect = _slow
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    with patch.object(receiver, "ASSIST_TIMEOUT", 0.01):
        chat = await start(hass, aioclient_mock, entry)
        await chat.answer(message(101, "Hi"))
        await answers_done(entry)

    assert "longer than" in caplog.text
    # No "try again": the agent may have done what it was asked for.
    assert len(chat.sent) == 1
    assert chat.sent[0]["message"].startswith("That took too long.")


async def test_assist_not_set_up(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    converse: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without Assist in Home Assistant, the event still fires."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    converse.assert_not_awaited()
    assert "Assist is not set up" in caplog.text
    assert [sent["message"] for sent in chat.sent] == [FAILED]
    assert len(events) == 1


async def test_assist_answer_not_posted(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed post of the answer is logged."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)
    chat.send_status = 403

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    assert len(chat.sent) == 1
    assert "Could not post the answer of Assist" in caplog.text


def _not_connected() -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(
        MagicMock(host="cloud.example.com", port=443, ssl=True),
        socket.gaierror(-3, "Temporary failure in name resolution"),
    )


@pytest.mark.parametrize(
    ("errors", "posts", "posted"),
    [
        ([_not_connected()], 2, True),
        ([_not_connected(), _not_connected()], 2, False),
        ([aiohttp.ServerDisconnectedError()], 1, False),
        ([TimeoutError()], 1, False),
    ],
    ids=["no_connection_once", "no_connection_twice", "disconnected", "timeout"],
)
async def test_assist_answer_retried_without_connection(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    errors: list[Exception],
    posts: int,
    posted: bool,
) -> None:
    """The answer is posted again once if no connection could be opened.

    Only then did the first post surely not reach Nextcloud. After a
    timeout or a dropped connection it may have, so a second post could
    show the answer twice.
    """
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)
    chat.send_errors = errors

    with patch.object(receiver, "ANSWER_RETRY_DELAY", 0):
        await chat.answer(message(101, "Hi"))
        await answers_done(entry)

    assert len(chat.sent) == posts
    assert {post["message"] for post in chat.sent} == {"Done."}
    assert ("Could not post the answer of Assist" in caplog.text) is not posted


async def test_assist_busy(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Too many questions at once: the ones over the limit are turned down."""
    release = asyncio.Event()

    async def _wait(*args: Any, **kwargs: Any) -> conversation.ConversationResult:
        await release.wait()
        return answer_of("Done.")

    assist.side_effect = _wait
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    with patch.object(receiver, "MAX_QUESTIONS", 1):
        chat = await start(hass, aioclient_mock, entry)
        await chat.answer(message(101, "One"), message(102, "Two"))
        release.set()
        await answers_done(entry)

    assert "still busy" in caplog.text
    assert [(sent["replyTo"], sent["message"]) for sent in chat.sent] == [
        (102, "I am still busy with earlier questions. Please ask again in a moment."),
        (101, "Done."),
    ]


async def test_assist_agent_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The technical text of an AI that is down goes to the log, not the chat."""
    response = intent.IntentResponse(language="en")
    response.async_set_error(
        intent.IntentResponseErrorCode.UNKNOWN, "Problem talking to the server"
    )
    assist.return_value = conversation.ConversationResult(response=response)
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    assert [sent["message"] for sent in chat.sent] == [FAILED]
    assert "Problem talking to the server" in caplog.text


async def test_assist_unexpected_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error nobody expected is logged, and the person still hears of it."""
    assist.side_effect = KeyError("x")
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hi"))
    await answers_done(entry)

    assert [sent["message"] for sent in chat.sent] == [FAILED]
    assert "Traceback" in caplog.text


async def test_assist_speaks_language_of_assistant(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    pipeline: SimpleNamespace,
) -> None:
    """The sentences come in the language of the assistant."""
    pipeline.language = "de"
    assist.side_effect = HomeAssistantError("agent broke")
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)

    await chat.answer(message(101, "Hallo"))
    await answers_done(entry)

    assert [sent["message"] for sent in chat.sent] == [
        "Ich kann gerade nicht antworten."
    ]


@pytest.mark.parametrize("deleted", [False, True], ids=["old", "deleted"])
async def test_waiting_question_expires(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    assist: AsyncMock,
    deleted: bool,
) -> None:
    """A question that waited too long, or was deleted, is not carried out."""
    release = asyncio.Event()

    async def _wait(*args: Any, **kwargs: Any) -> conversation.ConversationResult:
        await release.wait()
        return answer_of("Done.")

    assist.side_effect = _wait
    entry = entry_with({CONF_MESSAGES: MESSAGES_ASSIST})
    chat = await start(hass, aioclient_mock, entry)
    age = 0 if deleted else receiver.ASSIST_MAX_AGE - 1
    await chat.answer(
        message(101, "Slow one"), message(102, "Open the garage", age=age)
    )
    if deleted:
        await chat.answer(
            message(
                103,
                "You deleted a message",
                message_type="system",
                system="message_deleted",
                parent=message(102, "Message deleted", message_type="comment_deleted"),
            )
        )
        release.set()
        await answers_done(entry)
        assert [sent["replyTo"] for sent in chat.sent] == [101]
    else:
        now = time.time()
        with patch.object(receiver.time, "time", lambda: now + 60):
            release.set()
            await answers_done(entry)
        assert [sent["replyTo"] for sent in chat.sent] == [101, 102]
        assert chat.sent[1]["message"].startswith("Your question waited for more")

    assist.assert_awaited_once()


async def test_assist_stops_when_guests_come(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """A group opened for guests gets no more answers, from the next message on."""
    rooms = load_fixture("rooms.json")

    async def _rooms(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(method=method, url=url, json=rooms)

    aioclient_mock.get(TALK_ROOM, side_effect=_rooms)
    entry = entry_with(
        {CONF_MESSAGES: MESSAGES_ASSIST}, token=TOKEN_GROUP, title="Home"
    )
    chat = await start(hass, aioclient_mock, entry, TOKEN_GROUP)
    mention = {
        "mention-user1": {"type": "user", "id": USER_ID, "name": "Home Assistant"}
    }
    question = message(
        102, "{mention-user1} open the door", token=TOKEN_GROUP, parameters=mention
    )
    for room in rooms["ocs"]["data"]:
        if room["token"] == TOKEN_GROUP:
            room["type"] = 3

    await chat.answer(
        message(
            101,
            "Alex allowed guests",
            token=TOKEN_GROUP,
            message_type="system",
            system="guests_allowed",
        ),
        question,
    )
    await answers_done(entry)

    assist.assert_not_awaited()
    assert chat.sent == []


async def test_assist_silent_when_guests_unknown(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """If the conversation cannot be read after such a change, Assist waits."""
    entry = entry_with(
        {CONF_MESSAGES: MESSAGES_ASSIST}, token=TOKEN_GROUP, title="Home"
    )
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry, TOKEN_GROUP)
    account = entry.runtime_data.account
    mention = {
        "mention-user1": {"type": "user", "id": USER_ID, "name": "Home Assistant"}
    }

    read = account.async_read_conversations
    with patch.object(
        account,
        "async_read_conversations",
        _first_fails(read),
    ):
        await chat.answer(
            message(
                101,
                "Alex allowed guests",
                token=TOKEN_GROUP,
                message_type="system",
                system="guests_allowed",
            ),
            message(102, "{mention-user1} hi", token=TOKEN_GROUP, parameters=mention),
        )
    await answers_done(entry)

    assist.assert_not_awaited()
    assert [event.data["message_id"] for event in events] == [102]


def _first_fails(then: Any) -> Any:
    """Fail once, then do the real thing."""
    failed = False

    async def _call() -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise NextcloudTalkInvalidResponseError("broken")
        await then()

    return _call


async def test_not_found_from_a_proxy_keeps_position(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 404 while Talk still lists the conversation loses no message."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    events = async_capture_events(hass, EVENT_NEXTCLOUD_TALK)
    chat = await start(hass, aioclient_mock, entry)
    await chat.answer(message(101))

    await chat.answer(status=404)
    await chat.answer(message(102))

    assert chat.last_known_ids == [str(NEWEST), "101", "101", "102"]
    assert [event.data["message_id"] for event in events] == [101, 102]


async def test_removed_conversation_starts_fresh(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Back in a conversation after being removed, no backlog comes."""
    rooms = load_fixture("rooms.json")
    listed = rooms["ocs"]["data"]
    without = [room for room in listed if room["token"] != TOKEN]
    gone = False

    async def _rooms(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        nonlocal gone
        answer = ocs(without if gone else listed)
        gone = False
        return AiohttpClientMockResponse(method=method, url=url, json=answer)

    aioclient_mock.get(TALK_ROOM, side_effect=_rooms)
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    with patch.object(receiver, "GONE_DELAY", 0):
        chat = await start(hass, aioclient_mock, entry)
        await chat.answer(message(150))
        gone = True
        await chat.answer(status=404)

    assert chat.last_known_ids == [str(NEWEST), "150", str(NEWEST)]


async def test_first_wait_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """What comes while the very first wait fails is not skipped."""
    entry = entry_with({CONF_MESSAGES: MESSAGES_EVENTS})
    chat = await start(hass, aioclient_mock, entry)

    with patch.object(
        entry.runtime_data.client, "async_get_newest_message_id", AsyncMock()
    ) as newest:
        await chat.answer(status=502)

    newest.assert_not_awaited()
    assert chat.last_known_ids == [str(NEWEST), str(NEWEST)]


def test_pauses_stay_short() -> None:
    """After an outage, Assist still answers what came near its end."""
    assert max(REAL_RETRY_DELAYS) * 2 <= receiver.ASSIST_MAX_AGE


def _group_rooms(aioclient_mock: AiohttpClientMocker) -> Any:
    """Serve the room list; the returned function opens the group for guests."""
    rooms = load_fixture("rooms.json")

    async def _rooms(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(method=method, url=url, json=rooms)

    def _open() -> None:
        for room in rooms["ocs"]["data"]:
            if room["token"] == TOKEN_GROUP:
                room["type"] = 3

    aioclient_mock.get(TALK_ROOM, side_effect=_rooms)
    return _open


def _to_assist(message_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
    """A message in the group that mentions the account."""
    return message(
        message_id,
        f"{{mention-user1}} {text}".strip(),
        token=TOKEN_GROUP,
        parameters={
            "mention-user1": {"type": "user", "id": USER_ID, "name": "Home Assistant"}
        },
        **kwargs,
    )


async def test_guests_let_in_behind_the_lobby(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """Behind a lobby the change is not seen, so the kind is read again."""
    open_for_guests = _group_rooms(aioclient_mock)
    entry = entry_with(
        {CONF_MESSAGES: MESSAGES_ASSIST}, token=TOKEN_GROUP, title="Home"
    )
    chat = await start(hass, aioclient_mock, entry, TOKEN_GROUP)

    open_for_guests()
    with patch.object(receiver, "LOBBY_DELAY", 0):
        await chat.answer(status=412)
    await chat.answer(_to_assist(140, "who is home?"))
    await answers_done(entry)

    assist.assert_not_awaited()
    assert chat.sent == []


async def test_guests_come_while_questions_wait(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, assist: AsyncMock
) -> None:
    """Neither the running nor the waiting question is answered to guests."""
    release = asyncio.Event()

    async def _wait(*args: Any, **kwargs: Any) -> conversation.ConversationResult:
        await release.wait()
        return answer_of("The code is 1234.")

    assist.side_effect = _wait
    open_for_guests = _group_rooms(aioclient_mock)
    entry = entry_with(
        {CONF_MESSAGES: MESSAGES_ASSIST}, token=TOKEN_GROUP, title="Home"
    )
    chat = await start(hass, aioclient_mock, entry, TOKEN_GROUP)
    await chat.answer(_to_assist(101, "one"), _to_assist(102, "two"))

    open_for_guests()
    await chat.answer(
        message(
            103,
            "Alex allowed guests",
            token=TOKEN_GROUP,
            message_type="system",
            system="guests_allowed",
        )
    )
    release.set()
    await answers_done(entry)

    assist.assert_awaited_once()
    assert chat.sent == []
