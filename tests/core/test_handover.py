"""A handover in ``step()``: the source's own controller runs it, whatever Hydronicus is told.

Hydronicus sends a handed-over source nothing, so neither the Mode select nor
Control equipment off can stop it. A pump the source drives runs as long as it
does, and its heat sink loops stay open for it in heating.
"""

from __future__ import annotations

import pytest

from custom_components.hydronicus.core.model import Mode
from custom_components.hydronicus.core.step import State
from tests.core.test_step import NOW, OFF, ON, _plant, observe, run

HANDOVER = "binary_sensor.handover"
FLOOR = "switch.floor_valve"
CEILING = "switch.ceiling_valve"
SOURCE = "switch.boiler"
SINK = "heat sink while the source runs by itself"

PLANT = _plant("""
hydronicus: 2
name: Handed over
source:
  request: switch.boiler
  min_on: 0
  post_run: 0
  handover_sensor: binary_sensor.handover
  heat_sink_loops: [room.floor]
pumps:
  circulator: {driven_by: source, min_flow: guaranteed}
zones:
  room:
    temperature: [sensor.room]
    humidity: [sensor.room_rh]
    thermostat: {digital: {min_on: 0, min_off: 0}}
    loops:
      floor: {valves: [switch.floor_valve], pump: circulator}
      ceiling: {valves: [switch.ceiling_valve], pump: circulator}
""")


def _handed_over(*, mode: Mode, control: bool = True, source: bool = True) -> object:
    return observe(
        PLANT,
        mode=mode,
        control=control,
        on=[SOURCE, FLOOR] if source else [FLOOR],
        since={SOURCE: NOW - 600},
        readiness={HANDOVER: True},
        temperatures={"room": 18.0},
    )


def _heating() -> State:
    return State(
        live=True,
        mode=Mode.HEAT,
        last_mode=Mode.HEAT,
        flowing=True,
        source_request=True,
        source_observed=True,
        source_observed_changed=NOW - 600,
    )


@pytest.mark.parametrize(
    ("mode", "control"),
    [(Mode.OFF, True), (Mode.HEAT, False), (Mode.OFF, False)],
    ids=["mode select off", "control equipment off", "both off"],
)
def test_a_handover_keeps_the_heat_sink_open_when_hydronicus_is_told_to_stop(
    mode: Mode, control: bool
) -> None:
    state = _heating()
    for minute in range(0, 120, 5):
        handed = _handed_over(mode=mode, control=control)
        state, desired, _ = run(PLANT, handed, state, NOW + 60 * minute)  # type: ignore[arg-type]
        assert desired.source_handover
        assert SOURCE not in desired.outputs, "the source is sent nothing"
        assert desired.outputs[FLOOR] == ON, f"the heat sink is open at {minute} min"
        assert desired.outputs[CEILING] == OFF, "a loop that is no heat sink closes"
        assert desired.reasons["room.floor"] == SINK
        assert not desired.source_without_path
    assert state.live, "the off sequence waits for the source it cannot stop"


def test_a_handover_with_the_mode_off_opens_the_heat_sink_of_a_source_started_by_itself() -> None:
    rested = State(live=True, mode=Mode.OFF, last_mode=Mode.HEAT)
    _, desired, _ = run(PLANT, _handed_over(mode=Mode.OFF), rested)  # type: ignore[arg-type]
    assert desired.outputs[FLOOR] == ON
    assert desired.reasons["room.floor"] == SINK


def test_a_handover_after_cooling_opens_no_heat_sink() -> None:
    cooled = State(live=True, mode=Mode.OFF, last_mode=Mode.COOL)
    _, desired, _ = run(PLANT, _handed_over(mode=Mode.OFF), cooled)  # type: ignore[arg-type]
    assert desired.outputs[FLOOR] == OFF
    assert desired.outputs[CEILING] == OFF


def test_a_handover_with_the_mode_off_closes_the_heat_sink_once_the_source_is_seen_off() -> None:
    state = _heating()
    handed = _handed_over(mode=Mode.OFF, source=False)
    _, desired, _ = run(PLANT, handed, state)  # type: ignore[arg-type]
    assert desired.outputs[FLOOR] == OFF
