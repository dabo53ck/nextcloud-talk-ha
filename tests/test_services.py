"""Tests for the actions (send, edit, delete, reactions)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import ssl
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import aiohttp
import probatio
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.media_source import MediaImage
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ATTR_ENTITY_ID, CONF_URL, CONF_USERNAME
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from yarl import URL

from custom_components.nextcloud_talk import api
from custom_components.nextcloud_talk.const import (
    CONF_APP_PASSWORD,
    DOMAIN,
    SECTION_MANUAL,
)

from .conftest import (
    CAPABILITIES,
    CLOUD_USER,
    DAV,
    ENTRY_DATA,
    ENTRY_ID,
    ENTRY_TITLE,
    LOGIN_NAME,
    REFERENCE_FILE,
    SHARES,
    TALK_CHAT,
    TALK_REACTION,
    TALK_ROOM,
    TOKEN,
    TOKEN_SAM,
    conversation_subentry,
    load_fixture,
    mock_account,
    ocs,
    setup_integration,
)
from .ha_testing import AiohttpClientMocker, AiohttpClientMockResponse, MockConfigEntry

ALEX = "notify.alex"
SAM = "notify.sam"
SAM_SUBENTRY_ID = "01JNCTALKTESTSUBENTRYSAM00"
IMAGE = b"\xff\xd8\xff\xe0 fake jpeg"
DRAFT = "Talk/Alex-abcd1234/Draft"
DRAFT_UPLOAD = re.compile(rf"^{re.escape(DAV)}/{DRAFT}/[0-9a-f]{{32}}\.jpg$")
CLASSIC_UPLOAD = re.compile(rf"^{re.escape(DAV)}/Talk/[^/]+\.jpg$")
GET_IMAGE = "custom_components.nextcloud_talk.media.async_get_media_image"
CAMERA = "media-source://camera/camera.front_door"


@pytest.fixture(autouse=True)
def _fixed_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the random reference IDs predictable and the lookup instant.

    Every reference ID is then REFERENCE_FILE, which is the one of the
    file message in chat_history.json.
    """
    monkeypatch.setattr(api, "REFERENCE_LOOKUP_DELAY", 0)
    monkeypatch.setattr(api, "_random_reference_id", lambda: REFERENCE_FILE)


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> MockConfigEntry:
    """The account with the conversation alex, set up."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    return mock_config_entry


@pytest.fixture
async def two_conversations(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> MockConfigEntry:
    """The account with alex and sam."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[
            conversation_subentry(),
            conversation_subentry(
                token=TOKEN_SAM, title="Sam", subentry_id=SAM_SUBENTRY_ID
            ),
        ],
    )
    mock_account(aioclient_mock)
    await setup_integration(hass, entry)
    aioclient_mock.clear_requests()
    return entry


async def _call(
    hass: HomeAssistant,
    service: str,
    data: dict[str, Any],
    *,
    target: str | list[str] = ALEX,
    response: bool = False,
    context: Context | None = None,
) -> Any:
    return await hass.services.async_call(
        DOMAIN,
        service,
        {ATTR_ENTITY_ID: target, **data},
        blocking=True,
        return_response=response,
        context=context,
    )


def _sent(aioclient_mock: AiohttpClientMocker, token: str = TOKEN) -> dict[str, Any]:
    """Body of the text message posted to ``token``."""
    url = URL(f"{TALK_CHAT}/{token}")
    bodies = [
        call[2]
        for call in aioclient_mock.mock_calls
        if call[0] == "POST" and call[1] == url
    ]
    assert len(bodies) == 1
    body: dict[str, Any] = bodies[0]
    return body


def _mock_text(
    aioclient_mock: AiohttpClientMocker, token: str = TOKEN, **answer: Any
) -> None:
    if not answer:
        answer = {"status": 201, "json": load_fixture("chat_message_sent.json")}
    aioclient_mock.post(f"{TALK_CHAT}/{token}", **answer)


def _mock_attachment(aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=201)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment", json=load_fixture("attachment_posted.json")
    )
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", json=load_fixture("chat_history.json"))


def _attachment_post(aioclient_mock: AiohttpClientMocker) -> dict[str, Any]:
    url = URL(f"{TALK_CHAT}/{TOKEN}/attachment")
    body: dict[str, Any] = next(
        call[2] for call in aioclient_mock.mock_calls if call[1] == url
    )
    return body


def _requests(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, str]]:
    return [(call[0], str(call[1])) for call in aioclient_mock.mock_calls]


def _context_url(message_id: int = 101) -> str:
    return f"{TALK_CHAT}/{TOKEN}/{message_id}/context"


def _mock_message(
    aioclient_mock: AiohttpClientMocker, message_id: int = 101, **answer: Any
) -> None:
    """Answer the read of a message before it is edited or deleted.

    The fixture holds 101 from Home Assistant and 102 from alex.
    """
    if not answer:
        answer = {"json": load_fixture("chat_message_context.json")}
    aioclient_mock.get(_context_url(message_id), **answer)


def _reauth_started(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    return bool(list(entry.async_get_active_flows(hass, {SOURCE_REAUTH})))


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


async def test_actions_registered_once(
    hass: HomeAssistant, loaded: MockConfigEntry
) -> None:
    """The actions exist with the integration, not per entry."""
    for name in (
        "send_message",
        "edit_message",
        "delete_message",
        "add_reaction",
        "remove_reaction",
    ):
        assert hass.services.has_service(DOMAIN, name)


# ---------------------------------------------------------------------------
# send_message: text
# ---------------------------------------------------------------------------


async def test_send_text(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A text message; the response holds message and reference ID."""
    _mock_text(aioclient_mock)
    context = Context()

    response = await _call(
        hass,
        "send_message",
        {"message": "The door is open."},
        response=True,
        context=context,
    )

    assert response == {
        ALEX: {"message_id": 101, "reference_id": REFERENCE_FILE},
    }
    body = _sent(aioclient_mock)
    assert body == {"message": "The door is open.", "referenceId": REFERENCE_FILE}
    state = hass.states.get(ALEX)
    assert state is not None
    assert state.state != "unknown"
    assert state.context is context


async def test_send_slow_keeps_context(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A slow send (a large upload) still shows who sent it in the logbook.

    Home Assistant forgets a context after 5 seconds.
    """

    async def _slow(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        freezer.tick(timedelta(seconds=6))
        return AiohttpClientMockResponse(
            method, url, status=201, json=load_fixture("chat_message_sent.json")
        )

    aioclient_mock.post(f"{TALK_CHAT}/{TOKEN}", side_effect=_slow)
    context = Context()

    await _call(hass, "send_message", {"message": "Hi"}, context=context)

    state = hass.states.get(ALEX)
    assert state is not None
    assert state.context is context


async def test_send_text_options(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Title, silent and reply; without a response nothing comes back."""
    _mock_text(aioclient_mock)

    response = await _call(
        hass,
        "send_message",
        {
            "message": "The door is open.",
            "title": "Front door",
            "silent": True,
            "reply_to": "104",
            "attachment": None,
            "attachment_url": "",
            "attachment_file": None,
        },
    )

    assert response is None
    assert _sent(aioclient_mock) == {
        "message": "**Front door**\nThe door is open.",
        "referenceId": REFERENCE_FILE,
        "silent": True,
        "replyTo": 104,
    }


async def test_send_title_only(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A title alone is a message too."""
    _mock_text(aioclient_mock)

    await _call(hass, "send_message", {"message": "", "title": "Doorbell"})

    assert _sent(aioclient_mock)["message"] == "**Doorbell**"


async def test_send_empty(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Nothing to send: an input error, before any request."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "  \n "})

    assert err.value.translation_key == "empty_message"
    assert aioclient_mock.call_count == 0


async def test_send_too_long(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Too long for Talk: an input error with the numbers."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "x" * 32001})

    assert err.value.translation_key == "message_too_long"
    placeholders = err.value.translation_placeholders
    assert placeholders is not None
    assert placeholders["length"] == "32001"
    assert placeholders["max_length"] == "32000"
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize(
    ("answer", "key"),
    [
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"exc": TimeoutError()}, "timeout"),
        (
            {
                "exc": aiohttp.ClientConnectorCertificateError(
                    MagicMock(), ssl.SSLCertVerificationError(1, "self-signed")
                )
            },
            "ssl_error",
        ),
        (
            {
                "exc": aiohttp.ClientConnectorSSLError(
                    MagicMock(), ssl.SSLError(1, "[SSL] record layer failure")
                )
            },
            "no_https",
        ),
        ({"status": 403, "json": ocs([], 403)}, "forbidden"),
        ({"status": 404, "json": ocs([], 404)}, "not_found"),
        ({"status": 412, "json": ocs([], 412)}, "precondition_failed"),
        ({"status": 429, "json": ocs([], 429)}, "brute_force"),
        ({"status": 500, "text": "Internal error"}, "server_error"),
        (
            {
                "status": 503,
                "text": "",
                "headers": {"X-Nextcloud-Maintenance-Mode": "1"},
            },
            "maintenance",
        ),
        ({"status": 507, "json": ocs([], 507)}, "storage_full"),
        ({"status": 302, "text": ""}, "invalid_response"),
    ],
)
async def test_send_api_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
    key: str,
) -> None:
    """Errors of Nextcloud fail the action with a translated message.

    The technical reason is English and only goes to the log.
    """
    _mock_text(aioclient_mock, **answer)
    # Read after "not found", to see whether the conversation is gone.
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Hi"})

    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == key
    # The text is in the translations and every placeholder is filled.
    message = str(err.value)
    assert message != key
    assert "{" not in message
    assert not _reauth_started(hass, loaded)
    cause = err.value.__cause__
    assert isinstance(cause, api.NextcloudTalkError)
    assert cause.reason not in message
    assert any(
        record.name == "custom_components.nextcloud_talk.notify"
        and str(cause) in record.getMessage()
        for record in caplog.records
    )


async def test_send_bad_request(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 400 from Talk is an input error; an unknown code goes to the log.

    The text says the details are in the log, so it is a warning.
    """
    _mock_text(aioclient_mock, status=400, json=ocs({"error": "mentions"}, 400))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "Hi"})

    assert err.value.translation_key == "bad_request"
    assert "mentions" not in str(err.value)
    assert any(
        record.name == "custom_components.nextcloud_talk.notify"
        and record.levelno == logging.WARNING
        and "mentions" in record.getMessage()
        for record in caplog.records
    )


async def test_send_reply_not_possible(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A reply to a message Talk cannot answer says which field to fix."""
    _mock_text(aioclient_mock, status=400, json=ocs({"error": "reply-to"}, 400))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "Hi", "reply_to": 9})

    assert err.value.translation_key == "reply_not_possible"


async def test_send_rejected_by_talk(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Talk's 400 "message" is not called empty.

    The integration checked the text before sending; Talk also answers
    this way when something fails on the server.
    """
    _mock_text(aioclient_mock, status=400, json=ocs({"error": "message"}, 400))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "Hi"})

    assert err.value.translation_key == "message_rejected"


async def test_send_auth_failed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A rejected app password asks to sign in again; nothing more is sent."""
    _mock_text(aioclient_mock, status=401, json=ocs([], 401))

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Hi"})
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert _reauth_started(hass, loaded)

    with pytest.raises(HomeAssistantError):
        await _call(hass, "send_message", {"message": "Hi again"})
    assert aioclient_mock.call_count == 1


async def test_send_after_reauth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """After signing in again, sending works with the new app password."""
    _mock_text(aioclient_mock, status=401, json=ocs([], 401))
    with pytest.raises(HomeAssistantError):
        await _call(hass, "send_message", {"message": "Hi"})
    await hass.async_block_till_done()
    [flow] = loaded.async_get_active_flows(hass, {SOURCE_REAUTH})

    aioclient_mock.clear_requests()
    mock_account(aioclient_mock)
    _mock_text(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            SECTION_MANUAL: {
                CONF_USERNAME: LOGIN_NAME,
                CONF_APP_PASSWORD: "new-app-password",
            }
        },
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"

    await _call(hass, "send_message", {"message": "Hi again"})

    assert _sent(aioclient_mock)["message"] == "Hi again"
    post = next(call for call in aioclient_mock.mock_calls if call[0] == "POST")
    credentials = base64.b64encode(f"{LOGIN_NAME}:new-app-password".encode())
    assert post[3]["Authorization"] == f"Basic {credentials.decode()}"


async def test_send_to_two_accounts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """One call can reach conversations of two accounts; each uses its own."""
    other_ocs = "https://talk.example.com/ocs/v2.php"
    other_chat = f"{other_ocs}/apps/spreed/api/v1/chat/team5555"
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Home Assistant (talk.example.com)",
        data={**ENTRY_DATA, CONF_URL: "https://talk.example.com"},
        entry_id="01JNCTALKTESTENTRYOTHER000",
        subentries_data=[
            conversation_subentry(
                token="team5555", title="Team", subentry_id="01JNCTALKTESTSUBENTRYTEAM0"
            )
        ],
    )
    aioclient_mock.get(f"{other_ocs}/cloud/user", json=load_fixture("user.json"))
    aioclient_mock.get(
        f"{other_ocs}/cloud/capabilities", json=load_fixture("capabilities.json")
    )
    aioclient_mock.get(
        f"{other_ocs}/apps/spreed/api/v4/room",
        json=ocs(
            [{**load_fixture("rooms.json")["ocs"]["data"][0], "token": "team5555"}]
        ),
    )
    await setup_integration(hass, other)
    aioclient_mock.clear_requests()
    _mock_text(aioclient_mock)
    aioclient_mock.post(
        other_chat, status=201, json=load_fixture("chat_message_sent.json")
    )

    response = await _call(
        hass,
        "send_message",
        {"message": "Dinner"},
        target=[ALEX, "notify.team"],
        response=True,
    )

    assert set(response) == {ALEX, "notify.team"}
    assert sorted(str(call[1]) for call in aioclient_mock.mock_calls) == sorted(
        [f"{TALK_CHAT}/{TOKEN}", other_chat]
    )


async def test_send_unknown_entity(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Asking for a response without a matching conversation fails."""
    with pytest.raises(HomeAssistantError):
        await _call(
            hass,
            "send_message",
            {"message": "Hi"},
            target="notify.nobody",
            response=True,
        )
    assert aioclient_mock.call_count == 0


# ---------------------------------------------------------------------------
# send_message: several conversations
# ---------------------------------------------------------------------------


async def test_send_to_several(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """One message per conversation, one response entry each."""
    _mock_text(aioclient_mock)
    _mock_text(aioclient_mock, TOKEN_SAM)

    response = await _call(
        hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM], response=True
    )

    assert set(response) == {ALEX, SAM}
    assert _sent(aioclient_mock)["message"] == "Dinner"
    assert _sent(aioclient_mock, TOKEN_SAM)["message"] == "Dinner"


async def test_send_partly_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error says who got the message, so nobody resends it to all.

    The reason is only in the log: it is always English, and the message
    is shown in the language of the person.
    """
    _mock_text(aioclient_mock)
    _mock_text(aioclient_mock, TOKEN_SAM, status=403, json=ocs([], 403))

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM])

    assert err.value.translation_key == "partly_sent"
    assert err.value.translation_placeholders == {"sent": "Alex", "failed": "Sam"}
    assert isinstance(err.value.__cause__, HomeAssistantError)
    assert err.value.__cause__.translation_key == "forbidden"
    [record] = [
        record
        for record in caplog.records
        if record.name == "custom_components.nextcloud_talk.services"
    ]
    assert record.levelno == logging.WARNING
    assert "Sam" in record.getMessage()
    assert str(err.value.__cause__) in record.getMessage()
    # The technical reason as well, which the translated text leaves out.
    assert "HTTP 403" in record.getMessage()


async def test_send_all_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """If nothing went out, the error of the first conversation is raised."""
    _mock_text(aioclient_mock, exc=aiohttp.ClientConnectionError())
    _mock_text(aioclient_mock, TOKEN_SAM, exc=aiohttp.ClientConnectionError())

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM])

    assert err.value.translation_key == "cannot_connect"


def _slow(answer: dict[str, Any], log: list[str], name: str) -> Any:
    """Side effect that answers after a short wait and logs start and end."""

    async def _answer(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        log.append(f"{name} start")
        await asyncio.sleep(0.01)
        log.append(f"{name} end")
        return AiohttpClientMockResponse(method=method, url=url, **answer)

    return _answer


async def test_send_to_several_one_first(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """The first conversation gets the message before the others.

    So a rejected password costs one failed login, not one per target.
    """
    log: list[str] = []
    sent = {"status": 201, "json": load_fixture("chat_message_sent.json")}
    _mock_text(aioclient_mock, side_effect=_slow(sent, log, "alex"))
    _mock_text(aioclient_mock, TOKEN_SAM, side_effect=_slow(sent, log, "sam"))

    response = await _call(
        hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM], response=True
    )

    assert set(response) == {ALEX, SAM}
    first = log[0].split()[0]
    assert log[:2] == [f"{first} start", f"{first} end"]


async def test_send_to_several_auth_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """A rejected password at the first conversation stops the rest."""
    log: list[str] = []
    rejected = {"status": 401, "json": ocs([], 401)}
    _mock_text(aioclient_mock, side_effect=_slow(rejected, log, "alex"))
    _mock_text(aioclient_mock, TOKEN_SAM, side_effect=_slow(rejected, log, "sam"))

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM])
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert aioclient_mock.call_count == 1
    assert _reauth_started(hass, two_conversations)


async def test_send_to_several_first_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """Any other error at the first conversation does not stop the rest."""
    tried: list[str] = []
    forbidden = {"status": 403, "json": ocs([], 403)}
    sent = {"status": 201, "json": load_fixture("chat_message_sent.json")}

    async def _first_fails(
        method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        answer = sent if tried else forbidden
        tried.append(url.path.rsplit("/", 1)[-1])
        return AiohttpClientMockResponse(method=method, url=url, **answer)

    _mock_text(aioclient_mock, side_effect=_first_fails)
    _mock_text(aioclient_mock, TOKEN_SAM, side_effect=_first_fails)

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM])

    assert err.value.translation_key == "partly_sent"
    names = {TOKEN: "Alex", TOKEN_SAM: "Sam"}
    assert err.value.translation_placeholders == {
        "sent": names[tried[1]],
        "failed": names[tried[0]],
    }


@pytest.mark.parametrize("cancelled", [TOKEN, TOKEN_SAM])
async def test_send_unexpected_error_not_hidden(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
    cancelled: str,
) -> None:
    """A cancelled send is passed on, not turned into "partly sent".

    Both ways: for the conversation that goes first and for the others.
    """
    for token in (TOKEN, TOKEN_SAM):
        if token == cancelled:
            _mock_text(aioclient_mock, token, exc=asyncio.CancelledError())
        else:
            _mock_text(aioclient_mock, token)

    with pytest.raises(asyncio.CancelledError):
        await _call(hass, "send_message", {"message": "Dinner"}, target=[ALEX, SAM])


# ---------------------------------------------------------------------------
# send_message: reactions
# ---------------------------------------------------------------------------


async def test_send_with_reaction(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """The reaction is added to the new message right away."""
    _mock_text(aioclient_mock)
    aioclient_mock.post(f"{TALK_REACTION}/{TOKEN}/101", status=201, json=ocs({}))

    response = await _call(
        hass, "send_message", {"message": "Hi", "reaction": " 👍 "}, response=True
    )

    assert aioclient_mock.mock_calls[-1][2] == {"reaction": "👍"}
    assert response == {
        ALEX: {
            "message_id": 101,
            "reference_id": REFERENCE_FILE,
            "reaction_added": True,
        }
    }


@pytest.mark.parametrize("reaction", ["thumbsup", ":+1:", "👍 👍", "a👍", "x" * 17])
async def test_send_invalid_reaction(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    reaction: str,
) -> None:
    """Obvious mistakes are caught before anything is sent."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "Hi", "reaction": reaction})

    assert err.value.translation_key == "invalid_reaction"
    assert aioclient_mock.call_count == 0


async def test_send_reaction_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The message went out, so a failed reaction only logs a warning."""
    _mock_text(aioclient_mock)
    aioclient_mock.post(
        f"{TALK_REACTION}/{TOKEN}/101", status=400, json=ocs({"error": "reaction"}, 400)
    )

    response = await _call(
        hass, "send_message", {"message": "Hi", "reaction": "1️⃣"}, response=True
    )

    assert response[ALEX]["message_id"] == 101
    # An automation can check this instead of the log.
    assert response[ALEX]["reaction_added"] is False
    assert "did not add the reaction" in caplog.text


async def test_send_reaction_auth_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 401 on the reaction still asks to sign in again."""
    _mock_text(aioclient_mock)
    aioclient_mock.post(f"{TALK_REACTION}/{TOKEN}/101", status=401, json=ocs([], 401))

    await _call(hass, "send_message", {"message": "Hi", "reaction": "👍"})
    await hass.async_block_till_done()

    assert _reauth_started(hass, loaded)
    assert "did not add the reaction" in caplog.text


async def test_send_reactions_unsupported(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Without reactions on the server nothing is sent that would miss one."""
    capabilities = load_fixture("capabilities.json")
    capabilities["ocs"]["data"]["capabilities"]["spreed"]["features"].remove(
        "reactions"
    )
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=capabilities)
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "send_message", {"message": "Hi", "reaction": "👍"})

    assert err.value.translation_key == "reactions_unsupported"
    assert aioclient_mock.call_count == 0


# ---------------------------------------------------------------------------
# send_message: attachments
# ---------------------------------------------------------------------------


async def test_send_camera_snapshot(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Talk 24+: one message with the file and the text as caption."""
    _mock_attachment(aioclient_mock)
    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        response = await _call(
            hass,
            "send_message",
            {
                "message": "Motion in the garden",
                "title": "Garden",
                "silent": True,
                "attachment": {
                    "media_content_id": CAMERA,
                    "media_content_type": "image/jpeg",
                    "metadata": {"title": "Front door"},
                },
            },
            response=True,
        )

    assert response == {ALEX: {"message_id": 105, "reference_id": REFERENCE_FILE}}
    put = next(call for call in aioclient_mock.mock_calls if call[0] == "PUT")
    assert put[2] == IMAGE
    assert put[3]["Content-Type"] == "image/jpeg"
    body = _attachment_post(aioclient_mock)
    assert body["fileName"] == "Front door.jpg"
    assert json.loads(body["talkMetaData"]) == {
        "caption": "**Garden**\nMotion in the garden",
        "silent": True,
    }


async def test_send_file_without_text(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A file may go out without a caption; a bare media ID is enough."""
    _mock_attachment(aioclient_mock)
    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        await _call(hass, "send_message", {"message": "", "attachment": CAMERA})

    body = _attachment_post(aioclient_mock)
    assert body["fileName"] == "camera.front_door.jpg"
    assert json.loads(body["talkMetaData"]) == {}


async def test_send_media_without_type(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """In YAML the media type may be left out of the selection."""
    _mock_attachment(aioclient_mock)
    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        await _call(
            hass,
            "send_message",
            {"message": "x", "attachment": {"media_content_id": CAMERA}},
        )

    assert _attachment_post(aioclient_mock)["fileName"] == "camera.front_door.jpg"


async def test_send_media_invalid(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Anything else than a media selection is rejected by the schema."""
    with pytest.raises(probatio.Invalid):
        await _call(hass, "send_message", {"message": "x", "attachment": [CAMERA]})


async def test_send_one_snapshot_for_all(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
) -> None:
    """Several conversations get the same snapshot, taken once."""
    for token in (TOKEN, TOKEN_SAM):
        aioclient_mock.post(
            f"{TALK_CHAT}/{token}/attachment/folder",
            json=load_fixture("attachment_folder.json"),
        )
        aioclient_mock.post(
            f"{TALK_CHAT}/{token}/attachment",
            json=load_fixture("attachment_posted.json"),
        )
        aioclient_mock.get(
            f"{TALK_CHAT}/{token}", json=load_fixture("chat_history.json")
        )
    aioclient_mock.put(re.compile(rf"^{re.escape(DAV)}/"), status=201)

    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")) as get_image:
        await _call(
            hass,
            "send_message",
            {"message": "Motion", "attachment": CAMERA},
            target=[ALEX, SAM],
        )

    get_image.assert_awaited_once()
    puts = [call for call in aioclient_mock.mock_calls if call[0] == "PUT"]
    assert len(puts) == 2


async def test_send_file_path(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    tmp_path: Path,
) -> None:
    """A file from an allowed folder, such as a camera.snapshot picture."""
    (tmp_path / "snapshot.jpg").write_bytes(IMAGE)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    _mock_attachment(aioclient_mock)

    await _call(
        hass,
        "send_message",
        {"message": "Motion", "attachment_file": str(tmp_path / "snapshot.jpg")},
    )

    assert _attachment_post(aioclient_mock)["fileName"] == "snapshot.jpg"


async def test_send_file_path_not_allowed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    tmp_path: Path,
) -> None:
    """A file outside the allowed folders is refused before sending."""
    (tmp_path / "snapshot.jpg").write_bytes(IMAGE)
    hass.config.allowlist_external_dirs = set()

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            "send_message",
            {"message": "Motion", "attachment_file": str(tmp_path / "snapshot.jpg")},
        )

    assert err.value.translation_key == "file_not_allowed"
    assert aioclient_mock.call_count == 0


async def test_send_url(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A file from an allowed address."""
    hass.config.allowlist_external_urls = {"https://images.example.com/"}
    aioclient_mock.get(
        "https://images.example.com/snapshot.jpg",
        content=IMAGE,
        headers={"Content-Type": "image/jpeg"},
    )
    _mock_attachment(aioclient_mock)

    await _call(
        hass,
        "send_message",
        {
            "message": "Motion",
            "attachment_url": "https://images.example.com/snapshot.jpg",
        },
    )

    assert _attachment_post(aioclient_mock)["fileName"] == "snapshot.jpg"


async def test_send_url_not_allowed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """An address that is not allowed: the error names the YAML to add."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            "send_message",
            {"message": "x", "attachment_url": "http://192.0.2.1/status"},
        )

    assert err.value.translation_key == "url_not_allowed"
    assert aioclient_mock.call_count == 0


async def test_send_two_attachments(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Only one attachment source per message."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            "send_message",
            {
                "message": "x",
                "attachment": CAMERA,
                "attachment_file": "/config/www/snapshot.jpg",
            },
        )

    assert err.value.translation_key == "multiple_attachments"
    assert aioclient_mock.call_count == 0


async def test_send_file_classic_share(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Before Talk 24 the file goes out as a share in the Talk folder."""
    mock_account(aioclient_mock, capabilities="capabilities_old_talk.json")
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, json=load_fixture("share_created.json"))
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", json=load_fixture("chat_history.json"))

    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        response = await _call(
            hass,
            "send_message",
            {"message": "Motion", "attachment": {"media_content_id": CAMERA}},
            response=True,
        )

    assert response[ALEX]["message_id"] == 105
    share = next(call for call in aioclient_mock.mock_calls if call[1] == URL(SHARES))
    assert share[2]["shareWith"] == TOKEN
    assert json.loads(share[2]["talkMetaData"]) == {"caption": "Motion"}


async def test_send_file_share_limit(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The share limit (20 files in 10 minutes) gets its own message."""
    mock_account(aioclient_mock, capabilities="capabilities_old_talk.json")
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    # The rate limit answers before Talk, with an empty body.
    aioclient_mock.post(SHARES, status=429)

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _call(hass, "send_message", {"message": "x", "attachment": CAMERA})

    assert err.value.translation_key == "share_limit"


async def test_send_file_already_shared(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """403 "already shared" with the message in the chat counts as sent."""
    mock_account(aioclient_mock, capabilities="capabilities_old_talk.json")
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()
    aioclient_mock.put(CLASSIC_UPLOAD, status=201)
    aioclient_mock.post(SHARES, status=403, json=ocs([], 403, "Already shared"))
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", json=load_fixture("chat_history.json"))

    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        response = await _call(
            hass,
            "send_message",
            {"message": "x", "attachment": CAMERA},
            response=True,
        )

    assert response[ALEX]["message_id"] == 105


async def test_send_file_message_id_unknown(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sent, but Talk's history does not show it: no ID and no reaction."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=201)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment", json=load_fixture("attachment_posted.json")
    )
    aioclient_mock.get(f"{TALK_CHAT}/{TOKEN}", status=304)

    with patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")):
        response = await _call(
            hass,
            "send_message",
            {"message": "x", "attachment": CAMERA, "reaction": "👍"},
            response=True,
        )

    assert response == {
        ALEX: {
            "message_id": None,
            "reference_id": REFERENCE_FILE,
            "reaction_added": False,
        }
    }
    assert "reaction was not added" in caplog.text
    assert not any(
        str(call[1]).startswith(TALK_REACTION) for call in aioclient_mock.mock_calls
    )


async def test_send_file_federated(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Conversations on another server take text, but no files."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder", status=406, json=ocs([], 406)
    )

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(hass, "send_message", {"message": "x", "attachment": CAMERA})

    assert err.value.translation_key == "federated_files"


async def test_send_file_federated_before_upload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Before Talk 24, a file for another server is refused before the upload.

    Talk would only refuse the share afterwards, as "not found", and the
    file would stay in the account's Talk folder.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=ENTRY_TITLE,
        data=dict(ENTRY_DATA),
        entry_id=ENTRY_ID,
        subentries_data=[
            conversation_subentry(
                token="fedr1111", title="Partner team", federated=True
            )
        ],
    )
    mock_account(aioclient_mock, capabilities="capabilities_old_talk.json")
    await setup_integration(hass, entry)
    aioclient_mock.clear_requests()

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(
            hass,
            "send_message",
            {"message": "x", "attachment": CAMERA},
            target="notify.partner_team",
        )

    assert err.value.translation_key == "federated_files"
    assert aioclient_mock.call_count == 0


async def test_send_file_not_allowed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The admin can stop the account from sharing files; nothing is sent."""
    capabilities = load_fixture("capabilities.json")
    spreed = capabilities["ocs"]["data"]["capabilities"]["spreed"]
    spreed["config"]["attachments"]["allowed"] = False
    aioclient_mock.get(CLOUD_USER, json=load_fixture("user.json"))
    aioclient_mock.get(CAPABILITIES, json=capabilities)
    aioclient_mock.get(TALK_ROOM, json=load_fixture("rooms.json"))
    await setup_integration(hass, mock_config_entry)
    aioclient_mock.clear_requests()

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(hass, "send_message", {"message": "x", "attachment": CAMERA})

    assert err.value.translation_key == "attachments_not_allowed"
    assert str(err.value).startswith("This Nextcloud account may not share files")
    assert aioclient_mock.call_count == 0


async def test_send_file_too_large_for_server(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Nextcloud or a proxy in front of it may refuse a large upload."""
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=413, text="Request Entity Too Large")

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _call(hass, "send_message", {"message": "x", "attachment": CAMERA})

    assert err.value.translation_key == "file_too_large"
    assert "{" not in str(err.value)
    assert not any(
        call[1] == URL(f"{TALK_CHAT}/{TOKEN}/attachment")
        for call in aioclient_mock.mock_calls
    )


async def test_send_caption_too_long(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Captions have a smaller limit than texts (Talk counts them as JSON)."""
    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(hass, "send_message", {"message": "ä" * 6000, "attachment": CAMERA})

    assert err.value.translation_key == "message_too_long"
    assert aioclient_mock.call_count == 0


async def test_send_caption_too_long_on_server(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Talk can still refuse a caption that passed the check.

    The message then names no numbers.
    """
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment/folder",
        json=load_fixture("attachment_folder.json"),
    )
    aioclient_mock.put(DRAFT_UPLOAD, status=201)
    aioclient_mock.post(
        f"{TALK_CHAT}/{TOKEN}/attachment",
        status=413,
        json=ocs({"error": "message"}, 413),
    )

    with (
        patch(GET_IMAGE, return_value=MediaImage(IMAGE, "image/jpeg")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(hass, "send_message", {"message": "Motion", "attachment": CAMERA})

    assert err.value.translation_key == "message_too_long_server"
    assert (
        str(err.value) == "The message is too long for Talk. Shorten it and try again"
    )


# ---------------------------------------------------------------------------
# edit_message, delete_message, reactions
# ---------------------------------------------------------------------------


async def test_edit_message(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Editing replaces the text; the title works as when sending."""
    _mock_message(aioclient_mock)
    aioclient_mock.put(
        f"{TALK_CHAT}/{TOKEN}/101", json=load_fixture("chat_message_edited.json")
    )

    await _call(
        hass,
        "edit_message",
        {"message_id": 101, "message": "Closed again.", "title": "Front door"},
    )

    assert _requests(aioclient_mock) == [
        ("GET", f"{_context_url()}?limit=1"),
        ("PUT", f"{TALK_CHAT}/{TOKEN}/101"),
    ]
    method, url, body, _headers = aioclient_mock.mock_calls[-1]
    assert (method, str(url)) == ("PUT", f"{TALK_CHAT}/{TOKEN}/101")
    assert body == {"message": "**Front door**\nClosed again."}


@pytest.mark.parametrize(
    ("answer", "key", "by_user"),
    [
        ({"status": 400, "json": ocs({"error": "age"}, 400)}, "edit_too_old", True),
        ({"status": 404, "json": ocs([], 404)}, "message_not_found", True),
        ({"status": 405, "json": ocs([], 405)}, "not_allowed", True),
        ({"status": 403, "json": ocs([], 403)}, "forbidden", False),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect", False),
    ],
)
async def test_edit_message_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    answer: dict[str, Any],
    key: str,
    by_user: bool,
) -> None:
    """A wrong or too old message is an input error, an outage is not."""
    _mock_message(aioclient_mock)
    aioclient_mock.put(f"{TALK_CHAT}/{TOKEN}/101", **answer)

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "edit_message", {"message_id": 101, "message": "x"})

    assert isinstance(err.value, ServiceValidationError) is by_user
    assert err.value.translation_key == key


async def test_edit_message_empty(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """An empty new text is refused before sending."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "edit_message", {"message_id": 101, "message": " "})

    assert err.value.translation_key == "empty_message"
    assert aioclient_mock.call_count == 0


async def test_edit_message_auth_failed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A 401 while editing asks to sign in again."""
    _mock_message(aioclient_mock)
    aioclient_mock.put(f"{TALK_CHAT}/{TOKEN}/101", status=401, json=ocs([], 401))

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "edit_message", {"message_id": 101, "message": "x"})
    await hass.async_block_till_done()

    assert err.value.translation_key == "auth_failed"
    assert _reauth_started(hass, loaded)


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("edit_message", {"message_id": 101, "message": "x"}),
        ("delete_message", {"message_id": 101}),
        ("add_reaction", {"message_id": 101, "reaction": "👍"}),
        ("remove_reaction", {"message_id": 101, "reaction": "👍"}),
    ],
)
async def test_one_conversation_only(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    two_conversations: MockConfigEntry,
    service: str,
    data: dict[str, Any],
) -> None:
    """A message ID belongs to one conversation, so exactly one is allowed."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, service, data, target=[ALEX, SAM])

    assert err.value.translation_key == "one_conversation"
    assert err.value.translation_placeholders == {"count": "2"}
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize("message_id", [0, -1, "abc"])
async def test_invalid_message_id(
    hass: HomeAssistant, loaded: MockConfigEntry, message_id: Any
) -> None:
    """Message IDs are positive numbers."""
    with pytest.raises(probatio.Invalid):
        await _call(hass, "delete_message", {"message_id": message_id})


async def test_delete_message(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Deleting sends a DELETE for the message, once it is known as ours."""
    _mock_message(aioclient_mock)
    aioclient_mock.delete(
        f"{TALK_CHAT}/{TOKEN}/101", json=load_fixture("chat_message_deleted.json")
    )

    await _call(hass, "delete_message", {"message_id": "101"})

    assert _requests(aioclient_mock) == [
        ("GET", f"{_context_url()}?limit=1"),
        ("DELETE", f"{TALK_CHAT}/{TOKEN}/101"),
    ]


async def test_delete_message_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """System messages cannot be deleted."""
    _mock_message(aioclient_mock)
    aioclient_mock.delete(f"{TALK_CHAT}/{TOKEN}/101", status=405, json=ocs([], 405))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "delete_message", {"message_id": 101})

    assert err.value.translation_key == "not_allowed"


def _context(**changes: Any) -> dict[str, Any]:
    """The context fixture with message 101 changed."""
    context = load_fixture("chat_message_context.json")
    context["ocs"]["data"][0].update(changes)
    return context


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("edit_message", {"message": "x"}),
        ("delete_message", {}),
    ],
)
@pytest.mark.parametrize(
    ("message_id", "context"),
    [
        (102, load_fixture("chat_message_context.json")),
        (101, _context(actorType="guests")),
        (101, _context(actorType="bots", actorId="bot-homeassistant")),
        (101, _context(actorType="federated_users", actorId="homeassistant@other")),
    ],
    ids=["other_person", "guest_same_id", "bot", "federated_user"],
)
async def test_only_own_messages(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    service: str,
    data: dict[str, Any],
    message_id: int,
    context: dict[str, Any],
) -> None:
    """Messages of others stay untouched, even with moderator rights.

    As a moderator, the Home Assistant account may edit or delete the
    messages of others in group chats; a wrong ID would then change theirs.
    """
    _mock_message(aioclient_mock, message_id, json=context)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, service, {"message_id": message_id, **data})

    assert err.value.translation_key == "not_own_message"
    assert [method for method, _url in _requests(aioclient_mock)] == ["GET"]


@pytest.mark.parametrize(
    ("answer", "key", "by_user"),
    [
        (
            {"json": load_fixture("chat_message_context.json")},
            "message_not_found",
            True,
        ),
        ({"status": 304}, "message_not_found", True),
        ({"status": 404, "json": ocs([], 404)}, "message_not_found", True),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect", False),
    ],
    ids=["not_in_answer", "no_messages", "not_found", "connection"],
)
@pytest.mark.parametrize("service", ["edit_message", "delete_message"])
async def test_message_check_fails(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    loaded: MockConfigEntry,
    service: str,
    answer: dict[str, Any],
    key: str,
    by_user: bool,
) -> None:
    """A message that cannot be read is not changed either."""
    _mock_message(aioclient_mock, 150, **answer)
    data: dict[str, Any] = {"message_id": 150}
    if service == "edit_message":
        data["message"] = "x"

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, service, data)

    assert isinstance(err.value, ServiceValidationError) is by_user
    assert err.value.translation_key == key
    assert [method for method, _url in _requests(aioclient_mock)] == ["GET"]


async def test_add_reaction(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A reaction to any message of the conversation."""
    aioclient_mock.post(
        f"{TALK_REACTION}/{TOKEN}/104", status=201, json=load_fixture("reactions.json")
    )

    await _call(hass, "add_reaction", {"message_id": 104, "reaction": "👍"})

    assert aioclient_mock.mock_calls[-1][2] == {"reaction": "👍"}


async def test_add_reaction_rejected(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Talk's 400 gets a text that names the possible causes.

    Talk answers 400 for more than "not a single emoji": system messages
    and deleted ones take no reactions either.
    """
    aioclient_mock.post(f"{TALK_REACTION}/{TOKEN}/104", status=400)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "add_reaction", {"message_id": 104, "reaction": "👍👍"})

    assert err.value.translation_key == "reaction_rejected"


async def test_add_reaction_message_not_found(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """An unknown message ID is an input error about the message.

    The text must not suggest removing the conversation, which still works.
    """
    aioclient_mock.post(f"{TALK_REACTION}/{TOKEN}/999", status=404, json=ocs([], 404))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "add_reaction", {"message_id": 999, "reaction": "👍"})

    assert err.value.translation_key == "message_not_found"
    assert not ir.async_get(hass).issues


async def test_add_reaction_invalid(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """A word instead of an emoji is refused before sending."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "add_reaction", {"message_id": 104, "reaction": "like"})

    assert err.value.translation_key == "invalid_reaction"
    assert aioclient_mock.call_count == 0


async def test_remove_reaction(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """Removing sends the emoji as query parameter."""
    aioclient_mock.delete(
        f"{TALK_REACTION}/{TOKEN}/104", json=load_fixture("reactions.json")
    )

    await _call(hass, "remove_reaction", {"message_id": 104, "reaction": "👍"})

    method, url, _body, _headers = aioclient_mock.mock_calls[-1]
    assert method == "DELETE"
    assert url.query["reaction"] == "👍"


async def test_remove_reaction_not_found(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, loaded: MockConfigEntry
) -> None:
    """No such reaction: an input error with a text of its own.

    Talk answers 404 when the account has no such reaction, and also for a
    deleted message or one from another conversation. The text says that,
    not that the conversation may be gone, and no other request is made to
    tell the cases apart.
    """
    aioclient_mock.delete(f"{TALK_REACTION}/{TOKEN}/104", status=404, json=ocs([], 404))

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "remove_reaction", {"message_id": 104, "reaction": "👍"})

    assert err.value.translation_key == "reaction_not_found"
    assert str(err.value).startswith("This message has no such reaction")
    assert aioclient_mock.call_count == 1
