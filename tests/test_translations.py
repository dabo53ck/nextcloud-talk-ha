"""Translations, actions, icons and the manifest fit the code.

Home Assistant does not check this for custom integrations at runtime: a
missing text shows the bare key, and a missing placeholder shows ``{name}``
in the middle of a message.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.nextcloud_talk import api
from custom_components.nextcloud_talk.config_flow import CONVERSATION_KINDS, _error_key
from custom_components.nextcloud_talk.const import DOMAIN, VERSION

from .conftest import mock_account, setup_integration
from .ha_testing import AiohttpClientMocker, MockConfigEntry

REPO = Path(__file__).parents[1]
COMPONENT = REPO / "custom_components" / DOMAIN
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((COMPONENT / name).read_text(encoding="utf-8"))
    return data


EN = _load("translations/en.json")
DE = _load("translations/de.json")


def _flatten(data: Any, prefix: str = "") -> dict[str, str]:
    if not isinstance(data, dict):
        return {prefix: str(data)}
    flat: dict[str, str] = {}
    for key, value in data.items():
        flat.update(_flatten(value, f"{prefix}.{key}" if prefix else key))
    return flat


def _placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER.findall(text))


def _subclasses(
    cls: type[api.NextcloudTalkError],
) -> list[type[api.NextcloudTalkError]]:
    found = [cls]
    for subclass in cls.__subclasses__():
        found.extend(_subclasses(subclass))
    return found


def _api_errors() -> list[api.NextcloudTalkError]:
    """One error of every kind the API client raises."""
    errors: list[api.NextcloudTalkError] = [
        api.NextcloudTalkMessageTooLongError(32001, 32000),
        api.NextcloudTalkMessageTooLongError(None, None, status=413),
        api.NextcloudTalkBadRequestError("reply-to", status=400),
        api.NextcloudTalkEditTooOldError(),
        api.NextcloudTalkRedirectError("https://other.example.net"),
        *(
            api.NextcloudTalkNotSupportedError(feature)
            for feature in api.UnsupportedFeature
        ),
        *(
            api.NextcloudTalkUnavailableError(reason, talk_version="18.0.0")
            for reason in api.UnavailableReason
        ),
    ]
    # Every other error class takes the usual reason and status.
    special = {type(err) for err in errors}
    errors.extend(
        cls("Something failed", status=500)
        for cls in _subclasses(api.NextcloudTalkError)
        if cls not in special
    )
    return errors


API_ERRORS = _api_errors()
API_ERROR_IDS = [f"{type(err).__name__}-{err.translation_key}" for err in API_ERRORS]


def test_languages_match() -> None:
    """German has every English text, with the same placeholders."""
    english, german = _flatten(EN), _flatten(DE)
    assert set(german) == set(english)
    for key, text in english.items():
        assert _placeholders(german[key]) == _placeholders(text), key


def test_texts_written_out() -> None:
    """Custom integrations cannot use Home Assistant's shared texts."""
    assert not (COMPONENT / "strings.json").exists()
    for text in (*_flatten(EN).values(), *_flatten(DE).values()):
        assert text.strip()
        assert "[%key:" not in text


def test_manifest() -> None:
    """Domain and name first, the rest sorted; one version everywhere."""
    manifest = _load("manifest.json")
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])
    assert manifest["domain"] == DOMAIN
    assert manifest["version"] == VERSION
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == VERSION


@pytest.mark.parametrize("err", API_ERRORS, ids=API_ERROR_IDS)
def test_api_errors_have_texts(err: api.NextcloudTalkError) -> None:
    """Every error of the client has a text, and it fills the placeholders."""
    message = EN["exceptions"][err.translation_key]["message"]
    assert _placeholders(message) <= set(err.translation_placeholders)


@pytest.mark.parametrize("err", API_ERRORS, ids=API_ERROR_IDS)
def test_form_errors_have_texts(err: api.NextcloudTalkError) -> None:
    """Every form error the config flow shows for a client error has a text."""
    text = EN["config"]["error"][_error_key(err)]
    # The flow passes the Talk version only with errors about Talk, and the
    # target only with a redirect to another server.
    given: set[str] = set()
    if isinstance(err, api.NextcloudTalkUnavailableError):
        given = {"talk_version"}
    elif isinstance(err, api.NextcloudTalkRedirectError):
        given = {"url"}
    assert _placeholders(text) <= given


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_errors_without_markdown(texts: dict[str, Any]) -> None:
    """Error texts show as plain text in logs, traces and notifications."""
    for key, value in texts["exceptions"].items():
        assert "**" not in value["message"], key


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_errors_on_one_line(texts: dict[str, Any]) -> None:
    """The action dialog shows errors in one paragraph and drops line breaks.

    A YAML snippet or a list in an error text would end up on one line
    there and could no longer be copied.
    """
    for key, value in texts["exceptions"].items():
        assert "\n" not in value["message"], key


def _sections(data: Any, path: str = "") -> dict[str, Any]:
    """Every collapsible section of a form or action, by its path."""
    found: dict[str, Any] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "sections" and isinstance(value, dict):
                found.update({f"{path}.{key}.{name}": s for name, s in value.items()})
            else:
                found.update(_sections(value, f"{path}.{key}" if path else key))
    return found


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_sections_without_markdown(texts: dict[str, Any]) -> None:
    """The frontend shows the texts of a section as they are, not as Markdown.

    ``**`` would appear literally, so names of menus and buttons there are
    put in quotes instead.
    """
    sections = _sections(texts)
    assert "config.step.user.sections.manual" in sections
    assert "config.step.reauth_confirm.sections.manual" in sections
    for path, section in sections.items():
        for key, text in _flatten(section).items():
            assert "**" not in text, f"{path}.{key}"


# Texts the code names directly instead of through an API error, with the
# placeholders it passes. Reauth forms also get "name" from Home Assistant.
NAMED_TEXTS = {
    "config.error.wrong_account": {"user_id", "name"},
    "config.step.confirm.title": set(),
    "config.step.confirm.description": {"display_name", "user_id", "host"},
    "config.step.confirm.menu_options.use_account": set(),
    "config.step.confirm.menu_options.other_account": set(),
    "config.step.confirm.menu_option_descriptions.other_account": set(),
    "config_subentries.conversation.step.person_only.title": set(),
    "config_subentries.conversation.step.person_only.description": set(),
    "config_subentries.conversation.step.person_only.menu_options.person": set(),
    "exceptions.file_not_allowed.message": {"folder", "media"},
    "exceptions.file_not_allowed_protected.message": {"folder", "media"},
    "exceptions.url_not_allowed.message": {"url"},
    "config.abort.wrong_account": {"user_id"},
    "config.step.login.description": {"login_url"},
    "exceptions.partly_sent.message": {"sent", "failed"},
    "exceptions.reply_not_possible.message": set(),
    "exceptions.unreachable.message": set(),
    "exceptions.not_own_message.message": set(),
    "issues.unreachable.title": {"title"},
    "issues.unreachable.description": {"title"},
    "issues.unreachable_certificate.title": {"title"},
    "issues.unreachable_certificate.description": {"title"},
    "issues.unreachable_blocked.title": {"title"},
    "issues.unreachable_blocked.description": {"title"},
    "issues.conversation_gone.title": {"name"},
    "issues.conversation_gone.fix_flow.step.confirm.title": {"name"},
    "issues.conversation_gone.fix_flow.step.confirm.description": {"name"},
}


@pytest.mark.parametrize("key", NAMED_TEXTS)
def test_named_texts(key: str) -> None:
    """Texts set by name exist, and every placeholder they use is passed."""
    for texts in (EN, DE):
        assert _placeholders(_flatten(texts)[key]) <= NAMED_TEXTS[key], key


# Menus of the flows and the steps they offer, in this order.
MENUS = {
    "config.step.confirm": ["use_account", "other_account"],
    "config_subentries.conversation.step.user": ["person", "conversation"],
    "config_subentries.conversation.step.person_only": ["person"],
}


@pytest.mark.parametrize("menu", MENUS)
def test_menus_have_texts(menu: str) -> None:
    """Every option of a menu has a name and a description."""
    for texts in (EN, DE):
        step = texts
        for part in menu.split("."):
            step = step[part]
        assert list(step["menu_options"]) == MENUS[menu], menu
        assert list(step["menu_option_descriptions"]) == MENUS[menu], menu


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_no_technical_reasons(texts: dict[str, Any]) -> None:
    """Technical reasons (English, for logs) are not shown in the interface."""
    for key, text in _flatten(texts).items():
        assert not _placeholders(text) & {"reason", "error"}, key


def test_terms_english() -> None:
    """Conversation in general, one-to-one chat and group chat as kinds."""
    for key, text in _flatten(EN).items():
        rest = re.sub(r"(one-to-one|group) chats?", "", text, flags=re.IGNORECASE)
        assert not re.search(r"\bchats?\b", rest, re.IGNORECASE), key


def test_terms_german() -> None:
    """Unterhaltung in general, Einzelchat and Gruppenchat as kinds."""
    for key, text in _flatten(DE).items():
        assert not re.search(r"\bChats?\b", text), key
        assert "gruppenunterhaltung" not in text.lower(), key
        assert "einzelunterhaltung" not in text.lower(), key


def test_group_chat_notifications_hint() -> None:
    """Choosing a group chat tells how to get a push for every message.

    Servers set up before Nextcloud 33 notify in group chats only on an
    @-mention by default.
    """
    english = EN["config_subentries"]["conversation"]["step"]["conversation"]
    german = DE["config_subentries"]["conversation"]["step"]["conversation"]
    assert (
        "**Conversation settings → Notifications → All messages**"
        in english["description"]
    )
    assert (
        "**Unterhaltungseinstellungen → Benachrichtigungen → Alle Nachrichten**"
        in german["description"]
    )


# Menu paths as Nextcloud 35 and Talk 25 show them, by language: the last
# part of a path, and the whole path it must be written as.
MENU_PATHS = {
    "en": {
        "Devices & sessions": "Settings → Security → Devices & sessions",
        "Notifications → All messages": (
            "Conversation settings → Notifications → All messages"
        ),
    },
    "de": {
        "Geräte & Sitzungen": "Einstellungen → Sicherheit → Geräte & Sitzungen",
        "Benachrichtigungen → Alle Nachrichten": (
            "Unterhaltungseinstellungen → Benachrichtigungen → Alle Nachrichten"
        ),
    },
}


@pytest.mark.parametrize(
    ("texts", "language"), [(EN, "en"), (DE, "de")], ids=["en", "de"]
)
def test_menu_paths_match_nextcloud(texts: dict[str, Any], language: str) -> None:
    """Paths to settings name every step, the way Nextcloud labels them.

    Nextcloud has no "Personal settings" menu any more; the app passwords
    are under "Settings".
    """
    for key, text in _flatten(texts).items():
        assert "Personal settings" not in text, key
        assert "Persönliche Einstellungen" not in text, key
        for end, path in MENU_PATHS[language].items():
            assert text.count(end) == text.count(path), key


@pytest.mark.parametrize(
    ("texts", "path"),
    [
        (EN, '"Settings → Security → Devices & sessions"'),
        (DE, "„Einstellungen → Sicherheit → Geräte & Sitzungen“"),
    ],
    ids=["en", "de"],
)
def test_app_password_path(texts: dict[str, Any], path: str) -> None:
    """Both app password sections show the way to create one, in quotes."""
    steps = texts["config"]["step"]
    for step in ("user", "reauth_confirm"):
        assert path in steps[step]["sections"]["manual"]["description"], step


@pytest.mark.parametrize(
    ("texts", "buttons"),
    [(EN, ("Submit", "OK")), (DE, ("Absenden", "OK"))],
    ids=["en", "de"],
)
def test_repair_names_no_button(
    texts: dict[str, Any], buttons: tuple[str, ...]
) -> None:
    """The repair dialog does not name its button.

    Home Assistant labels it itself ("OK" in German today), and the label
    has changed before.
    """
    description = texts["issues"]["conversation_gone"]["fix_flow"]["step"]["confirm"][
        "description"
    ]
    for button in buttons:
        assert not re.search(rf"\b{button}\b", description), button


@pytest.mark.parametrize(
    ("texts", "other_file"),
    [(EN, "other file from the media"), (DE, "andere Datei aus den Medien")],
    ids=["en", "de"],
)
def test_attachment_from_media_honest(texts: dict[str, Any], other_file: str) -> None:
    """The media dialog only lists images, audio and video.

    For any other file the description points to the file path field.
    """
    fields = texts["services"]["send_message"]["fields"]
    description = fields["attachment"]["description"]
    assert other_file not in description
    assert fields["attachment_file"]["name"] in description


@pytest.mark.parametrize(
    ("texts", "reconfigure"),
    [(EN, "'Reconfigure'"), (DE, "„Neu konfigurieren“")],
    ids=["en", "de"],
)
def test_certificate_issue_names_http(texts: dict[str, Any], reconfigure: str) -> None:
    """The certificate notice tells how to switch to http, like the error does."""
    description = texts["issues"]["unreachable_certificate"]["description"]
    assert "http://" in description
    assert reconfigure in description


# Same pattern as the check of hassfest: no addresses in translations.
URL = re.compile(
    r"(((ftp|ftps|scp|http|https|mqtt|mqtts|socket|socks5):\/\/|www\.)"
    r"[^\s/$.?#].[^\s]*)"
)


def _strings(data: Any, path: str = "") -> dict[str, str]:
    """Every text of a translation file, by its path."""
    if isinstance(data, dict):
        found: dict[str, str] = {}
        for key, value in data.items():
            found.update(_strings(value, f"{path}.{key}" if path else key))
        return found
    return {path: data} if isinstance(data, str) else {}


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_no_addresses(texts: dict[str, Any]) -> None:
    """Hassfest refuses translations that contain an address such as https://..."""
    for key, value in _strings(texts).items():
        assert not URL.search(value), key


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_invalid_url_shows_example(texts: dict[str, Any]) -> None:
    """A refused address comes with an example of a valid one."""
    assert "cloud.example.com" in texts["config"]["error"]["invalid_url"]


@pytest.mark.parametrize("texts", [EN, DE], ids=["en", "de"])
def test_manual_section_named_right(texts: dict[str, Any]) -> None:
    """Texts that point to the app password section use its exact title."""
    config = texts["config"]
    name = config["step"]["user"]["sections"]["manual"]["name"]
    assert config["step"]["reauth_confirm"]["sections"]["manual"]["name"] == name
    assert f"**{name}**" in config["error"]["login_failed"]
    assert f"**{name}**" in config["step"]["login"]["description"]


def test_conversation_kinds_have_texts() -> None:
    """The labels in the list of conversations are all translated."""
    options = EN["selector"]["conversation_kind"]["options"]
    assert set(options) == set(CONVERSATION_KINDS)


def _fields(action: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Fields of an action (including those in sections) and its sections."""
    fields: set[str] = set()
    sections: set[str] = set()
    for name, field in (action.get("fields") or {}).items():
        if "fields" in field:
            sections.add(name)
            fields.update(field["fields"])
        else:
            fields.add(name)
    return fields, sections


def test_file_example_in_media_folder() -> None:
    """The example path is in the media folder, which needs a login.

    Home Assistant serves the www folder under /local/ without a login, so
    a camera snapshot there could be opened by anyone who reaches it.
    """
    actions = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))
    field = actions["send_message"]["fields"]["advanced"]["fields"]["attachment_file"]
    assert field["example"].startswith("/media/")
    for texts in (EN, DE):
        description = texts["services"]["send_message"]["fields"]["attachment_file"]
        assert "/media/" in description["description"]


async def test_actions_fit(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """services.yaml, translations, icons and registered actions agree."""
    mock_account(aioclient_mock)
    await setup_integration(hass, mock_config_entry)
    actions: dict[str, Any] = yaml.safe_load(
        (COMPONENT / "services.yaml").read_text(encoding="utf-8")
    )
    icons = _load("icons.json")

    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(actions)
    assert set(EN["services"]) == set(actions)
    assert set(icons["services"]) == set(actions)
    for name, action in actions.items():
        fields, sections = _fields(action)
        texts = EN["services"][name]
        assert texts["name"]
        assert texts["description"]
        assert set(texts.get("fields", {})) == fields, name
        assert set(texts.get("sections", {})) == sections, name
        assert set(icons["services"][name].get("sections", {})) == sections, name
        assert icons["services"][name]["service"]

    entity = er.async_get(hass).async_get("notify.alex")
    assert entity is not None
    assert set(icons["entity"]["notify"]) == {entity.translation_key}
