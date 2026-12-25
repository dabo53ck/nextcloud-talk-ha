"""The Nextcloud Talk integration.

One config entry per Nextcloud account that Home Assistant sends from.
Every conversation is a subentry with its own device and notify entity
(``notify.py``), so there is never a default target. Conversations that
receive messages also get a receiver (``receiver.py``) and an event entity
(``event.py``). The actions are registered once in ``async_setup``
(``services.py``), not per entry.
"""

from __future__ import annotations

import logging

import aiohttp
from homeassistant.const import CONF_URL, CONF_USERNAME, CONF_VERIFY_SSL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .account import NextcloudTalkAccount
from .api import NextcloudTalkClient, NextcloudTalkError
from .const import (
    CONF_APP_PASSWORD,
    CONF_APP_PASSWORD_CREATED,
    CONF_FEDERATED,
    CONF_USER_ID,
    DOMAIN,
    SUBENTRY_TYPE_CONVERSATION,
)
from .models import (
    NextcloudTalkConfigEntry,
    NextcloudTalkData,
    async_create_session,
    receives_messages,
)
from .pictures import async_forget_pictures
from .receiver import ConversationReceiver
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.EVENT, Platform.NOTIFY]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, once for all accounts."""
    async_setup_services(hass)
    return True


def _client(
    entry: NextcloudTalkConfigEntry, session: aiohttp.ClientSession
) -> NextcloudTalkClient:
    """Build the signed-in client from the entry data."""
    return NextcloudTalkClient(
        session,
        entry.data[CONF_URL],
        entry.data[CONF_USERNAME],
        entry.data[CONF_APP_PASSWORD],
        entry.data[CONF_USER_ID],
    )


async def async_migrate_entry(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> bool:
    """Bring the entry data up to the current version.

    Version 1.2: older entries marked an app password from the browser
    sign-in as made by Home Assistant, so removing the entry would have
    deleted it. The browser may hand back an app password that is also
    used elsewhere, and a 1.1 entry cannot tell which kind it holds, so
    all of them now keep their password.

    Home Assistant itself refuses entries of a newer major version.
    """
    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_APP_PASSWORD_CREATED: False},
            minor_version=2,
        )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> None:
    """Read the account, then set up the entities of every conversation.

    Without an answer from Nextcloud the entry loads anyway
    (``account.py``): its entities stay available and the actions report
    the outage, instead of Home Assistant skipping them without notice.
    Receivers start once the entities exist; they wait for Nextcloud on
    their own.
    """
    # Created inside the setup, the session is detached again when the
    # entry unloads or the setup fails.
    client = _client(entry, async_create_session(hass, entry.data[CONF_VERIFY_SSL]))
    account = NextcloudTalkAccount(hass, entry, client)
    entry.async_on_unload(account.async_stop)
    await account.async_start()
    entry.runtime_data = NextcloudTalkData(client=client, account=account)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    for subentry_id, subentry in entry.subentries.items():
        if (
            subentry.subentry_type != SUBENTRY_TYPE_CONVERSATION
            # Waiting for messages would go through the other server.
            or subentry.data.get(CONF_FEDERATED, False)
            or not receives_messages(subentry)
        ):
            continue
        receiver = ConversationReceiver(hass, entry, account, subentry)
        entry.runtime_data.receivers[subentry_id] = receiver
        receiver.async_start()


async def _async_update_listener(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> None:
    """Reload after a change to the entry or to one of its conversations.

    Adding, removing or renaming a subentry only saves the entry; without a
    reload the notify platform would not add or drop the entity.

    Every saved change reloads, so state that changes while running (such
    as the ID of the last message read) belongs in ``runtime_data``, never
    in the entry or subentry data.
    """
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> None:
    """Unload the entities; receivers and the session go with the entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: NextcloudTalkConfigEntry
) -> None:
    """Delete the app password Home Assistant made for this entry.

    That is only the one made in place of a typed-in account password. An
    app password typed in by hand or handed back by the browser sign-in
    may also be used by something else, so it stays. Deleting is the last
    request ever made with the password, so a failure is only logged.
    """
    async_forget_pictures(hass, entry.entry_id)
    if not entry.data.get(CONF_APP_PASSWORD_CREATED):
        return
    # The entry is already unloaded here, so its session is gone.
    session = async_create_session(
        hass, entry.data[CONF_VERIFY_SSL], auto_cleanup=False
    )
    try:
        await _client(entry, session).async_revoke_app_password()
    except NextcloudTalkError as err:
        _LOGGER.warning(
            "Could not delete the app password of Home Assistant in Nextcloud "
            "(%s); remove it under Settings → Security",
            err,
        )
    finally:
        session.detach()
