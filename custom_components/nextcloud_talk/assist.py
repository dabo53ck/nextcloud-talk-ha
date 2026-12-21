"""Answers from Assist to messages in Talk.

Uses the Assist pipeline (the assistant chosen under **Settings → Voice
assistants**) for its conversation agent and languages. Home Assistant
applies the pipeline option "Prefer handling commands locally" only to text
from its own frontend, so this module does the same itself: Home
Assistant's own agent tries first, and only what it does not understand
goes to the pipeline's agent, for example an AI.

The two agents keep separate conversations, so the AI never sees the failed
attempts of the local agent in its history.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Final

from homeassistant.const import MATCH_ALL
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import intent

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.conversation import ConversationResult

_LOGGER = logging.getLogger(__name__)

# Answers of the local agent that hand the question on to the pipeline's
# agent: it did not understand, or it found nothing to act on.
_HAND_ON: Final = frozenset(
    {
        intent.IntentResponseErrorCode.NO_INTENT_MATCH,
        intent.IntentResponseErrorCode.NO_VALID_TARGETS,
    }
)

# How the AI gets the message someone replied to: in the text of that one
# message, as chat apps show a reply. An extra system prompt would stay in
# the conversation for every later message, and small models tend to miss
# it at the end of a long prompt.
QUOTE_FORMAT: Final = '[Reply to: "{quote}"]\n{question}'


def assist_available(hass: HomeAssistant) -> bool:
    """Whether Assist is set up, so that it can answer."""
    return {"assist_pipeline", "conversation"} <= hass.config.components


def conversation_id(subentry_id: str, sender: str, user_id: str | None) -> str:
    """ID of the Assist conversation with one sender in one Talk chat.

    One per sender, so two people in a group chat do not share what they
    said. The Home Assistant user is part of it: Home Assistant refuses a
    conversation that another user started.
    """
    digest = hashlib.sha256(f"{sender}\n{user_id or ''}".encode()).hexdigest()
    return f"{DOMAIN}_{subentry_id}_{digest[:12]}"


async def async_ask(
    hass: HomeAssistant,
    question: str,
    *,
    chat: str,
    pipeline_id: str | None,
    conversation_id: str,
    context: Context,
    device_id: str | None,
    quote: str | None = None,
) -> str:
    """Ask Assist and return the text of its answer ("" if it has none).

    ``pipeline_id`` None means the preferred assistant; so does a chosen one
    that was deleted. ``chat`` names the Talk chat in the log. ``quote`` is
    the text of the message replied to; only an AI agent gets it.
    """
    # Imported only when Assist answers: sending messages has to work even
    # where Assist or the packages it needs are missing.
    from homeassistant.components import assist_pipeline, conversation

    try:
        pipeline = assist_pipeline.async_get_pipeline(hass, pipeline_id)
    except assist_pipeline.PipelineNotFound:
        _LOGGER.warning(
            "The assistant chosen for %s no longer exists; the preferred one "
            "answers instead",
            chat,
        )
        pipeline = assist_pipeline.async_get_pipeline(hass, None)
    agent_id = pipeline.conversation_engine
    if agent_id != conversation.HOME_ASSISTANT_AGENT and pipeline.prefer_local_intents:
        local = await conversation.async_converse(
            hass,
            question,
            f"{conversation_id}_local",
            context,
            language=pipeline.language,
            agent_id=conversation.HOME_ASSISTANT_AGENT,
            device_id=device_id,
        )
        if not _hand_on(local):
            return _speech(local)
    language = (
        pipeline.language
        if pipeline.conversation_language == MATCH_ALL
        else pipeline.conversation_language
    )
    if quote and agent_id != conversation.HOME_ASSISTANT_AGENT:
        # Home Assistant's own agent could no longer match the sentence.
        question = QUOTE_FORMAT.format(quote=quote, question=question)
    result = await conversation.async_converse(
        hass,
        question,
        conversation_id,
        context,
        language=language,
        agent_id=agent_id,
        device_id=device_id,
    )
    return _speech(result)


def _hand_on(result: ConversationResult) -> bool:
    """Whether the local agent passes the question on."""
    response = result.response
    return (
        response.response_type is intent.IntentResponseType.ERROR
        and response.error_code in _HAND_ON
    )


def _speech(result: ConversationResult) -> str:
    """The spoken text of an answer; errors of the agent answer in it too."""
    speech = result.response.speech.get("plain", {}).get("speech", "")
    return speech.strip() if isinstance(speech, str) else ""
