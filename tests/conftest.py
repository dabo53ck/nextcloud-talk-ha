"""Shared fixtures and helpers for the Nextcloud Talk tests.

Every HTTP call goes to Home Assistant's ``aioclient_mock``; nothing leaves
the machine. The fixtures in ``fixtures/`` are made-up answers of a
Nextcloud 35 server with Talk 25 (see ``fixtures/README.md``).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Generator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigSubentryDataWithId
from homeassistant.const import CONF_TOKEN, CONF_URL, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from yarl import URL

from custom_components.nextcloud_talk.const import (
    CONF_APP_PASSWORD,
    CONF_APP_PASSWORD_CREATED,
    CONF_FEDERATED,
    CONF_USER_ID,
    DOMAIN,
    SUBENTRY_TYPE_CONVERSATION,
)

from .ha_testing import AiohttpClientMocker, AiohttpClientMockResponse, MockConfigEntry

FIXTURES = Path(__file__).parent / "fixtures"

URL_BASE = "https://cloud.example.com"
OCS = f"{URL_BASE}/ocs/v2.php"
CLOUD_USER = f"{OCS}/cloud/user"
CAPABILITIES = f"{OCS}/cloud/capabilities"
APP_PASSWORD_URL = f"{OCS}/core/apppassword"
GET_APP_PASSWORD = f"{OCS}/core/getapppassword"
AUTOCOMPLETE = f"{OCS}/core/autocomplete/get"
TALK_CHAT = f"{OCS}/apps/spreed/api/v1/chat"
TALK_REACTION = f"{OCS}/apps/spreed/api/v1/reaction"
TALK_ROOM = f"{OCS}/apps/spreed/api/v4/room"
SHARES = f"{OCS}/apps/files_sharing/api/v1/shares"
DAV = f"{URL_BASE}/remote.php/dav/files/homeassistant"
STATUS = f"{URL_BASE}/status.php"
LOGIN_FLOW = f"{URL_BASE}/index.php/login/v2"
LOGIN_FLOW_POLL = f"{URL_BASE}/index.php/login/v2/poll"

LOGIN_NAME = "homeassistant"
APP_PASSWORD = "test-app-password"
USER_ID = "homeassistant"
DISPLAY_NAME = "Home Assistant"

# Conversations in rooms.json
TOKEN = "abcd1234"  # one-to-one chat with alex
TOKEN_SAM = "efgh5678"  # one-to-one chat with sam
TOKEN_GROUP = "home2468"  # group "Home"

# Reference IDs of the messages in chat_message_sent.json / chat_history.json
REFERENCE_TEXT = "a" * 64
REFERENCE_FILE = "f" * 64

# Config entry of the account above, with one conversation (alex).
ENTRY_ID = "01JNCTALKTESTENTRY00000000"
SUBENTRY_ID = "01JNCTALKTESTSUBENTRY00000"
ENTRY_TITLE = "Home Assistant (cloud.example.com)"
ENTRY_DATA: dict[str, Any] = {
    CONF_URL: URL_BASE,
    CONF_VERIFY_SSL: True,
    CONF_USERNAME: LOGIN_NAME,
    CONF_APP_PASSWORD: APP_PASSWORD,
    CONF_USER_ID: USER_ID,
    CONF_APP_PASSWORD_CREATED: True,
}

# Current minor version of the entry; older ones are migrated at setup.
ENTRY_MINOR_VERSION = 2

type SideEffect = Callable[[str, URL, Any], Awaitable[AiohttpClientMockResponse]]


def load_fixture(name: str) -> Any:
    """Return a JSON fixture from ``tests/fixtures``."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ocs(data: Any, status: int = 200, message: str = "OK") -> dict[str, Any]:
    """Wrap ``data`` in an OCS v2 envelope, as Nextcloud sends it."""
    return {
        "ocs": {
            "meta": {
                "status": "ok" if status < 300 else "failure",
                "statuscode": status,
                "message": message,
            },
            "data": data,
        }
    }


def responses(*answers: Mapping[str, Any]) -> SideEffect:
    """Side effect that gives one answer per call, in order.

    Each answer takes the keyword arguments of ``aioclient_mock.request``
    (``status``, ``json``, ``text``, ``headers``, ``exc``). The last answer
    is repeated when the calls outnumber them.
    """
    queue = list(answers)

    async def _answer(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        kwargs = dict(queue.pop(0) if len(queue) > 1 else queue[0])
        return AiohttpClientMockResponse(method=method, url=url, **kwargs)

    return _answer


def talk_too_old_capabilities() -> dict[str, Any]:
    """Capabilities of a Talk 18, which cannot send captions yet."""
    data: dict[str, Any] = load_fixture("capabilities_old_talk.json")
    spreed = data["ocs"]["data"]["capabilities"]["spreed"]
    spreed["features"].remove("media-caption")
    spreed["version"] = "18.0.7"
    return data


def mock_account(
    aioclient_mock: AiohttpClientMocker,
    *,
    capabilities: str = "capabilities.json",
    rooms: str = "rooms.json",
) -> None:
    """Answer account, capabilities and room list like a healthy server.

    Signed in with an app password, Nextcloud refuses to create another
    one from it (403), as for the app passwords the tests type in.
    """
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=load_fixture(capabilities))
    aioclient_mock.get(TALK_ROOM, json=load_fixture(rooms))
    aioclient_mock.get(
        GET_APP_PASSWORD,
        status=403,
        json=ocs([], 403, "You cannot request an new apppassword with an apppassword"),
    )


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> Generator[None]:
    """Enable loading of the custom integration in every test."""
    yield


def conversation_subentry(
    token: str = TOKEN,
    title: str = "Alex",
    subentry_id: str = SUBENTRY_ID,
    *,
    federated: bool | None = None,
    settings: Mapping[str, Any] | None = None,
) -> ConfigSubentryDataWithId:
    """Subentry data of one conversation, as the subentry flow stores it.

    ``federated`` None leaves the key out, as in older subentries.
    ``settings`` adds what to do with messages (``messages`` and so on).
    """
    data: dict[str, Any] = {CONF_TOKEN: token}
    if federated is not None:
        data[CONF_FEDERATED] = federated
    data.update(settings or {})
    return ConfigSubentryDataWithId(
        data=data,
        subentry_id=subentry_id,
        subentry_type=SUBENTRY_TYPE_CONVERSATION,
        title=title,
        unique_id=token,
    )


@pytest.fixture
def create_clientsession() -> Generator[MagicMock]:
    """Spy on the sessions the integration creates.

    The mocked aiohttp drops the session options, so only the arguments
    show whether the certificate check and the cookie block are set.
    """
    with patch(
        "custom_components.nextcloud_talk.models.async_create_clientsession",
        wraps=async_create_clientsession,
    ) as spy:
        yield spy


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """The account entry with the one-to-one chat with alex."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        minor_version=ENTRY_MINOR_VERSION,
        subentries_data=[conversation_subentry()],
    )


async def setup_integration(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add ``entry`` and set it up."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
