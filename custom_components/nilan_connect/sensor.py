"""Measurements of the unit, its codes and states, and its heat recovery efficiency."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import IntEnum
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfRatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from nilan_connect import Alarm, Key, PointKey

from .data import NilanConfigEntry, NilanData
from .entity import NilanEntity, NilanEntityDescription, NilanPointEntity, describe, state_name
from .units import ha_unit

PARALLEL_UPDATES = 0

ATTR_CODE = "code"
"""The state attribute holding the unit's own number for what an entity shows by name."""

UNKNOWN_CODE = "unknown_code"
"""The state of a last alarm whose code no alarm is known for."""

EFFICIENCY = "efficiency"
"""The heat recovery efficiency, which no point holds: it is worked out from three."""


@dataclass(frozen=True, kw_only=True)
class NilanSensorDescription(NilanEntityDescription, SensorEntityDescription):
    """A sensor of one point."""


@dataclass(frozen=True, kw_only=True)
class NilanLastAlarmDescription(NilanEntityDescription, SensorEntityDescription):
    """One of the last alarms, or info alarms, the unit raised, active or not."""

    code: Key[int]
    """The point holding the unit's own number for `point`."""


def _reading(
    point: Key[Any],
    device_class: SensorDeviceClass | None = None,
    *,
    enabled: bool = True,
    diagnostic: bool = False,
) -> NilanSensorDescription:
    return NilanSensorDescription(
        key=str(point),
        translation_key=str(point),
        point=point,
        device_class=device_class,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
        entity_registry_enabled_default=enabled,
    )


def _temperature(point: Key[float], *, enabled: bool = True) -> NilanSensorDescription:
    return _reading(point, SensorDeviceClass.TEMPERATURE, enabled=enabled)


def _code(point: Key[Any]) -> NilanSensorDescription:
    # A code is a number without an order, which has no statistics.
    return NilanSensorDescription(
        key=str(point),
        translation_key=str(point),
        point=point,
        entity_registry_enabled_default=False,
    )


def _preset(point: Key[float]) -> NilanSensorDescription:
    """A fan level's speed where the unit only reads it; where it can be written, it is a
    number."""
    return NilanSensorDescription(
        key=str(point),
        translation_key=str(point),
        point=point,
        entity_category=EntityCategory.DIAGNOSTIC,
        read_only=True,
    )


def _state(
    point: Key[Any], *, diagnostic: bool = False, enabled: bool = True
) -> NilanSensorDescription:
    """A state of the unit, shown by its name; its options are the states the unit's point has."""
    return NilanSensorDescription(
        key=str(point),
        translation_key=str(point),
        point=point,
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
        entity_registry_enabled_default=enabled,
    )


def _last_alarm(point: Key[Alarm], code: Key[int]) -> NilanLastAlarmDescription:
    return NilanLastAlarmDescription(
        key=str(point),
        translation_key=str(point),
        point=point,
        code=code,
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
    )


LAST_ALARMS: tuple[NilanLastAlarmDescription, ...] = (
    _last_alarm(PointKey.LAST_ALARM_1, PointKey.LAST_ALARM_1_CODE),
    _last_alarm(PointKey.LAST_ALARM_2, PointKey.LAST_ALARM_2_CODE),
    _last_alarm(PointKey.LAST_ALARM_3, PointKey.LAST_ALARM_3_CODE),
    _last_alarm(PointKey.LAST_ALARM_4, PointKey.LAST_ALARM_4_CODE),
    _last_alarm(PointKey.LAST_ALARM_5, PointKey.LAST_ALARM_5_CODE),
    _last_alarm(PointKey.LAST_INFO_ALARM_1, PointKey.LAST_INFO_ALARM_1_CODE),
    _last_alarm(PointKey.LAST_INFO_ALARM_2, PointKey.LAST_INFO_ALARM_2_CODE),
    _last_alarm(PointKey.LAST_INFO_ALARM_3, PointKey.LAST_INFO_ALARM_3_CODE),
    _last_alarm(PointKey.LAST_INFO_ALARM_4, PointKey.LAST_INFO_ALARM_4_CODE),
    _last_alarm(PointKey.LAST_INFO_ALARM_5, PointKey.LAST_INFO_ALARM_5_CODE),
)

LAST_ALARM_CODES: frozenset[Key[int]] = frozenset(description.code for description in LAST_ALARMS)
"""The points shown as an attribute of a last alarm, not as an entity."""

SENSORS: tuple[NilanSensorDescription, ...] = (
    _code(PointKey.ALARM_1_CODE),
    _code(PointKey.ALARM_2_CODE),
    _code(PointKey.ALARM_3_CODE),
    _code(PointKey.ALARM_BITS),
    _code(PointKey.ALARM_BITS_HIGH),
    _code(PointKey.STATE_CODE),
    _code(PointKey.HEAT_PUMP_STATE_CODE),
    _state(PointKey.ALARM_1),
    _state(PointKey.ALARM_2),
    _state(PointKey.ALARM_3),
    _state(PointKey.OPERATION_STATE),
    _state(PointKey.OPERATION_MODE_CURRENT),
    _state(PointKey.HEAT_PUMP_STATE),
    _state(PointKey.DAMPER_TEST_STATE, diagnostic=True),
    _state(PointKey.DAMPER_TEST_DAY, diagnostic=True),
    # The coil fitted is shown by the binary sensors of each kind of coil.
    _state(PointKey.ELECTRIC_COIL, diagnostic=True, enabled=False),
    # An installer's setting, or a fire protection's, that the unit only reads.
    _state(PointKey.INSTALLED_OPTION, diagnostic=True, enabled=False),
    _state(PointKey.OUTPUT_FUNCTION, diagnostic=True, enabled=False),
    _state(PointKey.FIRE_THERMOSTAT_RESET, diagnostic=True, enabled=False),
    _state(PointKey.FIRE_DAMPER_TEST_INTERVAL, diagnostic=True, enabled=False),
    # What an installer checks of the inputs and the fire protection.
    _reading(PointKey.FIRE_DAMPER_TEST_TIME_AGO, SensorDeviceClass.DURATION, enabled=False, diagnostic=True),
    _reading(PointKey.ANALOG_INPUT_VOLTAGE, SensorDeviceClass.VOLTAGE, enabled=False, diagnostic=True),
    _reading(PointKey.DIGITAL_INPUT_1_ACTIVE_TIME, SensorDeviceClass.DURATION, enabled=False, diagnostic=True),
    _reading(PointKey.FAN_LEVEL_ROOM_TEMPERATURE, enabled=False, diagnostic=True),
    _reading(PointKey.FAN_LEVEL5_SUPPLY_PRESET, diagnostic=True),
    _reading(PointKey.FAN_LEVEL6_SUPPLY_PRESET, diagnostic=True),
    NilanSensorDescription(
        key=str(PointKey.DAMPER_TEST_LAST_DATE),
        translation_key=str(PointKey.DAMPER_TEST_LAST_DATE),
        point=PointKey.DAMPER_TEST_LAST_DATE,
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    _reading(PointKey.CO2_LEVEL, SensorDeviceClass.CO2),
    _reading(PointKey.FAN_DUTYCYCLE_EXTRACT),
    _reading(PointKey.FAN_DUTYCYCLE_SUPPLY),
    _reading(PointKey.FAN_LEVEL_CURRENT),
    _reading(PointKey.FAN_LEVEL_SUPPLY),
    _reading(PointKey.FAN_LEVEL_EXTRACT),
    _reading(PointKey.FAN_RPM_SUPPLY),
    _reading(PointKey.FAN_RPM_EXTRACT),
    _reading(PointKey.ROTOR_SPEED),
    _reading(PointKey.BYPASS_POSITION),
    _reading(PointKey.WATER_VALVE_POSITION),
    _reading(PointKey.PREHEAT_OUTPUT),
    # No register says whether an after-heating element is fitted.
    _reading(PointKey.REHEAT_OUTPUT, enabled=False),
    _reading(PointKey.HEAT_PUMP_CAPACITY),
    _reading(PointKey.SUCTION_PRESSURE, SensorDeviceClass.PRESSURE),
    _reading(PointKey.DISCHARGE_PRESSURE, SensorDeviceClass.PRESSURE),
    _reading(PointKey.TIME_IN_STATE, SensorDeviceClass.DURATION, enabled=False),
    _reading(PointKey.FILTER_REPLACE_TIME_AGO, SensorDeviceClass.DURATION),
    _reading(PointKey.FILTER_REPLACE_TIME_REMAIN, SensorDeviceClass.DURATION),
    _reading(PointKey.HUMIDITY, SensorDeviceClass.HUMIDITY),
    _reading(PointKey.HUMIDITY_AVG, SensorDeviceClass.HUMIDITY),
    _reading(PointKey.HUMIDITY_HIGH_LEVEL),
    _reading(PointKey.HUMIDITY_HIGH_LEVEL_TIME, SensorDeviceClass.DURATION),
    _reading(PointKey.HUMIDITY_TARGET, SensorDeviceClass.HUMIDITY),
    _reading(PointKey.HUMIDITY_FAN_CORRECTION),
    _reading(PointKey.VOC_LEVEL, SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS),
    _temperature(PointKey.TEMP_EXHAUST),
    _temperature(PointKey.TEMP_EXTRACT),
    _temperature(PointKey.TEMP_OUTSIDE),
    _temperature(PointKey.TEMP_SUPPLY),
    _temperature(PointKey.TEMP_INTAKE),
    _temperature(PointKey.TEMP_PREHEAT_INTAKE),
    _temperature(PointKey.TEMP_SUPPLY_AFTER_HEATER),
    _temperature(PointKey.TEMP_ROOM),
    _temperature(PointKey.TEMP_ROOM_PANEL),
    _temperature(PointKey.TEMP_HEATER),
    _temperature(PointKey.TEMP_FROST_PROTECTION),
    _temperature(PointKey.TEMP_CONTROLLER, enabled=False),
    _temperature(PointKey.TEMP_AUX),
    # No published source says what sensors T10 to T13 measure, nor whether a unit has them.
    _temperature(PointKey.TEMP_SENSOR_T10, enabled=False),
    _temperature(PointKey.TEMP_SENSOR_T11, enabled=False),
    _temperature(PointKey.TEMP_SENSOR_T12, enabled=False),
    _temperature(PointKey.TEMP_SENSOR_T13, enabled=False),
    _temperature(PointKey.TEMP_HOTWATER_TOP),
    _temperature(PointKey.TEMP_HOTWATER_BOTTOM),
    _temperature(PointKey.TEMP_CENTRAL_HEAT_SUPPLY),
    _temperature(PointKey.TEMP_CENTRAL_HEAT_RETURN),
    _temperature(PointKey.TEMP_CONDENSER),
    _temperature(PointKey.TEMP_EVAPORATOR),
    _temperature(PointKey.TEMP_BEFORE_CONDENSER),
    _temperature(PointKey.TEMP_BEFORE_EVAPORATOR),
    _temperature(PointKey.TEMP_AFTER_CONDENSER),
    _temperature(PointKey.TEMP_PRESSURE_PIPE),
    _temperature(PointKey.TEMP_BUFFER_TANK),
    _temperature(PointKey.TEMP_HEAT_PUMP_OUTDOOR),
    *(
        _preset(point)
        for point in (
            PointKey.FAN_LEVEL1_SUPPLY_PRESET,
            PointKey.FAN_LEVEL2_SUPPLY_PRESET,
            PointKey.FAN_LEVEL3_SUPPLY_PRESET,
            PointKey.FAN_LEVEL4_SUPPLY_PRESET,
            PointKey.FAN_LEVEL1_EXTRACT_PRESET,
            PointKey.FAN_LEVEL2_EXTRACT_PRESET,
            PointKey.FAN_LEVEL3_EXTRACT_PRESET,
            PointKey.FAN_LEVEL4_EXTRACT_PRESET,
        )
    ),
)

EFFICIENCY_FROM: tuple[Key[float], Key[float], Key[float]] = (
    PointKey.TEMP_SUPPLY,
    PointKey.TEMP_OUTSIDE,
    PointKey.TEMP_EXTRACT,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NilanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a sensor for every described point the unit has, and its efficiency when it has
    the temperatures it is worked out from."""
    data = entry.runtime_data
    sensors: list[SensorEntity] = [
        NilanSensor(data, description) for description in describe(data, SENSORS)
    ]
    sensors.extend(NilanLastAlarm(data, description) for description in describe(data, LAST_ALARMS))
    if all(data.client.has(key) for key in EFFICIENCY_FROM):
        sensors.append(NilanEfficiency(data))
    async_add_entities(sensors)


class NilanSensor(NilanPointEntity, SensorEntity):
    """The value of one point: a number, a date, or a state by its name."""

    def __init__(self, data: NilanData, description: NilanSensorDescription) -> None:
        (point,) = data.client.select([description.point])
        if description.device_class is SensorDeviceClass.ENUM:
            self._attr_options = [state_name(state) for state in point.states]
        self._attr_native_unit_of_measurement = ha_unit(data.client, description.point)
        super().__init__(data, description)

    def _show(self) -> None:
        value = self._current(self._key)
        if isinstance(value, IntEnum):
            name = state_name(value)
            self._attr_native_value = name if name in (self._attr_options or ()) else None
        elif isinstance(value, int | float | date):
            self._attr_native_value = value
        else:
            self._attr_native_value = None


class NilanLastAlarm(NilanPointEntity, SensorEntity):
    """One of the last alarms, or info alarms, by its name, with the unit's own code as an attribute; a
    code no name is known for is shown as an unknown code.

    Both come from the one point holding the code: the client tells each point's change by itself,
    so a name and a code of two points would for a moment not belong together.
    """

    def __init__(self, data: NilanData, description: NilanLastAlarmDescription) -> None:
        (point,) = data.client.select([description.point])
        self._names = {code: state_name(state) for code, state in (point.codes or {}).items()}
        self._attr_options = [*(state_name(state) for state in point.states), UNKNOWN_CODE]
        self._code = description.code
        super().__init__(data, description)

    def _watched(self) -> tuple[Key[Any], ...]:
        return (self._code,)

    def _show(self) -> None:
        code = self._current(self._code)
        self._attr_extra_state_attributes = {**self._attr_extra_state_attributes, ATTR_CODE: code}
        self._attr_native_value = None if code is None else self._names.get(code, UNKNOWN_CODE)


class NilanEfficiency(NilanEntity, SensorEntity):
    """The supply side's temperature ratio of the heat recovery, in percent:
    (supply - outdoor) / (extract - outdoor).

    Worked out again whenever one of the three temperatures changes; unknown while the extract
    and outdoor air are equally warm.
    """

    _attr_translation_key = EFFICIENCY
    _attr_native_unit_of_measurement = UnitOfRatio.PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, data: NilanData) -> None:
        super().__init__(data, EFFICIENCY)

    def _watched(self) -> tuple[Key[Any], ...]:
        return EFFICIENCY_FROM

    def _show(self) -> None:
        supply, outside, extract = (self._current(key) for key in EFFICIENCY_FROM)
        if supply is None or outside is None or extract is None or extract == outside:
            self._attr_native_value = None
        else:
            self._attr_native_value = (supply - outside) / (extract - outside) * 100
