"""Event entities of Nextcloud Talk: what comes in from a conversation.

Only conversations that receive messages get one; when a conversation goes
back to only sending, its entity is removed. The receiver (``receiver.py``)
does not depend on it, so a disabled event entity does not stop the bus
event or Assist. The recorder leaves out the message texts, which the state
history would otherwise keep for every chat message.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import DOMAIN as EVENT_DOMAIN
from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_FEDERATED, DOMAIN, EVENT_TYPES, SUBENTRY_TYPE_CONVERSATION
from .entity import conversation_device_info, conversation_unique_id
from .models import NextcloudTalkConfigEntry, receives_messages
from .receiver import event_signal

# Events come from the receiver; there is nothing to poll.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NextcloudTalkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one event entity per conversation that receives messages."""
    registry = er.async_get(hass)
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_TYPE_CONVERSATION:
            continue
        if subentry.data.get(CONF_FEDERATED, False) or not receives_messages(subentry):
            # Back to only sending: remove the entity, or it stays behind
            # as unavailable.
            if entity_id := registry.async_get_entity_id(
                EVENT_DOMAIN, DOMAIN, _unique_id(entry, subentry_id)
            ):
                registry.async_remove(entity_id)
            continue
        async_add_entities(
            [NextcloudTalkEventEntity(hass, entry, subentry)],
            config_subentry_id=subentry_id,
        )


def _unique_id(entry: NextcloudTalkConfigEntry, subentry_id: str) -> str:
    return f"{conversation_unique_id(entry, subentry_id)}_message"


class NextcloudTalkEventEntity(EventEntity):
    """Reports new messages and reactions in one conversation."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "message"
    _attr_event_types = list(EVENT_TYPES)
    _unrecorded_attributes = frozenset(
        {"message", "reply_to_message", "file_name", "media_content_id"}
    )

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NextcloudTalkConfigEntry,
        subentry: ConfigSubentry,
    ) -> None:
        """Set up the entity for ``subentry``."""
        self._signal = event_signal(entry.entry_id, subentry.subentry_id)
        self._attr_unique_id = _unique_id(entry, subentry.subentry_id)
        self._attr_device_info = conversation_device_info(hass, entry, subentry)

    async def async_added_to_hass(self) -> None:
        """Listen to the receiver of the conversation."""
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self._async_event)
        )

    @callback
    def _async_event(self, event_type: str, data: dict[str, Any]) -> None:
        # The type is the state attribute event_type already.
        self._trigger_event(
            event_type, {key: value for key, value in data.items() if key != "type"}
        )
        self.async_write_ha_state()
