"""The entities of a CTS400: the ones an existing installation has, their values, and writes."""

from __future__ import annotations

import asyncio
import dataclasses
import math
from typing import Any

import pytest
from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from nilan_connect import Client, DataValue, Point, PointKey, Quality, WriteRange
from nilan_connect.testing import FakeClock, SimulatedMicroNabtoDevice
from pytest_homeassistant.common import MockConfigEntry

from custom_components.nilan_connect.climate import NilanClimate
from custom_components.nilan_connect.const import DOMAIN
from custom_components.nilan_connect.data import NilanData
from custom_components.nilan_connect.entity import describe, usable
from custom_components.nilan_connect.button import BUTTONS
from custom_components.nilan_connect.number import NUMBERS, NilanNumber, has_range
from custom_components.nilan_connect.select import SELECTS, levels
from custom_components.nilan_connect.switch import SWITCHES

from .conftest import NAME

SETPOINT_WRITE = 0x2B

# (platform, what the unique id ends with): (disabled by default, hidden by default)
EXISTING: dict[tuple[str, str], tuple[bool, bool]] = {
    **{("binary_sensor", key): (False, False) for key in (
        "alarm_status", "bypass_active", "defrost_active", "filter_ok",
        "humidity_high_active", "winter_mode_active")},
    **{("button", key): (False, False) for key in ("alarm_reset", "filter_replace_reset")},
    ("climate", "hvac"): (False, False),
    **{("number", key): (True, True) for key in (
        "defrost_break_time", "defrost_max_time",
        *(f"fan_level{n}_{side}_preset" for n in range(1, 5) for side in ("supply", "extract")),
        "fan_level_high_humidity", "temp_defrost_high_threshold",
        "temp_defrost_low_threshold", "temp_regulation_dead_band", "temp_supply_max",
        "temp_supply_min", "temp_winter_mode_threshold")},
    **{("number", key): (False, True) for key in (
        "fan_level_high_humidity_time", "fan_level_low_humidity", "filter_replace_interval",
        "humidity_low_threshold")},
    ("number", "temp_target"): (False, False),
    ("select", "fan_level"): (False, True),
    **{("sensor", key): (False, False) for key in (
        "efficiency", "fan_dutycycle_extract", "fan_dutycycle_supply",
        "fan_level_current", "filter_replace_time_ago", "filter_replace_time_remain", "humidity",
        "humidity_average", "humidity_high_level", "humidity_high_level_time", "temp_exhaust",
        "temp_extract", "temp_outside", "temp_supply")},
    ("switch", "enable"): (True, False),
}
"""Every entity a CTS400 had with Nilan Connect before this integration, as its entity registry
held them, and whether it was disabled or hidden by default. Their unique ids are the unit's
name, an underscore, and this. The unit has no extra sensor, so it keeps none of its CO2 or VOC
entities. Its alarm codes and alarm infos are left out: they were taken for one list of active alarms,
and are two histories, whose entities name them."""

CONFIG, DIAGNOSTIC = EntityCategory.CONFIG, EntityCategory.DIAGNOSTIC

# (platform, what the unique id ends with): (disabled by default, hidden by default, category)
FROM_THE_MANUAL: dict[tuple[str, str], tuple[bool, bool, EntityCategory | None]] = {
    **{("number", key): (False, True, CONFIG) for key in ("user_selection_1_timeout", "user_selection_2_timeout")},
    ("number", "temp_low_room_stop"): (True, True, CONFIG),
    ("select", "extra_input"): (False, False, CONFIG),
    **{("sensor", key): (False, False, DIAGNOSTIC) for key in (
        *(f"alarm_history_{n}" for n in range(1, 4)), *(f"info_history_{n}" for n in range(1, 6)))},
    **{("sensor", key): (True, False, DIAGNOSTIC) for key in (
        "installed_option", "output_function", "fire_thermostat_reset", "fire_damper_test_interval",
        "fire_damper_test_time_ago", "analog_input_voltage", "digital_input_1_active_time")},
    **{("binary_sensor", key): (True, False, DIAGNOSTIC) for key in (
        "fire_input_active", "fire_damper_open", "fire_damper_closed", "unit_stop", "sensor_t2_deselected",
        "fire_input_normally_closed")},
}
"""Every entity the rest of the CTS400's Modbus manual adds, whether it is disabled or hidden by
default, and its category; of the histories, the two places it does not name too. T7, the supply air after the heater, is not among them: the unit has no
after-heating element, so it has none."""

WITHOUT_EXTRA_SENSOR: frozenset[tuple[str, str]] = frozenset({
    ("sensor", "co2_level"), ("sensor", "voc_level"), ("number", "co2_threshold"),
    ("number", "voc_threshold"), ("number", "fan_level_high_co2")})
"""The entities a CTS400 without an extra sensor no longer has."""


def entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{NAME}_{key}")
    assert found is not None, key
    return found


def state_of(hass: HomeAssistant, platform: str, key: str) -> State:
    found = hass.states.get(entity_id(hass, platform, key))
    assert found is not None, key
    return found


def entity_of(hass: HomeAssistant, platform: str, key: str) -> Any:
    component: EntityComponent[Any] = hass.data["entity_components"][platform]
    return component.get_entity(entity_id(hass, platform, key))


async def refresh(hass: HomeAssistant, *entity_ids: str) -> None:
    """Read the entities' values from the unit now, as homeassistant.update_entity does."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": list(entity_ids)}, blocking=True
    )
    await hass.async_block_till_done()


async def written(gateway: SimulatedMicroNabtoDevice) -> list[tuple[int, ...]]:
    """A write gets no answer to wait for, so wait for the gateway to have received it."""
    for _ in range(100):
        if gateway.received(SETPOINT_WRITE):
            break
        await asyncio.sleep(0.01)
    return [item for command in gateway.received(SETPOINT_WRITE) for item in command.items]


async def test_an_existing_installation_keeps_every_entity_it_has(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    found = {
        (entry.domain, entry.unique_id.removeprefix(f"{NAME}_")): (
            entry.disabled_by is not None,
            entry.hidden_by is not None,
        )
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    assert {key: found.get(key) for key in EXISTING} == EXISTING
    assert {key: found.get(key) for key in FROM_THE_MANUAL} == {
        key: (disabled, hidden) for key, (disabled, hidden, _) in FROM_THE_MANUAL.items()}


async def test_an_entity_the_rest_of_the_manual_adds_is_in_its_category(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    registry = er.async_get(hass)
    found = {key: registry.async_get(entity_id(hass, *key)) for key in FROM_THE_MANUAL}
    assert {key: entry.entity_category if entry else None for key, entry in found.items()} == {
        key: category for key, (_, _, category) in FROM_THE_MANUAL.items()}


async def test_a_unit_without_an_extra_sensor_has_no_co2_or_voc_entities(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    """HR 48 of the real unit says no extra sensor is fitted."""
    registry = er.async_get(hass)
    found = {
        (entry.domain, entry.unique_id.removeprefix(f"{NAME}_"))
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    assert not found & WITHOUT_EXTRA_SENSOR


async def test_the_unit_is_one_device_identified_by_its_name(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert [(d.identifiers, d.name, d.manufacturer, d.model) for d in devices] == [
        ({(DOMAIN, NAME)}, NAME, "Nilan", "CTS 400")
    ]



@pytest.mark.parametrize(
    ("platform", "key", "state"),
    [
        ("sensor", "temp_outside", "15.2"),
        ("sensor", "temp_supply", "16.4"),
        ("sensor", "temp_extract", "23.1"),
        ("sensor", "temp_exhaust", "23.9"),
        ("sensor", "humidity", "56.0"),
        ("sensor", "fan_dutycycle_extract", "26.0"),
        ("sensor", "fan_level_current", "1"),
        ("sensor", "filter_replace_time_ago", "139.0"),
        ("sensor", "filter_replace_time_remain", "0.0"),
        ("binary_sensor", "alarm_status", STATE_ON),
        ("binary_sensor", "bypass_active", STATE_ON),
        ("binary_sensor", "filter_ok", STATE_ON),
        ("binary_sensor", "humidity_high_active", STATE_OFF),
        ("binary_sensor", "fan_level_overridden", STATE_OFF),
        ("binary_sensor", "humidity_average_ok", STATE_ON),
        ("binary_sensor", "winter_mode_active", STATE_OFF),
        ("number", "temp_target", "23.0"),
        ("select", "fan_level", "1"),
    ],
)
async def test_a_real_units_values_are_shown(
    hass: HomeAssistant, loaded: NilanData, platform: str, key: str, state: str
) -> None:
    """The filter entity is a problem, on, while the filter must be changed."""
    assert state_of(hass, platform, key).state == state


@pytest.mark.parametrize(
    ("key", "state", "code"),
    [("alarm_history_1", "none", 0), ("info_history_1", "change_filter", 1), ("info_history_4", "change_filter", 1),
     ("info_history_5", "defrost_timeout_exchanger", 15)],
)
async def test_a_history_names_what_the_unit_raised_and_gives_its_code(
    hass: HomeAssistant, loaded: NilanData, key: str, state: str, code: int
) -> None:
    shown = state_of(hass, "sensor", key)
    assert (shown.state, shown.attributes["code"]) == (state, code)
    assert shown.attributes["certainty"] == ("reported" if key.startswith("alarm") else "verified")


async def test_a_historys_name_and_code_change_together(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    """An automation started by the change reads the code of what it was started by."""
    place = entity_id(hass, "sensor", "info_history_5")
    seen: list[tuple[str, int]] = []

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        if (new := event.data["new_state"]) is not None:
            seen.append((new.state, new.attributes["code"]))

    stop = async_track_state_change_event(hass, place, changed)
    for code in (1, 99, 16):
        gateway.datapoint_registers[(0, 60)] = code
        await loaded.client.refresh([PointKey.INFO_HISTORY_5, PointKey.INFO_HISTORY_5_CODE])
        await hass.async_block_till_done()
    stop()
    assert seen == [("change_filter", 1), ("unknown_code", 99), ("sensor_t1_open", 16)]


async def test_a_historys_code_no_alarm_is_known_for_is_an_unknown_code_with_its_number(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    place = entity_id(hass, "sensor", "alarm_history_1")
    for code in (30, 31):
        gateway.datapoint_registers[(0, 51)] = code
        await refresh(hass, place)
        shown = state_of(hass, "sensor", "alarm_history_1")
        assert (shown.state, shown.attributes["code"]) == ("unknown_code", code)
        assert shown.state in shown.attributes["options"]


async def test_the_efficiency_is_the_supply_sides_temperature_ratio(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    efficiency = state_of(hass, "sensor", "efficiency")
    assert math.isclose(float(efficiency.state), (16.4 - 15.2) / (23.1 - 15.2) * 100)
    assert efficiency.attributes["unit_of_measurement"] == "%"


async def test_the_efficiency_follows_a_temperature_as_it_changes(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    gateway.datapoint_registers[(0, 28)] = 192  # supply air 19.2 °C
    await refresh(hass, entity_id(hass, "sensor", "temp_supply"))
    assert math.isclose(
        float(state_of(hass, "sensor", "efficiency").state), (19.2 - 15.2) / (23.1 - 15.2) * 100
    )


async def test_the_efficiency_is_unknown_while_extract_and_outdoor_air_are_equally_warm(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    gateway.datapoint_registers[(0, 29)] = 152  # extract air 15.2 °C, as outdoor
    await refresh(hass, entity_id(hass, "sensor", "efficiency"))
    assert state_of(hass, "sensor", "efficiency").state == STATE_UNKNOWN


async def test_entities_keep_their_values_through_one_missed_read_and_are_unavailable_after_ten_seconds(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice, clock: FakeClock
) -> None:
    outdoor = entity_id(hass, "sensor", "temp_outside")
    gateway.silent = True
    await refresh(hass, outdoor)
    assert state_of(hass, "sensor", "temp_outside").state == "15.2"
    clock.advance(10)
    await refresh(hass, outdoor)
    assert state_of(hass, "sensor", "temp_outside").state == STATE_UNAVAILABLE
    gateway.silent = False
    clock.advance(60)  # past the client's wait before it tries the gateway again
    await refresh(hass, outdoor)
    assert state_of(hass, "sensor", "temp_outside").state == "15.2"


@pytest.mark.parametrize(
    ("platform", "service", "key", "data", "register", "raw"),
    [
        ("number", "set_value", "temp_target", {"value": 21.5}, 37, 215),
        ("number", "set_value", "filter_replace_interval", {"value": 60}, 50, 60),
        ("select", "select_option", "fan_level", {"option": "3"}, 69, 3),
        ("switch", "turn_off", "enable", {}, 70, 0),
        ("switch", "turn_on", "enable", {}, 70, 1),
        ("button", "press", "alarm_reset", {}, 30, 1),
        ("button", "press", "filter_replace_reset", {}, 51, 1),
        ("climate", "set_temperature", "hvac", {"temperature": 21.0}, 37, 210),
        ("climate", "set_fan_mode", "hvac", {"fan_mode": "2"}, 69, 2),
        ("climate", "set_hvac_mode", "hvac", {"hvac_mode": HVACMode.OFF}, 70, 0),
        ("climate", "set_hvac_mode", "hvac", {"hvac_mode": HVACMode.AUTO}, 70, 1),
        ("climate", "turn_off", "hvac", {}, 70, 0),
        ("climate", "turn_on", "hvac", {}, 70, 1),
    ],
)
async def test_an_action_writes_its_setting(
    hass: HomeAssistant,
    loaded: NilanData,
    gateway: SimulatedMicroNabtoDevice,
    platform: str,
    service: str,
    key: str,
    data: dict[str, Any],
    register: int,
    raw: int,
) -> None:
    target = entity_id(hass, platform, key)
    registry = er.async_get(hass)
    found = registry.async_get(target)
    assert found is not None
    if found.disabled_by is not None:
        registry.async_update_entity(target, disabled_by=None)
        await hass.config_entries.async_reload(loaded_entry(hass).entry_id)
        await hass.async_block_till_done()
    await hass.services.async_call(
        platform, service, {"entity_id": target, **data}, blocking=True
    )
    assert (0, register, raw) in await written(gateway)


def loaded_entry(hass: HomeAssistant) -> Any:
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    return entry


async def test_a_value_the_setting_cannot_take_is_refused_before_it_is_sent(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    number = entity_of(hass, "number", "temp_target")
    with pytest.raises(ServiceValidationError) as raised:
        await number.async_set_native_value(30.5)
    assert raised.value.translation_key == "invalid_value"
    assert not gateway.received(SETPOINT_WRITE)


async def test_a_write_the_unit_does_not_take_is_an_error(
    hass: HomeAssistant, loaded: NilanData, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(key: Any, value: Any) -> bool:
        return False

    monkeypatch.setattr(loaded.client, "write", refused)
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": entity_id(hass, "button", "alarm_reset")},
            blocking=True,
        )
    assert raised.value.translation_key == "write_refused"


@pytest.mark.parametrize(
    ("changes", "action"),
    [
        ({}, HVACAction.COOLING),
        ({(0, 23): 0}, HVACAction.FAN),
        ({(0, 23): 0, (0, 70): 95}, HVACAction.DRYING),
        ({(0, 91): 1, (0, 70): 95}, HVACAction.DEFROSTING),
    ],
    ids=["bypass open", "ventilating", "high humidity", "de-icing"],
)
async def test_the_thermostat_says_what_the_unit_is_doing(
    hass: HomeAssistant,
    loaded: NilanData,
    gateway: SimulatedMicroNabtoDevice,
    changes: dict[tuple[int, int], int],
    action: HVACAction,
) -> None:
    """High humidity runs while IR 70, the time of high humidity, counts."""
    gateway.datapoint_registers.update(changes)
    await refresh(hass, entity_id(hass, "climate", "hvac"))
    state = state_of(hass, "climate", "hvac")
    assert state.state == HVACMode.AUTO
    assert state.attributes["hvac_action"] == action


@pytest.mark.parametrize(
    ("register", "key"),
    [(70, "humidity_high_active"), (65, "fan_level_overridden")],
    ids=["high humidity", "fan level overridden"],
)
async def test_a_state_turns_on_while_its_register_is_set(
    hass: HomeAssistant,
    loaded: NilanData,
    gateway: SimulatedMicroNabtoDevice,
    register: int,
    key: str,
) -> None:
    """High humidity follows IR 70, the time it has run, whatever IR 64 says."""
    gateway.datapoint_registers.update({(0, 64): 1, (0, register): 95})
    await refresh(hass, entity_id(hass, "binary_sensor", key))
    assert state_of(hass, "binary_sensor", key).state == STATE_ON


async def test_the_24_hour_humidity_average_status_is_diagnostic(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    entry = er.async_get(hass).async_get(entity_id(hass, "binary_sensor", "humidity_average_ok"))
    assert entry is not None
    assert entry.entity_category is EntityCategory.DIAGNOSTIC


async def test_the_thermostat_shows_the_unit_it_is(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    state = state_of(hass, "climate", "hvac")
    assert state.name == NAME
    assert state.attributes["current_temperature"] == 23.1
    assert state.attributes["current_humidity"] == 56.0
    assert state.attributes["temperature"] == 23.0
    assert state.attributes["fan_mode"] == "1"
    assert state.attributes["fan_modes"] == ["1", "2", "3", "4"]
    assert state.attributes["hvac_modes"] == [HVACMode.AUTO, HVACMode.OFF]
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == (10.0, 30.0)
    assert state.attributes["target_temp_step"] == 0.5


async def test_a_stopped_unit_is_off(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    gateway.setpoint_registers[(0, 70)] = 0
    await refresh(hass, entity_id(hass, "climate", "hvac"))
    state = state_of(hass, "climate", "hvac")
    assert state.state == HVACMode.OFF
    assert state.attributes["hvac_action"] == HVACAction.OFF


async def test_the_thermostat_shows_nothing_it_does_not_know(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    thermostat = entity_of(hass, "climate", "hvac")
    assert thermostat._action(None) is None


def test_a_value_is_shown_when_the_library_says_its_quality_has_something_to_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def only_missing(self: Quality) -> bool:
        return self is Quality.MISSING

    monkeypatch.setattr(Quality, "shows_a_value", property(only_missing))
    now = dt_util.utcnow()
    assert usable(DataValue(None, Quality.MISSING, now))
    assert not usable(DataValue(15.2, Quality.GOOD, now))
    assert not usable(None)


def _offering(monkeypatch: pytest.MonkeyPatch, client: Client, span: WriteRange | None) -> None:
    """Make every point of the unit say it can be written with `span`."""
    (point,) = client.select([PointKey.TEMP_TARGET])

    def offered(self: Point[Any]) -> WriteRange | None:
        return span

    monkeypatch.setattr(type(point), "write_range", offered)


async def test_a_number_offers_the_values_its_point_can_be_written_with(loaded: NilanData) -> None:
    client: Client = loaded.client
    checked = 0
    for description in describe(loaded, NUMBERS):
        (point,) = client.select([description.point])
        span = point.write_range()
        if not has_range(point) or span is None:
            continue
        number = NilanNumber(loaded, description)
        offered = (number.native_min_value, number.native_max_value, number.native_step)
        assert offered == (span.min, span.max, span.step), description.point
        checked += 1
    assert checked


async def test_a_number_of_a_point_written_with_any_value_in_its_range_has_no_step_of_its_own(
    loaded: NilanData, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offering(monkeypatch, loaded.client, WriteRange(15.0, 25.0, None))
    number = NilanNumber(loaded, NUMBERS[0])
    assert (number.native_min_value, number.native_max_value) == (15.0, 25.0)
    assert not hasattr(number, "_attr_native_step")


async def test_a_number_of_a_point_without_a_range_to_write_is_refused(
    loaded: NilanData, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offering(monkeypatch, loaded.client, None)
    with pytest.raises(ValueError, match="temp_target"):
        NilanNumber(loaded, NUMBERS[0])


@pytest.mark.parametrize("step", [0.1, None])
async def test_the_thermostat_offers_the_temperatures_its_target_can_be_written_with(
    loaded: NilanData, monkeypatch: pytest.MonkeyPatch, step: float | None
) -> None:
    _offering(monkeypatch, loaded.client, WriteRange(12.0, 28.0, step))
    thermostat = NilanClimate(loaded)
    assert (thermostat.min_temp, thermostat.max_temp) == (12.0, 28.0)
    assert getattr(thermostat, "_attr_target_temperature_step", None) == step


async def test_a_thermostat_whose_target_has_no_range_to_write_is_refused(
    loaded: NilanData, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offering(monkeypatch, loaded.client, None)
    with pytest.raises(ValueError, match="temp_target"):
        NilanClimate(loaded)


async def test_a_level_without_limits_has_no_levels(
    loaded: NilanData, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: Client = loaded.client
    (point,) = client.select([PointKey.FAN_LEVEL])
    def without_limits(keys: object) -> tuple[Point[Any], ...]:
        return (dataclasses.replace(point, limits=None),)

    monkeypatch.setattr(client, "select", without_limits)
    with pytest.raises(ValueError):
        levels(client, PointKey.FAN_LEVEL)


@pytest.mark.parametrize(
    ("platform", "key", "state"),
    [
        ("number", "user_selection_1_timeout", "0"),
        ("number", "user_selection_2_timeout", "0"),
        ("number", "temp_low_room_stop", "0.0"),
        ("select", "extra_input", "user_selection_2"),
        ("sensor", "installed_option", "normal"),
        ("sensor", "output_function", "off"),
        ("sensor", "fire_thermostat_reset", "manual"),
        ("sensor", "fire_damper_test_interval", "days_28"),
        ("sensor", "fire_damper_test_time_ago", "0"),
        ("sensor", "analog_input_voltage", "3.08"),
        ("sensor", "digital_input_1_active_time", "0"),
        *(("binary_sensor", key, STATE_OFF) for key in (
            "fire_input_active", "fire_damper_open", "fire_damper_closed", "unit_stop", "sensor_t2_deselected",
            "fire_input_normally_closed")),
    ],
)
async def test_a_real_units_values_from_the_rest_of_the_manual_are_shown(
    hass: HomeAssistant, entity_registry_enabled_by_default: None, loaded: NilanData, platform: str, key: str,
    state: str,
) -> None:
    assert state_of(hass, platform, key).state == state


async def test_an_extra_input_the_manuals_do_not_name_is_unknown_and_not_offered(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    """The Modbus manual lets HR 82 reach 3, which neither it nor the software instructions name."""
    gateway.setpoint_registers[(0, 82)] = 3
    await refresh(hass, entity_id(hass, "select", "extra_input"))
    found = state_of(hass, "select", "extra_input")
    assert found.state == STATE_UNKNOWN
    assert found.attributes["options"] == ["off", "user_selection_2", "filter_guard"]


async def test_choosing_an_extra_input_writes_its_number(
    hass: HomeAssistant, loaded: NilanData, gateway: SimulatedMicroNabtoDevice
) -> None:
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id(hass, "select", "extra_input"), "option": "filter_guard"},
        blocking=True,
    )
    assert await written(gateway) == [(0, 82, 2)]


def test_no_entity_writes_what_a_cts400_only_reads_from_the_rest_of_its_manual() -> None:
    """Its installer's and fire protection's settings, such as whether the fire input is normally
    closed."""
    only_read = {key for (_, key), (_, _, category) in FROM_THE_MANUAL.items() if category is DIAGNOSTIC}
    writing = {str(d.point) for ds in (NUMBERS, SELECTS, SWITCHES, BUTTONS) for d in ds}
    assert "fire_input_normally_closed" in only_read
    assert only_read & writing == set()
