"""Actions of the Nextcloud Talk integration.

Registered once in ``async_setup`` (quality rule action-setup), not per
config entry. Every action targets the notify entities of conversations;
there is no default conversation.

The actions are batched entity services: Home Assistant resolves the
target and hands over all matching entities at once. That lets
``send_message`` check its input and load an attachment once (one camera
snapshot for every conversation), and lets the actions about one message
insist on exactly one conversation, since a message ID belongs to one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Mapping
from typing import TYPE_CHECKING, Any, Final

import probatio as vol
from homeassistant.components.notify import ATTR_MESSAGE, ATTR_TITLE
from homeassistant.components.notify import DOMAIN as NOTIFY_DOMAIN
from homeassistant.core import (
    EntityServiceResponse,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.selector import MediaSelector, MediaSelectorConfig
from homeassistant.helpers.typing import VolDictType

from .api import NextcloudTalkAuthError
from .const import (
    ATTR_ATTACHMENT,
    ATTR_ATTACHMENT_FILE,
    ATTR_ATTACHMENT_URL,
    ATTR_MESSAGE_ID,
    ATTR_REACTION,
    ATTR_REPLY_TO,
    ATTR_SILENT,
    DOMAIN,
    SERVICE_ADD_REACTION,
    SERVICE_DELETE_MESSAGE,
    SERVICE_EDIT_MESSAGE,
    SERVICE_REMOVE_REACTION,
    SERVICE_SEND_MESSAGE,
)
from .media import (
    Attachment,
    async_file_attachment,
    async_media_attachment,
    async_url_attachment,
)

if TYPE_CHECKING:
    from .notify import NextcloudTalkNotifyEntity

_LOGGER = logging.getLogger(__name__)

_ATTACHMENT_SOURCES: Final = (
    ATTR_ATTACHMENT,
    ATTR_ATTACHMENT_URL,
    ATTR_ATTACHMENT_FILE,
)

# "*" shows every file in the media dialog; "*/*" would hide all of them
# and "image/*" would hide cameras that stream.
_MEDIA_SELECTOR: Final = MediaSelector(MediaSelectorConfig(accept=["*"]))

# Longest text a single emoji can plausibly take: a family emoji with skin
# tones joins up to ten code points.
_MAX_REACTION_LENGTH: Final = 16


def format_message(message: str, title: str | None) -> str:
    """Talk has no titles, so a title becomes a bold first line."""
    if not title:
        return message
    if not message.strip():
        return f"**{title}**"
    return f"**{title}**\n{message}"


def _media(value: Any) -> dict[str, Any] | None:
    """The media selection; in YAML a bare media ID is enough.

    The media type is only needed by the media dialog, so it may be left
    out in YAML as well.
    """
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return {"media_content_id": value}
    if isinstance(value, Mapping):
        value = {"media_content_type": "", **value}
    selected = _MEDIA_SELECTOR(value)
    # A single item: the selector is not configured with "multiple".
    assert isinstance(selected, dict)
    return selected


def _optional_text(value: Any) -> str | None:
    """Text field that may be empty, so templates can leave it out."""
    if value is None:
        return None
    text = cv.string(value).strip()
    return text or None


_MESSAGE_ID: Final = vol.All(vol.Coerce(int), vol.Range(min=1))

SEND_MESSAGE_SCHEMA: Final[VolDictType] = {
    vol.Required(ATTR_MESSAGE): cv.string,
    vol.Optional(ATTR_TITLE): _optional_text,
    vol.Optional(ATTR_ATTACHMENT): _media,
    vol.Optional(ATTR_ATTACHMENT_URL): _optional_text,
    vol.Optional(ATTR_ATTACHMENT_FILE): _optional_text,
    vol.Optional(ATTR_SILENT, default=False): cv.boolean,
    vol.Optional(ATTR_REPLY_TO): vol.Any(None, _MESSAGE_ID),
    vol.Optional(ATTR_REACTION): _optional_text,
}
EDIT_MESSAGE_SCHEMA: Final[VolDictType] = {
    vol.Required(ATTR_MESSAGE_ID): _MESSAGE_ID,
    vol.Required(ATTR_MESSAGE): cv.string,
    vol.Optional(ATTR_TITLE): _optional_text,
}
DELETE_MESSAGE_SCHEMA: Final[VolDictType] = {vol.Required(ATTR_MESSAGE_ID): _MESSAGE_ID}
REACTION_SCHEMA: Final[VolDictType] = {
    vol.Required(ATTR_MESSAGE_ID): _MESSAGE_ID,
    vol.Required(ATTR_REACTION): cv.string,
}


def _reaction(value: str) -> str:
    """Catch obvious mistakes before anything is sent.

    Talk decides what counts as one emoji; this only rejects words such
    as ``thumbsup`` or ``:+1:`` and several emojis in a row with spaces.
    """
    text = value.strip()
    if (
        not text
        or len(text) > _MAX_REACTION_LENGTH
        or text.isascii()
        or any(char.isspace() or (char.isalpha() and char.isascii()) for char in text)
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="invalid_reaction"
        )
    return text


async def _async_attachment(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> Attachment | None:
    """Load the attachment of a send action, if it has one."""
    given = [key for key in _ATTACHMENT_SOURCES if data.get(key)]
    if len(given) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="multiple_attachments"
        )
    if media := data.get(ATTR_ATTACHMENT):
        return await async_media_attachment(hass, media)
    if url := data.get(ATTR_ATTACHMENT_URL):
        return await async_url_attachment(hass, url)
    if path := data.get(ATTR_ATTACHMENT_FILE):
        return await async_file_attachment(hass, path)
    return None


async def _with_context[T](
    entity: NextcloudTalkNotifyEntity, call: ServiceCall, job: Awaitable[T]
) -> T:
    """Run ``job`` with the context of the call.

    Batched services do not set it themselves; without it the logbook
    could not tell which automation sent the message.
    """
    entity.async_set_context(call.context)
    return await job


async def _async_send_message(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> EntityServiceResponse:
    """Send to one targeted conversation, then to the rest at the same time.

    If Nextcloud rejects the app password for the first one, the others
    are not tried: each try would count as one more failed login. When
    some conversations fail, the error says which ones got the message,
    so nobody sends it again to everyone.
    """
    data = call.data
    message: str = data[ATTR_MESSAGE]
    title: str | None = data.get(ATTR_TITLE)
    reaction = _reaction(data[ATTR_REACTION]) if data.get(ATTR_REACTION) else None
    attachment = await _async_attachment(call.hass, data)
    if attachment is None and not format_message(message, title).strip():
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="empty_message"
        )

    async def _async_send(entity: NextcloudTalkNotifyEntity) -> dict[str, Any]:
        return await _with_context(
            entity,
            call,
            entity.async_send_talk_message(
                message,
                title=title,
                attachment=attachment,
                silent=data[ATTR_SILENT],
                reply_to=data.get(ATTR_REPLY_TO),
                reaction=reaction,
            ),
        )

    results: list[dict[str, Any] | BaseException] = []
    try:
        results.append(await _async_send(entities[0]))
    except Exception as err:
        if isinstance(err.__cause__, NextcloudTalkAuthError):
            raise
        results.append(err)
    results.extend(
        await asyncio.gather(
            *(_async_send(entity) for entity in entities[1:]),
            return_exceptions=True,
        )
    )

    response: EntityServiceResponse = {}
    sent: list[str] = []
    failed: list[tuple[str, Exception]] = []
    for entity, result in zip(entities, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            failed.append((entity.conversation_title, result))
        else:
            sent.append(entity.conversation_title)
            response[entity.entity_id] = result
    if not failed:
        return response
    first_error = failed[0][1]
    if not sent:
        raise first_error
    # The reasons go to the log: str() of an error is always English, and
    # the message itself is shown in the language of the person. The cause
    # is the technical reason that the translated text leaves out.
    for conversation, error in failed:
        detail = f" ({error.__cause__})" if error.__cause__ is not None else ""
        _LOGGER.warning(
            "Could not send the message to %s: %s%s", conversation, error, detail
        )
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="partly_sent",
        translation_placeholders={
            "sent": ", ".join(sent),
            "failed": ", ".join(conversation for conversation, _ in failed),
        },
    ) from first_error


def _single(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> NextcloudTalkNotifyEntity:
    """The one conversation a message action targets."""
    if len(entities) != 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="one_conversation",
            translation_placeholders={"count": str(len(entities))},
        )
    entity = entities[0]
    entity.async_set_context(call.context)
    return entity


async def _async_edit_message(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> None:
    entity = _single(entities, call)
    await entity.async_edit_talk_message(
        call.data[ATTR_MESSAGE_ID], call.data[ATTR_MESSAGE], call.data.get(ATTR_TITLE)
    )


async def _async_delete_message(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> None:
    entity = _single(entities, call)
    await entity.async_delete_talk_message(call.data[ATTR_MESSAGE_ID])


async def _async_add_reaction(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> None:
    entity = _single(entities, call)
    await entity.async_add_talk_reaction(
        call.data[ATTR_MESSAGE_ID], _reaction(call.data[ATTR_REACTION])
    )


async def _async_remove_reaction(
    entities: list[NextcloudTalkNotifyEntity], call: ServiceCall
) -> None:
    entity = _single(entities, call)
    await entity.async_remove_talk_reaction(
        call.data[ATTR_MESSAGE_ID], _reaction(call.data[ATTR_REACTION])
    )


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions of the integration."""
    service.async_register_batched_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        entity_domain=NOTIFY_DOMAIN,
        schema=SEND_MESSAGE_SCHEMA,
        func=_async_send_message,
        supports_response=SupportsResponse.OPTIONAL,
    )
    for name, schema, func in (
        (SERVICE_EDIT_MESSAGE, EDIT_MESSAGE_SCHEMA, _async_edit_message),
        (SERVICE_DELETE_MESSAGE, DELETE_MESSAGE_SCHEMA, _async_delete_message),
        (SERVICE_ADD_REACTION, REACTION_SCHEMA, _async_add_reaction),
        (SERVICE_REMOVE_REACTION, REACTION_SCHEMA, _async_remove_reaction),
    ):
        service.async_register_batched_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=NOTIFY_DOMAIN,
            schema=schema,
            func=func,
        )
