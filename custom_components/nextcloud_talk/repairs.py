"""Repair flows of Nextcloud Talk.

Only the issue about a conversation that Talk no longer lists can be fixed
here: the flow removes the conversation from Home Assistant. The issue
about Nextcloud not being reachable goes away by itself (``account.py``).
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN


class RemoveConversationFlow(RepairsFlow):
    """Remove a conversation that was deleted in Talk or that Home Assistant left.

    The issue holds entry and subentry in its data: issues of Home
    Assistant 2026.11 cannot be linked to a subentry.
    """

    def __init__(self, issue_id: str, entry_id: str, subentry_id: str) -> None:
        """Remember which conversation the issue is about."""
        self._issue_id = issue_id
        self._entry_id = entry_id
        self._subentry_id = subentry_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Start with the confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Ask before removing; finishing the flow deletes the issue."""
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            # Removed in the meantime by hand: nothing left to do.
            if entry is not None and self._subentry_id in entry.subentries:
                self.hass.config_entries.async_remove_subentry(entry, self._subentry_id)
            return self.async_create_entry(data={})
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id)
        placeholders = (issue.translation_placeholders if issue else None) or {}
        return self.async_show_form(
            step_id="confirm", description_placeholders=placeholders
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the flow for a fixable issue of this integration."""
    data = data or {}
    return RemoveConversationFlow(
        issue_id, str(data.get("entry_id")), str(data.get("subentry_id"))
    )
