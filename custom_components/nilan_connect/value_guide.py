"""The guide that tests a unit's Test values against its own panel: what it shows of them, what it
reads before and after the user changes one, the write it tries, and the test it stores."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, time
from enum import IntEnum
from typing import Any, Final, cast

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util
from nilan_connect import (
    CannotConnectError,
    Certainty,
    Client,
    DataValue,
    InvalidValueError,
    Key,
    Level,
    NotConnectedError,
    Point,
    Unit,
    WriteKind,
    WriteRange,
)

from .const import DOMAIN, WRITE_READ_BACK_AFTER
from .data import NilanConfigEntry
from .entity import state_name
from .guide import entity_names
from .mapping import Plain
from .number import has_range
from .select import NOT_CHOSEN
from .sensor import HISTORY_CODES
from .value_tests import add_value_test, plain, reading

_LOGGER = logging.getLogger(__name__)

CONF_VALUE: Final = "value"
"""The key of the Test value the user chose."""

CONF_ANSWER: Final = "answer"
"""The user's answer to whether what is shown matches the unit's panel."""

CONF_NOTE: Final = "note"
"""What the user says the panel shows, if anything."""

CONF_NEW_VALUE: Final = "new_value"
"""The value the user chose to write."""

ANSWERS: Final = ("yes", "unit_wrong", "no")
"""Whether the value shown matches the panel, by their translation keys, in the order offered."""

MATCHES: Final = "yes"
"""The answer that value and unit match, and the panel's answer that it shows what was written."""

PANEL_ANSWERS: Final = ("yes", "no")
"""Whether the panel shows the value written, by their translation keys."""

LABELS: Final = "value_test_label"
"""The translation key of the words the guide puts into its texts."""

READING: Final = "value_reading"
"""The progress shown while the guide reads."""

WRITING: Final = "value_writing"
"""The progress shown while the guide writes and reads back."""


def values_under_test(client: Client) -> list[Point[Any]]:
    """The points the unit shows only at the Test level that can be read and compared: candidates
    and inferred points; none below the Test level. A history's code is compared as the point it is
    the code of, whose raw registers hold it."""
    if client.level is not Level.TEST:
        return []
    return [point for point in client.points.values()
            if point.readable and (point.candidate is not None or point.certainty is Certainty.INFERRED)
            and point.key not in HISTORY_CODES]


def write_testable(point: Point[Any]) -> bool:
    """Whether a write of `point` can be tried with a value the user chooses within what it takes:
    an on/off, one of its states, or a number within the limits the manual gives."""
    return point.writable and point.write_kind is WriteKind.STATE and (
        point.key.type is bool or bool(point.states) or has_range(point))


class _Unanswered(Exception):
    """The unit left a read or a write unanswered; `error` says which."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


class ValueTestGuide:
    """One test at a time of a loaded unit's Test values; each test is stored as it ends."""

    def __init__(self, hass: HomeAssistant, entry: NilanConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._labels: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._state_names: dict[tuple[str, str], str] = {}
        self._task: asyncio.Task[str] | None = None
        self._pending: tuple[Callable[[], Awaitable[str]], str] = (self.read_all, "value_choose")
        self.progress_action = READING
        """What the read or write under way is shown as."""
        self._errors: dict[str, str] = {}
        self._key: Key[Any] | None = None
        self._before: DataValue[Any] | None = None
        self._after: DataValue[Any] | None = None
        """The value read when the change step opened, and after the change."""
        self._tried = False
        """Whether the user changed the value on the unit, rather than compared it as it was."""
        self._answer = ""
        self._note = ""
        self._new: object = None
        self._old: object = None
        """The value written, and the value read just before the write."""
        self._write: Plain | None = None
        self._read_back: DataValue[Any] | None = None
        """The value read back after the write; None where the read was unanswered."""
        self._done = "saved"
        """The label saying how the last test ended."""

    # ------------------------------------------------------------------------------ the unit

    @property
    def _client(self) -> Client:
        return self._entry.runtime_data.client

    def _point(self) -> Point[Any]:
        return self._client.points[self._require_key()]

    def _require_key(self) -> Key[Any]:
        key = self._key
        if key is None:
            raise ValueError("no value is chosen")
        return key

    def choices(self) -> list[tuple[str, str]]:
        """Each Test value by its key, with its label: its name and the value read now, by name."""
        client = self._client
        found = [(str(point.key), f"{self._name(point)} – {self.current_text(point, client.value(point.key))}")
                 for point in values_under_test(client)]
        return sorted(found, key=lambda choice: choice[1].lower())

    def choose(self, key: str) -> None:
        """Start a test of the Test value `key`, from nothing."""
        self._key = next(point.key for point in values_under_test(self._client) if str(point.key) == key)
        self._before = self._after = None
        self._tried = False
        self._answer = self._note = ""
        self._new = self._old = None
        self._write = self._read_back = None
        self._done = "saved"

    # ------------------------------------------------------------------------------- reading

    def prepare(self, job: Callable[[], Awaitable[str]], *, on_failure: str, action: str = READING) -> None:
        """Make `job` the next read or write, shown as `action`; when it fails, the guide goes on
        with `on_failure`, saying why."""
        self._pending = (job, on_failure)
        self.progress_action = action

    def reading(self) -> tuple[asyncio.Task[str], bool]:
        """The job under way, which gives the step to go on with, and whether it was started now,
        from the one prepared, as none was."""
        if self._task is not None:
            return self._task, False
        job, on_failure = self._pending
        self._task = self._hass.async_create_task(self._run(job, on_failure), "nilan_connect value test")
        return self._task, True

    async def finished(self, task: asyncio.Task[str]) -> str:
        """The step the ended job `task` goes on with; the next job starts afresh."""
        self._task = None
        return await task

    async def _run(self, job: Callable[[], Awaitable[str]], on_failure: str) -> str:
        try:
            return await job()
        except _Unanswered as err:
            self._errors = {"base": err.error}
        except (CannotConnectError, NotConnectedError) as err:
            _LOGGER.info("Testing a value of %s stopped: %s", self._entry.title, err)
            self._errors = {"base": "no_answer"}
        except InvalidValueError:
            self._errors = {CONF_NEW_VALUE: "invalid_value"}
        except Exception:
            _LOGGER.exception("Unexpected error while testing a value of %s", self._entry.title)
            self._errors = {"base": "unknown"}
        return on_failure

    def take_errors(self) -> dict[str, str]:
        """Why the last job failed, once; empty when it did not."""
        errors, self._errors = self._errors, {}
        return errors

    def take_problem(self) -> str:
        """Why the last job failed, once, in words; empty when it did not."""
        return "".join(self._label(f"problem_{error}") for error in self.take_errors().values())

    async def _read(self, keys: list[Key[Any]]) -> None:
        """Read `keys` now.

        Raises:
            _Unanswered: the unit left one unanswered.
        """
        client = self._client
        await client.refresh(keys)
        if any(client.consecutive_failures(str(key)) for key in keys):
            raise _Unanswered("no_answer")

    async def read_all(self) -> str:
        """Read every Test value, so that the choice shows them as they are now."""
        await self.load_labels()
        await self._read([point.key for point in values_under_test(self._client)])
        return "value_choose"

    async def read_before(self) -> str:
        """Read the chosen value before the user changes it."""
        key = self._require_key()
        await self._read([key])
        self._before = self._client.value(key)
        return "value_change"

    async def read_changed(self) -> str:
        """Read the chosen value after the user changed it; the user is told when it did not
        change."""
        await self._read_after(tried=True)
        return "value_compare" if self.changed else "value_unchanged"

    async def read_as_is(self) -> str:
        """Read the chosen value again, for a user who cannot change it."""
        await self._read_after(tried=False)
        return "value_compare"

    async def _read_after(self, *, tried: bool) -> None:
        key = self._require_key()
        await self._read([key])
        self._after = self._client.value(key)
        self._tried = tried

    @property
    def changed(self) -> bool:
        """Whether the value, or what the unit answered for it, changed between the two reads."""
        return _core(self._before) != _core(self._after)

    # ------------------------------------------------------------------------------- answers

    def answer(self, given: Mapping[str, Any]) -> None:
        """Take the user's answer to whether the value matches the panel, and what the panel shows."""
        self._answer = str(given[CONF_ANSWER])
        self._note = str(given.get(CONF_NOTE) or "").strip()

    @property
    def offers_write(self) -> bool:
        """Whether a write is offered: the value and unit matched, on a value a write can be tried
        with."""
        return self._answer == MATCHES and write_testable(self._point())

    def write_kind(self) -> str:
        """How the value to write is chosen: "boolean", "state" or "number"."""
        point = self._point()
        if point.key.type is bool:
            return "boolean"
        return "state" if point.states else "number"

    def states(self) -> list[tuple[str, str]]:
        """Each state the value can be written with, by its name, with its name in Home
        Assistant's language."""
        point = self._point()
        return [(state_name(state), self._state_text(point, state)) for state in self._writable_states(point)]

    def write_range(self) -> WriteRange:
        """The values the number can be written with."""
        span = self._point().write_range()
        assert span is not None
        return span

    def unit_word(self) -> str | None:
        """The unit of the value, as the guide words it; None for a value without one."""
        unit = self._point().unit
        return None if unit is None else self._unit_template(unit, plural=True).replace("{value}", "").strip()

    def suggested(self) -> object:
        """The value read after the change, as the form to write shows it; None while it has none."""
        current = None if self._after is None else self._after.value
        return state_name(current) if isinstance(current, IntEnum) else current

    def coerce(self, given: object) -> object:
        """The value the user chose to write, as the point takes it."""
        point = self._point()
        kind = self.write_kind()
        if kind == "boolean":
            return bool(given)
        if kind == "state":
            return next(state for state in self._writable_states(point) if state_name(state) == given)
        return int(cast(float, given)) if point.key.type is int else float(cast(float, given))

    def wants_to_write(self, value: object) -> None:
        """Make `value` the value the next write sends."""
        self._new = value

    async def write_new(self) -> str:
        """Read the value just before the write, write the value chosen, and read it back."""
        key = self._require_key()
        await self._read([key])
        before = self._client.value(key)
        taken, outcome, detail, back = await self._send(key, self._new, "write_no_answer")
        self._old = None if before is None else before.value
        self._read_back = back
        self._write = {"value": plain(self._new), "before": reading(before), "taken": taken, "outcome": outcome,
                       "detail": detail, "read_back": reading(back), "answer": None, "note": "", "set_back": None}
        return "value_written"

    async def _send(self, key: Key[Any], value: object, unanswered: str) -> tuple[bool, str, str, DataValue[Any] | None]:
        """Write `value` to `key` and read it back: whether the unit took it, how the write ended,
        why, and the value read back; None where the read was unanswered.

        Raises:
            _Unanswered: the unit left the write unanswered, with `unanswered`.
        """
        client = self._client
        taken = await client.write(key, value)
        writes = cast(Mapping[str, list[Mapping[str, object]]], client.diagnostics()["writes"])
        record = writes[str(key)][-1]
        outcome, detail = str(record["outcome"]), str(record["detail"])
        if outcome == "no_answer":
            raise _Unanswered(unanswered)
        if taken:
            await asyncio.sleep(WRITE_READ_BACK_AFTER)
        await client.refresh([key])
        back = None if client.consecutive_failures(str(key)) else client.value(key)
        return taken, outcome, detail, back

    def panel(self, given: Mapping[str, Any]) -> None:
        """Take the user's answer to whether the panel shows the value written, and what it shows."""
        write = self._require_write()
        write["answer"] = str(given[CONF_ANSWER])
        write["note"] = str(given.get(CONF_NOTE) or "").strip()

    @property
    def offers_set_back(self) -> bool:
        """Whether setting the value back is offered: the unit took the write, and the value read
        before it can be written."""
        write = self._require_write()
        return bool(write["taken"]) and self._old is not None and self._writable(self._old)

    async def set_back(self) -> str:
        """Write the value read before the write, read it back, and store the test."""
        key = self._require_key()
        taken, outcome, detail, back = await self._send(key, self._old, "no_answer")
        self._require_write()["set_back"] = {"value": plain(self._old), "taken": taken, "outcome": outcome,
                                             "detail": detail, "read_back": reading(back)}
        await self.save("saved_set_back" if taken else "saved_not_set_back")
        return "value_saved"

    def _require_write(self) -> Plain:
        write = self._write
        if write is None:
            raise ValueError("no write is tried")
        return write

    def _writable_states(self, point: Point[Any]) -> list[IntEnum]:
        return [state for state in point.states if all(state is not excluded for excluded in NOT_CHOSEN)]

    def _writable(self, value: object) -> bool:
        """Whether `value` is one the point can be written with."""
        point = self._point()
        if isinstance(value, IntEnum):
            return any(value is state for state in self._writable_states(point))
        if isinstance(value, bool):
            return True
        limits = point.limits
        return limits is None or limits.problem(cast(float, value)) is None

    async def save(self, done: str = "saved") -> None:
        """Store the test; `done` is the label saying how it ended."""
        point = self._point()
        candidate = point.candidate
        replaces = None if candidate is None or candidate.replaces is None else str(candidate.replaces)
        test: Plain = {
            "at": dt_util.utcnow().isoformat(),
            "key": str(point.key),
            "certainty": str(point.certainty),
            "candidate": candidate is not None,
            "replaces": replaces,
            "changed_on_unit": self._tried,
            "before": reading(self._before),
            "after": reading(self._after),
            "changed": self.changed,
            "answer": self._answer,
            "note": self._note,
            "write": self._write,
        }
        await add_value_test(self._hass, self._entry.entry_id, test)
        self._done = done

    # ---------------------------------------------------------------------------- the texts

    def texts(self) -> dict[str, str]:
        """The chosen value's name, and what was read and written of it, as the steps show them."""
        point = self._point()
        write = self._write or {}
        if not self._tried:
            change = self._label("as_is")
        elif self.changed:
            change = self._label("changed").replace("{before}", self.current_text(point, self._before)).replace(
                "{now}", self.current_text(point, self._after))
        else:
            change = self._label("unchanged")
        return {
            "name": self._name(point),
            "before": self.current_text(point, self._before),
            "now": self.current_text(point, self._after),
            "change": change,
            "written": self.value_text(point, self._new),
            "outcome": self._label("took" if write.get("taken") else "refused"),
            "read_back": self._label("no_answer") if self._read_back is None else self.current_text(
                point, self._read_back),
            "old": self.value_text(point, self._old),
            "done": self._label(self._done).replace("{old}", self.value_text(point, self._old)),
        }

    def current_text(self, point: Point[Any], current: DataValue[Any] | None) -> str:
        """`current`, a value of `point`, as the guide shows it: not read, no reading, or the value."""
        if current is None:
            return self._label("not_read")
        if current.value is None:
            return self._label("no_reading")
        return self.value_text(point, current.value)

    def value_text(self, point: Point[Any], value: object) -> str:
        """`value` of `point` with its unit, a state by its name, in Home Assistant's language."""
        if value is None:
            return self._label("no_reading")
        if isinstance(value, bool):
            return self._label("on" if value else "off")
        if isinstance(value, IntEnum):
            return self._state_text(point, value)
        if isinstance(value, (int, float)):
            return self._number_text(point, value)
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M")
        if isinstance(value, (date, time)):
            return value.isoformat()
        return str(value)

    def _number_text(self, point: Point[Any], number: float) -> str:
        text = str(number) if isinstance(number, int) else f"{number:.10g}"
        text = text.replace(".", self._label("decimal"))
        if point.unit is None:
            return text
        return self._unit_template(point.unit, plural=number != 1).replace("{value}", text)

    def _unit_template(self, unit: Unit, *, plural: bool) -> str:
        """The label of `unit`, "{value} months", or "{value} month" for one where it differs; its
        symbol after the value where no label words it."""
        word = f"unit_{unit.name.lower()}"
        one = None if plural else self._labels.get(f"{word}_one")
        return one or self._labels.get(word, "{value} " + unit.value)

    def _state_text(self, point: Point[Any], state: IntEnum) -> str:
        name = state_name(state)
        return self._state_names.get((str(point.key), name), name)

    def _name(self, point: Point[Any]) -> str:
        return self._names.get(str(point.key), str(point.key))

    async def load_labels(self) -> None:
        """Load the guide's words, and the values' and their states' names, in Home Assistant's
        language, once."""
        if self._labels:
            return
        language = self._hass.config.language
        labels = await async_get_translations(self._hass, language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.selector.{LABELS}.options."
        self._labels = {key.removeprefix(prefix): text for key, text in labels.items() if key.startswith(prefix)}
        entities = await async_get_translations(self._hass, language, "entity", [DOMAIN])
        self._names = entity_names(entities)
        self._state_names = _state_names(entities)

    def _label(self, key: str) -> str:
        return self._labels.get(key, key)


def _core(current: DataValue[Any] | None) -> tuple[object, tuple[int, ...]] | None:
    """What a read says of a value: the value and what the unit answered for it."""
    return None if current is None else (current.value, current.raw)


def _state_names(translations: Mapping[str, str]) -> dict[tuple[str, str], str]:
    """Each state's name by its point's key and the state's name:
    "component.<domain>.entity.<platform>.<key>.state.<state>"."""
    names: dict[tuple[str, str], str] = {}
    for key, text in translations.items():
        parts = key.split(".")
        if len(parts) == 7 and parts[5] == "state":
            names.setdefault((parts[4], parts[6]), text)
    return names
