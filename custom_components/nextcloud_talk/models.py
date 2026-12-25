"""Runtime data of a loaded entry and the HTTP session it talks through.

Kept apart from ``__init__.py`` so that the platforms, the actions and the
config flow can import the entry type without importing the setup module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .account import NextcloudTalkAccount
from .api import NextcloudTalkClient, TalkCapabilities, User
from .const import CONF_MESSAGES, MESSAGES_SEND_ONLY

if TYPE_CHECKING:
    from .receiver import ConversationReceiver


@dataclass(slots=True)
class NextcloudTalkData:
    """What a loaded config entry keeps in ``entry.runtime_data``.

    ``client`` is the one signed-in client of the account; ``account``
    knows whether Nextcloud answers and what it said about the account.
    ``receivers`` has one entry per conversation that receives messages,
    keyed by subentry ID.
    """

    client: NextcloudTalkClient
    account: NextcloudTalkAccount
    receivers: dict[str, ConversationReceiver] = field(default_factory=dict)

    @property
    def user(self) -> User | None:
        """The signed-in account; None until Nextcloud answered once."""
        return self.account.user

    @property
    def capabilities(self) -> TalkCapabilities | None:
        """What Talk can do; None until Nextcloud answered once."""
        return self.account.capabilities


type NextcloudTalkConfigEntry = ConfigEntry[NextcloudTalkData]


def receives_messages(subentry: ConfigSubentry) -> bool:
    """Whether Home Assistant listens to this conversation."""
    return bool(
        subentry.data.get(CONF_MESSAGES, MESSAGES_SEND_ONLY) != MESSAGES_SEND_ONLY
    )


@callback
def async_create_session(
    hass: HomeAssistant, verify_ssl: bool, *, auto_cleanup: bool = True
) -> aiohttp.ClientSession:
    """Return a session of our own that never stores cookies.

    Nextcloud opens a PHP session on every request and ignores Basic auth
    while a session cookie is signed in. Home Assistant's shared session
    keeps cookies for every integration (the WebDAV backup often talks to
    the same Nextcloud), so requests could run as another account.

    With ``auto_cleanup=False`` the caller has to ``detach()`` the session.
    """
    return async_create_clientsession(
        hass,
        verify_ssl=verify_ssl,
        auto_cleanup=auto_cleanup,
        cookie_jar=aiohttp.DummyCookieJar(),
    )
