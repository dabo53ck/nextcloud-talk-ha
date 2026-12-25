"""Config flow for Nextcloud Talk.

Signing in normally happens in the browser (Nextcloud Login Flow v2): Home
Assistant opens Nextcloud's sign-in page, asks Nextcloud in the background
until the person allows access, and receives an app password made for it.
Typing in an app password stays possible in a collapsed section, for
servers where the browser sign-in does not work.

Conversations are subentries: either a one-to-one chat with a person that
the flow starts itself, or a conversation the account is already part of.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, override

import aiohttp
import probatio as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    SubentryFlowContext,
    SubentryFlowResult,
)
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    CONF_TOKEN,
    CONF_URL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow, section
from homeassistant.helpers.selector import (
    AssistPipelineSelector,
    AssistPipelineSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations
from yarl import URL

from .api import (
    TRANSIENT_ERRORS,
    LoginCredentials,
    LoginFlow,
    NextcloudTalkAuthError,
    NextcloudTalkBruteForceError,
    NextcloudTalkClient,
    NextcloudTalkConnectionError,
    NextcloudTalkError,
    NextcloudTalkForbiddenError,
    NextcloudTalkInvalidResponseError,
    NextcloudTalkMaintenanceError,
    NextcloudTalkNoHttpsError,
    NextcloudTalkNotFoundError,
    NextcloudTalkNotNextcloudError,
    NextcloudTalkRedirectError,
    NextcloudTalkServerError,
    NextcloudTalkSSLError,
    NextcloudTalkTimeoutError,
    NextcloudTalkUnavailableError,
    Room,
    RoomType,
    User,
    UserMatch,
    async_get_server_status,
    async_poll_login_flow,
    async_start_login_flow,
)
from .assist import assist_available
from .const import (
    CONF_APP_PASSWORD,
    CONF_APP_PASSWORD_CREATED,
    CONF_ASSISTANT,
    CONF_FEDERATED,
    CONF_MESSAGES,
    CONF_PERSON,
    CONF_PICTURE_AI,
    CONF_USER_ID,
    DOMAIN,
    LOGIN_FLOW_TIMEOUT,
    LOGIN_POLL_INTERVAL,
    MESSAGES_ASSIST,
    MESSAGES_EVENTS,
    MESSAGES_SEND_ONLY,
    SECTION_MANUAL,
    SUBENTRY_TYPE_CONVERSATION,
)
from .models import NextcloudTalkConfigEntry, async_create_session

_LOGGER = logging.getLogger(__name__)

CONF_CONVERSATION = "conversation"
CONF_PICK_PERSON = "person"
CONF_SEARCH = "search"

# What the assistant picker sends for "Preferred" in some frontend versions.
_PREFERRED_PIPELINE = frozenset({"", "preferred"})

# AI Task entities that take attachments, for the list of the picture AI.
_SUPPORTS_ATTACHMENTS = "ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS"

# Labels for the kind of conversation in the list, translated under
# selector.conversation_kind (Talk's room types plus "on another server").
CONVERSATION_KINDS = ("one_to_one", "group", "public", "federated", "other")

# Conversations Talk makes for a purpose (objectType, Talk docs/constants.md).
# Talk deletes calendar event, instant meeting, phone and classified call
# conversations after a while; breakout rooms, the sample conversation and
# the chats about a file or a video verification are no place for messages
# from Home Assistant either.
TEMPORARY_OBJECT_TYPES = frozenset(
    {
        "classified",
        "event",
        "file",
        "instant_meeting",
        "phone_temporary",
        "room",
        "sample",
        "share:password",
    }
)

_MANUAL_SECTION = section(
    vol.Schema(
        {
            vol.Optional(CONF_USERNAME): TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
            ),
            vol.Optional(CONF_APP_PASSWORD): TextSelector(
                TextSelectorConfig(
                    type=TextSelectorType.PASSWORD, autocomplete="current-password"
                )
            ),
        }
    ),
    {"collapsed": True},
)

_URL_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.URL, autocomplete="url")
)

# No default on the section key: the frontend would then take an empty
# dict as the section data and drop what is suggested inside it.
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): _URL_SELECTOR,
        vol.Required(CONF_VERIFY_SSL, default=True): bool,
        vol.Optional(SECTION_MANUAL): _MANUAL_SECTION,
    }
)

REAUTH_SCHEMA = vol.Schema({vol.Optional(SECTION_MANUAL): _MANUAL_SECTION})

RECONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): _URL_SELECTOR,
        vol.Required(CONF_VERIFY_SSL): bool,
    }
)

SEARCH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SEARCH): TextSelector(
            TextSelectorConfig(type=TextSelectorType.SEARCH)
        )
    }
)


def _error_key(err: NextcloudTalkError) -> str:
    """Key under ``config.error`` for an error of the API client."""
    # Order matters: subclasses before their parents.
    if isinstance(err, NextcloudTalkUnavailableError):
        return err.translation_key  # talk_missing, talk_disabled, talk_too_old
    if isinstance(err, NextcloudTalkAuthError):
        return "invalid_auth"
    if isinstance(err, NextcloudTalkBruteForceError):
        return "brute_force"
    if isinstance(err, NextcloudTalkNoHttpsError):
        return "no_https"
    if isinstance(err, NextcloudTalkSSLError):
        return "ssl_error"
    if isinstance(err, NextcloudTalkTimeoutError):
        return "timeout"
    if isinstance(err, NextcloudTalkConnectionError):
        return "cannot_connect"
    if isinstance(err, NextcloudTalkMaintenanceError):
        return "maintenance"
    if isinstance(err, NextcloudTalkServerError):
        return "server_error"
    if isinstance(err, NextcloudTalkRedirectError):
        return "redirected_elsewhere"
    if isinstance(err, NextcloudTalkNotNextcloudError):
        return "not_nextcloud"
    if isinstance(err, NextcloudTalkInvalidResponseError):
        return "invalid_response"
    return "unknown"


def _entry_title(display_name: str, url: str) -> str:
    """Default title of an entry, e.g. "Home Assistant (cloud.example.com)".

    A port other than the default one is part of it, so two Nextcloud
    servers on one host get different titles.
    """
    parsed = URL(url)
    host = parsed.host or url
    if not parsed.is_default_port():
        if ":" in host:  # IPv6
            host = f"[{host}]"
        host = f"{host}:{parsed.port}"
    return f"{display_name} ({host})"


class NextcloudTalkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Connect Home Assistant to one Nextcloud account."""

    VERSION = 1
    # 2: app_password_created is no longer set by the browser sign-in.
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Start with nothing signed in."""
        super().__init__()
        self._url = ""
        self._verify_ssl = True
        self._user_input: dict[str, Any] = {}
        # One session per certificate setting, detached when the flow ends.
        self._sessions: dict[bool, aiohttp.ClientSession] = {}
        self._login: LoginFlow | None = None
        self._login_deadline = 0.0
        self._login_lock = asyncio.Lock()
        self._poll_task: asyncio.Task[None] | None = None
        self._credentials: LoginCredentials | None = None
        self._login_error: str | None = None
        # Client holding the app password made for this flow in place of a
        # typed-in account password, while no entry stores it; it is deleted
        # again if the flow ends without one. Passwords from the browser
        # sign-in are never deleted: the alternative sign-in there hands back
        # an app password that already exists and may be in use elsewhere,
        # and Home Assistant cannot tell the two apart.
        self._unused: NextcloudTalkClient | None = None
        self._user: User | None = None
        self._data: dict[str, Any] = {}

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Conversations are added as subentries."""
        return {SUBENTRY_TYPE_CONVERSATION: ConversationFlowHandler}

    # -- session and clean-up ---------------------------------------------

    def _session(self) -> aiohttp.ClientSession:
        """The flow's own session for the current certificate setting."""
        if (session := self._sessions.get(self._verify_ssl)) is None:
            session = async_create_session(
                self.hass, self._verify_ssl, auto_cleanup=False
            )
            self._sessions[self._verify_ssl] = session
        return session

    @callback
    @override
    def async_remove(self) -> None:
        """Stop the sign-in and clean up when the flow ends or is closed."""
        self._async_stop_polling()
        sessions = list(self._sessions.values())
        self._sessions.clear()
        if self._unused is None:
            for session in sessions:
                session.detach()
            return

        async def _async_clean_up() -> None:
            try:
                await self._async_discard_login()
            finally:
                for session in sessions:
                    session.detach()

        self.hass.async_create_background_task(
            _async_clean_up(), "Nextcloud Talk: delete unused app password"
        )

    def _mark_unused(self, login_name: str, app_password: str) -> None:
        """Remember the app password made for this flow."""
        self._unused = NextcloudTalkClient(
            self._session(), self._url, login_name, app_password
        )

    async def _async_discard_login(self) -> None:
        """Delete the app password made for this flow if no entry got it.

        Otherwise every cancelled attempt would leave a password called
        "Home Assistant (Nextcloud Talk HA)" behind in the account's security
        settings.
        """
        client, self._unused = self._unused, None
        if client is None:
            return
        try:
            await client.async_revoke_app_password()
        except NextcloudTalkError as err:
            _LOGGER.debug("Could not delete the unused app password: %s", err)

    # -- first setup ---------------------------------------------------------

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the address of Nextcloud."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=USER_SCHEMA)
        self._user_input = user_input
        self._verify_ssl = user_input[CONF_VERIFY_SSL]
        placeholders: dict[str, str] = {}
        if errors := await self._async_check_server(user_input[CONF_URL], placeholders):
            return self._async_show_start_form(errors, placeholders)
        return await self._async_sign_in(user_input.get(SECTION_MANUAL) or {})

    async def _async_check_server(
        self, url: str, placeholders: dict[str, str]
    ) -> dict[str, str]:
        """Find Nextcloud at ``url``; return form errors, if any.

        Fills ``placeholders`` for the error text where it needs some.
        """
        try:
            status = await async_get_server_status(self._session(), url)
        except ValueError:
            return {CONF_URL: "invalid_url"}
        except NextcloudTalkError as err:
            if isinstance(err, NextcloudTalkRedirectError):
                # The person decides whether that is their Nextcloud.
                placeholders["url"] = err.target
            return {"base": _error_key(err)}
        except Exception:
            _LOGGER.exception("Unexpected error while checking the address")
            return {"base": "unknown"}
        if not status.installed:
            return {"base": "not_installed"}
        if status.maintenance or status.needs_db_upgrade:
            return {"base": "maintenance"}
        # The address after redirects (for example http changed to https).
        self._url = status.base_url
        return {}

    @callback
    def _async_show_start_form(
        self,
        errors: dict[str, str],
        placeholders: Mapping[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Show the form a sign-in starts from again, with errors."""
        if self.source == SOURCE_REAUTH:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=self.add_suggested_values_to_schema(
                    REAUTH_SCHEMA, self._user_input
                ),
                errors=errors,
                description_placeholders=placeholders,
            )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, self._user_input
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_sign_in(self, manual: Mapping[str, Any]) -> ConfigFlowResult:
        """Use the typed-in app password, or else sign in in the browser."""
        login_name = str(manual.get(CONF_USERNAME) or "").strip()
        app_password = str(manual.get(CONF_APP_PASSWORD) or "").strip()
        if login_name and app_password:
            return await self._async_check_account(
                login_name, app_password, from_browser=False
            )
        if login_name or app_password:
            # Errors inside a section are only shown under the section key.
            return self._async_show_start_form({SECTION_MANUAL: "manual_incomplete"})
        return await self._async_start_login()

    # -- browser sign-in -----------------------------------------------------

    async def _async_start_login(self) -> ConfigFlowResult:
        """Start Nextcloud's browser sign-in and wait for it."""
        await self._async_reset_login()
        try:
            self._login = await async_start_login_flow(self._session(), self._url)
        except NextcloudTalkError as err:
            key = (
                _error_key(err) if isinstance(err, TRANSIENT_ERRORS) else "login_failed"
            )
            return self._async_show_start_form({"base": key})
        self._login_deadline = self.hass.loop.time() + LOGIN_FLOW_TIMEOUT
        return await self.async_step_login()

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait while the person signs in to Nextcloud in the browser.

        Runs again whenever the frontend fetches the flow (for example when
        the person comes back to Home Assistant) and when the background
        poll has a result.
        """
        # An external step may only lead to itself or to "external done".
        assert self._login is not None
        if not self._login_finished:
            if self._poll_task is None:
                self._poll_task = self.hass.async_create_background_task(
                    self._async_poll_login(), "Nextcloud Talk browser sign-in"
                )
            else:
                # Back from the browser: ask right away, not at the next poll.
                await self._async_poll_once()
        if self._login_finished:
            self._async_stop_polling()
            return self.async_external_step_done(next_step_id="check")
        # The link in the text helps when the browser blocked the new tab or
        # is signed in to the wrong account (open it in a private window).
        return self.async_external_step(
            step_id="login",
            url=self._login.login_url,
            description_placeholders={"login_url": self._login.login_url},
        )

    @property
    def _login_finished(self) -> bool:
        """The sign-in has credentials or has failed for good."""
        return self._credentials is not None or self._login_error is not None

    async def _async_poll_once(self) -> None:
        """Ask Nextcloud once whether access was allowed.

        Nextcloud hands out the credentials only once, so the background
        poll and a poll from the step must never run at the same time.
        """
        async with self._login_lock:
            if self._login_finished or self._login is None:
                return
            if self.hass.loop.time() >= self._login_deadline:
                self._login_error = "login_timeout"
                return
            try:
                credentials = await async_poll_login_flow(
                    self._session(), self._url, self._login.poll_token
                )
            except TRANSIENT_ERRORS as err:
                # A short network problem should not end the sign-in.
                _LOGGER.debug("Browser sign-in: no answer this time: %s", err)
                return
            except NextcloudTalkError as err:
                _LOGGER.debug("Browser sign-in failed: %s", err)
                self._login_error = "login_failed"
                return
            except Exception:
                # Ends the sign-in with an error on the form; otherwise the
                # background poll would die and leave the dialog waiting.
                _LOGGER.exception("Unexpected error during the browser sign-in")
                self._login_error = "unknown"
                return
            if credentials is not None:
                self._credentials = credentials

    async def _async_poll_login(self) -> None:
        """Poll until access is allowed, it fails or time runs out."""
        try:
            while self._login is not None and not self._login_finished:
                await asyncio.sleep(LOGIN_POLL_INTERVAL)
                await self._async_poll_once()
        finally:
            if self._poll_task is asyncio.current_task():
                self._poll_task = None
        # A task of its own: the step stops polling and must not cancel the
        # task it is running in.
        self.hass.async_create_task(self._async_advance_flow())

    async def _async_advance_flow(self) -> None:
        """Move the flow on from the browser step once there is a result."""
        if self.cur_step is None or self.cur_step["type"] is not (
            FlowResultType.EXTERNAL_STEP
        ):
            return
        with suppress(UnknownFlow):
            await self.hass.config_entries.flow.async_configure(self.flow_id)

    @callback
    def _async_stop_polling(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def _async_reset_login(self) -> None:
        """Forget an earlier browser sign-in before a new attempt."""
        self._async_stop_polling()
        await self._async_discard_login()
        self._login = None
        self._credentials = None
        self._login_error = None

    async def async_step_check(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check the account the browser sign-in returned."""
        credentials, error = self._credentials, self._login_error
        self._login = None
        self._credentials = None
        self._login_error = None
        if credentials is None:
            return self._async_show_start_form({"base": error or "login_failed"})
        return await self._async_check_account(
            credentials.login_name, credentials.app_password, from_browser=True
        )

    # -- account check -------------------------------------------------------

    async def _async_check_account(
        self, login_name: str, app_password: str, *, from_browser: bool
    ) -> ConfigFlowResult:
        """Sign in, read account and Talk, then continue by flow source."""
        client = NextcloudTalkClient(
            self._session(), self._url, login_name, app_password
        )
        try:
            user = await client.async_get_user()
            await client.async_get_capabilities()
        except NextcloudTalkError as err:
            return await self._async_account_error(err, from_browser=from_browser)
        except Exception:
            _LOGGER.exception("Unexpected error while checking the account")
            await self._async_discard_login()
            return self._async_show_start_form({"base": "unknown"})

        data = {
            CONF_URL: self._url,
            CONF_VERIFY_SSL: self._verify_ssl,
            CONF_USERNAME: login_name,
            CONF_APP_PASSWORD: app_password,
            CONF_USER_ID: user.id,
            # Only an app password Home Assistant made itself is deleted
            # when the entry is removed (_async_own_app_password).
            CONF_APP_PASSWORD_CREATED: False,
        }
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if user.id != entry.data[CONF_USER_ID]:
                await self._async_discard_login()
                # Show the form again: Home Assistant drops its repair
                # message when a reauth flow ends and starts a new reauth
                # only during the next setup, so ending here would leave no
                # way to sign in. The other account's password is not
                # suggested again.
                self._forget_manual_input()
                return self._async_show_start_form(
                    {"base": "wrong_account"},
                    {"user_id": entry.data[CONF_USER_ID]},
                )
        elif self._is_configured(self._url, user.id):
            await self._async_discard_login()
            return self.async_abort(reason="already_configured")

        if not from_browser:
            # Only now, so a wrong or known account gets no new password.
            try:
                await self._async_own_app_password(client, data)
            except NextcloudTalkError as err:
                return await self._async_account_error(err, from_browser=False)
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            return self._async_finish_update(entry, {**entry.data, **data})
        self._user = user
        self._data = data
        return await self.async_step_confirm()

    async def _async_own_app_password(
        self, client: NextcloudTalkClient, data: dict[str, Any]
    ) -> None:
        """Swap a typed-in account password for an app password of our own.

        Home Assistant then never stores the account password, and the app
        password is named after the integration in Nextcloud, so it can be
        found and deleted there. Nextcloud refuses (None) when the typed-in
        password is an app password already; that one is kept.
        """
        app_password = await client.async_create_app_password()
        if app_password is None:
            return
        self._mark_unused(data[CONF_USERNAME], app_password)
        data[CONF_APP_PASSWORD] = app_password
        data[CONF_APP_PASSWORD_CREATED] = True

    async def _async_account_error(
        self, err: NextcloudTalkError, *, from_browser: bool
    ) -> ConfigFlowResult:
        """Show the start form again with the error of the account check."""
        await self._async_discard_login()
        placeholders: dict[str, str] = {}
        if isinstance(err, NextcloudTalkUnavailableError):
            placeholders["talk_version"] = err.talk_version or "?"
        # A wrong typed-in password is shown at the section it came from.
        field = (
            SECTION_MANUAL
            if isinstance(err, NextcloudTalkAuthError) and not from_browser
            else "base"
        )
        return self._async_show_start_form({field: _error_key(err)}, placeholders)

    def _is_configured(
        self, url: str, user_id: str, *, except_entry: str | None = None
    ) -> bool:
        """Whether an entry already sends from this account on this server.

        No unique ID: the only stable value is URL plus user ID, and Home
        Assistant advises against unique IDs built from an address.
        """
        return any(
            entry.entry_id != except_entry
            and entry.data.get(CONF_URL) == url
            and entry.data.get(CONF_USER_ID) == user_id
            for entry in self._async_current_entries(include_ignore=False)
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show which account was signed in, with a way back if it is wrong.

        A browser that is signed in to Nextcloud already grants access for
        that account, often the person's own one.
        """
        assert self._user is not None
        return self.async_show_menu(
            step_id="confirm",
            menu_options=["use_account", "other_account"],
            description_placeholders={
                "display_name": self._user.display_name,
                "user_id": self._user.id,
                "host": URL(self._url).host or self._url,
            },
        )

    async def async_step_use_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the entry for the account that was signed in."""
        assert self._user is not None
        # Another flow may have finished the same account in the meantime.
        if self._is_configured(self._url, self._user.id):
            await self._async_discard_login()
            return self.async_abort(reason="already_configured")
        self._unused = None
        return self.async_create_entry(
            title=_entry_title(self._user.display_name, self._url), data=self._data
        )

    @override
    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go straight on to adding the first conversation.

        Without one the account has nowhere to send to, so the dialog opens
        right away. If no conversation can be added yet (the subentry flow
        ends at once, for example while Nextcloud cannot be reached), the
        setup just ends.
        """
        try:
            subentry = await self.hass.config_entries.subentries.async_init(
                (result["result"].entry_id, SUBENTRY_TYPE_CONVERSATION),
                context=SubentryFlowContext(source=SOURCE_USER),
            )
        except Exception:
            _LOGGER.exception("Could not open the dialog to add a conversation")
            return result
        if subentry["type"] is not FlowResultType.ABORT:
            result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, subentry["flow_id"])
        return result

    async def async_step_other_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go back to the start form and forget the account.

        An app password made in place of a typed-in account password is
        deleted again; one from the browser sign-in stays (see _unused). The
        typed-in login name and password are not suggested again: they
        belong to the wrong account.
        """
        await self._async_discard_login()
        self._user = None
        self._data = {}
        self._forget_manual_input()
        return self._async_show_start_form({})

    @callback
    def _forget_manual_input(self) -> None:
        """Stop suggesting the typed-in login name and password."""
        self._user_input = {
            key: value
            for key, value in self._user_input.items()
            if key != SECTION_MANUAL
        }

    # -- reauthentication ----------------------------------------------------

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Nextcloud rejected the app password: sign in again."""
        self._url = entry_data[CONF_URL]
        self._verify_ssl = entry_data[CONF_VERIFY_SSL]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start the new sign-in when the person is ready."""
        if user_input is None:
            return self._async_show_start_form({})
        self._user_input = user_input
        return await self._async_sign_in(user_input.get(SECTION_MANUAL) or {})

    # -- reconfigure ---------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or the certificate check of the server."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            self._verify_ssl = user_input[CONF_VERIFY_SSL]
            errors = await self._async_check_server(user_input[CONF_URL], placeholders)
        if user_input is not None and not errors:
            client = NextcloudTalkClient(
                self._session(),
                self._url,
                entry.data[CONF_USERNAME],
                entry.data[CONF_APP_PASSWORD],
            )
            try:
                user = await client.async_get_user()
                await client.async_get_capabilities()
            except NextcloudTalkAuthError:
                errors["base"] = "reconfigure_auth"
            except NextcloudTalkError as err:
                errors["base"] = _error_key(err)
                if isinstance(err, NextcloudTalkUnavailableError):
                    placeholders["talk_version"] = err.talk_version or "?"
            except Exception:
                _LOGGER.exception("Unexpected error while checking the account")
                errors["base"] = "unknown"
            else:
                if user.id != entry.data[CONF_USER_ID]:
                    return self.async_abort(
                        reason="wrong_account",
                        description_placeholders={"user_id": entry.data[CONF_USER_ID]},
                    )
                if self._is_configured(self._url, user.id, except_entry=entry.entry_id):
                    return self.async_abort(reason="already_configured")
                # Keep a title the person gave the entry; follow the host
                # only while it is still the generated one.
                title = entry.title
                if title == _entry_title(user.display_name, entry.data[CONF_URL]):
                    title = _entry_title(user.display_name, self._url)
                return self._async_finish_update(
                    entry,
                    {
                        **entry.data,
                        CONF_URL: self._url,
                        CONF_VERIFY_SSL: self._verify_ssl,
                    },
                    title=title,
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                RECONFIGURE_SCHEMA,
                user_input
                or {
                    CONF_URL: entry.data[CONF_URL],
                    CONF_VERIFY_SSL: entry.data[CONF_VERIFY_SSL],
                },
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    @callback
    def _async_finish_update(
        self,
        entry: ConfigEntry,
        data: Mapping[str, Any],
        *,
        title: str | None = None,
    ) -> ConfigFlowResult:
        """Store new data and make sure the entry runs with it.

        A loaded entry has the update listener, which reloads it on any
        change; async_update_reload_and_abort would reload it a second time
        and logs a warning for that. After a failed setup (for example the
        rejected password that started this reauth) Home Assistant has
        removed the listener, so the entry is reloaded here.

        ``title`` None keeps the title of the entry.
        """
        self._unused = None
        title = entry.title if title is None else title
        # Named on purpose: without a reason Home Assistant shows its own
        # generic text instead of the integration's.
        reason = (
            "reconfigure_successful"
            if self.source == SOURCE_RECONFIGURE
            else "reauth_successful"
        )
        if not entry.update_listeners:
            return self.async_update_reload_and_abort(
                entry, data=data, title=title, reason=reason
            )
        if dict(entry.data) == dict(data) and title == entry.title:
            # Nothing changed, so the listener stays quiet. The running
            # client has stopped after the rejected password, though.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_update_and_abort(entry, data=data, title=title, reason=reason)


class ConversationFlowHandler(ConfigSubentryFlow):
    """Add a conversation that gets its own notify entity."""

    def __init__(self) -> None:
        """Start without lists; they are read when needed."""
        super().__init__()
        self._rooms: dict[str, Room] = {}
        self._people: dict[str, UserMatch] = {}
        self._room: Room | None = None
        self._data: dict[str, Any] = {}

    @property
    def _entry(self) -> NextcloudTalkConfigEntry:
        entry: NextcloudTalkConfigEntry = self._get_entry()
        return entry

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose between a new one-to-one chat and a conversation that exists.

        The one-to-one chat comes first: a new account for Home Assistant is
        in no group chat yet. Choosing a conversation is only offered when
        there is one to choose, so the list is never empty.

        The entry also loads while Nextcloud cannot be reached (account.py),
        so the conversations are read here. If that fails, the flow ends with
        a text that says what to do.
        """
        # Both ways need the signed-in client of the loaded entry.
        if self._entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        try:
            rooms = await self._entry.runtime_data.client.async_get_rooms()
        except NextcloudTalkError as err:
            return self._async_abort_for(err)
        added = {subentry.unique_id for subentry in self._entry.subentries.values()}
        self._rooms = {
            room.token: room
            for room in sorted(rooms, key=lambda room: room.display_name.casefold())
            if _can_add(room) and room.token not in added
        }
        if not self._rooms:
            return await self.async_step_person_only()
        return self.async_show_menu(
            step_id="user", menu_options=["person", "conversation"]
        )

    async def async_step_person_only(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The menu without a list: there is no conversation to choose yet.

        It is a step of its own so that its text can say how to add a group
        chat.
        """
        return self.async_show_menu(step_id="person_only", menu_options=["person"])

    @callback
    def _async_abort_for(self, err: NextcloudTalkError) -> SubentryFlowResult:
        """End the flow on an error that the person cannot fix here."""
        if isinstance(err, NextcloudTalkAuthError):
            self._entry.async_start_reauth(self.hass)
            return self.async_abort(reason="auth_failed")
        if isinstance(err, TRANSIENT_ERRORS):
            return self.async_abort(reason="cannot_connect")
        return self.async_abort(reason=_subentry_error(err))

    async def async_step_conversation(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick one of the conversations the menu step has read."""
        if user_input is not None and (
            room := self._rooms.get(user_input[CONF_CONVERSATION])
        ):
            return await self._async_chosen(room)
        kinds = await self._async_kind_labels()
        options = [
            SelectOptionDict(
                value=room.token, label=f"{room.display_name} ({kinds[_kind(room)]})"
            )
            for room in self._rooms.values()
        ]
        return self.async_show_form(
            step_id="conversation",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CONVERSATION): SelectSelector(
                        SelectSelectorConfig(options=options)
                    )
                }
            ),
        )

    async def _async_kind_labels(self) -> dict[str, str]:
        """Translated kinds of conversation, in the server's language."""
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "selector", [DOMAIN]
        )
        prefix = f"component.{DOMAIN}.selector.conversation_kind.options."
        return {
            kind: translations.get(prefix + kind, kind) for kind in CONVERSATION_KINDS
        }

    async def async_step_person(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Search for the person to start a one-to-one chat with."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                people = await self._entry.runtime_data.client.async_search_users(
                    user_input[CONF_SEARCH]
                )
            except NextcloudTalkError as err:
                if isinstance(err, NextcloudTalkAuthError):
                    return self._async_abort_for(err)
                errors["base"] = _subentry_error(err)
            else:
                if people:
                    self._people = {person.id: person for person in people}
                    return await self.async_step_pick_person()
                errors["base"] = "nobody_found"
        return self.async_show_form(
            step_id="person",
            data_schema=self.add_suggested_values_to_schema(SEARCH_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_pick_person(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick one of the people found and open the one-to-one chat."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                room = await self._entry.runtime_data.client.async_create_one_to_one(
                    user_input[CONF_PICK_PERSON]
                )
            except NextcloudTalkAuthError as err:
                return self._async_abort_for(err)
            except NextcloudTalkNotFoundError:
                errors["base"] = "person_not_found"
            except NextcloudTalkForbiddenError:
                errors["base"] = "chat_not_allowed"
            except NextcloudTalkError as err:
                errors["base"] = _subentry_error(err)
            else:
                # Talk returns the chat that exists if there is one; if it
                # is already added, Home Assistant aborts on the unique ID.
                return await self._async_chosen(room)
        options = [
            SelectOptionDict(value=person.id, label=_person_label(person))
            for person in self._people.values()
        ]
        return self.async_show_form(
            step_id="pick_person",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PICK_PERSON): SelectSelector(
                        SelectSelectorConfig(options=options)
                    )
                }
            ),
            errors=errors,
        )

    # -- what Home Assistant does with messages in the conversation ----------

    async def _async_chosen(self, room: Room) -> SubentryFlowResult:
        """Ask next what Home Assistant does with the messages.

        Conversations on another server only send: Home Assistant gets no
        messages from them.
        """
        # Checked before the questions, so nobody answers them for a
        # conversation that is already added.
        if any(
            subentry.unique_id == room.token
            for subentry in self._entry.subentries.values()
        ):
            return self.async_abort(reason="already_configured")
        self._room = room
        self._data = _subentry_data(room)
        if room.is_federated:
            return self._async_finish()
        return await self.async_step_messages()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change what Home Assistant does with messages in a conversation."""
        subentry = self._get_reconfigure_subentry()
        if subentry.data.get(CONF_FEDERATED, False):
            return self.async_abort(reason="federated_send_only")
        if self._entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        try:
            rooms = await self._entry.runtime_data.client.async_get_rooms()
        except NextcloudTalkError as err:
            return self._async_abort_for(err)
        token = subentry.data[CONF_TOKEN]
        room = next((room for room in rooms if room.token == token), None)
        if room is None:
            return self.async_abort(reason="conversation_gone")
        self._room = room
        self._data = dict(subentry.data)
        return await self.async_step_messages()

    async def async_step_messages(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Only send, also report messages, or let Assist answer as well."""
        assert self._room is not None
        if user_input is not None:
            self._data[CONF_MESSAGES] = user_input[CONF_MESSAGES]
            if user_input[CONF_MESSAGES] == MESSAGES_ASSIST:
                return await self.async_step_assistant()
            self._data.pop(CONF_ASSISTANT, None)
            self._data.pop(CONF_PERSON, None)
            self._data.pop(CONF_PICTURE_AI, None)
            return self._async_finish()
        current = self._data.get(CONF_MESSAGES, MESSAGES_SEND_ONLY)
        modes = [MESSAGES_SEND_ONLY, MESSAGES_EVENTS]
        # Kept in the list when it is set, so a reconfigure does not change it
        # behind the person's back while Assist is not loaded.
        if current == MESSAGES_ASSIST or (
            _assist_possible(self._room) and assist_available(self.hass)
        ):
            modes.append(MESSAGES_ASSIST)
        return self.async_show_form(
            step_id="messages",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MESSAGES, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=modes,
                            translation_key="messages",
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            description_placeholders={"conversation": self._room.display_name},
        )

    async def async_step_assistant(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Which assistant answers, and in a one-to-one chat, for whom."""
        assert self._room is not None
        one_to_one = self._room.room_type is RoomType.ONE_TO_ONE
        if user_input is not None:
            pipeline = user_input.get(CONF_ASSISTANT)
            if pipeline and pipeline not in _PREFERRED_PIPELINE:
                self._data[CONF_ASSISTANT] = pipeline
            else:
                self._data.pop(CONF_ASSISTANT, None)
            if one_to_one and (person := user_input.get(CONF_PERSON)):
                self._data[CONF_PERSON] = person
            else:
                self._data.pop(CONF_PERSON, None)
            if picture_ai := user_input.get(CONF_PICTURE_AI):
                self._data[CONF_PICTURE_AI] = picture_ai
            else:
                self._data.pop(CONF_PICTURE_AI, None)
            return self._async_finish()
        fields: dict[Any, Any] = {
            vol.Optional(CONF_ASSISTANT): AssistPipelineSelector(
                AssistPipelineSelectorConfig()
            )
        }
        if one_to_one:
            fields[vol.Optional(CONF_PERSON)] = EntitySelector(
                EntitySelectorConfig(domain="person")
            )
        # Only where it can be of use: without an AI, one question less. An
        # AI chosen before stays visible, or saving would drop it unseen.
        usable, useless = _picture_ais(self.hass)
        if CONF_PICTURE_AI in self._data or usable:
            fields[vol.Optional(CONF_PICTURE_AI)] = EntitySelector(
                EntitySelectorConfig(
                    filter={
                        "domain": "ai_task",
                        "supported_features": [_SUPPORTS_ATTACHMENTS],
                    },
                    exclude_entities=useless,
                )
            )
        return self.async_show_form(
            step_id="assistant",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), self._data
            ),
            description_placeholders={"conversation": self._room.display_name},
        )

    @callback
    def _async_finish(self) -> SubentryFlowResult:
        """Add the conversation, or save the change to it."""
        assert self._room is not None
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._entry, self._get_reconfigure_subentry(), data=self._data
            )
        return self.async_create_entry(
            title=self._room.display_name,
            data=self._data,
            unique_id=self._room.token,
        )


def _can_add(room: Room) -> bool:
    """Whether the conversation makes sense as a target for messages.

    Leaves out conversations the account may not write to, archived ones,
    the account's own "Note to self", which nobody else reads, and the
    ones Talk makes for a purpose (``TEMPORARY_OBJECT_TYPES``).
    """
    return (
        room.can_post
        and not room.is_archived
        and room.room_type is not RoomType.NOTE_TO_SELF
        and room.object_type not in TEMPORARY_OBJECT_TYPES
    )


def _subentry_data(room: Room) -> dict[str, Any]:
    """What a conversation subentry stores.

    The notify entity needs to know before an upload whether the
    conversation is on another server: before Talk 24, the file would
    only be refused after the upload.
    """
    return {CONF_TOKEN: room.token, CONF_FEDERATED: room.is_federated}


def _picture_ais(hass: HomeAssistant) -> tuple[list[str], list[str]]:
    """AI Task entities that can look at pictures, and those that cannot.

    Some take attachments but only rate them. The filter of the selector
    cannot ask for two features at once, so those are left out by name.
    Whether a model understands pictures, Home Assistant does not know.
    """
    usable: list[str] = []
    useless: list[str] = []
    if "ai_task" not in hass.config.components:
        return usable, useless
    # Not at the top: AI Task may be missing where messages are only sent.
    from homeassistant.components.ai_task import AITaskEntityFeature

    needed = AITaskEntityFeature.GENERATE_DATA | AITaskEntityFeature.SUPPORT_ATTACHMENTS
    for state in hass.states.async_all("ai_task"):
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
        fits = features & needed == needed
        (usable if fits else useless).append(state.entity_id)
    return usable, useless


def _assist_possible(room: Room) -> bool:
    """Whether Assist may answer in the conversation.

    Never in public conversations, which anyone with the link can join, and
    never in conversations on another server, of which Home Assistant gets
    no messages.
    """
    return not room.is_federated and room.room_type in (
        RoomType.ONE_TO_ONE,
        RoomType.GROUP,
    )


def _kind(room: Room) -> str:
    """Kind of conversation, as key of ``CONVERSATION_KINDS``."""
    if room.is_federated:
        return "federated"
    if room.room_type is RoomType.ONE_TO_ONE:
        return "one_to_one"
    if room.room_type is RoomType.GROUP:
        return "group"
    if room.room_type is RoomType.PUBLIC:
        return "public"
    return "other"


def _person_label(person: UserMatch) -> str:
    """Name plus what tells two people with the same name apart."""
    if person.unique_name and person.unique_name != person.display_name:
        return f"{person.display_name} ({person.unique_name})"
    return person.display_name


def _subentry_error(err: NextcloudTalkError) -> str:
    """Key under ``config_subentries.conversation.error`` (or ``abort``).

    The reason is English and technical, so it goes to the log, which the
    text of api_error points to.
    """
    if isinstance(err, TRANSIENT_ERRORS):
        return "cannot_connect"
    _LOGGER.warning("Nextcloud reported an error while adding a conversation: %s", err)
    return "api_error"
