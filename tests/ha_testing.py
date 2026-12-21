"""The parts of Home Assistant's test package that the tests use.

Home Assistant ships its own test package (``pytest-homeassistant``) from
2026.11 on, which is also the declared minimum (hacs.json), so there is no
fallback to the old community package. Tests import from here, so a later
change of package only touches this file.
"""

from __future__ import annotations

from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from pytest_homeassistant.typing import ClientSessionGenerator

__all__ = [
    "AiohttpClientMockResponse",
    "AiohttpClientMocker",
    "ClientSessionGenerator",
    "MockConfigEntry",
    "async_capture_events",
    "async_fire_time_changed",
    "get_diagnostics_for_config_entry",
    "process_repair_fix_flow",
    "start_repair_fix_flow",
]
