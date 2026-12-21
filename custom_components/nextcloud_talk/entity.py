"""What the entities of one conversation share: their device and IDs.

Every conversation (subentry) has one device, linked to the account device.
Its notify entity sends; its event entity, when messages are received,
reports what comes in.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN, MANUFACTURER
from .models import NextcloudTalkConfigEntry


def conversation_unique_id(entry: NextcloudTalkConfigEntry, subentry_id: str) -> str:
    """Unique ID of the notify entity, and identifier of the device."""
    return f"{entry.entry_id}_{subentry_id}"


@callback
def conversation_device_info(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry, subentry: ConfigSubentry
) -> DeviceInfo:
    """Device of a conversation, named after it."""
    return DeviceInfo(
        identifiers={(DOMAIN, conversation_unique_id(entry, subentry.subentry_id))},
        name=subentry.title,
        entry_type=DeviceEntryType.SERVICE,
        manufacturer=MANUFACTURER,
        model="Talk conversation",
        via_device_id=dr.async_get_device_id_by_identifier(
            hass, (DOMAIN, entry.entry_id), config_entry_id=entry.entry_id
        ),
    )
