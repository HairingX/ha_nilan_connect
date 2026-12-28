"""Testing a value: the guide in the options, what it reads and writes and only that, what it
shows and stores, and what the diagnostics show of it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, cast

import probatio
import pytest
import pytest_socket
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv
from nilan_connect import CannotConnectError, DataValue, InvalidValueError, Key, PointKey, Quality, Unit
from nilan_connect.testing import FakeClock, SimulatedMicroNabtoDevice
from pytest_homeassistant.common import MockConfigEntry

from custom_components.nilan_connect import value_guide, value_tests
from custom_components.nilan_connect.const import CONF_LEVEL, CONF_UNIT_MODEL, DOMAIN, TEST_REPORT_URL, TESTING_ISSUE
from custom_components.nilan_connect.data import NilanData
from custom_components.nilan_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.nilan_connect.units import HA_UNITS
from custom_components.nilan_connect.value_guide import ANSWERS, PANEL_ANSWERS, ValueTestGuide
from custom_components.nilan_connect.value_tests import add_value_test, load_value_tests

from .conftest import CTS400, EMAIL, GATEWAY_ID, HOST, NAME, entry_data, simulated_gateway

REPOSITORY = Path(__file__).parents[1]
TRANSLATIONS = REPOSITORY / "custom_components" / "nilan_connect" / "translations"
CTS602 = {"device_number": 0, "device_model": 1140, "slave_device_number": 2763306, "slave_device_model": 0}
OPTIMA_260 = {"device_number": 0, "device_model": 1040, "slave_device_number": 70810, "slave_device_model": 26}
UNKNOWN = {"device_number": 1, "device_model": 9999, "slave_device_number": 1, "slave_device_model": 1}
EVERY_REGISTER = {(0, address): 0 for address in range(300)}

BYPASS_OFFSET = 195
"""The setpoint of a CTS602's hot water bypass offset, a number from 0 to 30 °C."""
HEATER = 193
"""The setpoint of a CTS602's hot water electric heater, on or off."""
CONTROL_SENSOR = 178
"""The setpoint of a CTS602's control sensor, one of its states."""
CURVE = 206
"""The setpoint of a CTS602's central heating curve, from 1 to 10."""
CONTROLLER = 31
"""The datapoint of a CTS602's controller temperature, read only, in hundredths of a degree."""


@pytest.fixture(params=[CTS602], ids=["cts602"])
async def gateway(request: pytest.FixtureRequest) -> AsyncIterator[SimulatedMicroNabtoDevice]:
    """A gateway in front of the controller asked for, every register it reads holding 0; a CTS400
    answers what the real one did."""
    pytest_socket.enable_socket()
    if request.param is CTS400:
        simulated = simulated_gateway()
    else:
        simulated = simulated_gateway(
            identity=request.param, datapoint_registers=dict(EVERY_REGISTER), setpoint_registers=dict(EVERY_REGISTER)
        )
    async with simulated:
        yield simulated


@pytest.fixture
def config_entry(gateway: SimulatedMicroNabtoDevice) -> MockConfigEntry:
    """An entry on the Test level."""
    return MockConfigEntry(domain=DOMAIN, title=NAME, unique_id=GATEWAY_ID, data=entry_data(gateway),
                           options={CONF_LEVEL: "test"}, version=2, minor_version=2)


@pytest.fixture(autouse=True)
def no_wait_after_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(value_guide, "WRITE_READ_BACK_AFTER", 0.0)


def _options(hass: HomeAssistant) -> Any:
    # HA declares the options manager's user input as a bare `dict`.
    options: Any = hass.config_entries.options
    return options


def _translations(language: str) -> dict[str, Any]:
    translations: dict[str, Any] = json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))
    return translations


async def _go(hass: HomeAssistant, flow_id: str, option: str) -> ConfigFlowResult:
    return await _options(hass).async_configure(flow_id, {"next_step_id": option})


async def _send(hass: HomeAssistant, flow_id: str, given: dict[str, Any]) -> ConfigFlowResult:
    return await _options(hass).async_configure(flow_id, given)


async def _done(hass: HomeAssistant, result: ConfigFlowResult, action: str = "value_reading") -> ConfigFlowResult:
    """The step a read or write in progress goes on with, once it has ended."""
    assert result.get("type") is FlowResultType.SHOW_PROGRESS
    assert result.get("progress_action") == action
    await hass.async_block_till_done()
    return await _options(hass).async_configure(result["flow_id"])


async def _chosen(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> ConfigFlowResult:
    """The guide, with `key` chosen and read before the change."""
    flow: ConfigFlowResult = await _options(hass).async_init(entry.entry_id)
    choose = await _done(hass, await _go(hass, flow["flow_id"], "test_value"))
    assert choose.get("step_id") == "value_choose"
    return await _done(hass, await _send(hass, choose["flow_id"], {"value": key}))


async def _compared(hass: HomeAssistant, entry: MockConfigEntry, key: str,
                    change: Callable[[], object] | None = None) -> ConfigFlowResult:
    """The guide at the question whether `key` matches the panel, after `change`, if any."""
    changing = await _chosen(hass, entry, key)
    if change is None:
        return await _done(hass, await _go(hass, changing["flow_id"], "value_as_is"))
    change()
    return await _done(hass, await _go(hass, changing["flow_id"], "value_read_changed"))


def _schema(form: ConfigFlowResult) -> list[dict[str, Any]]:
    """The form's fields as the frontend is sent them."""
    fields: Any = probatio.to_field_list(form.get("data_schema"), custom_serializer=cv.custom_serializer)
    assert isinstance(fields, list)
    return cast(list[dict[str, Any]], fields)


def _placeholders(result: ConfigFlowResult) -> dict[str, str]:
    return dict(result.get("description_placeholders") or {})


def _flow(hass: HomeAssistant, flow_id: str) -> Any:
    return getattr(_options(hass), "_progress")[flow_id]


async def _with_clock_moving(hass: HomeAssistant, clock: FakeClock, result: ConfigFlowResult) -> None:
    """Move the client's clock on until the job in progress ends, as a write the unit refuses is
    sent again after a wait on it."""
    task: asyncio.Task[str] = getattr(getattr(_flow(hass, result["flow_id"]), "_tester"), "_task")
    for _ in range(500):
        if task.done():
            return
        clock.advance(5)
        await asyncio.sleep(0.01)
    raise AssertionError("the job did not end")


# =========================================================================== translations


@pytest.mark.parametrize("language", ["en", "da"])
def test_the_value_guide_is_translated_with_its_placeholders_answers_and_words(language: str) -> None:
    translations = _translations(language)
    options = translations["options"]
    steps = options["step"]
    assert set(steps["init"]["menu_options"]) == {"settings", "map_unit", "test_value"}
    guide = [name for name in steps if name.startswith("value_")]
    assert set(guide) == {"value_choose", "value_change", "value_unchanged", "value_compare", "value_matched",
                          "value_write", "value_written", "value_restore", "value_saved"}
    assert all("**{unit}**" in steps[name]["description"] for name in guide)
    expected = {"value_change": {"name", "before", "problem"}, "value_unchanged": {"name", "now"},
                "value_compare": {"name", "now", "change"}, "value_matched": {"name"}, "value_write": {"name", "now"},
                "value_written": {"name", "written", "outcome", "read_back"}, "value_restore": {"name", "old", "problem"},
                "value_saved": {"done"}}
    for name, placeholders in expected.items():
        assert all(f"{{{each}}}" in steps[name]["description"] for each in placeholders), name
    menus = {"value_change": {"value_read_changed", "value_as_is"}, "value_unchanged": {"value_change", "value_compare"},
             "value_matched": {"value_write", "value_done"}, "value_restore": {"value_set_back", "value_keep"},
             "value_saved": {"value_another", "value_finish"}}
    assert {name: set(steps[name]["menu_options"]) for name in menus} == menus
    assert set(steps["value_choose"]["data"]) == {"value"}
    assert set(steps["value_compare"]["data"]) == set(steps["value_written"]["data"]) == {"answer", "note"}
    assert set(steps["value_write"]["data"]) == {"new_value"}
    assert all("{unit}" in options["progress"][action] for action in ("value_reading", "value_writing"))
    assert {"no_answer", "write_no_answer", "invalid_value", "unknown"} <= set(options["error"])
    assert {"not_loaded", "no_test_values", "value_tests_saved"} <= set(options["abort"])
    assert "{report_url}" in options["abort"]["value_tests_saved"]
    assert "kortlæg" not in options["abort"]["not_loaded"] and "mapped" not in options["abort"]["not_loaded"]
    selectors = translations["selector"]
    assert list(selectors["value_test_answer"]["options"]) == list(ANSWERS)
    assert list(selectors["value_test_panel"]["options"]) == list(PANEL_ANSWERS)
    labels = selectors["value_test_label"]["options"]
    units = {f"unit_{unit.name.lower()}" for unit in HA_UNITS}
    assert set(labels) == {"on", "off", "no_reading", "not_read", "no_answer", "as_is", "changed", "unchanged",
                           "took", "refused", "saved", "saved_set_back", "saved_not_set_back", "problem_no_answer",
                           "problem_unknown", "problem_invalid_value", "decimal", *units,
                           *(f"{unit}_one" for unit in ("unit_seconds", "unit_minutes", "unit_hours", "unit_days",
                                                           "unit_months"))}
    assert all("{value}" in text for key, text in labels.items() if key.startswith("unit_"))
    assert "{before}" in labels["changed"] and "{now}" in labels["changed"]
    assert "{old}" in labels["saved_set_back"] and "{old}" in labels["saved_not_set_back"]
    named = steps["init"]["menu_options"]["test_value"]
    assert f"**{named}**" in translations["issues"][TESTING_ISSUE]["description"]
    assert f"*{named}*" in steps["settings"]["description"]


# ==================================================================================== menu


@pytest.mark.parametrize(
    ("gateway", "level", "offered"),
    [(CTS602, "test", True), (CTS602, "documented", False), (CTS400, "test", True), (UNKNOWN, "test", False)],
    indirect=["gateway"], ids=["cts602_test", "cts602_documented", "cts400_test", "unrecognised_test"],
)
async def test_testing_a_value_is_offered_only_at_the_test_level_on_a_unit_with_test_values(
    hass: HomeAssistant, gateway: SimulatedMicroNabtoDevice, level: str, offered: bool
) -> None:
    """A unit no model matches has no value on the Test level."""
    named = {CONF_UNIT_MODEL: "Genvex Optima 295"} if gateway.identity == UNKNOWN else {}
    entry = MockConfigEntry(domain=DOMAIN, title=NAME, unique_id=GATEWAY_ID, data=entry_data(gateway, **named),
                            options={CONF_LEVEL: level}, version=2, minor_version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    menu: ConfigFlowResult = await _options(hass).async_init(entry.entry_id)
    assert menu.get("menu_options") == ["settings", "map_unit", *(["test_value"] if offered else [])]
    if not offered:
        ended = await _flow(hass, menu["flow_id"]).async_step_test_value()
        assert (ended.get("type"), ended.get("reason")) == (FlowResultType.ABORT, "no_test_values")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("gateway", [CTS400], indirect=True, ids=["cts400"])
async def test_a_historys_place_is_one_test_value_and_not_its_code_too(
    hass: HomeAssistant, loaded: NilanData
) -> None:
    offered = {str(point.key) for point in value_guide.values_under_test(loaded.client)}
    assert {key for key in offered if "history" in key} == {"alarm_history_4", "alarm_history_5"}


async def test_testing_a_value_is_not_offered_while_the_unit_is_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    menu: ConfigFlowResult = await _options(hass).async_init(config_entry.entry_id)
    assert menu.get("menu_options") == ["settings", "map_unit"]
    ended = await _flow(hass, menu["flow_id"]).async_step_test_value()
    assert (ended.get("type"), ended.get("reason")) == (FlowResultType.ABORT, "not_loaded")


# =================================================================================== guide


async def test_a_number_is_compared_written_read_back_and_set_back_and_the_test_is_stored(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    registers = gateway.setpoint_registers
    registers[(0, BYPASS_OFFSET)] = 2
    flow: ConfigFlowResult = await _options(hass).async_init(config_entry.entry_id)
    reading = await _go(hass, flow["flow_id"], "test_value")
    assert _placeholders(reading) == {"unit": "Nilan CTS 602"}
    choose = await _done(hass, reading)
    assert (choose.get("step_id"), choose.get("errors")) == ("value_choose", {})
    [field] = _schema(choose)
    choices = {option["value"]: option["label"] for option in field["selector"]["select"]["options"]}
    assert choices[str(PointKey.TEMP_HOTWATER_BYPASS_OFFSET)] == "Hot water bypass offset – 2 °C"
    assert choices[str(PointKey.HOTWATER_HEATER_ENABLE)] == "Hot water electric heater – off"
    assert choices[str(PointKey.CONTROL_SENSOR)] == "Control sensor – User panel"
    assert choices[str(PointKey.ALARM_1_TIME)] == "alarm_1_time – no reading"
    assert list(choices.values()) == sorted(choices.values(), key=str.lower)

    changing = await _done(hass, await _send(hass, choose["flow_id"], {"value": "temp_hotwater_bypass_offset"}))
    assert (changing.get("step_id"), changing.get("menu_options")) == (
        "value_change", ["value_read_changed", "value_as_is"])
    shown = _placeholders(changing)
    assert (shown["unit"], shown["name"], shown["before"], shown["problem"]) == (
        "Nilan CTS 602", "Hot water bypass offset", "2 °C", "")
    registers[(0, BYPASS_OFFSET)] = 3
    compare = await _done(hass, await _go(hass, changing["flow_id"], "value_read_changed"))
    assert compare.get("step_id") == "value_compare"
    assert (_placeholders(compare)["now"], _placeholders(compare)["change"]) == ("3 °C", "It changed: 2 °C → 3 °C.")
    assert [each["name"] for each in _schema(compare)] == ["answer", "note"]

    matched = await _send(hass, compare["flow_id"], {"answer": "yes", "note": " 3 degrees "})
    assert (matched.get("step_id"), matched.get("menu_options")) == ("value_matched", ["value_write", "value_done"])
    write = await _go(hass, matched["flow_id"], "value_write")
    [new_value] = _schema(write)
    assert new_value["selector"]["number"] == {"min": 0.0, "max": 30.0, "step": 1.0, "mode": "box",
                                               "unit_of_measurement": "°C"}
    assert new_value["description"] == {"suggested_value": 3.0}
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 7}), "value_writing")
    assert registers[(0, BYPASS_OFFSET)] == 7
    shown = _placeholders(written)
    assert (shown["written"], shown["outcome"], shown["read_back"]) == ("7 °C", "The unit took it.", "7 °C")

    restore = await _send(hass, written["flow_id"], {"answer": "yes"})
    assert (restore.get("step_id"), restore.get("menu_options")) == ("value_restore", ["value_set_back", "value_keep"])
    assert (_placeholders(restore)["old"], _placeholders(restore)["problem"]) == ("3 °C", "")
    saved = await _done(hass, await _go(hass, restore["flow_id"], "value_set_back"), "value_writing")
    assert registers[(0, BYPASS_OFFSET)] == 3
    assert (saved.get("step_id"), saved.get("menu_options")) == ("value_saved", ["value_another", "value_finish"])
    assert _placeholders(saved)["done"] == "It is set back to 3 °C, and the test is saved."

    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert test["at"]
    assert {key: test[key] for key in ("key", "certainty", "candidate", "replaces", "changed_on_unit", "changed",
                                       "answer", "note")} == {
        "key": "temp_hotwater_bypass_offset", "certainty": "inferred", "candidate": False, "replaces": None,
        "changed_on_unit": True, "changed": True, "answer": "yes", "note": "3 degrees"}
    assert (test["before"]["value"], test["before"]["raw"], test["before"]["quality"]) == (2.0, [2], "GOOD")
    assert (test["after"]["value"], test["after"]["raw"]) == (3.0, [3])
    write_test = test["write"]
    assert {key: write_test[key] for key in ("value", "taken", "outcome", "detail", "answer", "note")} == {
        "value": 7.0, "taken": True, "outcome": "taken", "detail": "", "answer": "yes", "note": ""}
    assert (write_test["before"]["value"], write_test["read_back"]["value"], write_test["read_back"]["raw"]) == (
        3.0, 7.0, [7])
    set_back = write_test["set_back"]
    assert (set_back["value"], set_back["taken"], set_back["outcome"], set_back["read_back"]["raw"]) == (
        3.0, True, "taken", [3])

    finished = await _go(hass, saved["flow_id"], "value_finish")
    assert (finished.get("type"), finished.get("reason")) == (FlowResultType.ABORT, "value_tests_saved")
    assert finished.get("description_placeholders") == {"report_url": TEST_REPORT_URL}


async def test_a_value_that_did_not_change_says_so_and_can_be_tried_again_or_compared_as_it_is(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    changing = await _chosen(hass, config_entry, "temp_hotwater_bypass_offset")
    unchanged = await _done(hass, await _go(hass, changing["flow_id"], "value_read_changed"))
    assert (unchanged.get("step_id"), unchanged.get("menu_options")) == (
        "value_unchanged", ["value_change", "value_compare"])
    assert _placeholders(unchanged)["now"] == "0 °C"
    again = await _go(hass, unchanged["flow_id"], "value_change")
    assert again.get("step_id") == "value_change"
    unchanged = await _done(hass, await _go(hass, again["flow_id"], "value_read_changed"))
    compare = await _go(hass, unchanged["flow_id"], "value_compare")
    assert _placeholders(compare)["change"] == "It did not change."
    saved = await _send(hass, compare["flow_id"], {"answer": "no", "note": "panel shows 5"})
    assert (saved.get("step_id"), _placeholders(saved)["done"]) == ("value_saved", "The test is saved.")
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["changed_on_unit"], test["changed"], test["answer"], test["note"], test["write"]) == (
        True, False, "no", "panel shows 5", None)
    choose = await _done(hass, await _go(hass, saved["flow_id"], "value_another"))
    assert choose.get("step_id") == "value_choose"


async def test_a_value_that_cannot_be_written_is_compared_as_it_is_and_stored_without_a_write(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    gateway.datapoint_registers[(0, CONTROLLER)] = 2150
    compare = await _compared(hass, config_entry, "temp_controller")
    assert (_placeholders(compare)["now"], _placeholders(compare)["change"]) == ("21.5 °C", "You compare it as it is.")
    saved = await _send(hass, compare["flow_id"], {"answer": "yes"})
    assert saved.get("step_id") == "value_saved"
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["changed_on_unit"], test["answer"], test["note"], test["write"]) == (False, "yes", "", None)


@pytest.mark.parametrize(("key", "answer"), [("temp_winter_supply_min", "yes"),
                                             ("temp_hotwater_bypass_offset", "unit_wrong")])
async def test_a_write_is_offered_only_for_a_value_that_matched_and_has_limits_to_write_within(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, key: str, answer: str
) -> None:
    """The manual gives no limits for a CTS602's lowest winter supply temperature."""
    compare = await _compared(hass, config_entry, key)
    saved = await _send(hass, compare["flow_id"], {"answer": answer})
    assert saved.get("step_id") == "value_saved"


async def test_a_value_that_matched_is_stored_without_a_write_when_the_user_finishes(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    matched = await _send(hass, compare["flow_id"], {"answer": "yes"})
    saved = await _go(hass, matched["flow_id"], "value_done")
    assert saved.get("step_id") == "value_saved"
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["answer"], test["write"]) == ("yes", None)


async def test_a_state_is_written_by_its_name_and_set_back(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    compare = await _compared(hass, config_entry, "control_sensor")
    assert _placeholders(compare)["now"] == "User panel"
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    [new_value] = _schema(write)
    options = new_value["selector"]["select"]["options"]
    assert options[:2] == [{"value": "user_panel", "label": "User panel"},
                           {"value": "external", "label": "External sensor"}]
    assert new_value["description"] == {"suggested_value": "user_panel"}
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": "inlet"}), "value_writing")
    assert gateway.setpoint_registers[(0, CONTROL_SENSOR)] == 2
    assert _placeholders(written)["read_back"] == "Inlet"
    restore = await _send(hass, written["flow_id"], {"answer": "no", "note": "still panel"})
    saved = await _done(hass, await _go(hass, restore["flow_id"], "value_set_back"), "value_writing")
    assert gateway.setpoint_registers[(0, CONTROL_SENSOR)] == 0
    assert _placeholders(saved)["done"] == "It is set back to User panel, and the test is saved."
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["value"], test["write"]["answer"], test["write"]["note"]) == ("INLET", "no", "still panel")
    assert test["write"]["set_back"]["value"] == "USER_PANEL"


async def test_an_on_off_value_is_written_with_a_switch_and_kept(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    compare = await _compared(hass, config_entry, "hotwater_heater_enable")
    assert _placeholders(compare)["now"] == "off"
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    [new_value] = _schema(write)
    assert new_value["selector"] == {"boolean": {}}
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": True}), "value_writing")
    assert gateway.setpoint_registers[(0, HEATER)] == 1
    assert _placeholders(written)["written"] == "on"
    restore = await _send(hass, written["flow_id"], {"answer": "yes"})
    assert _placeholders(restore)["old"] == "off"
    saved = await _go(hass, restore["flow_id"], "value_keep")
    assert (saved.get("step_id"), gateway.setpoint_registers[(0, HEATER)]) == ("value_saved", 1)
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["value"], test["write"]["set_back"]) == (True, None)


async def test_a_value_read_before_the_write_that_it_cannot_be_written_with_is_not_offered_back(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    """A CTS602's central heating curve reads 0 here, below its lowest, 1."""
    compare = await _compared(hass, config_entry, "central_heat_curve")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    [new_value] = _schema(write)
    assert new_value["selector"]["number"] == {"min": 1.0, "max": 10.0, "step": 1.0, "mode": "box"}
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 5.0}), "value_writing")
    assert gateway.setpoint_registers[(0, CURVE)] == 5
    saved = await _send(hass, written["flow_id"], {"answer": "yes"})
    assert saved.get("step_id") == "value_saved"
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["value"], test["write"]["before"]["value"]) == (5, 0)


async def test_a_write_the_unit_refuses_is_shown_and_stored_as_refused(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice,
    clock: FakeClock,
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    gateway.write_statuses = [1] * 50
    progress = await _send(hass, write["flow_id"], {"new_value": 4})
    await _with_clock_moving(hass, clock, progress)
    gateway.write_statuses = []
    written = await _done(hass, progress, "value_writing")
    assert gateway.setpoint_registers[(0, BYPASS_OFFSET)] == 0
    assert (_placeholders(written)["outcome"], _placeholders(written)["read_back"]) == (
        "The unit did not take it.", "0 °C")
    saved = await _send(hass, written["flow_id"], {"answer": "no"})
    assert saved.get("step_id") == "value_saved"
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["taken"], test["write"]["outcome"]) == (False, "refused")
    assert test["write"]["detail"]


async def test_setting_back_a_value_the_unit_refuses_says_so(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice,
    clock: FakeClock,
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 6}), "value_writing")
    restore = await _send(hass, written["flow_id"], {"answer": "yes"})
    gateway.write_statuses = [1] * 50
    progress = await _go(hass, restore["flow_id"], "value_set_back")
    await _with_clock_moving(hass, clock, progress)
    saved = await _done(hass, progress, "value_writing")
    assert gateway.setpoint_registers[(0, BYPASS_OFFSET)] == 6
    assert _placeholders(saved)["done"] == "The unit did not take 0 °C back: set it on the panel. The test is saved."
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["set_back"]["taken"], test["write"]["set_back"]["outcome"]) == (False, "refused")


# ================================================================================ failures


async def test_a_read_that_goes_unanswered_returns_to_its_step_with_the_reason(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice,
    clock: FakeClock,
) -> None:
    flow: ConfigFlowResult = await _options(hass).async_init(config_entry.entry_id)
    gateway.silent = True
    choose = await _done(hass, await _go(hass, flow["flow_id"], "test_value"))
    assert (choose.get("step_id"), choose.get("errors")) == ("value_choose", {"base": "no_answer"})
    again = await _done(hass, await _send(hass, choose["flow_id"], {"value": "temp_hotwater_bypass_offset"}))
    assert (again.get("step_id"), again.get("errors")) == ("value_choose", {"base": "no_answer"})
    gateway.silent = False
    clock.advance(60)  # past the client's wait before it asks the gateway again
    changing = await _done(hass, await _send(hass, again["flow_id"], {"value": "temp_hotwater_bypass_offset"}))
    gateway.silent = True
    back = await _done(hass, await _go(hass, changing["flow_id"], "value_as_is"))
    assert back.get("step_id") == "value_change"
    assert _placeholders(back)["problem"] == "**The unit was busy or did not answer.** Try again in a moment."
    assert await load_value_tests(hass, config_entry.entry_id) == []


async def test_a_write_that_goes_unanswered_returns_to_its_form_and_stores_nothing(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    client = loaded.client
    sent = client.write

    async def unanswered(key: Any, value: Any) -> bool:
        gateway.silent = True
        return await sent(key, value)

    monkeypatch.setattr(client, "write", unanswered)
    back = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 4}), "value_writing")
    assert (back.get("step_id"), back.get("errors")) == ("value_write", {"base": "write_no_answer"})
    assert await load_value_tests(hass, config_entry.entry_id) == []


async def test_a_write_whose_read_back_goes_unanswered_says_so(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice,
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock,
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    client = loaded.client
    sent = client.write

    async def then_silent(key: Any, value: Any) -> bool:
        taken = await sent(key, value)
        gateway.silent = True
        return taken

    monkeypatch.setattr(client, "write", then_silent)
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 4}), "value_writing")
    assert gateway.setpoint_registers[(0, BYPASS_OFFSET)] == 4
    assert _placeholders(written)["read_back"] == "no answer"
    restore = await _send(hass, written["flow_id"], {"answer": "yes"})
    back = await _done(hass, await _go(hass, restore["flow_id"], "value_set_back"), "value_writing")
    assert back.get("step_id") == "value_restore"
    assert _placeholders(back)["problem"] == "**The unit was busy or did not answer.** Try again in a moment."
    monkeypatch.setattr(client, "write", sent)
    gateway.silent = False
    clock.advance(60)
    saved = await _done(hass, await _go(hass, back["flow_id"], "value_set_back"), "value_writing")
    assert saved.get("step_id") == "value_saved"
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["write"]["read_back"], test["write"]["set_back"]["taken"]) == (None, True)


async def test_a_value_the_library_refuses_before_sending_is_an_error_on_the_form(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")

    async def refused(key: Any, value: Any) -> bool:
        raise InvalidValueError("no")

    monkeypatch.setattr(loaded.client, "write", refused)
    back = await _done(hass, await _send(hass, write["flow_id"], {"new_value": 4}), "value_writing")
    assert (back.get("step_id"), back.get("errors")) == ("value_write", {"new_value": "invalid_value"})


@pytest.mark.parametrize(("error", "reason"), [(CannotConnectError("gone"), "no_answer"),
                                               (RuntimeError("broken"), "unknown")])
async def test_a_read_that_fails_otherwise_returns_to_its_step_with_the_reason(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch,
    error: Exception, reason: str,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(loaded.client, "refresh", broken)
    flow: ConfigFlowResult = await _options(hass).async_init(config_entry.entry_id)
    choose = await _done(hass, await _go(hass, flow["flow_id"], "test_value"))
    assert (choose.get("step_id"), choose.get("errors")) == ("value_choose", {"base": reason})


async def test_closing_the_guide_part_way_stores_nothing(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    _options(hass).async_abort(compare["flow_id"])
    await hass.async_block_till_done()
    assert await load_value_tests(hass, config_entry.entry_id) == []


@pytest.mark.parametrize("step_id", ["test_value", "value_choose", "value_change", "value_unchanged",
                                     "value_compare", "value_matched", "value_done", "value_write", "value_written",
                                     "value_restore", "value_keep", "value_saved"])
async def test_every_step_of_a_unit_no_longer_set_up_ends_the_guide(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, step_id: str
) -> None:
    compare = await _compared(hass, config_entry, "temp_hotwater_bypass_offset")
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    ended: ConfigFlowResult = await getattr(_flow(hass, compare["flow_id"]), f"async_step_{step_id}")()
    assert (ended.get("type"), ended.get("reason")) == (FlowResultType.ABORT, "not_loaded")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


# ================================================================================ storage


async def test_a_unit_keeps_its_latest_tests(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(value_tests, "VALUE_TESTS_KEPT", 2)
    for number in range(3):
        await add_value_test(hass, "entry", {"key": str(number)})
    assert [test["key"] for test in await load_value_tests(hass, "entry")] == ["1", "2"]


async def test_the_diagnostics_show_the_tests_without_reading_the_unit_or_what_locates_it(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, gateway: SimulatedMicroNabtoDevice
) -> None:
    compare = await _compared(hass, config_entry, "hotwater_heater_enable")
    write = await _go(hass, (await _send(hass, compare["flow_id"], {"answer": "yes"}))["flow_id"], "value_write")
    written = await _done(hass, await _send(hass, write["flow_id"], {"new_value": True}), "value_writing")
    restore = await _send(hass, written["flow_id"], {"answer": "yes"})
    await _done(hass, await _go(hass, restore["flow_id"], "value_set_back"), "value_writing")
    sent = len(gateway.commands)
    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    assert len(gateway.commands) == sent
    assert diagnostics["value_tests"] == await load_value_tests(hass, config_entry.entry_id)
    assert diagnostics["value_tests"][0]["write"]["set_back"]["value"] is False
    text = json.dumps(diagnostics)
    for secret in (EMAIL, GATEWAY_ID, HOST):
        assert secret not in text, secret


async def test_the_tests_are_removed_with_the_entry(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    compare = await _compared(hass, config_entry, "temp_controller")
    await _send(hass, compare["flow_id"], {"answer": "yes"})
    assert await load_value_tests(hass, config_entry.entry_id)
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert await load_value_tests(hass, config_entry.entry_id) == []
    assert config_entry.entry_id not in hass.data.get(f"{DOMAIN}_value_test_locks", {})


@pytest.mark.parametrize("gateway", [OPTIMA_260], indirect=True, ids=["optima_260"])
async def test_a_candidate_is_stored_with_the_value_it_replaces(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    compare = await _compared(hass, config_entry, "bypass_active")
    await _send(hass, compare["flow_id"], {"answer": "yes"})
    [test] = await load_value_tests(hass, config_entry.entry_id)
    assert (test["certainty"], test["candidate"], test["replaces"]) == ("reported", True, "bypass_active")


# ================================================================================== words


@pytest.mark.parametrize(
    ("language", "key", "value", "text"),
    [
        ("en", PointKey.FILTER_REPLACE_TIME_AGO, 1.0, "1 day"),
        ("en", PointKey.FILTER_REPLACE_TIME_AGO, 2.5, "2.5 days"),
        ("da", PointKey.FILTER_REPLACE_TIME_AGO, 2.5, "2,5 dage"),
        ("da", PointKey.FILTER_REPLACE_TIME_AGO, 1, "1 dag"),
        ("en", PointKey.SERVICE_CAPACITY, -3.25, "-3.25%"),
        ("da", PointKey.SERVICE_CAPACITY, 50, "50 %"),
        ("en", PointKey.SUCTION_PRESSURE, 1.5, "1.5 bar"),
        ("en", PointKey.FAN_LEVEL_CURRENT, 3, "3"),
        ("da", PointKey.RUNNING, True, "til"),
        ("da", PointKey.OPERATION_MODE_CURRENT, None, "ingen måling"),
        ("en", PointKey.ALARM_1_TIME, datetime(2026, 11, 30, 14, 5, 9), "2026-11-30 14:05"),
        ("en", PointKey.DAMPER_TEST_LAST_DATE, date(2026, 11, 30), "2026-11-30"),
        ("en", PointKey.DAMPER_TEST_LAST_DATE, time(6, 30), "06:30:00"),
        ("en", PointKey.DAMPER_TEST_LAST_DATE, "text", "text"),
    ],
)
async def test_a_value_is_worded_with_its_unit_in_home_assistants_language(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry, language: str, key: Key[Any],
    value: object, text: str,
) -> None:
    hass.config.language = language
    guide = ValueTestGuide(hass, config_entry)
    await guide.load_labels()
    assert guide.value_text(loaded.client.points[key], value) == text


async def test_a_value_not_read_or_without_a_reading_says_so_and_a_unit_without_words_by_its_symbol(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    guide = ValueTestGuide(hass, config_entry)
    await guide.load_labels()
    point = loaded.client.points[PointKey.TEMP_CONTROLLER]
    assert guide.current_text(point, None) == "not read"
    assert guide.current_text(point, DataValue(None, Quality.NO_DATA, datetime(2026, 1, 1))) == "no reading"
    watts = dataclasses.replace(point, unit=Unit.WATT)
    assert guide.value_text(watts, 5) == "5 W"


async def test_a_guide_without_a_value_chosen_or_a_write_tried_has_none_to_show(
    hass: HomeAssistant, loaded: NilanData, config_entry: MockConfigEntry
) -> None:
    guide = ValueTestGuide(hass, config_entry)
    assert guide.suggested() is None
    with pytest.raises(ValueError, match="no value is chosen"):
        guide.texts()
    guide.choose("temp_controller")
    with pytest.raises(ValueError, match="no write is tried"):
        guide.panel({"answer": "yes"})
