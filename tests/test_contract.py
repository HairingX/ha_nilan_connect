"""The integration against what it is built on: every library point and unit, the translations,
the manifest and the Home Assistant it is tested with."""

from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import homeassistant
import pytest
import yaml
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.helpers.entity import EntityDescription
from nilan_connect import PointKey
from packaging.version import Version

from custom_components.nilan_connect.binary_sensor import BINARY_SENSORS
from custom_components.nilan_connect.button import BUTTONS
from custom_components.nilan_connect.climate import SHOWN
from custom_components.nilan_connect.data import NilanData
from custom_components.nilan_connect.entity import NilanEntityDescription, state_name
from custom_components.nilan_connect.number import NUMBERS
from custom_components.nilan_connect.select import SELECTS
from custom_components.nilan_connect.sensor import ATTR_CODE, EFFICIENCY, LAST_ALARMS, LAST_ALARM_CODES, SENSORS, UNKNOWN_CODE
from custom_components.nilan_connect.switch import SWITCHES
from custom_components.nilan_connect.units import HA_UNITS

INTEGRATION = Path(__file__).parents[1] / "custom_components" / "nilan_connect"
REPOSITORY = INTEGRATION.parents[1]

PLATFORMS: dict[str, tuple[NilanEntityDescription, ...]] = {
    "binary_sensor": BINARY_SENSORS,
    "button": BUTTONS,
    "number": NUMBERS,
    "select": SELECTS,
    "sensor": (*SENSORS, *LAST_ALARMS),
    "switch": SWITCHES,
}

NOT_AN_ENTITY: dict[str, str] = {
    str(key): "the controller's clock has no time zone, which a timestamp needs"
    for key in (PointKey.ALARM_1_TIME, PointKey.ALARM_2_TIME, PointKey.ALARM_3_TIME)
} | {str(key): "an attribute of the entity that names it" for key in LAST_ALARM_CODES}
"""Library points that are no entity, with the reason."""


def _described() -> list[str]:
    """The key of every point's entity, but those of settings shown otherwise where only read."""
    return [str(d.point) for descriptions in PLATFORMS.values() for d in descriptions if not d.read_only]


def test_every_library_point_is_one_entity_or_has_a_reason_not_to_be() -> None:
    described = _described()
    assert len(described) == len(set(described)), "a point with two entities"
    assert set(PointKey.all()) - set(described) - set(NOT_AN_ENTITY) == set()
    assert set(described) - set(PointKey.all()) == set()


def test_a_setting_shown_otherwise_where_it_is_only_read_is_a_number_where_it_can_be_written() -> None:
    """An Optima 270 only reads the fans' speeds at each level, which other units write."""
    read_only = {str(d.point): platform for platform, ds in PLATFORMS.items() for d in ds if d.read_only}
    assert read_only == dict.fromkeys(
        [f"fan_level{n}_{side}_preset" for n in range(1, 5) for side in ("supply", "extract")], "sensor")
    assert set(read_only) <= {str(d.point) for d in NUMBERS}


@pytest.mark.parametrize("platform", list(PLATFORMS))
def test_an_entity_is_named_and_found_by_its_points_key(platform: str) -> None:
    """The key is what an existing installation's unique ids end with."""
    for description in PLATFORMS[platform]:
        assert description.key == description.translation_key == str(description.point)


async def test_every_unit_of_the_library_has_its_home_assistant_unit(loaded: NilanData) -> None:
    units = {point.unit for point in loaded.client.points.values()}
    assert units - {None} <= set(HA_UNITS)


def _translations(language: str) -> dict[str, Any]:
    path = INTEGRATION / "translations" / f"{language}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _paths(tree: Mapping[str, Any], prefix: str = "") -> Iterator[str]:
    """Every leaf of a JSON tree, as its dotted path."""
    for key, value in tree.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from _paths(cast(dict[str, Any], value), path)
        else:
            yield path


def test_danish_translates_exactly_what_english_does() -> None:
    assert set(_paths(_translations("da"))) == set(_paths(_translations("en")))


@pytest.mark.parametrize("platform", list(PLATFORMS))
def test_every_entity_has_a_name(platform: str) -> None:
    names = _translations("en")["entity"][platform]
    descriptions: tuple[EntityDescription, ...] = PLATFORMS[platform]
    assert {d.translation_key for d in descriptions} | (
        {EFFICIENCY} if platform == "sensor" else set()
    ) == set(names)


@pytest.mark.parametrize("language", ["en", "da"])
def test_a_last_alarms_every_state_and_its_code_have_a_name(loaded: NilanData, language: str) -> None:
    names = _translations(language)["entity"]["sensor"]
    known = {state_name(state) for state in loaded.client.points[PointKey.LAST_INFO_ALARM_1].states}
    for description in LAST_ALARMS:
        assert set(names[str(description.point)]["state"]) == known | {UNKNOWN_CODE}
        assert names[str(description.point)]["state_attributes"][ATTR_CODE]["name"]


def test_every_icon_belongs_to_a_translated_entity() -> None:
    icons = json.loads((INTEGRATION / "icons.json").read_text(encoding="utf-8"))
    names = _translations("en")["entity"]
    for platform, entities in icons["entity"].items():
        for key in entities:
            assert key in names[platform], f"{platform}.{key}"


def _manifest() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (INTEGRATION / "manifest.json").read_text(encoding="utf-8")
    )
    return loaded


def _released(version: str) -> bool:
    """Whether `version` can be a release: one built from a branch carries a local part, such as
    `+g1c7097c`, which PyPI refuses."""
    return Version(version).local is None


def test_a_library_built_from_a_branch_is_not_a_release() -> None:
    assert _released("0.6.0")
    assert not _released("0.6.1.dev3+g1c7097c")


PINNED = ("nilan_connect", "modbus_event_connect")
"""The libraries the manifest pins: Home Assistant installs a requirement only while the version
installed does not meet it, so modbus_event_connect is pinned for its client's write log, which an
installation's older copy lacks."""


def test_the_manifest_pins_nothing_but_the_libraries() -> None:
    assert [line.split("==")[0] for line in _manifest()["requirements"]] == list(PINNED)


@pytest.mark.parametrize("library", PINNED)
def test_the_manifest_pins_the_library_version_the_tests_run(library: str) -> None:
    installed = importlib.metadata.version(library)
    if not _released(installed):
        pytest.skip(f"{library} {installed} is built from a branch, so no release pins it yet")
    assert f"{library}=={installed}" in _manifest()["requirements"]


def test_the_test_requirements_pin_what_the_manifest_requires() -> None:
    lines = (REPOSITORY / "requirements-test.txt").read_text(encoding="utf-8").splitlines()
    assert set(_manifest()["requirements"]) <= set(lines)


def test_the_libraries_developed_alongside_are_listed_in_the_order_they_are_installed() -> None:
    """nilan_connect requires modbus_event_connect and event_connect, which it is built on."""
    settings = tomllib.loads((REPOSITORY / "pyproject.toml").read_text(encoding="utf-8"))
    requires = importlib.metadata.requires("nilan_connect") or []
    assert any(line.startswith("event_connect") for line in requires)
    assert any(line.startswith("modbus_event_connect") for line in requires)
    assert settings["tool"]["ha-integration-workflows"]["libraries"] == [
        "event_connect", "modbus_event_connect", "nilan_connect"]


def test_the_tests_run_the_pymodbus_home_assistant_installs() -> None:
    """Home Assistant installs requirements under its package constraints, pymodbus among them;
    the library needs pymodbus."""
    constraints = Path(homeassistant.__file__).parent / "package_constraints.txt"
    pins = [
        line
        for line in constraints.read_text(encoding="utf-8").splitlines()
        if line.startswith("pymodbus==")
    ]
    assert pins == [f"pymodbus=={importlib.metadata.version('pymodbus')}"]


def test_hacs_requires_no_newer_home_assistant_than_the_tests_run() -> None:
    hacs = json.loads((REPOSITORY / "hacs.json").read_text(encoding="utf-8"))
    assert Version(hacs["homeassistant"]) <= Version(HA_VERSION)


def test_the_library_is_imported_from_its_package_not_from_the_integration() -> None:
    """The integration's folder has the library's name."""
    import nilan_connect

    assert INTEGRATION not in Path(nilan_connect.__file__).parents


NILAN_BRAND = {
    "icon.png": "631c858403b107e37affc69935f0dd4fec9984c0fc68e91738f31301334caaf5",
    "icon@2x.png": "b2468dd9ff3b1695e67d1dd873a3c748ec2cf18b1c89f2ae6fe4ae0b2f557b89",
    "logo.png": "20028d7244f1bc8ccb256b5541785f725928e5dd962c709dd18469ec0e9b644d",
    "logo@2x.png": "8ec76cca729c4bdb6bed02a2ae0fad878f5a3a47a5de4df04345bd98ae5bb3fa",
    "dark_logo.png": "c61815e2207fd50301314238fb1a994bf90a6df44670c481ac520adf06f87318",
    "dark_logo@2x.png": "c15cacd1d6e765ca1e46ff64a1d028fd8ee11449add2542a9257ccf04967141e",
}
"""Nilan's brand images, as Home Assistant's brands repository has them for this domain
(custom_integrations/nilan_connect)."""


def test_the_brand_images_are_nilans_as_the_brands_repository_has_them() -> None:
    found = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (INTEGRATION / "brand").iterdir()
    }
    assert found == NILAN_BRAND


QUALITY_SCALE_RULES = frozenset({
    # Bronze
    "action-setup", "appropriate-polling", "brands", "common-modules",
    "config-flow-test-coverage", "config-flow", "dependency-transparency", "docs-actions",
    "docs-conditions", "docs-high-level-description", "docs-installation-instructions",
    "docs-removal-instructions", "docs-triggers", "entity-event-setup", "entity-unique-id",
    "has-entity-name", "runtime-data", "test-before-configure", "test-before-setup",
    "unique-config-entry",
    # Silver
    "action-exceptions", "config-entry-unloading", "docs-configuration-parameters",
    "docs-installation-parameters", "entity-unavailable", "integration-owner",
    "log-when-unavailable", "parallel-updates", "reauthentication-flow", "test-coverage",
    # Gold
    "devices", "diagnostics", "discovery-update-info", "discovery", "docs-data-update",
    "docs-examples", "docs-known-limitations", "docs-supported-devices",
    "docs-supported-functions", "docs-troubleshooting", "docs-use-cases", "dynamic-devices",
    "entity-category", "entity-device-class", "entity-disabled-by-default",
    "entity-translations", "exception-translations", "icon-translations",
    "reconfiguration-flow", "repair-issues", "stale-devices",
    # Platinum
    "async-dependency", "inject-websession", "strict-typing",
})
"""The rules of Home Assistant's Integration Quality Scale, as its developer documentation lists
them. hassfest does not check this file for a custom integration, so this test does."""


def test_the_quality_scale_states_every_rule_and_explains_every_exemption() -> None:
    text = (INTEGRATION / "quality_scale.yaml").read_text(encoding="utf-8")
    rules = cast(dict[str, Any], yaml.safe_load(text)["rules"])
    assert set(rules) == QUALITY_SCALE_RULES
    for rule, state in rules.items():
        if state == "done":
            continue
        assert isinstance(state, dict), rule
        entry = cast(dict[str, Any], state)
        assert entry["status"] in ("done", "exempt", "todo"), rule
        if entry["status"] != "done":
            assert entry.get("comment"), f"{rule} is {entry['status']} without a reason"


def test_a_rule_the_quality_scale_states_done_has_nothing_left_to_do() -> None:
    text = (INTEGRATION / "quality_scale.yaml").read_text(encoding="utf-8")
    rules = cast(dict[str, Any], yaml.safe_load(text)["rules"])
    comments = {
        rule: str(cast(dict[str, Any], state).get("comment", ""))
        for rule, state in rules.items()
        if isinstance(state, dict) and cast(dict[str, Any], state)["status"] == "done"
    }
    assert {rule: comment for rule, comment in comments.items() if " yet" in comment} == {}


@pytest.mark.parametrize("point", SHOWN)
def test_everything_the_thermostat_shows_is_also_an_entity_of_its_own(point: str) -> None:
    """Each has a history of its own, and a plain action for scripts."""
    assert point in _described()


def test_nothing_imports_modbus_event_connect_itself() -> None:
    """nilan_connect gives the integration and its tests everything they use."""
    found: list[str] = []
    for path in [*INTEGRATION.rglob("*.py"), *Path(__file__).parent.rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            modules = (
                [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else []
            )
            found += [f"{path.name}: {m}" for m in modules if m.startswith("modbus_event_connect")]
    assert found == []


def test_the_manifest_names_the_logger_of_every_library_that_logs_about_the_unit() -> None:
    """An outage is logged by event_connect, which modbus_event_connect requires."""
    requires = importlib.metadata.requires("modbus_event_connect") or []
    libraries = {"modbus_event_connect", "nilan_connect"} | {
        "event_connect" for line in requires if line.startswith("event_connect")
    }
    assert libraries <= set(_manifest()["loggers"])
