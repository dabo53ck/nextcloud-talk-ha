"""Pictures from conversations, loaded only when something needs them.

The receivers note where each new picture is; nothing is downloaded then
and nothing is kept on disk. An AI task gets a picture through the media
source of the integration (``media_source.py``) with the ID from here.

The list lives in ``hass.data`` and not in the runtime data of the entry:
every change to a conversation reloads the entry, and an automation that
has just got a picture should still be able to load it.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Final

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey

from .api import (
    NextcloudTalkError,
    NextcloudTalkInvalidResponseError,
    TalkFile,
)
from .const import DOMAIN, MAX_PICTURE_SIZE, PICTURE_MEMORY
from .models import NextcloudTalkConfigEntry, receives_messages

# For each account: message ID, then the conversation (subentry ID) and file.
_PICTURES: Final[HassKey[dict[str, OrderedDict[int, tuple[str, TalkFile]]]]] = HassKey(
    f"{DOMAIN}_pictures"
)

# What the content has to start with. The type Nextcloud names comes from
# the file name only, and Talk apps name every photo ".jpg".
_SIGNATURES: Final = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


@callback
def async_remember_picture(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    message_id: int,
    file: TalkFile,
) -> str:
    """Make a picture available and return its media content ID."""
    pictures = hass.data.setdefault(_PICTURES, {}).setdefault(entry_id, OrderedDict())
    pictures[message_id] = (subentry_id, file)
    pictures.move_to_end(message_id)
    while len(pictures) > PICTURE_MEMORY:
        pictures.popitem(last=False)
    return f"media-source://{DOMAIN}/{entry_id}/{message_id}"


@callback
def async_forget_picture(hass: HomeAssistant, entry_id: str, message_id: int) -> None:
    """The message was deleted: its picture is not available any more."""
    hass.data.get(_PICTURES, {}).get(entry_id, OrderedDict()).pop(message_id, None)


@callback
def async_forget_pictures(hass: HomeAssistant, entry_id: str) -> None:
    """The account was removed: forget all its pictures."""
    hass.data.get(_PICTURES, {}).pop(entry_id, None)


def _picture_type(content: bytes) -> str | None:
    """MIME type by the content; None if AI models cannot be given it."""
    for signature, mime_type in _SIGNATURES:
        if content.startswith(signature):
            return mime_type
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


async def async_load_picture(hass: HomeAssistant, identifier: str) -> tuple[bytes, str]:
    """Download a picture; returns its content and MIME type.

    ``identifier`` is the part of the media content ID after the domain.
    """
    entry_id, _, message_id = identifier.partition("/")
    known: tuple[str, TalkFile] | None = None
    if (pictures := hass.data.get(_PICTURES, {}).get(entry_id)) is not None:
        known = pictures.get(int(message_id)) if message_id.isdecimal() else None
    entry: NextcloudTalkConfigEntry | None = hass.config_entries.async_get_entry(
        entry_id
    )
    if (
        known is None
        or entry is None
        # Whoever removes a conversation, or sets it back to only sending,
        # wants Home Assistant to have nothing more to do with its pictures.
        or (subentry := entry.subentries.get(known[0])) is None
        or not receives_messages(subentry)
    ):
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="picture_unknown"
        )
    file = known[1]
    if entry.state is not ConfigEntryState.LOADED:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="cannot_connect"
        )
    if file.size is not None and file.size > MAX_PICTURE_SIZE:
        raise _too_large()
    data = entry.runtime_data
    try:
        content = await data.account.async_request(
            data.client.async_download_file(file, MAX_PICTURE_SIZE)
        )
    except NextcloudTalkInvalidResponseError as err:
        if err.status == 200:  # larger than Talk said
            raise _too_large() from err
        raise _load_failed(err) from err
    except NextcloudTalkError as err:
        raise _load_failed(err) from err
    if (mime_type := _picture_type(content)) is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="picture_format",
        )
    return content, mime_type


def _load_failed(err: NextcloudTalkError) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=err.translation_key,
        translation_placeholders=err.translation_placeholders,
    )


def _too_large() -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="picture_too_large",
        translation_placeholders={
            "max_size": f"{MAX_PICTURE_SIZE // (1024 * 1024)} MB"
        },
    )
