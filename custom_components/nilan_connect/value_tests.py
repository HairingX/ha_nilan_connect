"""The tests of a unit's Test values, kept so that its diagnostics can show them: what the user
compared on the unit's panel, what was read before and after, and each write tried with how it
ended."""

from __future__ import annotations

import asyncio
from datetime import date, time
from enum import Enum
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey
from nilan_connect import DataValue

from .const import DOMAIN, VALUE_TESTS_KEPT
from .mapping import Plain

STORAGE_VERSION = 1
"""The version of the stored tests' shape."""

_LOCKS: HassKey[dict[str, asyncio.Lock]] = HassKey(f"{DOMAIN}_value_test_locks")
"""One lock per entry, so that two guides of one unit never store over each other."""


def _store(hass: HomeAssistant, entry_id: str) -> Store[Plain]:
    return Store[Plain](hass, STORAGE_VERSION, f"{DOMAIN}.value_tests.{entry_id}")


def _lock(hass: HomeAssistant, entry_id: str) -> asyncio.Lock:
    return hass.data.setdefault(_LOCKS, {}).setdefault(entry_id, asyncio.Lock())


async def load_value_tests(hass: HomeAssistant, entry_id: str) -> list[Plain]:
    """The entry's tests as stored, the oldest first; none before the first is stored."""
    stored = await _store(hass, entry_id).async_load()
    return list(stored["tests"]) if stored is not None else []


async def add_value_test(hass: HomeAssistant, entry_id: str, test: Plain) -> None:
    """Store `test` as the newest; the oldest gives way beyond the latest kept."""
    async with _lock(hass, entry_id):
        kept = [*await load_value_tests(hass, entry_id), test][-VALUE_TESTS_KEPT:]
        await _store(hass, entry_id).async_save({"tests": kept})


async def remove_value_tests(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the entry's stored tests, once no guide is storing, and the lock guides store
    under."""
    async with _lock(hass, entry_id):
        await _store(hass, entry_id).async_remove()
    hass.data.setdefault(_LOCKS, {}).pop(entry_id, None)


def plain(value: object) -> object:
    """`value` as JSON holds it: a state by its name, a time in ISO 8601."""
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, (date, time)):
        return value.isoformat()
    return value


def reading(current: DataValue[Any] | None) -> Plain | None:
    """`current` as plain data: its value, raw registers, quality and when it was read; None for
    a value never read."""
    if current is None:
        return None
    return {"value": plain(current.value), "raw": list(current.raw), "quality": current.quality.name,
            "at": current.timestamp.isoformat()}
