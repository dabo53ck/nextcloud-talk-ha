"""Client for Nextcloud and its chat app Talk.

Kept free of Home Assistant imports (only aiohttp, yarl and the standard
library), so it can move into its own package later. New messages come in
by long polling, as in the Talk web app: one request per conversation that
Talk answers as soon as something new arrives.

The caller owns the aiohttp session. Home Assistant passes one with
``aiohttp.DummyCookieJar()``: Nextcloud opens a PHP session on every request
and ignores Basic auth while a session cookie is logged in, so a shared
cookie jar would mix accounts and break once that session expires.

Rules every request follows (sources: Talk ``docs/*.md`` and code of
nextcloud/spreed v25, nextcloud/server stable35):

- Basic auth with the *login name* from the sign-in. WebDAV paths use the
  *user id* from ``/cloud/user``; the two can differ.
- ``OCS-APIRequest: true`` on every request, WebDAV included. Without it
  Nextcloud answers 412 "CSRF check failed", the same code as an active
  lobby.
- Nothing that posts to a chat is retried automatically: a retry after a
  timeout can post the message twice.
- After a 401 the client sends nothing more. Each failed login counts for
  Nextcloud's brute-force protection, which after about ten failures blocks
  every login from Home Assistant's address for 30 minutes, often with the
  whole household behind the same router.
- Errors carry an HTTP status and a short reason, never credentials,
  server addresses or conversation tokens.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import IntEnum, IntFlag, StrEnum
from pathlib import PurePosixPath
from typing import Any, ClassVar, Final
from urllib.parse import quote

import aiohttp
from yarl import URL

from .const import (
    CAPTION_RESERVE,
    DEFAULT_ATTACHMENT_FOLDER,
    DEFAULT_MAX_LENGTH,
    DOWNLOAD_TIMEOUT,
    LOGIN_FLOW_DEVICE_NAME,
    POLL_GRACE,
    POLL_TIMEOUT,
    REQUEST_TIMEOUT,
    REQUIRED_TALK_FEATURES,
    UPLOAD_TIMEOUT,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

_OCS: Final = "/ocs/v2.php"
_TALK_CHAT: Final = f"{_OCS}/apps/spreed/api/v1/chat"
_TALK_REACTION: Final = f"{_OCS}/apps/spreed/api/v1/reaction"
_TALK_ROOM: Final = f"{_OCS}/apps/spreed/api/v4/room"
_SHARES: Final = f"{_OCS}/apps/files_sharing/api/v1/shares"
_DAV_FILES: Final = "/remote.php/dav/files"

# A light room list: no last message, and reading it does not set the
# account to "online".
_ROOM_LIST_PARAMS: Final = {"includeLastMessage": "false", "noStatusUpdate": "1"}

# Talk routes only accept tokens of this form. Anything else is answered
# with 404, and an unknown token on GET /room/{token} even counts as a
# brute-force attempt, so tokens are checked before they go into a URL.
_TOKEN_RE: Final = re.compile(r"[a-z0-9]{4,30}")

# Placeholders in a message text, such as {mention-user1} or {file}.
_PLACEHOLDER_RE: Final = re.compile(r"\{([A-Za-z0-9_-]+)\}")
# Left behind where a mention was dropped from the middle of a text.
_DOUBLE_SPACE_RE: Final = re.compile(r" {2,}")

# One part of a host name: letters, digits and hyphens, not at either end.
# Underscores too, as Docker names containers like "nextcloud_app".
_HOST_LABEL_RE: Final = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)", re.IGNORECASE)

# Characters PHP's trim() removes; Talk trims with it before counting.
_PHP_WHITESPACE: Final = " \t\n\r\0\x0b"

# Talk accepts at most 64 bytes as reference ID and does not check that
# it is unique; 64 random hex characters are what its docs recommend.
_MAX_REFERENCE_ID: Final = 64

# Shares to a conversation (files_sharing share type "room").
_SHARE_TYPE_ROOM: Final = 10

# Neither the attachment endpoint nor the classic share returns the ID of
# the chat message they create. It is looked up by reference ID in the
# newest messages, with a few short retries in case the database lags.
REFERENCE_LOOKUP_ATTEMPTS: Final = 3
REFERENCE_LOOKUP_DELAY: Final = 0.5
_REFERENCE_LOOKUP_LIMIT: Final = 50

# Largest answer read into memory. Real ones stay far below: a long room
# list or 200 chat messages take a few hundred kilobytes. Answers before
# signing in (status.php, browser sign-in) come from an address not yet
# known to be Nextcloud and get a smaller limit.
_MAX_ANSWER_SIZE: Final = 10 * 1024 * 1024
_MAX_PUBLIC_ANSWER_SIZE: Final = 1024 * 1024
_CHUNK_SIZE: Final = 64 * 1024

# status.php: redirects are followed by hand and only on the same host,
# so a sign-in never goes to an address nobody entered.
_REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
_MAX_STATUS_REDIRECTS: Final = 5

# Path segments that belong to Nextcloud itself and never to the address
# it is installed under. Pasted browser addresses are cut at the first one.
_ROUTE_SEGMENTS: Final = frozenset(
    {
        "apps",
        "call",
        "f",
        "index.php",
        "login",
        "ocs",
        "public.php",
        "remote.php",
        "s",
        "settings",
        "status.php",
    }
)

# Characters that are not allowed or cause trouble in file names on
# Nextcloud or on the devices that download the file.
_UNSAFE_FILE_CHARS: Final = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
_SAFE_SUFFIX: Final = re.compile(r"\.[A-Za-z0-9]{1,10}")
_MAX_FILE_NAME_BYTES: Final = 200


# ---------------------------------------------------------------------------
# Constants of the Talk API
# ---------------------------------------------------------------------------


class RoomType(IntEnum):
    """Conversation types (Talk ``docs/constants.md``)."""

    ONE_TO_ONE = 1
    GROUP = 2
    PUBLIC = 3
    CHANGELOG = 4
    FORMER_ONE_TO_ONE = 5
    NOTE_TO_SELF = 6


class ParticipantType(IntEnum):
    """Role of the account in a conversation."""

    OWNER = 1
    MODERATOR = 2
    USER = 3
    GUEST = 4
    USER_SELF_JOINED = 5
    GUEST_MODERATOR = 6


class Permission(IntFlag):
    """Bits of a participant's ``permissions`` in a conversation."""

    CUSTOM = 1
    START_CALL = 2
    JOIN_CALL = 4
    LOBBY_IGNORE = 8
    PUBLISH_AUDIO = 16
    PUBLISH_VIDEO = 32
    PUBLISH_SCREEN = 64
    CHAT = 128
    REACT = 256


_MODERATOR_TYPES: Final = frozenset(
    {ParticipantType.OWNER, ParticipantType.MODERATOR, ParticipantType.GUEST_MODERATOR}
)


class UnavailableReason(StrEnum):
    """Why Talk cannot be used with this account.

    The values double as translation keys.
    """

    TALK_DISABLED = "talk_disabled"
    """Talk is installed but not enabled for this account (allowed groups)."""
    TALK_MISSING = "talk_missing"
    """Talk is not installed or switched off on the server."""
    TALK_TOO_OLD = "talk_too_old"
    """Talk lacks features this integration needs (older than Talk 19)."""


class UnsupportedFeature(StrEnum):
    """Something the server or the conversation cannot do.

    The values double as translation keys.
    """

    FEDERATED_FILES = "federated_files"
    """Files cannot be sent to a conversation hosted on another server."""
    REACTIONS = "reactions_unsupported"
    """The server's database cannot store emoji reactions."""
    ATTACHMENTS = "attachments_not_allowed"
    """The account may not share files (for example a guest account)."""


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class NextcloudTalkError(Exception):
    """Base class of all errors raised by this module.

    ``status`` is the HTTP status, or None when there was no answer or the
    client stopped the request itself. ``reason`` is a short English text
    for logs. Neither ever holds credentials, server addresses or tokens.
    """

    _translation_key: ClassVar[str] = "api_error"

    def __init__(self, reason: str, *, status: int | None = None) -> None:
        """Store the reason and the HTTP status."""
        self.reason = reason
        self.status = status
        super().__init__(reason if status is None else f"{reason} (HTTP {status})")

    @property
    def translation_key(self) -> str:
        """Key of the matching text under ``exceptions`` in the translations."""
        return self._translation_key

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """Values for the placeholders of that text."""
        return {"reason": self.reason}


class NextcloudTalkConnectionError(NextcloudTalkError):
    """Nextcloud did not answer (network, DNS, refused connection)."""

    _translation_key = "cannot_connect"


class NextcloudTalkTimeoutError(NextcloudTalkConnectionError):
    """Nextcloud did not answer in time."""

    _translation_key = "timeout"


class NextcloudTalkConnectFailedError(NextcloudTalkConnectionError):
    """No connection to Nextcloud could be opened (DNS, refused connection).

    The request was never sent, so even a post can safely be tried again.
    After a timeout or a dropped connection it may have arrived.
    """


class NextcloudTalkSSLError(NextcloudTalkConnectionError):
    """The TLS certificate was not accepted."""

    _translation_key = "ssl_error"


class NextcloudTalkNoHttpsError(NextcloudTalkSSLError):
    """The TLS handshake failed for a reason other than the certificate.

    Usually there is no https at the address, for example a Nextcloud that
    only speaks http on port 8080. Turning off the certificate check does
    not help then.
    """

    _translation_key = "no_https"


class NextcloudTalkServerError(NextcloudTalkError):
    """Nextcloud (or a proxy in front of it) answered with a 5xx error."""

    _translation_key = "server_error"


class NextcloudTalkMaintenanceError(NextcloudTalkServerError):
    """Nextcloud is in maintenance mode or being upgraded (temporary)."""

    _translation_key = "maintenance"


class NextcloudTalkAuthError(NextcloudTalkError):
    """The login name or app password was rejected (401).

    The client sends no further requests afterwards; the caller has to
    start re-authentication.
    """

    _translation_key = "auth_failed"


class NextcloudTalkRateLimitError(NextcloudTalkError):
    """Nextcloud refused the request because of a limit (429)."""

    _translation_key = "rate_limited"


class NextcloudTalkShareLimitError(NextcloudTalkRateLimitError):
    """Limit of 20 file shares in 10 minutes per account reached.

    Only the classic share (servers without Talk's attachment endpoint)
    has this limit. Nextcloud sends no Retry-After; it is not retried.
    """

    _translation_key = "share_limit"


class NextcloudTalkBruteForceError(NextcloudTalkRateLimitError):
    """Nextcloud blocks logins from this address after failed attempts."""

    _translation_key = "brute_force"


class NextcloudTalkForbiddenError(NextcloudTalkError):
    """The account may not do this (403), for example a read-only chat."""

    _translation_key = "forbidden"


class NextcloudTalkNotFoundError(NextcloudTalkError):
    """Conversation, message, user or file not found (404)."""

    _translation_key = "not_found"


class NextcloudTalkReactionNotFoundError(NextcloudTalkNotFoundError):
    """404 on removing a reaction.

    Talk answers 404 when the account has no such reaction on the
    message, and also when the message was deleted, is a system message or
    belongs to another conversation, or when the conversation is gone.
    """

    _translation_key = "reaction_not_found"


class NextcloudTalkFileGoneError(NextcloudTalkNotFoundError):
    """A file from a message is no longer there (404 on the download).

    Its owner deleted it or stopped sharing it, or the message is gone.
    """

    _translation_key = "file_gone"


class NextcloudTalkNotAllowedError(NextcloudTalkError):
    """This kind of message cannot be changed (405), e.g. a system message."""

    _translation_key = "not_allowed"


class NextcloudTalkPreconditionError(NextcloudTalkError):
    """412: the conversation's lobby is active (or the CSRF check failed)."""

    _translation_key = "precondition_failed"


class NextcloudTalkMessageTooLongError(NextcloudTalkError):
    """The text or caption is longer than Talk allows.

    ``length`` and ``max_length`` are in the unit Talk counts; both are None
    when only the server noticed (413) and the length is not known.
    """

    _translation_key = "message_too_long"

    def __init__(
        self,
        length: int | None,
        max_length: int | None,
        *,
        status: int | None = None,
    ) -> None:
        """Store the measured length and the limit."""
        self.length = length
        self.max_length = max_length
        if length is not None and max_length is not None:
            reason = f"Message too long ({length} of {max_length} characters)"
        else:
            reason = "Message too long"
        super().__init__(reason, status=status)

    @property
    def translation_key(self) -> str:
        """Key of a text without numbers when the length is not known (413)."""
        if self.length is None or self.max_length is None:
            return "message_too_long_server"
        return self._translation_key

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """Length and limit, or "?" where unknown."""
        return {
            "reason": self.reason,
            "length": "?" if self.length is None else str(self.length),
            "max_length": "?" if self.max_length is None else str(self.max_length),
        }


class NextcloudTalkFileTooLargeError(NextcloudTalkError):
    """The server (or a proxy) refused the upload as too large (413)."""

    _translation_key = "file_too_large"


class NextcloudTalkStorageFullError(NextcloudTalkError):
    """The account's storage quota is used up (507)."""

    _translation_key = "storage_full"


class NextcloudTalkBadRequestError(NextcloudTalkError):
    """Talk rejected the input (400) or the client did before sending.

    ``error`` is Talk's short error code where it sends one ("message" for
    an empty text, "reply-to" for a message that cannot be answered,
    "reaction" for something that is not one emoji), otherwise a code set
    by this client ("message_id", "bad_request").
    """

    _translation_key = "bad_request"

    def __init__(self, error: str, *, status: int | None = None) -> None:
        """Store Talk's error code."""
        self.error = error
        super().__init__(f"Rejected: {error}", status=status)

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """The error code as placeholder ``error``."""
        return {"reason": self.reason, "error": self.error}


class NextcloudTalkEditTooOldError(NextcloudTalkBadRequestError):
    """Messages can only be edited for 24 hours ("Note to self": always)."""

    _translation_key = "edit_too_old"

    def __init__(self, *, status: int | None = 400) -> None:
        """Talk's error code for this case is "age"."""
        super().__init__("age", status=status)


class NextcloudTalkNotSupportedError(NextcloudTalkError):
    """The server or the conversation cannot do what was asked."""

    def __init__(
        self, feature: UnsupportedFeature, *, status: int | None = None
    ) -> None:
        """Store which feature is missing."""
        self.feature = feature
        super().__init__(f"Not supported: {feature.value}", status=status)

    @property
    def translation_key(self) -> str:
        """One translation key per missing feature."""
        return self.feature.value


class NextcloudTalkUnavailableError(NextcloudTalkError):
    """Talk cannot be used with this account (see ``UnavailableReason``)."""

    def __init__(
        self,
        unavailable: UnavailableReason,
        *,
        talk_version: str | None = None,
        status: int | None = None,
    ) -> None:
        """Store why Talk is unavailable and, if known, its version."""
        self.unavailable = unavailable
        self.talk_version = talk_version
        super().__init__(f"Talk unavailable: {unavailable.value}", status=status)

    @property
    def translation_key(self) -> str:
        """One translation key per reason."""
        return self.unavailable.value

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """The installed Talk version as ``talk_version`` ("?" if unknown)."""
        return {"reason": self.reason, "talk_version": self.talk_version or "?"}


class NextcloudTalkInvalidResponseError(NextcloudTalkError):
    """The answer was not what the API documents (or a redirect)."""

    _translation_key = "invalid_response"


class NextcloudTalkNotNextcloudError(NextcloudTalkInvalidResponseError):
    """The address does not lead to a Nextcloud server."""

    _translation_key = "not_nextcloud"


class NextcloudTalkRedirectError(NextcloudTalkInvalidResponseError):
    """status.php redirects to another host, or from https to http.

    Following it would send the sign-in to an address nobody entered, or
    unencrypted. ``target`` (scheme, host and port) is only for the form
    that asks for the address; the message itself leaves it out.
    """

    _translation_key = "redirected_elsewhere"

    def __init__(self, target: str, *, status: int | None = None) -> None:
        """Store where the redirect leads."""
        self.target = target
        super().__init__("Redirected to another address", status=status)

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """Where the redirect leads, as placeholder ``url``."""
        return {"reason": self.reason, "url": self.target}


# Errors that usually go away by themselves: Home Assistant retries the setup
# (ConfigEntryNotReady) instead of giving up.
TRANSIENT_ERRORS: Final[tuple[type[NextcloudTalkError], ...]] = (
    NextcloudTalkConnectionError,
    NextcloudTalkServerError,
    NextcloudTalkBruteForceError,
)


class _SubfoldersDisabled(Exception):
    """The admin switched off the attachment endpoint (501)."""


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


def _as_int(value: Any) -> int | None:
    """``value`` as int, or None (bools are not numbers here)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def _as_str(value: Any) -> str | None:
    """``value`` if it is a non-empty string, otherwise None."""
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True, slots=True)
class ServerStatus:
    """Answer of ``/status.php``, readable without signing in.

    ``base_url`` is the normalised address the answer came from after
    redirects (for example http changed to https); use it from here on.
    """

    base_url: str
    installed: bool
    maintenance: bool
    needs_db_upgrade: bool
    version: str
    version_string: str
    product_name: str

    @classmethod
    def from_api(cls, data: Mapping[str, Any], base_url: str) -> ServerStatus:
        """Parse the JSON of status.php."""
        version = _as_str(data.get("version")) or ""
        return cls(
            base_url=base_url,
            installed=data.get("installed") is True,
            maintenance=data.get("maintenance") is True,
            needs_db_upgrade=data.get("needsDbUpgrade") is True,
            version=version,
            version_string=_as_str(data.get("versionstring")) or version,
            product_name=_as_str(data.get("productname")) or "Nextcloud",
        )


@dataclass(frozen=True, slots=True)
class LoginFlow:
    """A started browser sign-in (Login Flow v2).

    Open ``login_url`` in the browser, then poll with ``poll_token`` until
    the person has approved access. The flow ends after 20 minutes.
    """

    login_url: str
    poll_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LoginCredentials:
    """Result of an approved browser sign-in.

    The ``server`` address Nextcloud also returns is left out on purpose:
    it is the address the *browser* used and may not be reachable from
    Home Assistant. Keep using the address the person entered.
    """

    login_name: str
    app_password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class User:
    """The signed-in account (``/cloud/user``)."""

    id: str
    display_name: str

    @classmethod
    def from_api(cls, data: Any) -> User:
        """Parse the OCS data; the id is required."""
        user_id = _as_str(data.get("id")) if isinstance(data, Mapping) else None
        if user_id is None or not isinstance(data, Mapping):
            raise NextcloudTalkInvalidResponseError("Account data without an id")
        display_name = (
            _as_str(data.get("displayname"))
            or _as_str(data.get("display-name"))
            or user_id
        )
        return cls(id=user_id, display_name=display_name)


@dataclass(frozen=True, slots=True)
class TalkCapabilities:
    """What the server and its Talk app can do (``/cloud/capabilities``).

    ``features`` holds Talk's ``features`` and ``features-local`` together.
    ``conversation_subfolders`` means the attachment endpoint of Talk 24+
    can be used; without it files go out as classic shares.
    """

    nextcloud_version: str
    nextcloud_major: int
    talk_version: str
    features: frozenset[str]
    max_length: int
    attachments_allowed: bool
    attachments_folder: str
    conversation_subfolders: bool

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> TalkCapabilities:
        """Parse the OCS data; the caller checked that ``spreed`` exists."""
        version = data.get("version")
        version = version if isinstance(version, Mapping) else {}
        capabilities = data.get("capabilities")
        spreed: Any = (
            capabilities.get("spreed") if isinstance(capabilities, Mapping) else None
        )
        spreed = spreed if isinstance(spreed, Mapping) else {}
        features: set[str] = set()
        for key in ("features", "features-local"):
            values = spreed.get(key)
            if isinstance(values, list):
                features.update(value for value in values if isinstance(value, str))
        config = spreed.get("config")
        config = config if isinstance(config, Mapping) else {}
        chat = config.get("chat")
        chat = chat if isinstance(chat, Mapping) else {}
        max_length = _as_int(chat.get("max-length"))
        attachments = config.get("attachments")
        attachments = attachments if isinstance(attachments, Mapping) else {}
        return cls(
            nextcloud_version=_as_str(version.get("string")) or "",
            nextcloud_major=_as_int(version.get("major")) or 0,
            talk_version=_as_str(spreed.get("version")) or "",
            features=frozenset(features),
            max_length=max_length
            if max_length and max_length > 0
            else DEFAULT_MAX_LENGTH,
            attachments_allowed=attachments.get("allowed") is not False,
            attachments_folder=_as_str(attachments.get("folder"))
            or DEFAULT_ATTACHMENT_FOLDER,
            conversation_subfolders=attachments.get("conversation-subfolders") is True,
        )

    def has_feature(self, feature: str) -> bool:
        """Whether Talk lists ``feature`` (global or local)."""
        return feature in self.features

    @property
    def is_supported(self) -> bool:
        """Whether this Talk version has everything the integration needs."""
        return REQUIRED_TALK_FEATURES <= self.features

    @property
    def supports_reactions(self) -> bool:
        """Emoji reactions work (needs a database that can store emojis)."""
        return "reactions" in self.features

    @property
    def react_permission(self) -> bool:
        """Reactions need their own permission bit (Talk 24+)."""
        return "react-permission" in self.features

    @property
    def caption_max_length(self) -> int:
        """Limit for ``caption_length()`` of a file caption."""
        return max(0, self.max_length - CAPTION_RESERVE)


@dataclass(frozen=True, slots=True)
class Room:
    """A conversation as the signed-in account sees it.

    ``type`` stays a plain int so a future conversation type does not
    break parsing; ``room_type`` gives the enum where it is known.
    ``permissions`` are the final permissions Talk computed for the account.
    """

    token: str
    type: int
    name: str
    display_name: str
    read_only: bool
    permissions: int
    participant_type: int
    lobby_state: int
    is_archived: bool
    remote_server: str | None
    object_type: str

    @classmethod
    def from_api(cls, data: Any) -> Room | None:
        """Parse one conversation; None if it has no usable token."""
        if not isinstance(data, Mapping):
            return None
        token = _as_str(data.get("token"))
        if token is None or not is_valid_token(token):
            return None
        name = _as_str(data.get("name")) or ""
        return cls(
            token=token,
            type=_as_int(data.get("type")) or 0,
            name=name,
            display_name=_as_str(data.get("displayName")) or name or token,
            read_only=_as_int(data.get("readOnly")) == 1,
            permissions=_as_int(data.get("permissions")) or 0,
            participant_type=_as_int(data.get("participantType")) or 0,
            lobby_state=_as_int(data.get("lobbyState")) or 0,
            is_archived=data.get("isArchived") is True,
            remote_server=_as_str(data.get("remoteServer")),
            object_type=_as_str(data.get("objectType")) or "",
        )

    @property
    def room_type(self) -> RoomType | None:
        """``type`` as enum, None for types this client does not know."""
        try:
            return RoomType(self.type)
        except ValueError:
            return None

    @property
    def is_federated(self) -> bool:
        """Hosted on another server: text works, files do not."""
        return self.remote_server is not None

    @property
    def is_moderator(self) -> bool:
        """The account owns or moderates the conversation."""
        return self.participant_type in _MODERATOR_TYPES

    @property
    def _passes_lobby(self) -> bool:
        return (
            self.lobby_state == 0
            or self.is_moderator
            or bool(self.permissions & Permission.LOBBY_IGNORE)
        )

    @property
    def _writable(self) -> bool:
        return not self.read_only and self.type != RoomType.CHANGELOG

    @property
    def can_post(self) -> bool:
        """The account may post messages and files here.

        Same order of checks as Talk: read-only and changelog (403), lobby
        (412), then the chat permission (403).
        """
        return (
            self._writable
            and self._passes_lobby
            and bool(self.permissions & Permission.CHAT)
        )

    def can_react(self, capabilities: TalkCapabilities) -> bool:
        """The account may add reactions here.

        Talk 24+ has a separate permission for it; before, the chat
        permission covered reactions.
        """
        needed = Permission.REACT if capabilities.react_permission else Permission.CHAT
        return (
            capabilities.supports_reactions
            and self._writable
            and self._passes_lobby
            and bool(self.permissions & needed)
        )


@dataclass(frozen=True, slots=True)
class UserMatch:
    """A Nextcloud user found by ``async_search_users``.

    ``unique_name`` is what Nextcloud shows to tell people with the same
    display name apart (often the e-mail address); it can be empty.
    """

    id: str
    display_name: str
    unique_name: str

    @classmethod
    def from_api(cls, data: Any) -> UserMatch | None:
        """Parse one autocomplete result; None unless it is a user."""
        if not isinstance(data, Mapping) or data.get("source") != "users":
            return None
        user_id = _as_str(data.get("id"))
        if user_id is None:
            return None
        return cls(
            id=user_id,
            display_name=_as_str(data.get("label")) or user_id,
            unique_name=_as_str(data.get("shareWithDisplayNameUnique")) or "",
        )


class FileKind(StrEnum):
    """Kinds of files in a message, as the event names them."""

    IMAGE = "image"
    VIDEO = "video"
    VOICE = "voice"
    AUDIO = "audio"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class TalkFile:
    """A file someone shared in a message.

    ``path`` is where the file is for this account, relative to its files;
    None if this Nextcloud does not hold it. ``mime_type`` comes from the
    ending of the file name, so the content can be something else.
    """

    kind: FileKind
    name: str
    path: str | None
    mime_type: str
    size: int | None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One chat message (also file and system messages).

    ``message`` is Talk's text with placeholders such as ``{file}``;
    ``parameters`` holds what they stand for (``text()`` fills them in).
    ``reference_id`` is None when the sender gave none. ``parent`` is the
    message this one quotes, or for a reaction the message reacted to; its
    own parent is not kept. ``reactions`` counts the reactions per emoji.
    ``file_lost`` marks a message whose file is missing, once Talk's
    sentence about that was taken out (``without_file_notice``).
    """

    id: int
    token: str
    actor_type: str
    actor_id: str
    actor_display_name: str
    timestamp: int
    message: str
    message_type: str
    system_message: str
    reference_id: str | None
    parameters: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    parent: ChatMessage | None = None
    reactions: Mapping[str, int] = field(default_factory=dict)
    file_lost: bool = False

    @classmethod
    def from_api(cls, data: Any, *, with_parent: bool = True) -> ChatMessage | None:
        """Parse one message; None if it has no id."""
        if not isinstance(data, Mapping):
            return None
        message_id = _as_int(data.get("id"))
        if message_id is None:
            return None
        return cls(
            id=message_id,
            token=_as_str(data.get("token")) or "",
            actor_type=_as_str(data.get("actorType")) or "",
            actor_id=_as_str(data.get("actorId")) or "",
            actor_display_name=_as_str(data.get("actorDisplayName")) or "",
            timestamp=_as_int(data.get("timestamp")) or 0,
            message=_as_str(data.get("message")) or "",
            message_type=_as_str(data.get("messageType")) or "",
            system_message=_as_str(data.get("systemMessage")) or "",
            reference_id=_as_str(data.get("referenceId")),
            parameters=_message_parameters(data.get("messageParameters")),
            parent=cls.from_api(data.get("parent"), with_parent=False)
            if with_parent
            else None,
            reactions=_reaction_counts(data.get("reactions")),
        )

    @property
    def file(self) -> TalkFile | None:
        """The file of the message; None if it has none (left)."""
        data = self.parameters.get("file")
        if data is None or data.get("type") != "file":
            return None
        mime_type = (_as_str(data.get("mimetype")) or "").lower()
        main_type = mime_type.partition("/")[0]
        if self.message_type == "voice-message":
            kind = FileKind.VOICE
        elif main_type in ("image", "video", "audio"):
            kind = FileKind(main_type)
        else:
            kind = FileKind.FILE
        path = _as_str(data.get("path"))
        return TalkFile(
            kind=kind,
            name=_as_str(data.get("name")) or "",
            # A leading slash or no path at all: on another server.
            path=None if not path or path.startswith("/") else path,
            mime_type=mime_type,
            size=_as_int(data.get("size")),
        )

    @property
    def file_missing(self) -> bool:
        """Whether the message had a file that Talk cannot find.

        Talk then writes a sentence of its own in front of the text, such as
        "Alex shared a file which is no longer available". It names the
        sender in ``actor``, as only messages with a file do. This also
        happens for a moment when a message is read before the account has
        got access to a file just shared.
        """
        return self.file_lost or (
            self.message_type in ("comment", "voice-message")
            and "actor" in self.parameters
            and "file" not in self.parameters
            and "object" not in self.parameters
        )

    def without_file_notice(self) -> ChatMessage:
        """The message without Talk's sentence about a missing file."""
        if self.file_lost or not self.file_missing:
            return self
        _, _, caption = self.message.partition("\n\n")
        return replace(self, message=caption.strip(), file_lost=True)

    @property
    def only_placeholder(self) -> bool:
        """Whether there is no text beside the file or object shared."""
        return self.message.strip() in ("", "{file}", "{object}")

    def text(self, *, leave_out_user: str | None = None) -> str:
        """The text with its placeholders filled in, as Talk shows it.

        Mentions become "@" and the name, files their file name, anything
        else its name. A mention of ``leave_out_user`` (a user ID) is
        dropped, so a question to the account reads like plain text.
        """

        def _fill(match: re.Match[str]) -> str:
            key = match.group(1)
            parameter = self.parameters.get(key)
            if parameter is None:
                return match.group(0)
            name = _as_str(parameter.get("name")) or ""
            if key.startswith("mention-"):
                if (
                    leave_out_user is not None
                    and parameter.get("type") == "user"
                    and _as_str(parameter.get("id")) == leave_out_user
                ):
                    return ""
                return f"@{name}" if name else ""
            return name

        text = _PLACEHOLDER_RE.sub(_fill, self.message)
        return _DOUBLE_SPACE_RE.sub(" ", text).strip() if leave_out_user else text

    def mentions_user(self, user_id: str) -> bool:
        """Whether the message mentions the user with this ID."""
        return any(
            key.startswith("mention-")
            and parameter.get("type") == "user"
            and _as_str(parameter.get("id")) == user_id
            for key, parameter in self.parameters.items()
        )


def _message_parameters(value: Any) -> dict[str, Mapping[str, Any]]:
    """The ``messageParameters`` of a message; Talk sends [] when empty."""
    if not isinstance(value, Mapping):
        return {}
    return {
        key: parameter
        for key, parameter in value.items()
        if isinstance(key, str) and isinstance(parameter, Mapping)
    }


def _reaction_counts(value: Any) -> dict[str, int]:
    """The ``reactions`` of a message: emoji and how many reacted with it."""
    if not isinstance(value, Mapping):
        return {}
    return {
        emoji: count
        for emoji, raw in value.items()
        if isinstance(emoji, str) and (count := _as_int(raw) or 0) > 0
    }


@dataclass(frozen=True, slots=True)
class SendResult:
    """What a sent message can be found by later.

    ``message_id`` is needed to edit, delete or react. It can be None for
    files when Talk's answer did not lead to the message (a warning is
    logged then); the message was still sent.
    """

    reference_id: str
    message_id: int | None

    def as_dict(self) -> dict[str, Any]:
        """Response data of the send action."""
        return {"message_id": self.message_id, "reference_id": self.reference_id}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_valid_host(host: str) -> bool:
    """Whether ``host`` (as yarl gives it, IDNA-encoded) can be connected to."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return True
    name = host.removesuffix(".")
    labels = name.split(".")
    if len(name) > 253 or not all(_HOST_LABEL_RE.fullmatch(part) for part in labels):
        return False
    # A name ending in digits only is a broken IPv4 address (192.0.2.300).
    return not labels[-1].isdigit()


def normalize_url(url: str) -> str:
    """Reduce an entered or pasted address to the Nextcloud base address.

    Adds ``https://`` when the scheme is missing, lowercases scheme and
    host, drops the default port, credentials, query and fragment, and cuts
    the path at the first part that belongs to Nextcloud itself (so a copied
    browser address such as ``.../index.php/apps/spreed`` works). Keeps
    installations in a subfolder (``https://example.com/nextcloud``).
    Raises ValueError for anything that is not an http(s) address with a
    valid host name or IP address.
    """
    text = url.strip()
    if not text:
        raise ValueError("No address given")
    if "://" not in text:
        text = f"https://{text}"
    try:
        parsed = URL(text)
    except ValueError as err:
        raise ValueError("Not a valid address") from err
    if parsed.scheme not in ("http", "https") or not parsed.raw_host:
        raise ValueError("Not an http(s) address")
    if not _is_valid_host(parsed.raw_host):
        # yarl takes "keine adresse" as a host; connecting would fail later
        # with an error that blames the network.
        raise ValueError("Not a valid host")
    kept: list[str] = []
    for segment in parsed.raw_path.split("/"):
        if not segment:
            continue
        if segment.lower() in _ROUTE_SEGMENTS:
            break
        kept.append(segment)
    origin = f"{parsed.scheme}://{parsed.host_port_subcomponent}"
    return f"{origin}/{'/'.join(kept)}" if kept else origin


def is_valid_token(token: str) -> bool:
    """Whether ``token`` has the form Talk accepts for conversations."""
    return _TOKEN_RE.fullmatch(token) is not None


def message_length(message: str) -> int:
    """Length of a text message the way Talk counts it (after trimming)."""
    return len(message.strip(_PHP_WHITESPACE))


def caption_length(caption: str) -> int:
    """Length of a file caption the way Talk counts it.

    Talk stores a file message as JSON made by PHP's json_encode and counts
    that text: non-ASCII characters become ``\\uXXXX`` (6 characters, emoji
    12) and PHP also escapes ``/``. Compare with
    ``TalkCapabilities.caption_max_length``.
    """
    text = caption.strip(_PHP_WHITESPACE)
    return len(json.dumps(text)) - 2 + text.count("/")


def safe_file_name(name: str) -> str:
    """A file name Nextcloud accepts, keeping the extension.

    Drops any folder part, replaces characters that are not allowed, and
    shortens long names. Falls back to ``file``.
    """
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UNSAFE_FILE_CHARS.sub("_", base).strip().lstrip(".").strip()
    if not cleaned:
        return "file"
    if len(cleaned.encode()) > _MAX_FILE_NAME_BYTES:
        suffix = _file_suffix(cleaned)
        stem = cleaned[: len(cleaned) - len(suffix)] if suffix else cleaned
        budget = _MAX_FILE_NAME_BYTES - len(suffix)
        stem = stem.encode()[:budget].decode(errors="ignore").rstrip()
        cleaned = f"{stem or 'file'}{suffix}"
    return cleaned


def _file_suffix(name: str) -> str:
    """The extension of ``name`` if it looks like one (``.jpg``), else ""."""
    suffix = PurePosixPath(name).suffix
    return suffix if _SAFE_SUFFIX.fullmatch(suffix) else ""


def _quote_path(path: str) -> str:
    """Percent-encode each segment of a relative file path."""
    return "/".join(quote(segment, safe="") for segment in path.split("/") if segment)


def _checked_token(token: str) -> str:
    if not isinstance(token, str) or not is_valid_token(token):
        raise NextcloudTalkNotFoundError("Not a valid conversation token")
    return token


def _checked_id(message_id: int) -> int:
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        raise NextcloudTalkBadRequestError("message_id")
    if message_id < 1:
        raise NextcloudTalkBadRequestError("message_id")
    return message_id


def _random_reference_id() -> str:
    """A new reference ID of 64 random hex characters."""
    return secrets.token_hex(_MAX_REFERENCE_ID // 2)


def _new_reference_id(reference_id: str | None) -> str:
    """The given reference ID, or a new random one."""
    if reference_id is None:
        return _random_reference_id()
    if (
        not reference_id
        or len(reference_id) > _MAX_REFERENCE_ID
        or not reference_id.isascii()
        or reference_id.strip() != reference_id
    ):
        raise ValueError("reference_id must be 1 to 64 ASCII characters")
    return reference_id


def _describe(err: BaseException) -> str:
    """Error type plus reason, without the server address.

    aiohttp puts host and port (or the URL) into its messages, and these
    texts end up in logs and in the Home Assistant interface.
    """
    name = type(err).__name__
    reason: object = None
    if isinstance(err, aiohttp.ClientConnectorCertificateError):
        reason = getattr(err.certificate_error, "reason", None)
    elif isinstance(err, aiohttp.ClientConnectorError):
        reason = getattr(err.os_error, "reason", None) or _os_reason(err.os_error)
    elif isinstance(err, OSError):
        reason = _os_reason(err)
    return f"{name} ({reason})" if reason else name


def _os_reason(err: OSError) -> str | None:
    """The standard text for the error number; asyncio adds the address."""
    if isinstance(err, socket.gaierror):
        return err.strerror  # "Name or service not known", without the name
    return os.strerror(err.errno) if err.errno else None


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Answer:
    """One HTTP answer with its body decoded as JSON where possible."""

    status: int
    headers: Mapping[str, str]
    body: Any
    url: URL
    raw: bytes = b""

    @property
    def is_ocs(self) -> bool:
        return isinstance(self.body, Mapping) and isinstance(
            self.body.get("ocs"), Mapping
        )

    @property
    def ocs_data(self) -> Any:
        return self.body["ocs"].get("data") if self.is_ocs else None

    @property
    def ocs_message(self) -> str:
        if not self.is_ocs:
            return ""
        meta = self.body["ocs"].get("meta")
        message = meta.get("message") if isinstance(meta, Mapping) else None
        return message if isinstance(message, str) else ""

    @property
    def error_code(self) -> str | None:
        data = self.ocs_data
        return _as_str(data.get("error")) if isinstance(data, Mapping) else None


type _Params = Mapping[str, str] | Sequence[tuple[str, str]]


async def _async_read_limited(
    resp: aiohttp.ClientResponse, max_size: int, label: str
) -> bytes:
    """Read the body, giving up as soon as it is larger than ``max_size``.

    A wrong or hostile server could otherwise fill the memory of Home
    Assistant within the timeout.
    """
    length = resp.headers.get(aiohttp.hdrs.CONTENT_LENGTH, "")
    if length.isdigit() and int(length) > max_size:
        raise NextcloudTalkInvalidResponseError(
            f"{label}: answer too large", status=resp.status
        )
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
        size += len(chunk)
        if size > max_size:
            raise NextcloudTalkInvalidResponseError(
                f"{label}: answer too large", status=resp.status
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _async_send(
    session: aiohttp.ClientSession,
    method: str,
    url: URL,
    *,
    label: str,
    headers: Mapping[str, str],
    params: _Params | None = None,
    json_body: Mapping[str, Any] | None = None,
    form: Mapping[str, str] | None = None,
    content: bytes | None = None,
    request_timeout: float = REQUEST_TIMEOUT,
    max_size: int | None = None,
    parse: bool = True,
) -> _Answer:
    """Send one request; network problems and oversized answers raise here.

    Never follows redirects: aiohttp would send the credentials along to
    wherever they lead. ``max_size`` defaults to ``_MAX_ANSWER_SIZE``.
    ``parse`` False leaves the body as it is: files come from other people
    and can be large, and parsing would hold up Home Assistant.
    Logs method, ``label``, status and duration at debug level; never the
    address, the token or the credentials.
    """
    start = time.monotonic()
    try:
        async with session.request(
            method,
            url,
            params=params,
            json=json_body,
            data=form if form is not None else content,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=request_timeout),
            allow_redirects=False,
        ) as resp:
            raw = await _async_read_limited(
                resp, _MAX_ANSWER_SIZE if max_size is None else max_size, label
            )
            answer_status = resp.status
            answer_headers = resp.headers
            answer_url = resp.url
    except aiohttp.ClientConnectorCertificateError as err:
        raise NextcloudTalkSSLError(_describe(err)) from err
    except aiohttp.ClientSSLError as err:
        # Never falls back to http on its own: the app password would then
        # go over the network unencrypted.
        raise NextcloudTalkNoHttpsError(_describe(err)) from err
    except TimeoutError as err:
        _LOGGER.debug(
            "%s %s: no answer in %.2f s", method, label, time.monotonic() - start
        )
        raise NextcloudTalkTimeoutError("No answer in time") from err
    except aiohttp.ClientConnectorError as err:
        _LOGGER.debug(
            "%s %s: no connection after %.2f s: %s",
            method,
            label,
            time.monotonic() - start,
            type(err).__name__,
        )
        raise NextcloudTalkConnectFailedError(_describe(err)) from err
    except aiohttp.ClientError as err:
        _LOGGER.debug(
            "%s %s failed after %.2f s: %s",
            method,
            label,
            time.monotonic() - start,
            type(err).__name__,
        )
        raise NextcloudTalkConnectionError(_describe(err)) from err
    _LOGGER.debug(
        "%s %s: HTTP %s in %.2f s",
        method,
        label,
        answer_status,
        time.monotonic() - start,
    )
    body: Any = None
    if raw and parse:
        try:
            body = json.loads(raw)
        except ValueError:
            body = None  # HTML from a proxy, or an empty WebDAV answer
    return _Answer(answer_status, answer_headers, body, answer_url, raw)


def _error_for(answer: _Answer, label: str) -> NextcloudTalkError:
    """The error that matches an unwanted answer."""
    status = answer.status
    if 300 <= status < 400:
        # Redirects are not followed with credentials; the target is left
        # out of the message because it holds an address.
        return NextcloudTalkInvalidResponseError(f"{label}: redirected", status=status)
    if status == 400:
        error = answer.error_code or "bad_request"
        if error == "age":
            return NextcloudTalkEditTooOldError(status=status)
        return NextcloudTalkBadRequestError(error, status=status)
    if status == 401:
        return NextcloudTalkAuthError("App password rejected", status=status)
    if status == 403:
        return NextcloudTalkForbiddenError(f"{label}: not allowed", status=status)
    if status == 404:
        return NextcloudTalkNotFoundError(f"{label}: not found", status=status)
    if status == 405:
        return NextcloudTalkNotAllowedError(f"{label}: not possible", status=status)
    if status == 406:
        # Talk's answer when a feature does not work across servers.
        return NextcloudTalkNotSupportedError(
            UnsupportedFeature.FEDERATED_FILES, status=status
        )
    if status == 412:
        if "csrf" in answer.ocs_message.lower():
            return NextcloudTalkPreconditionError("CSRF check failed", status=status)
        return NextcloudTalkPreconditionError("Lobby is active", status=status)
    if status == 413:
        return NextcloudTalkMessageTooLongError(None, None, status=status)
    if status == 429:
        return NextcloudTalkBruteForceError(
            "Too many failed logins from this address", status=status
        )
    if status == 503 and answer.headers.get("X-Nextcloud-Maintenance-Mode") == "1":
        return NextcloudTalkMaintenanceError("Maintenance mode", status=status)
    if status == 507:
        return NextcloudTalkStorageFullError("Storage full", status=status)
    if status >= 500:
        return NextcloudTalkServerError(f"{label}: server error", status=status)
    return NextcloudTalkInvalidResponseError(
        f"{label}: unexpected answer", status=status
    )


def _public_headers(user_agent: str) -> dict[str, str]:
    """Headers for requests without signing in."""
    return {
        "Accept": "application/json",
        "OCS-APIRequest": "true",
        "User-Agent": user_agent,
    }


# ---------------------------------------------------------------------------
# Before signing in
# ---------------------------------------------------------------------------


async def async_get_server_status(
    session: aiohttp.ClientSession, url: str, *, user_agent: str = USER_AGENT
) -> ServerStatus:
    """Check that ``url`` leads to Nextcloud (``/status.php``, no sign-in).

    Follows redirects on the same host, for example from http to https or
    to another path; ``ServerStatus.base_url`` is where they ended. A
    redirect to another host or from https to http raises
    ``NextcloudTalkRedirectError``: the sign-in would follow it. Raises
    ``NextcloudTalkNotNextcloudError`` if the answer is not Nextcloud's,
    ValueError if ``url`` is not an address, and connection or TLS errors
    as usual. ``installed`` and ``maintenance`` are left for the caller.
    """
    base = normalize_url(url)
    target = URL(f"{base}/status.php", encoded=True)
    for _hop in range(_MAX_STATUS_REDIRECTS + 1):
        answer = await _async_send(
            session,
            "GET",
            target,
            label="server status",
            headers=_public_headers(user_agent),
            max_size=_MAX_PUBLIC_ANSWER_SIZE,
        )
        location = answer.headers.get(aiohttp.hdrs.LOCATION)
        if answer.status not in _REDIRECT_STATUSES or not location:
            break
        target = _same_server_redirect(target, location, answer.status)
    else:
        raise NextcloudTalkInvalidResponseError(
            "server status: too many redirects", status=answer.status
        )
    if answer.status >= 500:
        raise _error_for(answer, "server status")
    body = answer.body
    if (
        answer.status != 200
        or not isinstance(body, Mapping)
        or not isinstance(body.get("installed"), bool)
        or _as_str(body.get("version")) is None
    ):
        raise NextcloudTalkNotNextcloudError(
            "No Nextcloud status at this address", status=answer.status
        )
    try:
        final_base = normalize_url(str(target))
    except ValueError:
        final_base = base
    return ServerStatus.from_api(body, final_base)


def _same_server_redirect(current: URL, location: str, status: int) -> URL:
    """Where a redirect of status.php leads, if it stays on the server.

    The same host is enough, with or without a new port or path; leaving
    https is not allowed. Raises ``NextcloudTalkRedirectError`` otherwise.
    """
    try:
        target = current.join(URL(location))
        origin = str(target.origin())
    except ValueError as err:
        raise NextcloudTalkInvalidResponseError(
            "server status: broken redirect", status=status
        ) from err
    if (
        target.host != current.host
        or target.scheme not in ("http", "https")
        or (current.scheme == "https" and target.scheme != "https")
    ):
        raise NextcloudTalkRedirectError(origin, status=status)
    return target


async def async_start_login_flow(
    session: aiohttp.ClientSession,
    url: str,
    *,
    device_name: str = LOGIN_FLOW_DEVICE_NAME,
) -> LoginFlow:
    """Start a browser sign-in (Login Flow v2) on the server at ``url``.

    ``device_name`` goes out as User-Agent; Nextcloud names the new app
    password after it. Must not look like a Talk app (see const.USER_AGENT).
    """
    base = normalize_url(url)
    answer = await _async_send(
        session,
        "POST",
        URL(f"{base}/index.php/login/v2", encoded=True),
        label="start browser sign-in",
        headers=_public_headers(device_name),
        max_size=_MAX_PUBLIC_ANSWER_SIZE,
    )
    if answer.status != 200:
        raise _error_for(answer, "start browser sign-in")
    body = answer.body
    poll = body.get("poll") if isinstance(body, Mapping) else None
    login_url = _as_str(body.get("login")) if isinstance(body, Mapping) else None
    poll_token = _as_str(poll.get("token")) if isinstance(poll, Mapping) else None
    # The address is opened in the person's browser: only plain web links.
    if (
        login_url is None
        or poll_token is None
        or not login_url.lower().startswith(("https://", "http://"))
    ):
        raise NextcloudTalkInvalidResponseError("Browser sign-in did not start")
    return LoginFlow(login_url=login_url, poll_token=poll_token)


async def async_poll_login_flow(
    session: aiohttp.ClientSession,
    url: str,
    poll_token: str,
    *,
    user_agent: str = USER_AGENT,
) -> LoginCredentials | None:
    """Ask once whether the browser sign-in was approved.

    Returns the credentials (Nextcloud hands them out only once) or None
    while the person has not approved yet; after 20 minutes the flow is
    gone and the answer stays None, so the caller keeps the time.

    Polls the address the person entered, not the ``poll.endpoint`` from
    the start answer: Nextcloud builds that one from its own host settings,
    which behind a reverse proxy can be an address Home Assistant cannot
    reach, and the token would go to a host nobody entered.
    """
    base = normalize_url(url)
    answer = await _async_send(
        session,
        "POST",
        URL(f"{base}/index.php/login/v2/poll", encoded=True),
        label="poll browser sign-in",
        headers=_public_headers(user_agent),
        form={"token": poll_token},
        max_size=_MAX_PUBLIC_ANSWER_SIZE,
    )
    if answer.status == 404:
        return None
    if answer.status != 200:
        raise _error_for(answer, "poll browser sign-in")
    body = answer.body
    login_name = _as_str(body.get("loginName")) if isinstance(body, Mapping) else None
    app_password = (
        _as_str(body.get("appPassword")) if isinstance(body, Mapping) else None
    )
    if login_name is None or app_password is None:
        raise NextcloudTalkInvalidResponseError("Sign-in answer without credentials")
    return LoginCredentials(login_name=login_name, app_password=app_password)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class NextcloudTalkClient:
    """Signed-in client for one Nextcloud account.

    One instance per config entry. ``login_name`` and ``app_password`` go
    into Basic auth; ``user_id`` (from ``/cloud/user``) is needed for file
    uploads and is fetched on demand when not given. Capabilities are
    cached by ``async_get_capabilities``; methods that need them fetch them
    once if that has not happened yet.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        login_name: str,
        app_password: str,
        user_id: str | None = None,
        *,
        user_agent: str = USER_AGENT,
    ) -> None:
        """Set up the client; ``session`` stays owned by the caller."""
        self._session = session
        self._base_url = normalize_url(base_url)
        self._user_id = user_id
        # Basic auth built by hand: aiohttp deprecates BasicAuth, and its
        # replacement is missing from the aiohttp of older Home Assistant
        # releases. UTF-8, because that is how Nextcloud reads the header.
        credentials = base64.b64encode(f"{login_name}:{app_password}".encode())
        self._headers: dict[str, str] = {
            "Accept": "application/json",
            "Authorization": f"Basic {credentials.decode('ascii')}",
            "OCS-APIRequest": "true",
            "User-Agent": user_agent,
        }
        self._capabilities: TalkCapabilities | None = None
        self._auth_failed = False

    @property
    def base_url(self) -> str:
        """Normalised address of the server."""
        return self._base_url

    @property
    def user_id(self) -> str | None:
        """Nextcloud user id, once known."""
        return self._user_id

    @property
    def capabilities(self) -> TalkCapabilities | None:
        """Capabilities from the last ``async_get_capabilities`` call."""
        return self._capabilities

    @property
    def auth_failed(self) -> bool:
        """Whether the app password was rejected (or revoked) before.

        From then on every method raises ``NextcloudTalkAuthError`` without
        sending anything.
        """
        return self._auth_failed

    @property
    def max_length(self) -> int:
        """Longest text message Talk accepts."""
        if self._capabilities is None:
            return DEFAULT_MAX_LENGTH
        return self._capabilities.max_length

    # -- transport ---------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        label: str,
        params: _Params | None = None,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        request_timeout: float = REQUEST_TIMEOUT,
        max_size: int | None = None,
        parse: bool = True,
    ) -> _Answer:
        """Send one signed-in request; ``path`` must be percent-encoded.

        Raises on network problems and on 401; every other status is
        returned for the caller to judge.
        """
        if self._auth_failed:
            raise NextcloudTalkAuthError("Not sent: the app password was rejected")
        headers = (
            self._headers
            if extra_headers is None
            else {**self._headers, **extra_headers}
        )
        answer = await _async_send(
            self._session,
            method,
            URL(f"{self._base_url}{path}", encoded=True),
            label=label,
            headers=headers,
            params=params,
            json_body=json_body,
            content=content,
            request_timeout=request_timeout,
            max_size=max_size,
            parse=parse,
        )
        if answer.status == 401:
            # Stop here for good: more failed logins would get the whole
            # address blocked by Nextcloud's brute-force protection.
            self._auth_failed = True
            raise NextcloudTalkAuthError("App password rejected", status=401)
        return answer

    @staticmethod
    def _check(answer: _Answer, label: str, ok: Collection[int] = (200,)) -> None:
        if answer.status not in ok:
            raise _error_for(answer, label)

    @staticmethod
    def _data(answer: _Answer, label: str) -> Any:
        if not answer.is_ocs:
            raise NextcloudTalkInvalidResponseError(f"{label}: not an OCS answer")
        return answer.ocs_data

    async def _require_capabilities(self) -> TalkCapabilities:
        if self._capabilities is None:
            return await self.async_get_capabilities()
        return self._capabilities

    async def _require_user_id(self) -> str:
        if self._user_id is None:
            return (await self.async_get_user()).id
        return self._user_id

    # -- account -----------------------------------------------------------

    async def async_get_user(self) -> User:
        """Return the signed-in account and remember its user id.

        Also the cheapest way to check that the app password works.
        """
        label = "read account"
        answer = await self._request("GET", f"{_OCS}/cloud/user", label=label)
        self._check(answer, label)
        user = User.from_api(self._data(answer, label))
        self._user_id = user.id
        return user

    async def async_get_capabilities(self) -> TalkCapabilities:
        """Return (and cache) what the server and Talk can do.

        Raises ``NextcloudTalkUnavailableError`` when Talk is not enabled
        for the account, not installed, or too old for this integration.
        """
        label = "read capabilities"
        answer = await self._request("GET", f"{_OCS}/cloud/capabilities", label=label)
        self._check(answer, label)
        data = self._data(answer, label)
        if not isinstance(data, Mapping):
            raise NextcloudTalkInvalidResponseError(f"{label}: no data")
        capabilities = data.get("capabilities")
        spreed = (
            capabilities.get("spreed") if isinstance(capabilities, Mapping) else None
        )
        if not isinstance(spreed, Mapping) or not spreed:
            raise await self._talk_unavailable()
        parsed = TalkCapabilities.from_api(data)
        if not parsed.is_supported:
            raise NextcloudTalkUnavailableError(
                UnavailableReason.TALK_TOO_OLD, talk_version=parsed.talk_version
            )
        self._capabilities = parsed
        return parsed

    async def _talk_unavailable(self) -> NextcloudTalkError:
        """Tell "Talk off for this account" from "Talk not installed".

        Both hide Talk from the capabilities. The room list then answers 403
        (account not in Talk's allowed groups) or 404 (no such route).
        """
        label = "check Talk"
        answer = await self._request(
            "GET", _TALK_ROOM, label=label, params=_ROOM_LIST_PARAMS
        )
        if answer.status == 403:
            return NextcloudTalkUnavailableError(
                UnavailableReason.TALK_DISABLED, status=403
            )
        if answer.status in (200, 404):
            return NextcloudTalkUnavailableError(
                UnavailableReason.TALK_MISSING, status=answer.status
            )
        return _error_for(answer, label)

    async def async_create_app_password(
        self, *, device_name: str = LOGIN_FLOW_DEVICE_NAME
    ) -> str | None:
        """Get an app password for the account password this client uses.

        Nextcloud names the new app password after ``device_name`` (sent
        as User-Agent) under **Settings → Security**. Returns None when
        the client already signs in with an app password: Nextcloud then
        refuses with 403, which does not count as a failed login.
        """
        label = "create app password"
        answer = await self._request(
            "GET",
            f"{_OCS}/core/getapppassword",
            label=label,
            extra_headers={"User-Agent": device_name},
        )
        if answer.status == 403:
            return None
        self._check(answer, label)
        data = self._data(answer, label)
        password = (
            _as_str(data.get("apppassword")) if isinstance(data, Mapping) else None
        )
        if not password:
            raise NextcloudTalkInvalidResponseError(f"{label}: no app password")
        return password

    async def async_revoke_app_password(self) -> None:
        """Delete the app password this client signs in with.

        Call it once, as the very last request: afterwards every request
        with this password would count as a failed login, so the client
        refuses to send any.
        """
        label = "revoke app password"
        answer = await self._request("DELETE", f"{_OCS}/core/apppassword", label=label)
        self._check(answer, label)
        self._auth_failed = True

    # -- conversations -----------------------------------------------------

    async def async_get_rooms(self) -> list[Room]:
        """Return every conversation of the account, archived ones included.

        This list is also the safe way to check that a conversation still
        exists: GET /room/{token} counts unknown tokens as brute-force
        attempts.
        """
        label = "read conversations"
        answer = await self._request(
            "GET", _TALK_ROOM, label=label, params=_ROOM_LIST_PARAMS
        )
        self._check(answer, label)
        data = self._data(answer, label)
        if not isinstance(data, list):
            raise NextcloudTalkInvalidResponseError(f"{label}: not a list")
        rooms = [room for item in data if (room := Room.from_api(item)) is not None]
        if len(rooms) != len(data):
            _LOGGER.debug(
                "Skipped %s conversations without a token", len(data) - len(rooms)
            )
        return rooms

    async def async_find_room(self, token: str) -> Room | None:
        """Return the conversation with ``token``, or None if the account has none."""
        _checked_token(token)
        for room in await self.async_get_rooms():
            if room.token == token:
                return room
        return None

    async def async_search_users(
        self, query: str, *, limit: int = 20
    ) -> list[UserMatch]:
        """Find Nextcloud users for a one-to-one chat (by name, id or e-mail).

        Uses the same search as Talk's "New conversation" dialog. The own
        account is left out. Which users show up depends on the server's
        sharing settings (some servers only find exact matches).
        """
        label = "search users"
        params = [
            ("search", query.strip()),
            ("itemType", "call"),
            ("itemId", "new"),
            ("shareTypes[]", "0"),
            ("limit", str(max(1, limit))),
        ]
        answer = await self._request(
            "GET", f"{_OCS}/core/autocomplete/get", label=label, params=params
        )
        self._check(answer, label)
        data = self._data(answer, label)
        if not isinstance(data, list):
            raise NextcloudTalkInvalidResponseError(f"{label}: not a list")
        return [
            match
            for item in data
            if (match := UserMatch.from_api(item)) is not None
            and match.id != self._user_id
        ]

    async def async_create_one_to_one(self, user_id: str) -> Room:
        """Open the one-to-one chat with ``user_id`` and return it.

        Talk returns the existing chat if there is one (200) and creates it
        otherwise (201). An unknown user raises ``NextcloudTalkNotFoundError``.
        """
        label = "start one-to-one chat"
        answer = await self._request(
            "POST",
            _TALK_ROOM,
            label=label,
            json_body={"roomType": int(RoomType.ONE_TO_ONE), "invite": user_id},
        )
        self._check(answer, label, ok=(200, 201))
        room = Room.from_api(self._data(answer, label))
        if room is None:
            raise NextcloudTalkInvalidResponseError(f"{label}: no conversation")
        return room

    # -- chat --------------------------------------------------------------

    def check_text(self, message: str) -> None:
        """Raise the error Talk would give for ``message``: empty or too long.

        Runs before anything is sent, also for callers that read something
        first, such as the message before an edit.
        """
        length = message_length(message)
        if length == 0:
            raise NextcloudTalkBadRequestError("message")
        if length > self.max_length:
            raise NextcloudTalkMessageTooLongError(length, self.max_length)

    async def async_send_message(
        self,
        token: str,
        message: str,
        *,
        silent: bool = False,
        reply_to: int | None = None,
        reference_id: str | None = None,
    ) -> SendResult:
        """Post a text message (Markdown) to the conversation ``token``.

        ``silent`` sends it without push notifications, ``reply_to`` quotes
        an earlier message. ``reference_id`` defaults to a new random one.
        Checks the length before sending. Not retried on errors.
        """
        token = _checked_token(token)
        self.check_text(message)
        reference = _new_reference_id(reference_id)
        body: dict[str, Any] = {"message": message, "referenceId": reference}
        if silent:
            body["silent"] = True
        if reply_to is not None:
            body["replyTo"] = _checked_id(reply_to)
        label = "send message"
        answer = await self._request(
            "POST", f"{_TALK_CHAT}/{token}", label=label, json_body=body
        )
        if answer.status == 413:
            raise NextcloudTalkMessageTooLongError(
                message_length(message), self.max_length, status=413
            )
        self._check(answer, label, ok=(201,))
        # The answer is the new message; it is null when the message is not
        # visible to the sender.
        data = answer.ocs_data
        message_id = _as_int(data.get("id")) if isinstance(data, Mapping) else None
        return SendResult(reference_id=reference, message_id=message_id)

    async def async_send_file(
        self,
        token: str,
        content: bytes,
        file_name: str,
        *,
        mime_type: str | None = None,
        caption: str | None = None,
        silent: bool = False,
        reply_to: int | None = None,
        reference_id: str | None = None,
        federated: bool = False,
    ) -> SendResult:
        """Share a file in the conversation ``token`` as one chat message.

        ``caption`` (Markdown) is shown with the file, in the same message
        and the same push notification. Uses Talk's attachment endpoint
        (Talk 24+, no share limit) and falls back to a classic share in the
        attachment folder (``/Talk``) when the server has it switched off.
        Uploaded files stay on the account: deleting them would leave
        "file no longer available" in the chat.

        ``federated`` marks a conversation hosted on another server
        (``Room.is_federated``), which takes no files. The attachment
        endpoint says so before the upload; a classic share would only
        fail after it, as "conversation not found".
        """
        token = _checked_token(token)
        if federated:
            raise NextcloudTalkNotSupportedError(UnsupportedFeature.FEDERATED_FILES)
        capabilities = await self._require_capabilities()
        if not capabilities.attachments_allowed:
            raise NextcloudTalkNotSupportedError(UnsupportedFeature.ATTACHMENTS)
        caption_text = (caption or "").strip(_PHP_WHITESPACE)
        if caption_text:
            length = caption_length(caption_text)
            if length > capabilities.caption_max_length:
                raise NextcloudTalkMessageTooLongError(
                    length, capabilities.caption_max_length
                )
        reference = _new_reference_id(reference_id)
        meta: dict[str, Any] = {}
        if caption_text:
            meta["caption"] = caption_text
        if silent:
            meta["silent"] = True
        if reply_to is not None:
            meta["replyTo"] = _checked_id(reply_to)
        # Talk wants the metadata as a JSON *string*; as an object the
        # attachment endpoint answers 400.
        talk_meta = json.dumps(meta)
        name = safe_file_name(file_name)
        user_id = await self._require_user_id()

        message_id: int | None = None
        if capabilities.conversation_subfolders:
            try:
                await self._post_attachment(
                    token, user_id, content, name, mime_type, reference, talk_meta
                )
            except _SubfoldersDisabled:
                _LOGGER.debug("Attachment endpoint switched off, sharing the file")
                message_id = await self._post_share(
                    token, user_id, content, name, mime_type, reference, talk_meta
                )
        else:
            message_id = await self._post_share(
                token, user_id, content, name, mime_type, reference, talk_meta
            )
        if message_id is None:
            message_id = await self._async_find_message_id(token, reference)
        return SendResult(reference_id=reference, message_id=message_id)

    async def _post_attachment(
        self,
        token: str,
        user_id: str,
        content: bytes,
        name: str,
        mime_type: str | None,
        reference: str,
        talk_meta: str,
    ) -> None:
        """Attachment endpoint: Draft folder, upload, then post the message.

        The upload goes to a random name in the Draft folder, which nobody
        else can see; Talk moves it to the shared folder under ``name`` and
        resolves name conflicts itself.
        """
        label = "prepare attachment"
        answer = await self._request(
            "POST",
            f"{_TALK_CHAT}/{token}/attachment/folder",
            label=label,
            json_body={"fileNames": [name]},
        )
        if answer.status == 501:
            raise _SubfoldersDisabled
        self._check(answer, label)
        data = self._data(answer, label)
        folder = _as_str(data.get("folder")) if isinstance(data, Mapping) else None
        segments = [segment for segment in (folder or "").split("/") if segment]
        if not segments or any(segment in (".", "..") for segment in segments):
            raise NextcloudTalkInvalidResponseError(f"{label}: no usable folder")
        file_path = "/".join(
            [*segments, f"{secrets.token_hex(16)}{_file_suffix(name)}"]
        )
        await self._webdav_put(user_id, file_path, content, mime_type)

        label = "post attachment"
        answer = await self._request(
            "POST",
            f"{_TALK_CHAT}/{token}/attachment",
            label=label,
            json_body={
                "filePath": file_path,
                "referenceId": reference,
                "talkMetaData": talk_meta,
                "fileName": name,
            },
        )
        if answer.status == 501:
            # Switched off between the two calls; the file stays in the
            # Draft folder, which only this account sees.
            raise _SubfoldersDisabled
        self._check(answer, label)

    async def _post_share(
        self,
        token: str,
        user_id: str,
        content: bytes,
        name: str,
        mime_type: str | None,
        reference: str,
        talk_meta: str,
    ) -> int | None:
        """Classic share: upload to the attachment folder, share to the room.

        Returns the message id when it was already looked up, else None.
        The file name gets a time stamp and a random part: overwriting an
        existing file would change it in older messages too, and sharing
        the same file twice is refused.
        """
        capabilities = await self._require_capabilities()
        folder = capabilities.attachments_folder.strip("/")
        suffix = _file_suffix(name)
        stem = name[: len(name) - len(suffix)] if suffix else name
        unique = (
            f"{stem} {datetime.now():%Y-%m-%d %H-%M-%S} {secrets.token_hex(3)}{suffix}"
        )
        path = f"{folder}/{unique}" if folder else unique
        await self._webdav_put(user_id, path, content, mime_type, parents=folder)

        label = "share file"
        answer = await self._request(
            "POST",
            _SHARES,
            label=label,
            json_body={
                "path": f"/{path}",
                "shareType": _SHARE_TYPE_ROOM,
                "shareWith": token,
                "permissions": 1,
                "referenceId": reference,
                "talkMetaData": talk_meta,
            },
        )
        if answer.status == 429:
            if "maximum delay" in answer.ocs_message.lower():
                raise NextcloudTalkBruteForceError(
                    "Too many failed logins from this address", status=429
                )
            raise NextcloudTalkShareLimitError(
                "Nextcloud allows 20 file shares in 10 minutes", status=429
            )
        if answer.status == 403:
            # "Already shared with this conversation": Talk posts the
            # message anyway. The text is translated, so check the chat.
            message_id = await self._async_find_message_id(token, reference, warn=False)
            if message_id is None:
                raise _error_for(answer, label)
            return message_id
        self._check(answer, label)
        return None

    async def _webdav_put(
        self,
        user_id: str,
        path: str,
        content: bytes,
        mime_type: str | None,
        *,
        parents: str | None = None,
    ) -> None:
        """Upload ``content`` to ``path`` (relative to the user's files).

        Never overwrites (``If-None-Match: *``). With ``parents``, a missing
        folder (409) is created and the upload tried once more.
        """
        label = "upload file"
        dav_path = f"{_DAV_FILES}/{quote(user_id, safe='')}/{_quote_path(path)}"
        headers = {
            "Content-Type": mime_type or "application/octet-stream",
            "If-None-Match": "*",
        }
        answer = await self._request(
            "PUT",
            dav_path,
            label=label,
            content=content,
            extra_headers=headers,
            request_timeout=UPLOAD_TIMEOUT,
        )
        if answer.status == 409 and parents:
            await self._webdav_mkdirs(user_id, parents)
            answer = await self._request(
                "PUT",
                dav_path,
                label=label,
                content=content,
                extra_headers=headers,
                request_timeout=UPLOAD_TIMEOUT,
            )
        if answer.status == 413:
            raise NextcloudTalkFileTooLargeError("File too large", status=413)
        if answer.status == 412:
            raise NextcloudTalkInvalidResponseError(
                "A file with this name exists already", status=412
            )
        self._check(answer, label, ok=(201, 204))

    async def async_download_file(self, file: TalkFile, max_size: int) -> bytes:
        """Return the content of a file someone shared in a conversation.

        Raises ``NextcloudTalkFileGoneError`` if the account cannot find the
        file (any more), and gives up on a file larger than ``max_size``.
        """
        label = "download file"
        if file.path is None:
            raise NextcloudTalkFileGoneError(f"{label}: not on this server")
        user_id = await self._require_user_id()
        answer = await self._request(
            "GET",
            f"{_DAV_FILES}/{quote(user_id, safe='')}/{_quote_path(file.path)}",
            label=label,
            request_timeout=DOWNLOAD_TIMEOUT,
            max_size=max_size,
            parse=False,
        )
        if answer.status == 404:
            raise NextcloudTalkFileGoneError(f"{label}: not found", status=404)
        self._check(answer, label)
        return answer.raw

    async def _webdav_mkdirs(self, user_id: str, folder: str) -> None:
        """Create ``folder`` and its parents; existing ones answer 405."""
        label = "create folder"
        done: list[str] = []
        for segment in folder.split("/"):
            if not segment:
                continue
            done.append(segment)
            answer = await self._request(
                "MKCOL",
                f"{_DAV_FILES}/{quote(user_id, safe='')}/{_quote_path('/'.join(done))}",
                label=label,
            )
            self._check(answer, label, ok=(201, 405))

    async def _async_find_message_id(
        self, token: str, reference: str, *, warn: bool = True
    ) -> int | None:
        """Find the id of the message with ``reference`` among the newest.

        Returns None (and logs a warning if ``warn``) when it does not show
        up; the message itself was sent, so this is not an error.
        """
        for attempt in range(REFERENCE_LOOKUP_ATTEMPTS):
            if attempt:
                await asyncio.sleep(REFERENCE_LOOKUP_DELAY)
            try:
                messages = await self.async_get_messages(
                    token, limit=_REFERENCE_LOOKUP_LIMIT
                )
            except NextcloudTalkError as err:
                if warn:
                    _LOGGER.warning(
                        "The file was sent, but its message ID could not be read: %s",
                        err,
                    )
                return None
            for chat_message in messages:
                if chat_message.reference_id == reference:
                    return chat_message.id
        if warn:
            _LOGGER.warning(
                "The file was sent, but its message ID was not found; editing, "
                "deleting and reactions need it"
            )
        return None

    async def async_get_messages(
        self, token: str, *, limit: int = 50
    ) -> list[ChatMessage]:
        """Return the newest messages of a conversation, newest first.

        Leaves the read marker, the account's online status and its
        notifications as they are. ``limit`` is capped at 200 by Talk.
        """
        messages, _ = await self._async_history(token, limit)
        return messages

    async def async_get_newest_message_id(self, token: str) -> int:
        """ID of the newest message of a conversation; 0 if it has none.

        Talk hides some messages from the account, so the newest one can be
        missing from the list; Talk still names it in a header.
        """
        messages, last_given = await self._async_history(token, 1)
        return max([last_given or 0, *(message.id for message in messages)])

    async def _async_history(
        self, token: str, limit: int
    ) -> tuple[list[ChatMessage], int | None]:
        """The newest messages, and the ID of the last one Talk looked at."""
        token = _checked_token(token)
        params = {
            "lookIntoFuture": "0",
            "limit": str(min(max(1, limit), 200)),
            "setReadMarker": "0",
            "noStatusUpdate": "1",
        }
        if self._capabilities and self._capabilities.has_feature(
            "chat-keep-notifications"
        ):
            params["markNotificationsAsRead"] = "0"
        label = "read messages"
        answer = await self._request(
            "GET", f"{_TALK_CHAT}/{token}", label=label, params=params
        )
        if answer.status == 304:
            return [], None  # no messages at all
        self._check(answer, label)
        data = self._data(answer, label)
        if not isinstance(data, list):
            raise NextcloudTalkInvalidResponseError(f"{label}: not a list")
        messages = [
            chat_message
            for item in data
            if (chat_message := ChatMessage.from_api(item)) is not None
        ]
        return messages, _as_int(answer.headers.get("X-Chat-Last-Given"))

    async def async_wait_for_messages(
        self, token: str, last_known_id: int, *, wait: int = POLL_TIMEOUT
    ) -> tuple[list[ChatMessage], int]:
        """Wait for messages newer than ``last_known_id`` (long polling).

        Talk answers as soon as something new arrives, or after ``wait``
        seconds (at most 30) with nothing. Returns the new messages, oldest
        first, and the ID to wait from next time. Talk sets the read marker
        of the account, as a Talk app does for an open chat, so people see
        that Home Assistant got their message; the online status of the
        account stays as it is.
        """
        token = _checked_token(token)
        wait = min(max(0, wait), POLL_TIMEOUT)
        params = {
            "lookIntoFuture": "1",
            "lastKnownMessageId": str(max(0, last_known_id)),
            "timeout": str(wait),
            "limit": "100",
            "noStatusUpdate": "1",
        }
        label = "wait for messages"
        answer = await self._request(
            "GET",
            f"{_TALK_CHAT}/{token}",
            label=label,
            params=params,
            request_timeout=wait + POLL_GRACE,
        )
        if answer.status == 304:
            return [], last_known_id  # nothing new in time
        self._check(answer, label)
        data = self._data(answer, label)
        if not isinstance(data, list):
            raise NextcloudTalkInvalidResponseError(f"{label}: not a list")
        messages = sorted(
            (
                chat_message
                for item in data
                if (chat_message := ChatMessage.from_api(item)) is not None
            ),
            key=lambda chat_message: chat_message.id,
        )
        # Talk names the last message it looked at, which can be newer than
        # the last one it returned (messages the account may not see).
        next_id = max(
            last_known_id,
            _as_int(answer.headers.get("X-Chat-Last-Given")) or 0,
            *(chat_message.id for chat_message in messages),
        )
        return messages, next_id

    async def async_get_message(self, token: str, message_id: int) -> ChatMessage:
        """Return one message of a conversation.

        Talk has no endpoint for a single message; its context (the message
        and its neighbours, since Talk 16) holds it. Raises
        ``NextcloudTalkNotFoundError`` if the conversation has no message
        with this ID.
        """
        token = _checked_token(token)
        message_id = _checked_id(message_id)
        label = "read message"
        answer = await self._request(
            "GET",
            f"{_TALK_CHAT}/{token}/{message_id}/context",
            label=label,
            params={"limit": "1"},
        )
        # 304: the conversation has no messages at all.
        if answer.status != 304:
            self._check(answer, label)
            data = self._data(answer, label)
            if not isinstance(data, list):
                raise NextcloudTalkInvalidResponseError(f"{label}: not a list")
            for item in data:
                chat_message = ChatMessage.from_api(item)
                if chat_message is not None and chat_message.id == message_id:
                    return chat_message
        raise NextcloudTalkNotFoundError(f"{label}: not found")

    async def async_edit_message(
        self, token: str, message_id: int, message: str
    ) -> None:
        """Replace the text of a message (or the caption of a file message).

        Possible for 24 hours (in "Note to self" always); older messages
        raise ``NextcloudTalkEditTooOldError``.
        """
        token = _checked_token(token)
        message_id = _checked_id(message_id)
        self.check_text(message)
        label = "edit message"
        answer = await self._request(
            "PUT",
            f"{_TALK_CHAT}/{token}/{message_id}",
            label=label,
            json_body={"message": message},
        )
        if answer.status == 413:
            # No numbers: for a file message Talk counts the caption as
            # JSON, which is longer than the text measured here.
            raise NextcloudTalkMessageTooLongError(None, None, status=413)
        # 202: done, but a bot or bridge in the conversation gets a copy.
        self._check(answer, label, ok=(200, 202))

    async def async_delete_message(self, token: str, message_id: int) -> None:
        """Delete a message for everyone (no time limit since Talk 19)."""
        token = _checked_token(token)
        message_id = _checked_id(message_id)
        label = "delete message"
        answer = await self._request(
            "DELETE", f"{_TALK_CHAT}/{token}/{message_id}", label=label
        )
        self._check(answer, label, ok=(200, 202))

    def _check_reaction(self, reaction: str) -> str:
        capabilities = self._capabilities
        if capabilities is not None and not capabilities.supports_reactions:
            raise NextcloudTalkNotSupportedError(UnsupportedFeature.REACTIONS)
        text = reaction.strip()
        if not text:
            raise NextcloudTalkBadRequestError("reaction")
        return text

    async def async_add_reaction(
        self, token: str, message_id: int, reaction: str
    ) -> None:
        """React to a message with one emoji (also to own messages).

        Talk itself checks that it is a single emoji and answers 400
        otherwise (``NextcloudTalkBadRequestError`` with ``error`` "reaction").
        """
        token = _checked_token(token)
        message_id = _checked_id(message_id)
        text = self._check_reaction(reaction)
        label = "add reaction"
        answer = await self._request(
            "POST",
            f"{_TALK_REACTION}/{token}/{message_id}",
            label=label,
            json_body={"reaction": text},
        )
        if answer.status == 400:
            raise NextcloudTalkBadRequestError("reaction", status=400)
        # 200: the account had reacted with this emoji already.
        self._check(answer, label, ok=(200, 201))

    async def async_remove_reaction(
        self, token: str, message_id: int, reaction: str
    ) -> None:
        """Remove the account's reaction.

        Raises ``NextcloudTalkReactionNotFoundError`` if it had none with
        this emoji on the message.
        """
        token = _checked_token(token)
        message_id = _checked_id(message_id)
        text = self._check_reaction(reaction)
        label = "remove reaction"
        # As query parameter: PHP reads no form body on DELETE.
        answer = await self._request(
            "DELETE",
            f"{_TALK_REACTION}/{token}/{message_id}",
            label=label,
            params={"reaction": text},
        )
        if answer.status == 400:
            raise NextcloudTalkBadRequestError("reaction", status=400)
        if answer.status == 404:
            raise NextcloudTalkReactionNotFoundError(f"{label}: not found", status=404)
        self._check(answer, label)
