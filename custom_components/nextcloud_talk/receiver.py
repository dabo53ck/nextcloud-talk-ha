"""Incoming messages of one conversation.

For every conversation that receives messages (``CONF_MESSAGES``), a
background task of the entry waits for new ones the way the Talk web app
does: one request that Talk answers as soon as something new arrives
(``NextcloudTalkClient.async_wait_for_messages``). This needs no admin
rights, no bot and no address of Home Assistant that Nextcloud can reach.

What arrives while Home Assistant is not listening is never fetched later:
after a start or a reload, receiving begins with the newest message. After
a short outage it goes on from the last message seen. Each message and
reaction fires ``nextcloud_talk_event`` and goes to the event entity of the
conversation. Messages of the account itself and of bots are left out, so
an answer never triggers another one.

With Assist on, it answers the other person in a one-to-one chat, and in a
group chat whoever mentions the account. Messages from guests (public
conversations) never reach Assist.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components.notify import DOMAIN as NOTIFY_DOMAIN
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_TOKEN
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .account import NextcloudTalkAccount
from .api import (
    ChatMessage,
    NextcloudTalkAuthError,
    NextcloudTalkConnectFailedError,
    NextcloudTalkError,
    NextcloudTalkNotFoundError,
    NextcloudTalkPreconditionError,
    NextcloudTalkRateLimitError,
    NextcloudTalkUnavailableError,
    Room,
    RoomType,
)
from .assist import assist_available, async_ask, conversation_id
from .const import (
    ASSIST_MAX_AGE,
    CONF_ASSISTANT,
    CONF_MESSAGES,
    CONF_PERSON,
    DOMAIN,
    EVENT_NEXTCLOUD_TALK,
    EVENT_TYPE_MESSAGE,
    EVENT_TYPE_REACTION,
    EVENT_TYPE_REACTION_REMOVED,
    MESSAGES_ASSIST,
    MESSAGES_SEND_ONLY,
)
from .entity import conversation_unique_id

if TYPE_CHECKING:
    from .models import NextcloudTalkConfigEntry

_LOGGER = logging.getLogger(__name__)

# Pauses in seconds after an error, growing with every failure in a row.
RETRY_DELAYS: Final = (5, 10, 30, 60, 120, 300)
# Pause while the conversation is gone or behind a lobby, and after Talk
# asked to slow down.
GONE_DELAY: Final = 300
LOBBY_DELAY: Final = 300
RATE_LIMIT_DELAY: Final = 1800
# An answer faster than this with nothing new means something in between
# (a proxy, a cache) does not hold the request open; pause briefly so the
# loop does not spin.
MIN_POLL_SECONDS: Final = 1.0

# Questions waiting for Assist per conversation; more are dropped.
MAX_QUESTIONS: Final = 5
# Seconds Assist may take for one answer.
ASSIST_TIMEOUT: Final = 300
# Seconds before the answer is posted again when no connection could open.
ANSWER_RETRY_DELAY: Final = 5
# Messages whose reactions are remembered, to tell which emoji a removed
# reaction was: Talk only says that one was removed.
REACTION_MEMORY: Final = 500

# Talk's message types that are not something someone wrote.
_SKIPPED_TYPES: Final = frozenset({"system", "comment_deleted", "command"})


def receives_messages(subentry: ConfigSubentry) -> bool:
    """Whether Home Assistant listens to this conversation."""
    return bool(
        subentry.data.get(CONF_MESSAGES, MESSAGES_SEND_ONLY) != MESSAGES_SEND_ONLY
    )


def event_signal(entry_id: str, subentry_id: str) -> str:
    """Dispatcher signal for the event entity of a conversation."""
    return f"{DOMAIN}_{entry_id}_{subentry_id}_event"


class ConversationReceiver:
    """Waits for new messages in one conversation and passes them on."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NextcloudTalkConfigEntry,
        account: NextcloudTalkAccount,
        subentry: ConfigSubentry,
    ) -> None:
        """Set up for ``subentry``; ``async_start`` starts waiting."""
        self._hass = hass
        self._entry = entry
        self._account = account
        self._client = account.client
        self._subentry_id = subentry.subentry_id
        self._name = subentry.title
        self._token: str = subentry.data[CONF_TOKEN]
        self._assist = subentry.data.get(CONF_MESSAGES) == MESSAGES_ASSIST
        self._pipeline_id: str | None = subentry.data.get(CONF_ASSISTANT)
        self._person: str | None = subentry.data.get(CONF_PERSON)
        self._reactions: OrderedDict[int, Mapping[str, int]] = OrderedDict()
        self._assist_lock = asyncio.Lock()
        self._questions = 0
        self.running = False
        self.last_error: str | None = None

    @callback
    def async_start(self) -> None:
        """Start waiting; the task ends when the entry unloads."""
        self._entry.async_create_background_task(
            self._hass, self._async_run(), f"{DOMAIN} receive messages"
        )

    # -- waiting for messages ----------------------------------------------------

    async def _async_run(self) -> None:
        """Wait for messages until the entry unloads or the sign-in fails."""
        self.running = True
        failures = 0
        last_id: int | None = None
        try:
            while True:
                try:
                    delay, last_id = await self._async_receive(last_id)
                except NextcloudTalkAuthError:
                    # The account asks to sign in again; that reloads.
                    self.last_error = "invalid_auth"
                    return
                except NextcloudTalkUnavailableError:
                    return  # the entry reloads and shows why
                except NextcloudTalkNotFoundError as err:
                    # Removed from the conversation, or it was deleted:
                    # the check shows the repair issue for it. Until the
                    # list shows it again, it is not asked for: asking for
                    # an unknown conversation counts as a brute-force
                    # attempt.
                    self.last_error = err.translation_key
                    self._account.rooms.pop(self._token, None)
                    await self._account.async_check_conversations()
                    delay, last_id = GONE_DELAY, None
                except NextcloudTalkPreconditionError as err:
                    self.last_error = err.translation_key
                    delay, last_id = LOBBY_DELAY, None
                except NextcloudTalkRateLimitError as err:
                    self.last_error = err.translation_key
                    delay = RATE_LIMIT_DELAY
                except NextcloudTalkError as err:
                    # Outages; the account checks Nextcloud on its own.
                    # Waiting goes on from the last message seen, so what
                    # was written meanwhile still arrives (Assist answers it
                    # only while it is recent).
                    self.last_error = err.translation_key
                    delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)]
                    failures += 1
                    _LOGGER.debug(
                        "Receiving in %s failed (%s); trying again in %s s",
                        self._name,
                        err,
                        delay,
                    )
                except Exception:
                    # A bug must not end receiving until the next reload.
                    self.last_error = "unknown"
                    delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)]
                    failures += 1
                    _LOGGER.exception("Receiving in %s failed", self._name)
                else:
                    failures = 0
                    self.last_error = None
                if delay:
                    await asyncio.sleep(delay)
        finally:
            self.running = False

    async def _async_receive(self, last_id: int | None) -> tuple[float, int]:
        """Wait once for new messages and handle them.

        Returns the pause before the next wait and the ID to wait from.
        """
        await self._account.async_ready()
        room = await self._async_room()
        if room is None:
            raise NextcloudTalkNotFoundError("conversation not listed")
        if last_id is None:
            last_id = await self._account.async_request(
                self._client.async_get_newest_message_id(self._token)
            )
        started = time.monotonic()
        messages, next_id = await self._account.async_request(
            self._client.async_wait_for_messages(self._token, last_id)
        )
        self._account.async_conversation_reachable(self._subentry_id)
        for chat_message in messages:
            try:
                self._async_handle(chat_message, room)
            except Exception:
                # One message Home Assistant cannot handle is skipped, so
                # the ones after it still arrive.
                _LOGGER.exception(
                    "Could not handle message %s in %s", chat_message.id, self._name
                )
        if not messages and time.monotonic() - started < MIN_POLL_SECONDS:
            return MIN_POLL_SECONDS, next_id
        return 0, next_id

    async def _async_room(self) -> Room | None:
        """The conversation from the account's list; read it if needed.

        A list that cannot be read raises: that is an outage, not a sign
        that the conversation is gone.
        """
        if (room := self._account.rooms.get(self._token)) is None:
            await self._account.async_request(self._account.async_read_conversations())
            room = self._account.rooms.get(self._token)
        return room

    # -- passing messages on -------------------------------------------------------

    @callback
    def _async_handle(self, chat_message: ChatMessage, room: Room) -> None:
        """Fire the event of one message, and ask Assist if it should answer."""
        removed = self._async_note_reactions(chat_message)
        if self._is_own(chat_message) or chat_message.actor_type == "bots":
            return
        parent = chat_message.parent
        if chat_message.message_type == "system":
            if parent is None:
                return
            if chat_message.system_message == "reaction":
                self._async_fire(
                    EVENT_TYPE_REACTION,
                    chat_message,
                    parent,
                    reaction=chat_message.message,
                )
            elif chat_message.system_message == "reaction_revoked":
                self._async_fire(
                    EVENT_TYPE_REACTION_REMOVED, chat_message, parent, reaction=removed
                )
            return
        if chat_message.message_type in _SKIPPED_TYPES:
            return
        self._async_fire(EVENT_TYPE_MESSAGE, chat_message, chat_message)
        if self._assist and (question := self._question(chat_message, room)):
            self._async_queue_question(chat_message, question)

    def _is_own(self, chat_message: ChatMessage) -> bool:
        return (
            chat_message.actor_type == "users"
            and chat_message.actor_id == self._client.user_id
        )

    @callback
    def _async_note_reactions(self, chat_message: ChatMessage) -> str | None:
        """Remember the reactions of the messages seen.

        For a removed reaction, returns the emoji whose count went down
        since the message was seen last; None if that is not known.
        """
        removed: str | None = None
        parent = chat_message.parent
        if parent is not None:
            if chat_message.system_message == "reaction_revoked":
                before = self._reactions.get(parent.id)
                if before is not None:
                    fewer = [
                        emoji
                        for emoji, count in before.items()
                        if parent.reactions.get(emoji, 0) < count
                    ]
                    removed = fewer[0] if len(fewer) == 1 else None
            self._remember(parent.id, parent.reactions)
        if chat_message.message_type != "system":
            self._remember(chat_message.id, chat_message.reactions)
        return removed

    def _remember(self, message_id: int, reactions: Mapping[str, int]) -> None:
        self._reactions[message_id] = reactions
        self._reactions.move_to_end(message_id)
        while len(self._reactions) > REACTION_MEMORY:
            self._reactions.popitem(last=False)

    @callback
    def _async_fire(
        self,
        event_type: str,
        chat_message: ChatMessage,
        subject: ChatMessage,
        *,
        reaction: str | None = None,
    ) -> None:
        """Fire the bus event and update the event entity.

        ``subject`` is the message the event is about: the new message
        itself, or the message that got the reaction.
        """
        quoted = chat_message.parent if event_type == EVENT_TYPE_MESSAGE else None
        data: dict[str, Any] = {
            "type": event_type,
            "message_id": subject.id,
            "message": subject.text(),
            "from_home_assistant": self._is_own(subject),
            "reply_to": quoted.id if quoted else None,
            "reply_to_message": quoted.text() if quoted else None,
            "reaction": reaction,
            "user_id": chat_message.actor_id,
            "user_name": chat_message.actor_display_name,
            "timestamp": dt_util.utc_from_timestamp(chat_message.timestamp).isoformat(),
        }
        unique_id = conversation_unique_id(self._entry, self._subentry_id)
        self._hass.bus.async_fire(
            EVENT_NEXTCLOUD_TALK,
            {
                **data,
                "entity_id": er.async_get(self._hass).async_get_entity_id(
                    NOTIFY_DOMAIN, DOMAIN, unique_id
                ),
                "device_id": self._device_id(),
            },
        )
        async_dispatcher_send(
            self._hass,
            event_signal(self._entry.entry_id, self._subentry_id),
            event_type,
            data,
        )

    def _device_id(self) -> str | None:
        device = dr.async_get(self._hass).async_get_device_by_identifier(
            (DOMAIN, conversation_unique_id(self._entry, self._subentry_id)),
            self._entry.entry_id,
        )
        return None if device is None else device.id

    # -- Assist ------------------------------------------------------------------

    def _question(self, chat_message: ChatMessage, room: Room) -> str | None:
        """The text for Assist, or None if Assist does not answer it.

        One-to-one chats: only the other person. Group chats: only someone
        who mentions the account. Other conversations (public ones, where
        guests write) never. Old messages, for example from a backlog after
        an outage, never.
        """
        own = self._client.user_id
        if (
            own is None
            or chat_message.message_type != "comment"
            or chat_message.actor_type != "users"
        ):
            return None
        if room.room_type is RoomType.ONE_TO_ONE:
            if chat_message.actor_id != room.name:
                return None
        elif room.room_type is not RoomType.GROUP or not chat_message.mentions_user(
            own
        ):
            return None
        if abs(time.time() - chat_message.timestamp) > ASSIST_MAX_AGE:
            # Logged: a wrong clock on Nextcloud or Home Assistant ends up here too.
            _LOGGER.debug(
                "Assist does not answer message %s in %s: sent %s, more than "
                "%s seconds from now",
                chat_message.id,
                self._name,
                dt_util.utc_from_timestamp(chat_message.timestamp).isoformat(),
                ASSIST_MAX_AGE,
            )
            return None
        if chat_message.message.strip() == "{file}":
            return None  # a file without a caption asks nothing
        return chat_message.text(leave_out_user=own) or None

    @callback
    def _async_queue_question(self, chat_message: ChatMessage, question: str) -> None:
        """Answer in the background, one question after the other."""
        if self._questions >= MAX_QUESTIONS:
            _LOGGER.warning(
                "Assist is still busy with earlier questions in %s; this one "
                "gets no answer",
                self._name,
            )
            return
        self._questions += 1
        # A background task, so unloading the entry cancels it instead of
        # waiting for Assist.
        self._entry.async_create_background_task(
            self._hass,
            self._async_answer(chat_message, question),
            f"{DOMAIN} answer with Assist",
        )

    async def _async_answer(self, chat_message: ChatMessage, question: str) -> None:
        """Ask Assist and post its answer as a reply to the question."""
        try:
            async with self._assist_lock:
                answer = await self._async_ask(chat_message, question)
                if not answer:
                    return
                await self._async_post_answer(chat_message, answer)
        finally:
            self._questions -= 1

    async def _async_post_answer(self, chat_message: ChatMessage, answer: str) -> None:
        """Post the answer as a reply, once more if no connection could open."""
        for retry in (True, False):
            try:
                await self._account.async_request(
                    self._client.async_send_message(
                        self._token,
                        answer[: self._client.max_length],
                        reply_to=chat_message.id,
                    )
                )
            except NextcloudTalkConnectFailedError as err:
                # The post never left Home Assistant, so posting again cannot
                # show the answer twice. Short DNS or network glitches happen.
                if retry:
                    _LOGGER.debug(
                        "No connection to post the answer of Assist in %s: %s",
                        self._name,
                        err,
                    )
                    await asyncio.sleep(ANSWER_RETRY_DELAY)
                    continue
                self._log_not_posted(err)
            except NextcloudTalkError as err:
                self._log_not_posted(err)
            return

    def _log_not_posted(self, err: NextcloudTalkError) -> None:
        _LOGGER.warning(
            "Could not post the answer of Assist in %s: %s", self._name, err
        )

    async def _async_ask(self, chat_message: ChatMessage, question: str) -> str:
        """The answer of Assist; "" if there is none or Assist failed."""
        if not assist_available(self._hass):
            _LOGGER.warning(
                "Assist is not set up in Home Assistant, so it cannot answer in %s",
                self._name,
            )
            return ""
        user_id = self._user_id()
        quote = chat_message.parent.text() if chat_message.parent else None
        try:
            async with asyncio.timeout(ASSIST_TIMEOUT):
                return await async_ask(
                    self._hass,
                    question,
                    chat=self._name,
                    pipeline_id=self._pipeline_id,
                    conversation_id=conversation_id(
                        self._subentry_id,
                        f"{chat_message.actor_type}/{chat_message.actor_id}",
                        user_id,
                    ),
                    context=Context(user_id=user_id),
                    device_id=self._device_id(),
                    quote=quote or None,
                )
        except TimeoutError:
            _LOGGER.warning(
                "Assist took longer than %s seconds to answer in %s",
                ASSIST_TIMEOUT,
                self._name,
            )
        except (HomeAssistantError, ValueError) as err:
            # ValueError: the conversation agent of the assistant is not
            # loaded, for example after an error of its integration.
            _LOGGER.warning("Assist could not answer in %s: %s", self._name, err)
        return ""

    def _user_id(self) -> str | None:
        """Home Assistant user of the chosen person, if there is one."""
        if (
            self._person is None
            or (state := self._hass.states.get(self._person)) is None
        ):
            return None
        user_id = state.attributes.get("user_id")
        return user_id if isinstance(user_id, str) else None
