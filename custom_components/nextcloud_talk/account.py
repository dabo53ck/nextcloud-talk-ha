"""Connection state of one Nextcloud account, and its repair issues.

The entry loads even when Nextcloud does not answer during setup. Home
Assistant skips a notify action without any error when its entity is
missing or unavailable, so messages would be lost without notice. Instead,
every action asks Nextcloud directly; while it cannot be reached, the action
fails with an error that shows in the automation trace.

While Nextcloud cannot be reached, a check asks it once a minute, and from
the first failed check on a repair issue says so. A single failed request
(a short interruption) shows no issue. Conversations that Talk no longer
lists for the account get a repair issue that offers to remove them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_TOKEN
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

from .api import (
    TRANSIENT_ERRORS,
    NextcloudTalkAuthError,
    NextcloudTalkBruteForceError,
    NextcloudTalkClient,
    NextcloudTalkError,
    NextcloudTalkSSLError,
    NextcloudTalkUnavailableError,
    Room,
    TalkCapabilities,
    User,
)
from .const import (
    CONNECTION_CHECK_INTERVAL,
    DOMAIN,
    MANUFACTURER,
    SUBENTRY_TYPE_CONVERSATION,
)

if TYPE_CHECKING:
    from .models import NextcloudTalkConfigEntry

_LOGGER = logging.getLogger(__name__)

# Repair issue IDs. Home Assistant 2026.11 cannot link an issue to a
# subentry (config_subentry_id came in 2026.12), so the conversation issue
# carries the subentry in its ID and in its data.
ISSUE_UNREACHABLE: Final = "unreachable"
ISSUE_CONVERSATION_GONE: Final = "conversation_gone"


def conversation_issue_id(subentry_id: str) -> str:
    """ID of the repair issue about a conversation that is gone."""
    return f"{ISSUE_CONVERSATION_GONE}_{subentry_id}"


def _unreachable_key(err: NextcloudTalkError | None) -> str:
    """Translation key of the issue, by what keeps Nextcloud away."""
    if isinstance(err, NextcloudTalkSSLError):
        return "unreachable_certificate"
    if isinstance(err, NextcloudTalkBruteForceError):
        return "unreachable_blocked"
    return ISSUE_UNREACHABLE


class NextcloudTalkAccount:
    """The signed-in client of one entry, and whether Nextcloud answers.

    ``user`` and ``capabilities`` are None until Nextcloud answered once:
    the setup does not wait for it. ``rooms`` holds the conversations from
    the last time their list was read. Every request that may tell whether
    Nextcloud can be reached goes through ``async_request``.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NextcloudTalkConfigEntry,
        client: NextcloudTalkClient,
    ) -> None:
        """Start without account data; ``async_start`` reads it."""
        self._hass = hass
        self._entry = entry
        self.client = client
        self.user: User | None = None
        self.capabilities: TalkCapabilities | None = None
        self.rooms: dict[str, Room] = {}
        self._online = True
        self._failed_checks = 0
        self._last_error: NextcloudTalkError | None = None
        # One sign-in at a time: with a revoked app password, parallel
        # sign-ins would each count as a failed login.
        self._load_lock = asyncio.Lock()
        self._cancel_check: CALLBACK_TYPE | None = None
        self._stopped = False

    @property
    def online(self) -> bool:
        """Whether Nextcloud answered the last request."""
        return self._online

    @property
    def failed_checks(self) -> int:
        """Background checks that found no Nextcloud since the outage began."""
        return self._failed_checks

    @property
    def last_error(self) -> str | None:
        """Translation key of the error that started the outage, if any."""
        return None if self._last_error is None else self._last_error.translation_key

    @property
    def _unreachable_issue_id(self) -> str:
        return f"{ISSUE_UNREACHABLE}_{self._entry.entry_id}"

    # -- setup and unload ------------------------------------------------------

    async def async_start(self) -> None:
        """Read the account while the entry sets up.

        A rejected app password and a missing Talk stop the setup as
        before. Errors that usually go away by themselves leave the
        account offline, with the background check running.
        """
        self._async_forget_removed_conversations()
        self._async_register_device()
        try:
            await self._async_load()
        except TRANSIENT_ERRORS as err:
            self._async_lost(err)
            return
        except NextcloudTalkAuthError as err:
            ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key=err.translation_key,
                translation_placeholders=err.translation_placeholders,
            ) from err
        except NextcloudTalkUnavailableError as err:
            # Talk missing, switched off for the account or too old:
            # retrying does not help until someone changes Nextcloud.
            ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key=err.translation_key,
                translation_placeholders=err.translation_placeholders,
            ) from err
        except NextcloudTalkError as err:
            # An answer that is not from Nextcloud's API, for example a
            # page of a proxy while Nextcloud starts.
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key=err.translation_key,
                translation_placeholders=err.translation_placeholders,
            ) from err
        ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)
        await self.async_check_conversations()

    @callback
    def async_stop(self) -> None:
        """Stop the background check; the entry unloads.

        The unreachable issue stays: after a reload during the outage it
        would otherwise come back as new, even if it was ignored.
        """
        self._stopped = True
        self._async_cancel_check()

    # -- requests --------------------------------------------------------------

    async def async_ready(self) -> TalkCapabilities:
        """Return the capabilities; read the account first if still needed.

        Raises the error of the client when Nextcloud does not answer;
        nothing was sent then.
        """
        if (capabilities := self.capabilities) is not None:
            return capabilities
        async with self._load_lock:
            loaded = self.capabilities is None
            if loaded:
                await self.async_request(self._async_load())
        if loaded:
            await self.async_check_conversations()
        assert self.capabilities is not None
        return self.capabilities

    async def async_request[T](self, request: Awaitable[T]) -> T:
        """Await one request to Nextcloud and note what it says about the link.

        A rejected app password asks to sign in again: the client sends
        nothing more until then. Talk gone or switched off reloads the
        entry, so it shows the same error as a failed setup.
        """
        try:
            result = await request
        except TRANSIENT_ERRORS as err:
            self._async_lost(err)
            raise
        except NextcloudTalkError as err:
            self._async_answered()
            if isinstance(err, NextcloudTalkAuthError):
                self._entry.async_start_reauth(self._hass)
            elif isinstance(err, NextcloudTalkUnavailableError):
                self._hass.config_entries.async_schedule_reload(self._entry.entry_id)
            raise
        self._async_answered()
        return result

    async def _async_load(self) -> None:
        """Read account and capabilities, as the setup does."""
        user = await self.client.async_get_user()
        capabilities = await self.client.async_get_capabilities()
        self.user = user
        self.capabilities = capabilities
        self._async_register_device()

    @callback
    def _async_register_device(self) -> None:
        """Create or update the account device.

        The conversation devices link to it with via_device_id, so it has to
        exist before the platform sets them up, also without Nextcloud.
        The Talk version is only set once known, so an outage does not
        erase the one from before.
        """
        version: dict[str, Any] = {}
        if self.capabilities is not None:
            version["sw_version"] = self.capabilities.talk_version or None
        dr.async_get(self._hass).async_get_or_create(
            config_entry_id=self._entry.entry_id,
            identifiers={(DOMAIN, self._entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            name=self._entry.title,
            manufacturer=MANUFACTURER,
            model="Talk",
            configuration_url=self.client.base_url,
            **version,
        )

    # -- outage ----------------------------------------------------------------

    @callback
    def _async_lost(self, err: NextcloudTalkError) -> None:
        """Nextcloud did not answer: check again in a minute."""
        self._last_error = err
        if self._online:
            self._online = False
            _LOGGER.info(
                "Nextcloud of %s cannot be reached (%s); checking every %s seconds",
                self._entry.title,
                err,
                CONNECTION_CHECK_INTERVAL,
            )
        if isinstance(err, NextcloudTalkSSLError):
            # A rejected certificate rarely fixes itself, so the issue
            # shows at once instead of after the first check.
            self._async_create_unreachable_issue()
        self._async_schedule_check()

    @callback
    def _async_answered(self) -> None:
        """Nextcloud answered: the outage is over."""
        self._async_cancel_check()
        if self._online:
            return
        self._online = True
        self._failed_checks = 0
        self._last_error = None
        ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)
        _LOGGER.info("Nextcloud of %s can be reached again", self._entry.title)

    @callback
    def _async_create_unreachable_issue(self) -> None:
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._unreachable_issue_id,
            config_entry_id=self._entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=_unreachable_key(self._last_error),
            translation_placeholders={"title": self._entry.title},
        )

    @callback
    def _async_schedule_check(self) -> None:
        if self._stopped or self._cancel_check is not None:
            return
        self._cancel_check = async_call_later(
            self._hass,
            CONNECTION_CHECK_INTERVAL,
            HassJob(
                self._async_start_check,
                f"{DOMAIN} connection check",
                cancel_on_shutdown=True,
            ),
        )

    @callback
    def _async_cancel_check(self) -> None:
        if self._cancel_check is not None:
            self._cancel_check()
            self._cancel_check = None

    @callback
    def _async_start_check(self, _now: datetime) -> None:
        self._cancel_check = None
        # A background task of the entry ends when the entry unloads.
        self._entry.async_create_background_task(
            self._hass, self._async_check(), f"{DOMAIN} connection check"
        )

    async def _async_check(self) -> None:
        """Ask Nextcloud whether it is back, as a signed-in request.

        Signed in, so a revoked app password stops the checks at once
        instead of failing once a minute. Reads the account like the setup,
        so a message after the outage goes out without waiting.
        """
        async with self._load_lock:
            if self._online:
                return  # a message got through in the meantime
            try:
                await self.async_request(self._async_load())
            except TRANSIENT_ERRORS:
                self._failed_checks += 1
                self._async_create_unreachable_issue()
                return
            except NextcloudTalkError as err:
                _LOGGER.debug("Connection check of %s: %s", self._entry.title, err)
                return
        await self.async_check_conversations()

    # -- conversations ---------------------------------------------------------

    def _conversations(self) -> Iterable[ConfigSubentry]:
        return (
            subentry
            for subentry in self._entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_CONVERSATION
        )

    @callback
    def _async_forget_removed_conversations(self) -> None:
        """Delete the issues of conversations no longer in the entry.

        Removing a conversation reloads the entry, so this runs then, also
        while Nextcloud cannot be reached.
        """
        with ir.async_refresh_issues(
            self._hass,
            DOMAIN,
            issue_id_pattern=f"{ISSUE_CONVERSATION_GONE}_",
            config_entry_id=self._entry.entry_id,
        ) as refresh:
            refresh.async_keep(
                conversation_issue_id(subentry.subentry_id)
                for subentry in self._conversations()
            )

    async def async_check_conversations(self) -> bool:
        """Show a repair issue for every conversation Talk no longer lists.

        When the list cannot be read, the issues stay as they are. Returns
        whether it could be read.
        """
        try:
            await self.async_read_conversations()
        except NextcloudTalkError as err:
            if isinstance(err, NextcloudTalkAuthError):
                self._entry.async_start_reauth(self._hass)
            _LOGGER.debug(
                "Could not check the conversations of %s: %s", self._entry.title, err
            )
            return False
        return True

    async def async_read_conversations(self) -> None:
        """Read the account's conversations and update the repair issues.

        The account's list of conversations tells safely whether one is
        gone: asking for a single unknown conversation counts as a
        brute-force attempt. Raises the error of the client when the list
        cannot be read.
        """
        conversations = list(self._conversations())
        if not conversations:
            return
        rooms = await self.client.async_get_rooms()
        self.rooms = {room.token: room for room in rooms}
        tokens = set(self.rooms)
        # Issues not created again in the block are deleted at its end.
        with ir.async_refresh_issues(
            self._hass,
            DOMAIN,
            issue_id_pattern=f"{ISSUE_CONVERSATION_GONE}_",
            config_entry_id=self._entry.entry_id,
        ):
            for subentry in conversations:
                if subentry.data[CONF_TOKEN] not in tokens:
                    self._async_conversation_gone(subentry)

    @callback
    def _async_conversation_gone(self, subentry: ConfigSubentry) -> None:
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            conversation_issue_id(subentry.subentry_id),
            config_entry_id=self._entry.entry_id,
            data={
                "entry_id": self._entry.entry_id,
                "subentry_id": subentry.subentry_id,
            },
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_CONVERSATION_GONE,
            translation_placeholders={"name": subentry.title},
        )

    @callback
    def async_conversation_reachable(self, subentry_id: str) -> None:
        """A request to the conversation worked: it is not gone."""
        ir.async_delete_issue(self._hass, DOMAIN, conversation_issue_id(subentry_id))
