"""Attachments of the send action: media, a file path or an address.

Every source ends up as an ``Attachment``: the bytes, their MIME type and a
file name with a matching extension. Nextcloud picks the preview in the
chat by the extension, so it has to fit the content.

Addresses typed in by people are only loaded when Home Assistant allows
them (``allowlist_external_urls``), and file paths only from allowed
folders (``allowlist_external_dirs``). Otherwise anyone who may run actions
could make Home Assistant fetch pages from the home network, such as a
router's status page, and post them to a chat.
"""

from __future__ import annotations

import errno
import logging
import mimetypes
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final

import aiohttp
from aiohttp import hdrs
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.media_source import (
    MediaSourceError,
    async_get_media_image,
    async_resolve_media,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import get_url
from yarl import URL

from .api import safe_file_name
from .const import DOMAIN, DOWNLOAD_TIMEOUT, MAX_ATTACHMENT_SIZE

_LOGGER = logging.getLogger(__name__)

# A redirect may lead anywhere, so for addresses people type in every hop
# is checked against the allowlist before it is requested.
_REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS: Final = 5

# How long a signed link to a file of Home Assistant itself stays valid.
_SIGNED_PATH_VALIDITY: Final = timedelta(minutes=5)

_CHUNK_SIZE: Final = 64 * 1024
_OCTET_STREAM: Final = "application/octet-stream"

# File name for media without a usable name, by the first part of the MIME
# type (image upload stores every picture as "original").
_GENERIC_NAMES: Final = {"image": "image", "video": "video", "audio": "audio"}

# Top folders of the host with system files, keys or backups. The error for
# a file there names no YAML to allow the folder: copying it would let
# everyone who may run actions send those files to a chat.
_PROTECTED_TOP_FOLDERS: Final = frozenset(
    {
        "backup",
        "bin",
        "boot",
        "dev",
        "etc",
        "lib",
        "lib64",
        "proc",
        "root",
        "run",
        "sbin",
        "ssl",
        "sys",
        "usr",
        "var",
    }
)
# The same inside the configuration folder (backups of container installs).
_PROTECTED_CONFIG_FOLDERS: Final = frozenset({"backups"})

# Where the media folder is when Home Assistant does not name one.
_DEFAULT_MEDIA_FOLDER: Final = "/media"


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file ready to send to Talk."""

    content: bytes = field(repr=False)
    mime_type: str
    file_name: str


class _FileNotAllowedError(Exception):
    """The path is outside the folders Home Assistant may read.

    ``folder`` is the folder to name in the text (``_not_allowed``);
    ``protected`` marks folders that should never be allowed.
    """

    def __init__(self, folder: Path, *, protected: bool) -> None:
        """Store the folder and whether it holds secrets or system files."""
        super().__init__(str(folder))
        self.folder = folder
        self.protected = protected


class _FileMissingError(Exception):
    """There is no file at the path, or it is a folder."""


class _TooLargeError(Exception):
    """The file is larger than MAX_ATTACHMENT_SIZE."""


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def _max_size() -> str:
    return f"{MAX_ATTACHMENT_SIZE // (1024 * 1024)} MB"


def _too_large() -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="attachment_too_large",
        translation_placeholders={"max_size": _max_size()},
    )


def _empty() -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key="attachment_empty"
    )


def _media_unavailable(err: Exception, *, by_user: bool) -> HomeAssistantError:
    """Media that could not be loaded.

    ``by_user`` marks causes in the selection itself (unknown item, camera
    switched off), which are no fault of Home Assistant. The reason is
    technical and English, so it only goes to the log.
    """
    _LOGGER.debug("Could not load the media: %s", str(err) or type(err).__name__)
    error_class = ServiceValidationError if by_user else HomeAssistantError
    return error_class(translation_domain=DOMAIN, translation_key="media_unavailable")


def _origin(url: URL) -> str:
    """Scheme, host and port only: paths and queries may hold secrets."""
    try:
        return str(url.origin())
    except ValueError:
        return "?"


def _download_failed(url: URL, error: str) -> HomeAssistantError:
    """The download failed; ``error`` goes to the log only."""
    origin = _origin(url)
    _LOGGER.debug("Could not download the attachment from %s: %s", origin, error)
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="download_failed",
        translation_placeholders={"url": origin},
    )


def _file_read_failed(path: str, err: OSError) -> HomeAssistantError:
    """The file could not be read; the reason goes to the log only."""
    _LOGGER.debug("Could not read %s: %s", path, err.strerror or type(err).__name__)
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="file_read_failed",
        translation_placeholders={"path": path},
    )


def _media_folder(hass: HomeAssistant) -> str:
    """The media folder, where files work without any configuration."""
    return next(iter(hass.config.media_dirs.values()), _DEFAULT_MEDIA_FOLDER)


def _is_protected(folder: Path, config_dir: Path) -> bool:
    """Whether ``folder`` holds secrets or system files.

    That is the configuration folder (secrets.yaml) and every folder above
    it, hidden folders (.storage holds the tokens of all integrations),
    backups and the system folders of the host. Inside the configuration
    folder only its own subfolders count, since it is often hidden itself
    (~/.homeassistant).
    """
    if folder == config_dir or folder in config_dir.parents:
        return True
    if folder.is_relative_to(config_dir):
        parts = folder.relative_to(config_dir).parts
        if parts[0] in _PROTECTED_CONFIG_FOLDERS:
            return True
    else:
        parts = folder.parts[1:]
        if parts[0] in _PROTECTED_TOP_FOLDERS:
            return True
    return any(part.startswith(".") for part in parts)


# ---------------------------------------------------------------------------
# Names and types
# ---------------------------------------------------------------------------


def _guess_type(name: str) -> str | None:
    return mimetypes.guess_type(name, strict=False)[0]


def _file_name(hint: str | None, mime_type: str) -> str:
    """A safe file name whose extension fits ``mime_type``.

    Keeps the extension of ``hint`` when it is a known one; otherwise adds
    the usual extension of the MIME type (``camera.front_door`` becomes
    ``camera.front_door.jpg``).
    """
    generic = _GENERIC_NAMES.get(mime_type.split("/", 1)[0], "file")
    name = safe_file_name(hint) if hint and hint.strip() else generic
    if _guess_type(name) is None and mime_type != _OCTET_STREAM:
        extension = mimetypes.guess_extension(mime_type, strict=False)
        if extension:
            name = safe_file_name(f"{name}{extension}")
    return name


def _content_type(headers: Mapping[str, str]) -> str | None:
    """MIME type of a response without parameters such as charset."""
    value = headers.get(hdrs.CONTENT_TYPE, "").split(";", 1)[0].strip().lower()
    return value or None


def _attachment(content: bytes, mime_type: str | None, hint: str | None) -> Attachment:
    """Check the size and pick type and name."""
    if not content:
        raise _empty()
    if len(content) > MAX_ATTACHMENT_SIZE:
        raise _too_large()
    if not mime_type or mime_type == _OCTET_STREAM:
        mime_type = (hint and _guess_type(hint)) or _OCTET_STREAM
    return Attachment(content, mime_type, _file_name(hint, mime_type))


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _open_without_waiting(path: str, flags: int) -> int:
    """Open like ``open()``, but do not wait for a writer on a named pipe."""
    return os.open(path, flags | os.O_NONBLOCK)


def _check_file(info: os.stat_result, path: Path) -> None:
    """Check that ``path`` is a regular file within the size limit.

    Anything that is not a regular file counts as missing: a named pipe
    would block a worker thread, and a device such as /dev/zero reports
    size 0 and never ends.
    """
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(errno.ENOENT, "Not a regular file", str(path))
    if info.st_size > MAX_ATTACHMENT_SIZE:
        raise _TooLargeError


def _read_path(path: Path) -> bytes:
    """Read a file of at most MAX_ATTACHMENT_SIZE bytes. Blocking.

    Checked before opening, and again on the open file in case the path
    changed in between. The read stops one byte past the limit, so
    ``_attachment`` still refuses a file that reports a wrong size.
    """
    _check_file(path.stat(), path)
    with open(path, "rb", opener=_open_without_waiting) as file:
        _check_file(os.fstat(file.fileno()), path)
        return file.read(MAX_ATTACHMENT_SIZE + 1)


def _not_allowed(
    hass: HomeAssistant, given: Path, resolved: Path
) -> _FileNotAllowedError:
    """The error for a file outside the allowed folders. Blocking.

    ``given`` is the folder of the path as the action gave it, ``resolved``
    the folder its link leads to, if the file is a link. Home Assistant
    checks the resolved path, so that is the folder to allow. Only when
    the given folder is blocked for good does the text name it instead:
    /etc/os-release is a link to /usr/lib/os-release, and the text should
    say /etc.
    """
    config_dir = Path(hass.config.config_dir).resolve()
    if not hass.config.is_allowed_path(str(given)) and _is_protected(given, config_dir):
        return _FileNotAllowedError(given, protected=True)
    return _FileNotAllowedError(resolved, protected=_is_protected(resolved, config_dir))


def _read_allowed_file(hass: HomeAssistant, path: str) -> bytes:
    """Read ``path`` if Home Assistant may. Blocking.

    The path is resolved once, and the check and the read use that same
    path, so a link in ``www`` cannot point outside the allowed folders.
    Swapping the link right after the check no longer changes what is
    read. The allowlist is checked before anything else, so the answer
    does not tell whether a file elsewhere exists.
    """
    file = Path(path).resolve()
    if not hass.config.is_allowed_path(str(file)):
        raise _not_allowed(hass, Path(path).parent.resolve(), file.parent)
    try:
        return _read_path(file)
    except (FileNotFoundError, NotADirectoryError) as err:
        raise _FileMissingError from err


async def async_file_attachment(hass: HomeAssistant, path: str) -> Attachment:
    """Load a file from the Home Assistant host (``attachment_file``).

    Relative paths count from the configuration folder, so ``www/x.jpg``
    is the file that ``/local/x.jpg`` serves.
    """
    full_path = hass.config.path(path.strip())
    try:
        content = await hass.async_add_executor_job(_read_allowed_file, hass, full_path)
    except _FileNotAllowedError as err:
        folder = str(err.folder)
        media = _media_folder(hass)
        if err.protected:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="file_not_allowed_protected",
                translation_placeholders={"folder": folder, "media": media},
            ) from err
        # The text names the setting in one line: the action dialog drops
        # line breaks, so a YAML snippet could not be copied from there.
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="file_not_allowed",
            translation_placeholders={"folder": folder, "media": media},
        ) from err
    except _FileMissingError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="file_not_found",
            translation_placeholders={"path": full_path},
        ) from err
    except _TooLargeError as err:
        raise _too_large() from err
    except OSError as err:
        raise _file_read_failed(full_path, err) from err
    name = os.path.basename(full_path)
    return _attachment(content, _guess_type(name), name)


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


def _check_allowed(hass: HomeAssistant, url: URL) -> None:
    """Raise unless Home Assistant may load ``url``.

    Credentials in the address (``https://user:pass@host/``) are left out
    of the check, as the allowlist holds plain addresses.
    """
    if url.scheme not in ("http", "https") or not url.host:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="url_not_supported"
        )
    if hass.config.is_allowed_external_url(str(url.with_user(None))):
        return
    allowed = f"{_origin(url)}/"
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="url_not_allowed",
        translation_placeholders={"url": allowed},
    )


async def _async_read_limited(response: aiohttp.ClientResponse) -> bytes:
    """Read the body, giving up as soon as it is too large."""
    length = response.headers.get(hdrs.CONTENT_LENGTH, "")
    if length.isdigit() and int(length) > MAX_ATTACHMENT_SIZE:
        raise _too_large()
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
        size += len(chunk)
        if size > MAX_ATTACHMENT_SIZE:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def _async_download(
    hass: HomeAssistant, url: URL, *, check_allowed: bool
) -> tuple[bytes, str | None, str]:
    """Download ``url``; returns content, MIME type and a name hint.

    Always verifies the certificate. With ``check_allowed`` the address
    and every redirect must be on the allowlist.
    """
    session = async_get_clientsession(hass)
    timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
    try:
        for _hop in range(_MAX_REDIRECTS + 1):
            if check_allowed:
                _check_allowed(hass, url)
            async with session.get(
                url, timeout=timeout, allow_redirects=not check_allowed
            ) as response:
                location = response.headers.get(hdrs.LOCATION)
                if check_allowed and response.status in _REDIRECT_STATUSES and location:
                    url = url.join(URL(location))
                    continue
                if response.status != HTTPStatus.OK:
                    raise _download_failed(url, f"HTTP {response.status}")
                content = await _async_read_limited(response)
                return content, _content_type(response.headers), url.name
    except TimeoutError as err:
        raise _download_failed(url, "timeout") from err
    except aiohttp.ClientError as err:
        raise _download_failed(url, type(err).__name__) from err
    raise _download_failed(url, "too many redirects")


async def async_url_attachment(hass: HomeAssistant, url: str) -> Attachment:
    """Download a file from an address someone typed in (``attachment_url``)."""
    try:
        parsed = URL(url.strip())
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="url_not_supported"
        ) from err
    content, mime_type, hint = await _async_download(hass, parsed, check_allowed=True)
    _LOGGER.debug("Downloaded an attachment of %d bytes", len(content))
    return _attachment(content, mime_type, hint)


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------


def _media_title(media: Mapping[str, Any]) -> str | None:
    """The title the media browser showed for the selected item.

    Missing when the action comes from YAML.
    """
    metadata = media.get("metadata")
    title = metadata.get("title") if isinstance(metadata, Mapping) else None
    return title if isinstance(title, str) and title.strip() else None


async def async_media_attachment(
    hass: HomeAssistant, media: Mapping[str, Any]
) -> Attachment:
    """Load what the media selector picked (``attachment``).

    Cameras and image entities give a snapshot directly. Other items are
    resolved: local files are read from disk, links into Home Assistant
    (such as Frigate's event snapshots or text-to-speech) are fetched with
    a signed link, and absolute links from a media source are downloaded.
    """
    media_id = str(media["media_content_id"])
    # For the file name: what people saw in the media browser, else the
    # last part of the media ID (camera.front_door).
    title = _media_title(media)
    id_name = media_id.rstrip("/").rsplit("/", 1)[-1]

    try:
        image = await async_get_media_image(hass, media_id)
    except MediaSourceError as err:
        raise _media_unavailable(err, by_user=True) from err
    except HomeAssistantError as err:
        raise _media_unavailable(err, by_user=False) from err
    if image is not None:
        return _attachment(image.content, image.mime_type, title or id_name)

    try:
        resolved = await async_resolve_media(hass, media_id, None)
    except MediaSourceError as err:
        raise _media_unavailable(err, by_user=True) from err
    except AssertionError as err:
        # The local media source asserts a known MIME type, so a file with
        # an unknown extension ends here.
        raise _media_unavailable(ValueError("unknown file type"), by_user=True) from err
    except HomeAssistantError as err:
        raise _media_unavailable(err, by_user=False) from err

    if resolved.path is not None:
        path = resolved.path
        try:
            content = await hass.async_add_executor_job(_read_path, path)
        except _TooLargeError as err:
            raise _too_large() from err
        except FileNotFoundError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="file_not_found",
                translation_placeholders={"path": str(path)},
            ) from err
        except OSError as err:
            raise _file_read_failed(str(path), err) from err
        return _attachment(content, resolved.mime_type, title or path.name)

    url = URL(resolved.url)
    if not url.absolute:
        # A link into Home Assistant itself; the signature stands in for a
        # login and expires after a few minutes.
        try:
            base = get_url(hass)
        except HomeAssistantError as err:
            raise _media_unavailable(err, by_user=False) from err
        signed = async_sign_path(
            hass, resolved.url, _SIGNED_PATH_VALIDITY, use_content_user=True
        )
        url = URL(f"{base}{signed}")
    elif url.scheme not in ("http", "https"):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="media_not_supported"
        )
    # A media source picked this address, so the allowlist does not apply;
    # it only guards addresses that people type in.
    content, mime_type, url_hint = await _async_download(hass, url, check_allowed=False)
    return _attachment(
        content, resolved.mime_type or mime_type, title or url_hint or id_name
    )
