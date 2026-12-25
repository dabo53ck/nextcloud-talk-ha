"""Diagnostics for Nextcloud Talk.

Left out: app password, login name, user ID, server address, conversation
tokens (a public conversation's token is its guest link), every name of an
account or conversation, and the assistant and person chosen for Assist.
Kept: versions, the Talk features that matter here, whether Nextcloud can
be reached and, per conversation, its kind, permissions, what Home
Assistant does with its messages and whether receiving works.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import CONF_TOKEN, CONF_URL, CONF_USERNAME
from homeassistant.core import HomeAssistant
from yarl import URL

from .api import NextcloudTalkError, Room, TalkCapabilities
from .const import (
    CONF_APP_PASSWORD,
    CONF_ASSISTANT,
    CONF_MESSAGES,
    CONF_PERSON,
    CONF_PICTURE_AI,
    CONF_USER_ID,
    MESSAGES_SEND_ONLY,
    SUBENTRY_TYPE_CONVERSATION,
)
from .models import NextcloudTalkConfigEntry
from .receiver import ConversationReceiver

TO_REDACT = {CONF_APP_PASSWORD, CONF_TOKEN, CONF_URL, CONF_USERNAME, CONF_USER_ID}

# Talk features that change what the integration does or can do.
RELEVANT_FEATURES = (
    "chat-keep-notifications",
    "chat-reference-id",
    "chat-replies",
    "delete-messages",
    "edit-messages",
    "edit-messages-note-to-self",
    "federation-v1",
    "markdown-messages",
    "media-caption",
    "react-permission",
    "reactions",
    "silent-send",
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    url = URL(entry.data[CONF_URL])
    conversations = [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_CONVERSATION
    ]
    diagnostics: dict[str, Any] = {
        "entry": {
            "title": REDACTED,
            "state": entry.state.value,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            # What can matter about the address without telling it.
            "url": {
                "scheme": url.scheme,
                "custom_port": url.explicit_port is not None,
                "subfolder": url.path not in ("", "/"),
            },
        },
        "conversations": {"configured": len(conversations)},
    }
    if entry.state is not ConfigEntryState.LOADED:
        return diagnostics

    data = entry.runtime_data
    account = data.account
    capabilities = account.capabilities
    diagnostics["connection"] = {
        "online": account.online,
        # False while Nextcloud has not answered since the setup.
        "account_loaded": capabilities is not None,
        "failed_checks": account.failed_checks,
        "last_error": account.last_error,
    }
    # Also without Nextcloud: receiving problems matter most then.
    subentries = [
        _messages(subentry, data.receivers.get(subentry.subentry_id))
        for subentry in conversations
    ]
    diagnostics["conversations"]["subentries"] = subentries
    if capabilities is None:
        return diagnostics
    diagnostics["server"] = _server(capabilities)
    try:
        rooms = await data.client.async_get_rooms()
    except NextcloudTalkError as err:
        diagnostics["conversations"]["error"] = err.translation_key
        return diagnostics
    by_token = {room.token: room for room in rooms}
    diagnostics["conversations"]["account_total"] = len(rooms)
    diagnostics["conversations"]["subentries"] = [
        {
            **_conversation(by_token.get(subentry.data[CONF_TOKEN]), capabilities),
            **messages,
        }
        for subentry, messages in zip(conversations, subentries, strict=True)
    ]
    return diagnostics


def _server(capabilities: TalkCapabilities) -> dict[str, Any]:
    """Versions and settings of Nextcloud and Talk."""
    return {
        "nextcloud_version": capabilities.nextcloud_version,
        "talk_version": capabilities.talk_version,
        "talk_supported": capabilities.is_supported,
        "max_length": capabilities.max_length,
        "attachments_allowed": capabilities.attachments_allowed,
        "conversation_subfolders": capabilities.conversation_subfolders,
        "features": {
            feature: capabilities.has_feature(feature) for feature in RELEVANT_FEATURES
        },
    }


def _messages(
    subentry: ConfigSubentry, receiver: ConversationReceiver | None
) -> dict[str, Any]:
    """What Home Assistant does with the messages, and how receiving goes."""
    result: dict[str, Any] = {
        "messages": subentry.data.get(CONF_MESSAGES, MESSAGES_SEND_ONLY),
        # Only whether they are set: a person entity can name someone.
        "assistant_chosen": CONF_ASSISTANT in subentry.data,
        "person_chosen": CONF_PERSON in subentry.data,
        "picture_ai_chosen": CONF_PICTURE_AI in subentry.data,
    }
    if receiver is not None:
        result["receiving"] = {
            "running": receiver.running,
            "last_error": receiver.last_error,
        }
    return result


def _conversation(room: Room | None, capabilities: TalkCapabilities) -> dict[str, Any]:
    """Kind and permissions of one configured conversation, without names."""
    if room is None:
        # Deleted in Nextcloud, or the account was removed from it.
        return {"found": False}
    room_type = room.room_type
    return {
        "found": True,
        "type": room_type.name.lower() if room_type is not None else room.type,
        "federated": room.is_federated,
        "archived": room.is_archived,
        "read_only": room.read_only,
        "lobby_state": room.lobby_state,
        "participant_type": room.participant_type,
        "permissions": room.permissions,
        "can_post": room.can_post,
        "can_react": room.can_react(capabilities),
    }
