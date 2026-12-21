"""Tests for loading attachments (media, file paths, addresses)."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.components.media_source import MediaImage, PlayMedia, Unresolvable
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.setup import async_setup_component
from yarl import URL

from custom_components.nextcloud_talk import media
from custom_components.nextcloud_talk.media import (
    Attachment,
    async_file_attachment,
    async_media_attachment,
    async_url_attachment,
)

from .ha_testing import AiohttpClientMocker

IMAGE = b"\xff\xd8\xff\xe0 fake jpeg"
ALLOWED = "https://images.example.com/"
GARDEN = f"{ALLOWED}garden.jpg"
GET_IMAGE = "custom_components.nextcloud_talk.media.async_get_media_image"
RESOLVE = "custom_components.nextcloud_talk.media.async_resolve_media"
OPEN = "custom_components.nextcloud_talk.media._open_without_waiting"
TRANSLATIONS = Path(media.__file__).parent / "translations"


@pytest.fixture
def www(hass: HomeAssistant, tmp_path: Path) -> Path:
    """A configuration folder whose www folder may be read.

    The media folder is where Home Assistant OS and the container have it.
    """
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": "/media"}
    folder = tmp_path / "www"
    folder.mkdir()
    hass.config.allowlist_external_dirs = {str(folder)}
    return folder


@pytest.fixture
def allow_images(hass: HomeAssistant) -> None:
    """Allow downloads from images.example.com."""
    hass.config.allowlist_external_urls = {ALLOWED}


@pytest.fixture
def session_get(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> Generator[MagicMock]:
    """Spy on the downloads, to see how they treat redirects.

    The mocked session ignores ``allow_redirects``, so only the arguments
    show whether aiohttp would follow a redirect on its own.
    """
    session = async_get_clientsession(hass)
    with patch.object(session, "get", wraps=session.get) as spy:
        yield spy


def _placeholders(err: pytest.ExceptionInfo[HomeAssistantError]) -> dict[str, str]:
    assert err.value.translation_placeholders is not None
    return err.value.translation_placeholders


def _logged(caplog: pytest.LogCaptureFixture, text: str) -> bool:
    """Whether the reason of an error went to the debug log."""
    return any(
        record.name == media.__name__
        and record.levelno == logging.DEBUG
        and text in record.getMessage()
        for record in caplog.records
    )


def _assert_texts_filled(err: pytest.ExceptionInfo[HomeAssistantError]) -> None:
    """Both languages get every placeholder their text uses."""
    given = set(_placeholders(err))
    for language in ("en", "de"):
        texts = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )
        message = texts["exceptions"][err.value.translation_key]["message"]
        assert set(re.findall(r"\{(\w+)\}", message)) <= given, language


def _assert_names_setting(
    err: pytest.ExceptionInfo[HomeAssistantError], setting: str
) -> None:
    """Both languages name the setting under homeassistant: in one line."""
    for language in ("en", "de"):
        texts = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )
        message = texts["exceptions"][err.value.translation_key]["message"]
        assert f"homeassistant: → {setting}" in message, language
        assert "configuration.yaml" in message, language
        assert "\n" not in message, language


# ---------------------------------------------------------------------------
# File names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hint", "mime_type", "name"),
    [
        ("garden.jpg", "image/jpeg", "garden.jpg"),
        ("camera.front_door", "image/jpeg", "camera.front_door.jpg"),
        ("Front door", "image/png", "Front door.png"),
        ("report", "application/pdf", "report.pdf"),
        (None, "image/jpeg", "image.jpg"),
        ("  ", "video/mp4", "video.mp4"),
        (None, "audio/mpeg", "audio.mp3"),
        (None, "application/octet-stream", "file"),
        ("data", "application/x-unknown-type", "data"),
        ("../a:b.jpg", "image/jpeg", "a_b.jpg"),
    ],
)
def test_file_name(hint: str | None, mime_type: str, name: str) -> None:
    """The extension always fits the type, since Nextcloud previews by it."""
    assert media._file_name(hint, mime_type) == name


def test_attachment_repr_hides_content() -> None:
    """The bytes never end up in a log line."""
    attachment = Attachment(IMAGE, "image/jpeg", "garden.jpg")
    assert "fake jpeg" not in repr(attachment)


# ---------------------------------------------------------------------------
# File paths
# ---------------------------------------------------------------------------


async def test_file(hass: HomeAssistant, www: Path) -> None:
    """A file in an allowed folder, by absolute path."""
    (www / "snapshot.jpg").write_bytes(IMAGE)

    attachment = await async_file_attachment(hass, f"  {www}/snapshot.jpg ")

    assert attachment == Attachment(IMAGE, "image/jpeg", "snapshot.jpg")


async def test_file_relative(hass: HomeAssistant, www: Path) -> None:
    """Relative paths count from the configuration folder."""
    (www / "report.pdf").write_bytes(b"%PDF-1.7")

    attachment = await async_file_attachment(hass, "www/report.pdf")

    assert attachment.mime_type == "application/pdf"
    assert attachment.file_name == "report.pdf"


async def test_file_unknown_type(hass: HomeAssistant, www: Path) -> None:
    """Files of unknown type go out as they are."""
    (www / "data.unknownext").write_bytes(b"1,2,3")

    attachment = await async_file_attachment(hass, str(www / "data.unknownext"))

    assert attachment.mime_type == "application/octet-stream"
    assert attachment.file_name == "data.unknownext"


async def test_file_not_allowed(hass: HomeAssistant, www: Path, tmp_path: Path) -> None:
    """Outside the allowed folders, the error names the folder to allow.

    The text says where it goes in one line: the action dialog drops line
    breaks, so a YAML snippet could not be copied from there.
    """
    secret = tmp_path / "private" / "secrets.yaml"
    secret.parent.mkdir()
    secret.write_text("password: x")

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(secret))

    assert err.value.translation_key == "file_not_allowed"
    assert _placeholders(err) == {"folder": str(secret.parent), "media": "/media"}
    _assert_texts_filled(err)
    _assert_names_setting(err, "allowlist_external_dirs")


@pytest.mark.parametrize(
    ("path", "folder"),
    [
        ("snapshot.jpg", "{config}"),
        ("/snapshot.jpg", "/"),
        (".storage/auth", "{config}/.storage"),
        (".cloud/x/y.json", "{config}/.cloud/x"),
        ("backups/full.tar", "{config}/backups"),
        ("{parent}/other.jpg", "{parent}"),
        ("/etc/hostname", "/etc"),
        ("/root/notes.txt", "/root"),
        ("/ssl/privkey.pem", "/ssl"),
        ("/backup/full.tar", "/backup"),
        ("/home/alex/.ssh/id_ed25519", "/home/alex/.ssh"),
    ],
)
async def test_file_not_allowed_protected(
    hass: HomeAssistant, www: Path, tmp_path: Path, path: str, folder: str
) -> None:
    """Folders with passwords or system files get no YAML to allow them.

    Copying it would let everyone who may run actions send secrets.yaml or
    the tokens in .storage to a chat. The text points to the media folder.
    """
    names = {"config": str(tmp_path), "parent": str(tmp_path.parent)}

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, path.format(**names))

    assert err.value.translation_key == "file_not_allowed_protected"
    assert _placeholders(err) == {"folder": folder.format(**names), "media": "/media"}
    _assert_texts_filled(err)


async def test_file_not_allowed_hidden_config_folder(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A configuration folder that is hidden itself (~/.homeassistant) is fine.

    Only hidden folders inside it count, so its own subfolders still get
    the YAML.
    """
    config = tmp_path / ".homeassistant"
    hass.config.config_dir = str(config)
    hass.config.media_dirs = {}
    hass.config.allowlist_external_dirs = set()

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, "snapshots/front.jpg")

    assert err.value.translation_key == "file_not_allowed"
    assert _placeholders(err)["folder"] == str(config / "snapshots")
    # Without a media folder of its own, the usual one is named.
    assert _placeholders(err)["media"] == "/media"


async def test_file_not_allowed_names_folder_given(
    hass: HomeAssistant, www: Path, tmp_path: Path
) -> None:
    """A link in a blocked folder: the text names that folder.

    /etc/os-release, for example, is a link to /usr/lib/os-release; the
    text names /etc, the folder the action asked for.
    """
    real = tmp_path / "outside" / "real.jpg"
    real.parent.mkdir()
    real.write_text("x")
    link = tmp_path / "backups" / "link.jpg"
    link.parent.mkdir()
    link.symlink_to(real)

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(link))

    assert err.value.translation_key == "file_not_allowed_protected"
    assert _placeholders(err)["folder"] == str(link.parent)


async def test_file_not_allowed_names_folder_to_allow(
    hass: HomeAssistant, www: Path, tmp_path: Path
) -> None:
    """A link between two folders that may be allowed names its target.

    Home Assistant checks where the link leads, so that is the folder the
    text tells the person to allow.
    """
    real = tmp_path / "elsewhere" / "real.jpg"
    real.parent.mkdir()
    real.write_text("x")
    link = tmp_path / "outside" / "link.jpg"
    link.parent.mkdir()
    link.symlink_to(real)

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(link))

    assert err.value.translation_key == "file_not_allowed"
    assert _placeholders(err)["folder"] == str(real.parent)


async def test_file_symlink_out_of_folder(
    hass: HomeAssistant, www: Path, tmp_path: Path
) -> None:
    """A link in an allowed folder must not lead outside of it."""
    target = tmp_path / "secrets.yaml"
    target.write_text("password: x")
    (www / "link.jpg").symlink_to(target)

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(www / "link.jpg"))

    # The link leads into the configuration folder itself. The folder of
    # the link is allowed, so the text names the one it leads to.
    assert err.value.translation_key == "file_not_allowed_protected"
    assert _placeholders(err)["folder"] == str(tmp_path)


async def test_file_symlink_swapped_after_check(
    hass: HomeAssistant, www: Path, tmp_path: Path
) -> None:
    """The path that was checked is the one that is read.

    A link swapped right after the check must not lead outside the
    allowed folder. The file keeps the name of the link.
    """
    (www / "real.jpg").write_bytes(IMAGE)
    link = www / "link.jpg"
    link.symlink_to(www / "real.jpg")
    secret = tmp_path / "secrets.yaml"
    secret.write_text("password: x")
    check = hass.config.is_allowed_path

    def check_then_swap(path: str) -> bool:
        allowed = check(path)
        link.unlink()
        link.symlink_to(secret)
        return allowed

    with patch.object(hass.config, "is_allowed_path", side_effect=check_then_swap):
        attachment = await async_file_attachment(hass, str(link))

    assert attachment == Attachment(IMAGE, "image/jpeg", "link.jpg")


async def test_file_fifo(hass: HomeAssistant, www: Path) -> None:
    """A named pipe is not a regular file: reading it would block a thread."""
    os.mkfifo(www / "pipe.jpg")

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(www / "pipe.jpg"))

    assert err.value.translation_key == "file_not_found"


@pytest.mark.parametrize("name", ["missing.jpg", "folder", "file.jpg/inner.jpg"])
async def test_file_not_found(hass: HomeAssistant, www: Path, name: str) -> None:
    """A missing file or a folder: the path is wrong."""
    (www / "folder").mkdir()
    (www / "file.jpg").write_bytes(IMAGE)

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(www / name))

    assert err.value.translation_key == "file_not_found"
    assert _placeholders(err)["path"] == str(www / name)


async def test_file_too_large(
    hass: HomeAssistant, www: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size is checked before the file is opened."""
    monkeypatch.setattr(media, "MAX_ATTACHMENT_SIZE", 4)
    (www / "big.jpg").write_bytes(IMAGE)

    with (
        patch(OPEN) as opened,
        pytest.raises(ServiceValidationError) as err,
    ):
        await async_file_attachment(hass, str(www / "big.jpg"))

    assert err.value.translation_key == "attachment_too_large"
    assert _placeholders(err) == {"max_size": "0 MB"}
    opened.assert_not_called()


async def test_file_empty(hass: HomeAssistant, www: Path) -> None:
    """An empty file is no attachment."""
    (www / "empty.jpg").write_bytes(b"")

    with pytest.raises(ServiceValidationError) as err:
        await async_file_attachment(hass, str(www / "empty.jpg"))

    assert err.value.translation_key == "attachment_empty"


async def test_file_read_error(
    hass: HomeAssistant, www: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A file that cannot be read fails the action; the reason is logged."""
    (www / "locked.jpg").write_bytes(IMAGE)

    with (
        patch(OPEN, side_effect=PermissionError(13, "Denied")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_file_attachment(hass, str(www / "locked.jpg"))

    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "file_read_failed"
    assert _placeholders(err) == {"path": str(www / "locked.jpg")}
    assert _logged(caplog, "Denied")


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


async def test_url(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, allow_images: None
) -> None:
    """An allowed address is downloaded; the type comes from the answer."""
    aioclient_mock.get(
        GARDEN,
        content=IMAGE,
        headers={"Content-Type": "image/jpeg; charset=binary"},
    )

    attachment = await async_url_attachment(hass, f" {GARDEN} ")

    assert attachment == Attachment(IMAGE, "image/jpeg", "garden.jpg")


async def test_url_type_from_name(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, allow_images: None
) -> None:
    """Without a useful Content-Type the name decides."""
    aioclient_mock.get(
        f"{ALLOWED}plan.pdf",
        content=b"%PDF",
        headers={"Content-Type": "application/octet-stream"},
    )

    attachment = await async_url_attachment(hass, f"{ALLOWED}plan.pdf")

    assert attachment.mime_type == "application/pdf"


async def test_url_with_credentials(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, allow_images: None
) -> None:
    """Credentials in the address do not count for the allowlist."""
    aioclient_mock.get(GARDEN, content=IMAGE, headers={"Content-Type": "image/jpeg"})

    attachment = await async_url_attachment(
        hass, "https://user:secret@images.example.com/garden.jpg"
    )

    assert attachment.file_name == "garden.jpg"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://images.example.com/garden.jpg",
        "/local/garden.jpg",
        "https://",
        "http://[::1",
    ],
)
async def test_url_not_supported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, url: str
) -> None:
    """Only http(s) addresses with a host."""
    with pytest.raises(ServiceValidationError) as err:
        await async_url_attachment(hass, url)

    assert err.value.translation_key == "url_not_supported"
    assert aioclient_mock.call_count == 0


async def test_url_not_allowed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The error names the address to allow, without secrets."""
    with pytest.raises(ServiceValidationError) as err:
        await async_url_attachment(
            hass, "http://admin:secret@192.0.2.1:8080/status?token=abc"
        )

    assert err.value.translation_key == "url_not_allowed"
    assert _placeholders(err) == {"url": "http://192.0.2.1:8080/"}
    _assert_texts_filled(err)
    _assert_names_setting(err, "allowlist_external_urls")
    assert aioclient_mock.call_count == 0


async def test_url_redirect_checked(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    allow_images: None,
    session_get: MagicMock,
) -> None:
    """Redirects are followed by hand, each target checked first.

    aiohttp itself must not follow them: it would skip the allowlist.
    """
    aioclient_mock.get(GARDEN, status=302, headers={"Location": "/new/garden.jpg"})
    aioclient_mock.get(
        f"{ALLOWED}new/garden.jpg",
        content=IMAGE,
        headers={"Content-Type": "image/jpeg"},
    )

    attachment = await async_url_attachment(hass, GARDEN)

    assert attachment.content == IMAGE
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [
        GARDEN,
        f"{ALLOWED}new/garden.jpg",
    ]
    assert [call.kwargs["allow_redirects"] for call in session_get.call_args_list] == [
        False,
        False,
    ]


async def test_url_redirect_not_allowed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    allow_images: None,
    session_get: MagicMock,
) -> None:
    """A redirect into the home network is not followed."""
    aioclient_mock.get(
        GARDEN, status=301, headers={"Location": "http://192.0.2.1/admin"}
    )

    with pytest.raises(ServiceValidationError) as err:
        await async_url_attachment(hass, GARDEN)

    assert err.value.translation_key == "url_not_allowed"
    assert aioclient_mock.call_count == 1
    session_get.assert_called_once()
    assert session_get.call_args.kwargs["allow_redirects"] is False


async def test_url_too_many_redirects(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    allow_images: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A redirect loop ends after a few hops."""
    aioclient_mock.get(GARDEN, status=307, headers={"Location": GARDEN})

    with pytest.raises(HomeAssistantError) as err:
        await async_url_attachment(hass, GARDEN)

    assert err.value.translation_key == "download_failed"
    assert _placeholders(err) == {"url": "https://images.example.com"}
    assert _logged(caplog, "too many redirects")
    assert aioclient_mock.call_count == media._MAX_REDIRECTS + 1


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"status": 404}, "HTTP 404"),
        ({"status": 302}, "HTTP 302"),
        ({"exc": aiohttp.ClientConnectionError()}, "ClientConnectionError"),
        ({"exc": TimeoutError()}, "timeout"),
    ],
)
async def test_url_download_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    allow_images: None,
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    error: str,
) -> None:
    """Download errors name the server only, never path or query.

    The reason goes to the log, also without path or query.
    """
    aioclient_mock.get(f"{GARDEN}?token=secret", **answer)

    with pytest.raises(HomeAssistantError) as err:
        await async_url_attachment(hass, f"{GARDEN}?token=secret")

    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "download_failed"
    assert _placeholders(err) == {"url": "https://images.example.com"}
    assert _logged(caplog, error)
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "headers", [{"Content-Length": "99"}, {}], ids=["announced", "streamed"]
)
async def test_url_too_large(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    allow_images: None,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    """Too large: by Content-Length, or counted while reading."""
    monkeypatch.setattr(media, "MAX_ATTACHMENT_SIZE", 8)
    aioclient_mock.get(GARDEN, content=IMAGE, headers=headers)

    with pytest.raises(ServiceValidationError) as err:
        await async_url_attachment(hass, GARDEN)

    assert err.value.translation_key == "attachment_too_large"


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------


async def test_media_camera(hass: HomeAssistant) -> None:
    """A camera gives a snapshot, named after what the browser showed."""
    image = MediaImage(IMAGE, "image/jpeg")
    with patch(GET_IMAGE, return_value=image) as get_image:
        attachment = await async_media_attachment(
            hass,
            {
                "media_content_id": "media-source://camera/camera.front_door",
                "media_content_type": "image/jpeg",
                "metadata": {"title": "Front door"},
            },
        )

    assert attachment == Attachment(IMAGE, "image/jpeg", "Front door.jpg")
    get_image.assert_awaited_once_with(hass, "media-source://camera/camera.front_door")


async def test_media_camera_from_yaml(hass: HomeAssistant) -> None:
    """Without a title (YAML) the name comes from the media ID."""
    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        attachment = await async_media_attachment(
            hass, {"media_content_id": "media-source://camera/camera.front_door"}
        )

    assert attachment.file_name == "camera.front_door.jpg"


@pytest.mark.parametrize(
    ("error", "by_user"),
    [
        (Unresolvable("Camera camera.front_door is off"), True),
        (HomeAssistantError("Unable to get image"), False),
    ],
)
async def test_media_snapshot_failed(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    by_user: bool,
) -> None:
    """A switched-off camera is the person's call; a broken one is not."""
    with (
        patch(GET_IMAGE, side_effect=error),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_media_attachment(
            hass, {"media_content_id": "media-source://camera/camera.front_door"}
        )

    assert isinstance(err.value, ServiceValidationError) is by_user
    assert err.value.translation_key == "media_unavailable"
    assert not err.value.translation_placeholders
    assert _logged(caplog, str(error))


@pytest.mark.parametrize(
    ("content", "key"),
    [(IMAGE, "attachment_too_large"), (b"", "attachment_empty")],
)
async def test_media_snapshot_size(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, content: bytes, key: str
) -> None:
    """Snapshots get the same size checks as files."""
    monkeypatch.setattr(media, "MAX_ATTACHMENT_SIZE", 4)

    with (
        patch(GET_IMAGE, return_value=MediaImage(content, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await async_media_attachment(
            hass, {"media_content_id": "media-source://camera/camera.front_door"}
        )

    assert err.value.translation_key == key


def test_origin_of_relative_address() -> None:
    """Error texts never fail because an address has no origin."""
    assert media._origin(URL("/local/snapshot.jpg")) == "?"


@pytest.fixture
async def local_media(hass: HomeAssistant, tmp_path: Path) -> Path:
    """The real local media source, on a temporary folder."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    assert await async_setup_component(hass, "media_source", {})
    return tmp_path


async def test_media_local_file(hass: HomeAssistant, local_media: Path) -> None:
    """Local media are read from disk."""
    (local_media / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

    attachment = await async_media_attachment(
        hass, {"media_content_id": "media-source://media_source/local/clip.mp4"}
    )

    assert attachment.mime_type == "video/mp4"
    assert attachment.file_name == "clip.mp4"


async def test_media_local_file_missing(hass: HomeAssistant, local_media: Path) -> None:
    """A media item whose file is gone."""
    with pytest.raises(ServiceValidationError) as err:
        await async_media_attachment(
            hass, {"media_content_id": "media-source://media_source/local/gone.jpg"}
        )

    assert err.value.translation_key == "file_not_found"


async def test_media_local_unknown_type(
    hass: HomeAssistant, local_media: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The local source asserts a known type; that becomes a clear error."""
    (local_media / "data.unknownext").write_bytes(b"1,2,3")

    with pytest.raises(ServiceValidationError) as err:
        await async_media_attachment(
            hass,
            {"media_content_id": "media-source://media_source/local/data.unknownext"},
        )

    assert err.value.translation_key == "media_unavailable"
    assert not err.value.translation_placeholders
    assert _logged(caplog, "unknown file type")


async def test_media_local_too_large(
    hass: HomeAssistant, local_media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Media files have the same size limit."""
    monkeypatch.setattr(media, "MAX_ATTACHMENT_SIZE", 4)
    (local_media / "big.jpg").write_bytes(IMAGE)

    with pytest.raises(ServiceValidationError) as err:
        await async_media_attachment(
            hass, {"media_content_id": "media-source://media_source/local/big.jpg"}
        )

    assert err.value.translation_key == "attachment_too_large"


@pytest.mark.parametrize(
    ("name", "make"),
    [
        ("zero.jpg", lambda path: path.symlink_to("/dev/zero")),
        ("pipe.jpg", os.mkfifo),
    ],
    ids=["device", "fifo"],
)
async def test_media_local_not_a_file(
    hass: HomeAssistant, local_media: Path, name: str, make: Callable[[Path], None]
) -> None:
    """Only regular files are read.

    The local media source does not check this itself. A link to
    /dev/zero reports size 0 and never ends; a named pipe blocks.
    """
    make(local_media / name)

    with pytest.raises(ServiceValidationError) as err:
        await async_media_attachment(
            hass, {"media_content_id": f"media-source://media_source/local/{name}"}
        )

    assert err.value.translation_key == "file_not_found"


async def test_media_local_read_error(hass: HomeAssistant, local_media: Path) -> None:
    """Read errors of media files fail the action."""
    (local_media / "locked.jpg").write_bytes(IMAGE)

    with (
        patch(OPEN, side_effect=PermissionError(13, "Denied")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_media_attachment(
            hass, {"media_content_id": "media-source://media_source/local/locked.jpg"}
        )

    assert err.value.translation_key == "file_read_failed"


async def test_media_unknown_source(hass: HomeAssistant, local_media: Path) -> None:
    """A media ID of a source that does not exist."""
    with pytest.raises(ServiceValidationError) as err:
        await async_media_attachment(
            hass, {"media_content_id": "media-source://nope/x"}
        )

    assert err.value.translation_key == "media_unavailable"


async def test_media_resolve_failed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Other errors while resolving are failures of the action."""
    with (
        patch(GET_IMAGE, return_value=None),
        patch(RESOLVE, side_effect=HomeAssistantError("Frigate is away")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_media_attachment(hass, {"media_content_id": "media-source://x/y"})

    assert not isinstance(err.value, ServiceValidationError)
    assert not err.value.translation_placeholders
    assert _logged(caplog, "Frigate is away")


async def test_media_link_into_home_assistant(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, local_media: Path
) -> None:
    """Relative links (Frigate, text-to-speech) are fetched with a signature."""
    hass.config.internal_url = "http://192.0.2.10:8123"
    resolved = PlayMedia("/api/frigate/notifications/1234/snapshot.jpg", "image/jpeg")
    aioclient_mock.get(
        re.compile(
            r"^http://192\.0\.2\.10:8123/api/frigate/notifications/1234/snapshot\.jpg"
        ),
        content=IMAGE,
        headers={"Content-Type": "image/jpeg"},
    )

    with patch(GET_IMAGE, return_value=None), patch(RESOLVE, return_value=resolved):
        attachment = await async_media_attachment(
            hass,
            {
                "media_content_id": "media-source://frigate/event/1234",
                "metadata": {"title": "Person 12:00"},
            },
        )

    assert attachment == Attachment(IMAGE, "image/jpeg", "Person 12_00.jpg")
    assert "authSig" in aioclient_mock.mock_calls[0][1].query


async def test_media_link_without_address(
    hass: HomeAssistant, local_media: Path
) -> None:
    """Without a known address of Home Assistant, the link cannot be fetched."""
    resolved = PlayMedia("/api/tts_proxy/abc.mp3", "audio/mpeg")
    with (
        patch(GET_IMAGE, return_value=None),
        patch(RESOLVE, return_value=resolved),
        patch(
            "custom_components.nextcloud_talk.media.get_url",
            side_effect=NoURLAvailableError,
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await async_media_attachment(hass, {"media_content_id": "media-source://tts/x"})

    assert err.value.translation_key == "media_unavailable"


async def test_media_absolute_link(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, session_get: MagicMock
) -> None:
    """A link the media source chose needs no allowlist entry.

    Its redirects may be followed, as the media source picked the address.
    """
    resolved = PlayMedia("https://cdn.example.net/clips/clip.mp4", "video/mp4")
    aioclient_mock.get(resolved.url, content=b"\x00\x00\x00\x18ftypmp42")

    with patch(GET_IMAGE, return_value=None), patch(RESOLVE, return_value=resolved):
        attachment = await async_media_attachment(
            hass, {"media_content_id": "media-source://other/clip"}
        )

    assert attachment.mime_type == "video/mp4"
    assert attachment.file_name == "clip.mp4"
    assert session_get.call_args.kwargs["allow_redirects"] is True


async def test_media_other_scheme(hass: HomeAssistant) -> None:
    """Streams such as RTSP cannot be sent as a file."""
    resolved = PlayMedia("rtsp://192.0.2.5/stream", "application/x-rtsp")
    with (
        patch(GET_IMAGE, return_value=None),
        patch(RESOLVE, return_value=resolved),
        pytest.raises(ServiceValidationError) as err,
    ):
        await async_media_attachment(
            hass, {"media_content_id": "media-source://other/stream"}
        )

    assert err.value.translation_key == "media_not_supported"


async def test_media_get_image_not_supported_by_source(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Sources without snapshots return None and are resolved instead.

    The address is not on the allowlist; a media source chose it.
    """
    resolved = PlayMedia("https://cdn.example.net/a.png", "image/png")
    aioclient_mock.get(resolved.url, content=IMAGE)
    with (
        patch(GET_IMAGE, AsyncMock(return_value=None)) as get_image,
        patch(RESOLVE, return_value=resolved) as resolve,
    ):
        attachment = await async_media_attachment(
            hass, {"media_content_id": "media-source://other/a"}
        )

    get_image.assert_awaited_once()
    resolve.assert_awaited_once_with(hass, "media-source://other/a", None)
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [resolved.url]
    assert attachment == Attachment(IMAGE, "image/png", "a.png")
