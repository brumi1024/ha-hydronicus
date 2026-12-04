"""A defrost holds an ordinary release of the source request until it ends.

On ``home`` a heat pump without a buffer tank takes a defrost's heat from the
zone loops through a separator. Twice in November Hydronicus released the
request a minute or three into a defrost: the heat pump dropped the defrost at
once and stopped its compressor, to restart later from a part-frosted coil.

A release for an ordinary reason now waits, with the loops that were open, until
the defrost sensor reads off or ``DEFROST_HOLD`` has passed. A release on
evidence still goes at once, and a defrost sensor that is missing holds nothing.
"""

from __future__ import annotations

from dataclasses import replace

from custom_components.hydronicus.core.model import HoldKind, Mode, OptionTarget, Plant
from custom_components.hydronicus.core.step import (
    CONTROL_GRACE,
    DEFROST_HOLD,
    Observations,
    State,
    SwitchState,
    step,
)

from .test_step import NOW, OFF, ON, _plant, observe, targets

HOUSE = """
hydronicus: 2
name: House
source:
  request: switch.hp
  mode: {entity: select.hp_mode, heat: Heat, cool: Cool}
  post_run: 0
  min_on: 1500
  health_sensor: binary_sensor.link
  defrost_sensor: binary_sensor.defrost
pumps:
  circulation: {switch: switch.circulation_pump, overrun: 180}
zones:
  living:
    temperature: [sensor.living]
    humidity: [sensor.living_rh]
    loops:
      floor: {valves: [switch.living_valve], pump: circulation, modes: [heat]}
"""
PLANT = _plant(HOUSE)
REQUEST = "switch.hp"
SELECT = "select.hp_mode"
VALVE = "switch.living_valve"
PUMP = "switch.circulation_pump"
HEALTH = "binary_sensor.link"
DEFROST = "binary_sensor.defrost"
OUTPUTS = (VALVE, PUMP, REQUEST)
COLD = {"living": 19.0}
WARM = {"living": 23.0}
SINCE = NOW - 3600.0
# The defrost begins as the zone is satisfied.
BEGINS = NOW + 10.0
# A sentinel for a defrost sensor that Home Assistant does not have at all.
MISSING = "missing"


def heating(
    plant: Plant = PLANT,
    *,
    temperatures: dict[str, float] = COLD,
    defrost: bool | None | str = False,
    defrost_since: float = SINCE,
    health: bool | None = True,
    on: tuple[str, ...] = OUTPUTS,
    option: str = "Heat",
    mode: Mode = Mode.HEAT,
    control: bool = True,
) -> Observations:
    """The heat pump and the loop on since an hour, the defrost sensor as given."""
    observations = observe(
        plant,
        mode=mode,
        control=control,
        temperatures=temperatures,
        on=on,
        since=dict.fromkeys((*OUTPUTS, SELECT), SINCE),
        option=option,
        readiness={HEALTH: health},
    )
    readiness = dict(observations.readiness)
    if defrost != MISSING:
        assert defrost is None or isinstance(defrost, bool)
        readiness[DEFROST] = SwitchState(defrost, defrost_since)
    return replace(observations, readiness=readiness)


def running(plant: Plant = PLANT) -> State:
    """The State of a house that has heated steadily for twenty minutes."""
    state = State()
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(plant, heating(plant), state, at)
    assert desired.source_request is True
    assert desired.reasons["source"] == "requested"
    return state


def defrost_holds(at: float, **kwargs: object) -> None:
    """At ``at`` the zone is satisfied in a defrost, and the request and its loop stay on."""
    _, desired, due = step(
        PLANT,
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS, **kwargs),  # type: ignore[arg-type]
        running(),
        at,
    )
    assert desired.source_request is True
    assert desired.reasons["source"] == "held while the source defrosts"
    assert targets(desired, *OUTPUTS) == [ON] * len(OUTPUTS)
    assert desired.reasons["living.floor"] == "held open while the source defrosts"
    assert any(
        hold.target == "source"
        and hold.kind is HoldKind.DEFROST
        and hold.until == BEGINS + DEFROST_HOLD
        for hold in desired.holds
    )
    assert due is not None and at + due <= BEGINS + DEFROST_HOLD + 1.0


# The hold


def test_a_satisfied_zone_waits_for_the_defrost_to_end_with_its_loop_open() -> None:
    state = running()
    state, desired, _ = step(
        PLANT, heating(temperatures=WARM, defrost=True, defrost_since=BEGINS), state, BEGINS + 60.0
    )
    assert desired.source_request is True
    assert desired.reasons["source"] == "held while the source defrosts"
    assert targets(desired, *OUTPUTS) == [ON] * len(OUTPUTS)
    assert PUMP not in state.overruns, "the overrun waits with the release"

    ends = BEGINS + 200.0
    _, desired, _ = step(
        PLANT, heating(temperatures=WARM, defrost=False, defrost_since=ends), state, ends
    )
    assert desired.source_request is False
    assert desired.reasons["source"] == "released"
    assert desired.outputs[REQUEST] == OFF
    assert desired.outputs[PUMP] == ON, "the pump runs on until the request is seen off"
    assert all(hold.kind is not HoldKind.DEFROST for hold in desired.holds)


def test_a_defrost_while_a_zone_calls_changes_nothing() -> None:
    _, desired, _ = step(
        PLANT, heating(defrost=True, defrost_since=BEGINS), running(), BEGINS + 60.0
    )
    assert desired.reasons["source"] == "requested"
    assert desired.reasons["living.floor"] == "wanted"
    assert all(hold.kind is not HoldKind.DEFROST for hold in desired.holds)


def test_the_owners_mode_off_waits_for_the_defrost_like_the_minimum_on_time() -> None:
    defrost_holds(BEGINS + 60.0, mode=Mode.OFF)


def test_a_change_to_cooling_waits_for_the_defrost_and_keeps_heating_until_then() -> None:
    state = running()
    state, desired, _ = step(
        PLANT,
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS, mode=Mode.COOL),
        state,
        BEGINS + 60.0,
    )
    assert desired.mode is Mode.HEAT, "the old mode stays until its flow has stopped"
    assert desired.reasons["source"] == "held while the source defrosts"
    assert desired.outputs[SELECT] == OptionTarget("Heat")


def test_the_hold_ends_after_its_cap_and_the_status_says_so() -> None:
    state = running()
    stuck = NOW - DEFROST_HOLD
    _, desired, _ = step(
        PLANT, heating(temperatures=WARM, defrost=True, defrost_since=stuck), state, NOW + 10.0
    )
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF
    assert desired.reasons["source"] == (
        f"released; {DEFROST} has read on for over 15 min, so the defrost holds it no longer"
    )


def test_the_hold_reaches_its_cap_while_it_holds() -> None:
    state = running()
    at = BEGINS + 60.0
    state, desired, due = step(
        PLANT, heating(temperatures=WARM, defrost=True, defrost_since=BEGINS), state, at
    )
    assert desired.source_request is True
    while due is not None and at + due <= BEGINS + DEFROST_HOLD + 1.0:
        at += due
        state, desired, due = step(
            PLANT, heating(temperatures=WARM, defrost=True, defrost_since=BEGINS), state, at
        )
    assert at >= BEGINS + DEFROST_HOLD
    assert desired.source_request is False
    assert "holds it no longer" in desired.reasons["source"]


def test_the_end_of_hold_after_demand_waits_for_the_defrost_with_its_heat_sink() -> None:
    plant = _plant(
        HOUSE.replace(
            "  defrost_sensor: binary_sensor.defrost\n",
            "  defrost_sensor: binary_sensor.defrost\n"
            "  heat_sink_loops: [living.floor]\n"
            "  hold_after_demand: 600\n"
            "  heat_sink_overshoot: 5\n",
        )
    )
    state = running(plant)
    state, desired, _ = step(plant, heating(plant, temperatures=WARM), state, NOW + 10.0)
    assert desired.reasons["source"] == "held after demand, into its heat sink"
    begins = NOW + 500.0
    at = NOW + 700.0
    observations = heating(plant, temperatures=WARM, defrost=True, defrost_since=begins)
    state, desired, _ = step(plant, observations, state, at)
    assert desired.source_request is True
    assert desired.reasons["source"] == "held while the source defrosts"
    assert targets(desired, *OUTPUTS) == [ON] * len(OUTPUTS)
    ends = heating(plant, temperatures=WARM, defrost=False, defrost_since=at + 60)
    _, desired, _ = step(plant, ends, state, at + 60.0)
    assert desired.source_request is False
    assert desired.reasons["source"] == "released"


# What a defrost does not hold


def test_a_health_fault_releases_at_once_in_a_defrost() -> None:
    state, desired, _ = step(
        PLANT,
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS, health=False),
        running(),
        BEGINS + 60.0,
    )
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF
    assert desired.reasons["source"] == f"source health sensor {HEALTH} reports a fault"

    # Once the request is seen off, the stop sequence runs as after any release.
    off = BEGINS + 70.0
    observations = heating(
        temperatures=WARM, defrost=True, defrost_since=BEGINS, health=False, on=(VALVE, PUMP)
    )
    outputs = dict(observations.outputs) | {REQUEST: SwitchState(False, off)}
    _, desired, _ = step(PLANT, replace(observations, outputs=outputs), state, off)
    assert desired.reasons[PUMP] == "overrun"
    assert desired.reasons.get("living.floor") != "held open while the source defrosts"


def test_a_mode_select_showing_another_option_releases_at_once_in_a_defrost() -> None:
    _, desired, _ = step(
        PLANT,
        heating(defrost=True, defrost_since=BEGINS, option="Cool"),
        running(),
        BEGINS + 60.0,
    )
    assert desired.source_request is False
    assert desired.reasons["source"] == "waiting for the source mode"


def test_control_equipment_off_stops_at_once_in_a_defrost() -> None:
    state = replace(running(), live=True)
    _, desired, _ = step(
        PLANT,
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS, control=False),
        state,
        BEGINS + 60.0,
    )
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF


def test_the_control_equipment_grace_holds_nothing_past_its_end_in_a_defrost() -> None:
    """In the grace the defrost holds as usual; when the grace ends the source stops."""
    observations = replace(
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS),
        control=False,
        switched_off=True,
    )
    state, desired, _ = step(PLANT, observations, replace(running(), live=True), BEGINS + 60.0)
    assert desired.source_request is True
    assert desired.reasons["source"] == "held while the source defrosts"

    _, desired, _ = step(PLANT, observations, state, BEGINS + 60.0 + CONTROL_GRACE)
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF


def test_a_loop_that_stops_passing_flow_ends_the_hold() -> None:
    """Invariant 3 wins: without a ready loop whose pump runs, the release goes ahead."""
    _, desired, _ = step(
        PLANT,
        heating(temperatures=WARM, defrost=True, defrost_since=BEGINS, on=(VALVE, REQUEST)),
        running(),
        BEGINS + 60.0,
    )
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF


# Missing information holds nothing


def test_an_unavailable_defrost_sensor_reads_as_not_defrosting() -> None:
    _, desired, _ = step(
        PLANT, heating(temperatures=WARM, defrost=None, defrost_since=BEGINS), running(), BEGINS
    )
    assert desired.source_request is False
    assert desired.reasons["source"] == "released"
    assert "source_unknown" not in desired.reasons
    assert desired.source_fault is None


def test_a_defrost_sensor_home_assistant_lacks_reads_as_not_defrosting() -> None:
    _, desired, _ = step(PLANT, heating(temperatures=WARM, defrost=MISSING), running(), BEGINS)
    assert desired.source_request is False
    assert desired.reasons["source"] == "released"


def test_a_defrost_never_starts_a_source_at_rest() -> None:
    state = State()
    rest = heating(temperatures=WARM, on=(), defrost=True, defrost_since=NOW - 60.0)
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(PLANT, rest, state, at)
        assert desired.source_request is False
        assert desired.outputs[REQUEST] == OFF
        assert all(target == OFF for target in targets(desired, VALVE, PUMP))


def test_a_source_without_a_defrost_sensor_releases_as_before() -> None:
    plant = _plant(HOUSE.replace("  defrost_sensor: binary_sensor.defrost\n", ""))
    _, desired, _ = step(
        plant,
        heating(plant, temperatures=WARM, defrost=True, defrost_since=BEGINS),
        running(plant),
        BEGINS + 60.0,
    )
    assert desired.source_request is False
    assert desired.reasons["source"] == "released"
