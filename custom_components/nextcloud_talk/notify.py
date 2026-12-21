"""Notify entities of Nextcloud Talk: one per conversation (subentry).

Each conversation gets its own device, linked to the account device, and
one entity named after it, so every message needs an explicit target and
nothing ever goes to a default conversation. ``notify.send_message`` sends
text; the integration's own actions (``services.py``) call the methods
below for files, replies, edits and reactions.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import Any, Final, override

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_TOKEN
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import NextcloudTalkAccount
from .api import (
    NextcloudTalkBadRequestError,
    NextcloudTalkConnectionError,
    NextcloudTalkError,
    NextcloudTalkMaintenanceError,
    NextcloudTalkMessageTooLongError,
    NextcloudTalkNotAllowedError,
    NextcloudTalkNotFoundError,
    NextcloudTalkNotSupportedError,
    NextcloudTalkServerError,
    NextcloudTalkSSLError,
    SendResult,
    TalkCapabilities,
    UnsupportedFeature,
)
from .const import CONF_FEDERATED, DOMAIN, MANUFACTURER, SUBENTRY_TYPE_CONVERSATION
from .media import Attachment
from .models import NextcloudTalkConfigEntry
from .services import format_message

_LOGGER = logging.getLogger(__name__)

# Sending does not poll; requests to different conversations may overlap.
PARALLEL_UPDATES = 0

# Errors in the input of the action. As ServiceValidationError they show
# without a stack trace.
_INPUT_ERRORS: Final = (
    NextcloudTalkBadRequestError,
    NextcloudTalkMessageTooLongError,
    NextcloudTalkNotAllowedError,
    NextcloudTalkNotSupportedError,
)

# Errors while reading the account before a request, which mean only that
# Nextcloud cannot be reached. Nothing was sent then, so the text says so
# instead of "it may still have worked". Errors with a clearer text of their
# own (certificate, maintenance) keep it.
_UNREACHABLE_ERRORS: Final = (NextcloudTalkConnectionError, NextcloudTalkServerError)
_OWN_TEXT_ERRORS: Final = (NextcloudTalkSSLError, NextcloudTalkMaintenanceError)

# Errors nobody expects. Their texts point to the log, so the reason is
# logged as a warning; for every other error it goes to the debug log.
_DETAILS_IN_LOG: Final = frozenset({"api_error", "bad_request"})

# Error codes the client sets itself before sending, with a clearer text.
_BAD_REQUEST_KEYS: Final = {"message": "empty_message", "reaction": "invalid_reaction"}

# The same codes in a 400 answer from Talk. Talk also answers this way when
# something fails on the server, or when a message takes no reactions (a
# system message, a deleted one), so the text does not guess the cause.
# "reply-to" means Talk cannot reply to the given message (wrong ID, deleted,
# or a system message).
_SERVER_BAD_REQUEST_KEYS: Final = {
    "message": "message_rejected",
    "reaction": "reaction_rejected",
    "reply-to": "reply_not_possible",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NextcloudTalkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one notify entity per conversation subentry."""
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_TYPE_CONVERSATION:
            continue
        async_add_entities(
            [NextcloudTalkNotifyEntity(hass, entry, subentry)],
            config_subentry_id=subentry_id,
        )


class NextcloudTalkNotifyEntity(NotifyEntity):
    """Sends messages to one Talk conversation.

    Stays available while the entry is loaded, also when Nextcloud cannot
    be reached: an outage shows up as an error of the action instead of the
    entity going unavailable, which would make automations skip messages
    without telling anyone.
    """

    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "conversation"
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NextcloudTalkConfigEntry,
        subentry: ConfigSubentry,
    ) -> None:
        """Set up the entity for ``subentry``."""
        self._entry = entry
        self._client = entry.runtime_data.client
        self._account: NextcloudTalkAccount = entry.runtime_data.account
        self._subentry_id = subentry.subentry_id
        self.token: str = subentry.data[CONF_TOKEN]
        self._federated: bool = subentry.data.get(CONF_FEDERATED, False)
        # For messages about several conversations at once.
        self.conversation_title = subentry.title
        unique_id = f"{entry.entry_id}_{subentry.subentry_id}"
        self._attr_unique_id = unique_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, unique_id)},
            name=subentry.title,
            entry_type=DeviceEntryType.SERVICE,
            manufacturer=MANUFACTURER,
            model="Talk conversation",
            via_device_id=dr.async_get_device_id_by_identifier(
                hass, (DOMAIN, entry.entry_id), config_entry_id=entry.entry_id
            ),
        )

    def _error(
        self,
        err: NextcloudTalkError,
        *,
        about_message: bool = False,
        before_sending: bool = False,
    ) -> HomeAssistantError:
        """Translate an API error for the action that caused it.

        With ``about_message``, "not found" most likely means a wrong
        message ID, so it becomes an input error that talks about the
        message. ``before_sending`` marks errors from reading
        the account, before anything was sent.

        The reason of the error is English and technical, so the texts
        leave it out and it goes to the log instead.
        """
        translation_key = err.translation_key
        if (
            before_sending
            and isinstance(err, _UNREACHABLE_ERRORS)
            and not isinstance(err, _OWN_TEXT_ERRORS)
        ):
            translation_key = "unreachable"
        if isinstance(err, NextcloudTalkBadRequestError):
            keys = _BAD_REQUEST_KEYS if err.status is None else _SERVER_BAD_REQUEST_KEYS
            translation_key = keys.get(err.error, translation_key)
        if about_message and translation_key == "not_found":
            translation_key = "message_not_found"
        level = logging.WARNING if translation_key in _DETAILS_IN_LOG else logging.DEBUG
        _LOGGER.log(level, "Request for %s failed: %s", self.entity_id, err)
        by_user = isinstance(err, _INPUT_ERRORS) or (
            about_message and isinstance(err, NextcloudTalkNotFoundError)
        )
        error_class = ServiceValidationError if by_user else HomeAssistantError
        return error_class(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders=err.translation_placeholders,
        )

    async def _async_ready(self) -> TalkCapabilities:
        """Read the account first if Nextcloud did not answer during setup."""
        try:
            return await self._account.async_ready()
        except NextcloudTalkError as err:
            raise self._error(err, before_sending=True) from err

    async def _async_request[T](
        self, request: Awaitable[T], *, about_message: bool = False
    ) -> T:
        """Await one request to this conversation and translate its errors.

        "Not found" for the conversation itself (not for a message ID)
        checks whether Talk still lists it, which shows the repair issue.
        A request that works ends that issue.
        """
        try:
            result = await self._account.async_request(request)
        except NextcloudTalkNotFoundError as err:
            if not about_message:
                await self._account.async_check_conversations()
            raise self._error(err, about_message=about_message) from err
        except NextcloudTalkError as err:
            raise self._error(err, about_message=about_message) from err
        self._account.async_conversation_reachable(self._subentry_id)
        return result

    @callback
    def _async_renew_context(self, context: Context | None) -> None:
        """Set the context of the call again before the state is written.

        Home Assistant drops an entity's context after 5 seconds, and a
        large upload can take longer. The logbook would then not show which
        automation or person sent the message.
        """
        if context is not None:
            self.async_set_context(context)

    @override
    async def async_send_message(self, message: str, title: str | None = None) -> None:
        """Send a text (``notify.send_message``)."""
        context = self._context
        await self._async_ready()
        await self._async_request(
            self._client.async_send_message(self.token, format_message(message, title))
        )
        # Home Assistant writes the new state right after this returns.
        self._async_renew_context(context)

    async def async_send_talk_message(
        self,
        message: str,
        *,
        title: str | None = None,
        attachment: Attachment | None = None,
        silent: bool = False,
        reply_to: int | None = None,
        reaction: str | None = None,
    ) -> dict[str, Any]:
        """Send a text, or a file with the text as caption, in one message.

        One message means one push notification. Returns the response data
        of the action. ``reaction`` is added right afterwards; if that
        fails, the message is still sent, so the action does not fail (an
        automation that retried would send the message twice). The
        response then has ``reaction_added`` false and the log a warning.
        """
        capabilities = await self._async_ready()
        if reaction and not capabilities.supports_reactions:
            # Checked first, so nothing is sent that would then miss it.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=UnsupportedFeature.REACTIONS.value,
            )
        text = format_message(message, title)
        context = self._context
        if attachment is None:
            result = await self._async_request(
                self._client.async_send_message(
                    self.token, text, silent=silent, reply_to=reply_to
                )
            )
        else:
            result = await self._async_request(
                self._client.async_send_file(
                    self.token,
                    attachment.content,
                    attachment.file_name,
                    mime_type=attachment.mime_type,
                    caption=text or None,
                    silent=silent,
                    reply_to=reply_to,
                    federated=self._federated,
                )
            )
        self._async_renew_context(context)
        self._async_record_notification()
        response = result.as_dict()
        if reaction:
            response["reaction_added"] = await self._async_react_after_send(
                result, reaction
            )
        return response

    async def _async_react_after_send(self, result: SendResult, reaction: str) -> bool:
        """Add the reaction to the message just sent; False if that failed."""
        if result.message_id is None:
            _LOGGER.warning(
                "Sent the message to %s, but Talk did not tell which message it "
                "is, so the reaction was not added",
                self.entity_id,
            )
            return False
        try:
            await self._account.async_request(
                self._client.async_add_reaction(self.token, result.message_id, reaction)
            )
        except NextcloudTalkError as err:
            _LOGGER.warning(
                "Sent the message to %s, but Talk did not add the reaction (%s)",
                self.entity_id,
                err,
            )
            return False
        return True

    async def _async_check_own_message(self, message_id: int) -> None:
        """Refuse to change a message that Home Assistant did not send.

        As a moderator, the account may edit or delete the messages of
        others in group chats; a wrong ID would then change theirs.
        """
        chat_message = await self._async_request(
            self._client.async_get_message(self.token, message_id), about_message=True
        )
        if (
            chat_message.actor_type != "users"
            or chat_message.actor_id != self._client.user_id
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_own_message"
            )

    async def async_edit_talk_message(
        self, message_id: int, message: str, title: str | None = None
    ) -> None:
        """Replace the text of a message, or the caption of a file."""
        text = format_message(message, title)
        try:
            # Before reading the message, so a wrong input costs no request.
            self._client.check_text(text)
        except NextcloudTalkError as err:
            raise self._error(err) from err
        await self._async_ready()
        await self._async_check_own_message(message_id)
        await self._async_request(
            self._client.async_edit_message(self.token, message_id, text),
            about_message=True,
        )

    async def async_delete_talk_message(self, message_id: int) -> None:
        """Delete a message for everyone in the conversation."""
        await self._async_ready()
        await self._async_check_own_message(message_id)
        await self._async_request(
            self._client.async_delete_message(self.token, message_id),
            about_message=True,
        )

    async def async_add_talk_reaction(self, message_id: int, reaction: str) -> None:
        """Add an emoji reaction to a message."""
        await self._async_ready()
        await self._async_request(
            self._client.async_add_reaction(self.token, message_id, reaction),
            about_message=True,
        )

    async def async_remove_talk_reaction(self, message_id: int, reaction: str) -> None:
        """Remove a reaction of the account from a message."""
        await self._async_ready()
        await self._async_request(
            self._client.async_remove_reaction(self.token, message_id, reaction),
            about_message=True,
        )
