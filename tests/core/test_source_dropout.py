"""Missing information never stops a source Hydronicus is already requesting.

The scenes replay what ``home`` showed between 2026-11-03 and 2026-12-03: the
Midea bridge's entities went unavailable for about two seconds whenever its
Shelly reconnected to the broker, while its Modbus link to the heat pump never
failed. Each time the request was released, and once the entities returned the
release was carried out and the heat pump sat out its twelve minutes off, a
restart from standstill that the heat pump sometimes paid for with an E8 flow fault.

Missing information only gates a start, a release that has not been carried out
yet is withdrawn once its cause clears, and positive evidence of a fault still
releases at once.
"""

from __future__ import annotations

from dataclasses import replace

from custom_components.hydronicus.core.model import HoldKind, Mode, OptionTarget, Plant
from custom_components.hydronicus.core.step import (
    RIDE_THROUGH,
    NumericState,
    Observations,
    OptionState,
    Sent,
    State,
    SwitchState,
    step,
)

from .test_step import NOW, OFF, ON, _plant, observe, targets

# The heat pump of home, bound through its bridge, with one heating loop.
HOUSE = """
hydronicus: 2
name: House
source:
  request: switch.hp
  mode: {entity: select.hp_mode, heat: Heat, cool: Cool}
  post_run: 0
  min_on: 1500
  min_off: 720
  health_sensor: binary_sensor.link
  handover_sensor: binary_sensor.handover
  heat_sink_loops: [living.ceiling]
  hold_after_demand: 14400
  heat_sink_overshoot: 0.5
  supply:
    entity: number.hp_supply
    heat_temperature: 33
    cool_temperature: 18
    minimum: 16
    maximum: 50
    step: 1
pumps:
  circulation: {switch: switch.circulation_pump, overrun: 180}
zones:
  living:
    temperature: [sensor.living]
    humidity: [sensor.living_rh]
    loops:
      ceiling: {valves: [switch.living_valve], pump: circulation, modes: [heat]}
"""
PLANT = _plant(HOUSE)
REQUEST = "switch.hp"
SELECT = "select.hp_mode"
SUPPLY = "number.hp_supply"
HEALTH = "binary_sensor.link"
OUTPUTS = ("switch.living_valve", "switch.circulation_pump", REQUEST)
# Everything the bridge owns.
BRIDGE = (REQUEST, SELECT, SUPPLY)
COLD = {"living": 20.0}
SINCE = NOW - 3600.0
# The blip: the bridge's entities go at NOW + 0.5 and are back two seconds later.
LOST = NOW + 0.5
BACK = LOST + 2.0


def heating(
    plant: Plant = PLANT,
    *,
    unavailable: tuple[str, ...] = (),
    health: bool | None = True,
    lost: float = LOST,
    on: tuple[str, ...] = OUTPUTS,
    option: str = "Heat",
    setpoint: float = 33.0,
    mode: Mode = Mode.HEAT,
    temperatures: dict[str, float] | None = None,
) -> Observations:
    """The zone calling with its loop and the heat pump on, ``unavailable`` gone since ``lost``."""
    observations = observe(
        plant,
        mode=mode,
        temperatures=COLD if temperatures is None else temperatures,
        on=on,
        since=dict.fromkeys((*OUTPUTS, SELECT), SINCE) | dict.fromkeys(unavailable, lost),
        unavailable=unavailable,
        option=option,
        readiness={HEALTH: health, "binary_sensor.handover": False},
    )
    outputs = dict(observations.outputs)
    outputs[SUPPLY] = (
        NumericState(None, lost) if SUPPLY in unavailable else NumericState(setpoint, SINCE)
    )
    return replace(observations, outputs=outputs)


def running(plant: Plant = PLANT) -> State:
    """The State of a house that has heated steadily for an hour."""
    state = State()
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(plant, heating(plant), state, at)
    assert targets(desired, *OUTPUTS) == [ON] * len(OUTPUTS)
    assert desired.source_request is True
    assert desired.reasons["source"] == "requested"
    return state


def blip(unavailable: tuple[str, ...], *, health: bool | None = True) -> None:
    """The bridge loses ``unavailable`` for two seconds: the source runs on throughout."""
    state = running()
    state, desired, _ = step(PLANT, heating(unavailable=unavailable, health=health), state, LOST)
    assert desired.source_request is True
    assert desired.outputs.get(REQUEST) != OFF
    assert state.source_request is True
    missing = [*unavailable, *(() if health is not None else (HEALTH,))]
    shown = desired.reasons["source_unknown"]
    assert all(entity in shown for entity in missing if entity != REQUEST), shown
    for at in (BACK, BACK + 60.0, BACK + 900.0):
        state, desired, _ = step(PLANT, heating(), state, at)
        assert desired.source_request is True
        assert desired.outputs[REQUEST] == ON
        assert desired.reasons["source"] == "requested"
        assert "source_unknown" not in desired.reasons
    assert state.source_observed_changed == SINCE, "the run goes on from its real start"


# The scenes


def test_a_blip_of_the_health_sensor_the_request_and_the_mode_select_stops_nothing() -> None:
    blip((REQUEST, SELECT), health=None)


def test_a_blip_of_the_request_and_the_mode_select_stops_nothing() -> None:
    blip((REQUEST, SELECT))


def test_a_blip_of_the_supply_number_stops_nothing_in_heating() -> None:
    blip((SUPPLY,))


def test_a_blip_of_the_whole_bridge_stops_nothing() -> None:
    blip(BRIDGE, health=None)


def test_a_release_of_a_long_outage_is_withdrawn_when_the_request_returns_on() -> None:
    """The bridge is gone for two minutes; the request returns still on."""
    state = running()
    at, due = LOST, None
    while at < LOST + 120.0:
        state, desired, due = step(PLANT, heating(unavailable=BRIDGE, health=None), state, at)
        at += 10.0
    assert desired.source_request is False, "past the grace the request is unknown"
    assert desired.reasons["source"] == "off"
    assert at > LOST + RIDE_THROUGH

    state, desired, _ = step(PLANT, heating(), state, LOST + 120.0)
    assert desired.reasons["source"] == "requested"
    assert desired.source_request is True
    assert desired.outputs[REQUEST] == ON
    assert all(hold.kind is not HoldKind.MIN_OFF for hold in desired.holds)
    assert state.source_request is True
    assert state.source_observed_changed == SINCE, "no new start: min_on counts from the real one"


# What still releases, and what still keeps a source off


def test_a_health_fault_releases_a_running_source_at_once() -> None:
    state = running()
    _, desired, _ = step(PLANT, heating(health=False), state, LOST)
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF
    assert desired.reasons["source"] == f"source health sensor {HEALTH} reports a fault"


def resting() -> State:
    """The State of a house whose heat pump has rested for an hour."""
    state = State()
    calm = {"living": 22.0}
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(PLANT, heating(on=(), temperatures=calm), state, at)
    assert desired.source_request is False
    return state


def test_a_source_at_rest_does_not_start_without_its_inputs() -> None:
    state = resting()
    loop_on = ("switch.living_valve", "switch.circulation_pump")
    for unavailable, health, reason in (
        ((), None, f"source health sensor {HEALTH} is unavailable"),
        ((SELECT,), True, "waiting for the source mode"),
        ((SUPPLY,), True, "waiting for the source supply temperature"),
    ):
        _, desired, _ = step(
            PLANT,
            heating(unavailable=unavailable, health=health, on=loop_on),
            state,
            NOW + 1.0,
        )
        assert desired.source_request is False, reason
        assert desired.reasons["source"] == reason
        assert "source_unknown" not in desired.reasons
    _, desired, _ = step(PLANT, heating(on=loop_on), state, NOW + 1.0)
    assert desired.source_request is True, "and starts once they report"


def test_a_mode_switch_unavailable_keeps_a_running_source_but_gates_a_start() -> None:
    plant = _plant(
        HOUSE.replace(
            "  post_run: 0\n", "  post_run: 0\n  mode_switches: {switch.backup: [heat]}\n"
        )
    )
    on = (*OUTPUTS, "switch.backup")
    state = State()
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(plant, heating(plant, on=on), state, at)
    assert desired.source_request is True
    _, desired, _ = step(plant, heating(plant, on=on, unavailable=("switch.backup",)), state, LOST)
    assert desired.source_request is True
    assert "switch.backup" in desired.reasons["source_unknown"]
    _, desired, _ = step(plant, heating(plant, on=OUTPUTS), state, LOST)
    assert desired.source_request is False, "a mode switch in the wrong state releases"
    assert desired.reasons["source"] == "waiting for the source mode"

    rest = State()
    loop_on = ("switch.living_valve", "switch.circulation_pump")
    calm = {"living": 22.0}
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        rest, _, _ = step(plant, heating(plant, on=("switch.backup",), temperatures=calm), rest, at)
    _, desired, _ = step(
        plant, heating(plant, on=loop_on, unavailable=("switch.backup",)), rest, NOW + 1.0
    )
    assert desired.source_request is False


def test_a_staggered_return_after_a_long_outage_stops_nothing() -> None:
    """The request comes back on a moment before the select, the setpoint, and health."""
    state = running()
    for at in (LOST, LOST + 30.0, LOST + 61.0, LOST + 90.0):
        state, desired, _ = step(PLANT, heating(unavailable=BRIDGE, health=None), state, at)
    assert desired.source_request is False
    assert state.source_release_pending is True

    rest = (SELECT, SUPPLY)
    state, desired, _ = step(PLANT, heating(unavailable=rest, health=None), state, LOST + 120.0)
    assert desired.source_request is True
    assert desired.outputs[REQUEST] == ON
    assert desired.reasons["source"] == "requested"
    assert all(entity in desired.reasons["source_unknown"] for entity in (*rest, HEALTH))
    state, desired, _ = step(PLANT, heating(), state, LOST + 121.0)
    assert desired.reasons["source"] == "requested"
    assert "source_unknown" not in desired.reasons
    assert state.source_release_pending is False


COOLING = _plant(
    HOUSE.replace("modes: [heat]}", "modes: [heat, cool]}").replace(
        "  circulation: {switch: switch.circulation_pump, overrun: 180}",
        "  circulation: {switch: switch.circulation_pump, overrun: 180, "
        "supply_temperature: sensor.supply}",
    )
)


def test_cooling_still_releases_on_an_unavailable_setpoint() -> None:
    warm = {"living": 25.0}

    def cooling(unavailable: tuple[str, ...] = ()) -> Observations:
        return heating(
            COOLING,
            unavailable=unavailable,
            mode=Mode.COOL,
            option="Cool",
            setpoint=18.0,
            temperatures=warm,
        )

    state = State()
    for at in (NOW - 1200.0, NOW - 600.0, NOW):
        state, desired, _ = step(COOLING, cooling(), state, at)
    assert desired.source_request is True, desired.reasons
    _, desired, _ = step(COOLING, cooling((SUPPLY,)), state, LOST)
    assert desired.source_request is False
    assert desired.reasons["source"] == "waiting for the source supply temperature"
    _, desired, _ = step(COOLING, cooling((SELECT,)), state, LOST)
    assert desired.source_request is True, "an unknown select is no condensation risk"


def test_a_mode_select_that_shows_the_other_mode_releases() -> None:
    state = running()
    _, desired, _ = step(PLANT, heating(option="Cool"), state, LOST)
    assert desired.source_request is False
    assert desired.outputs[REQUEST] == OFF


def test_a_mode_write_still_pending_releases() -> None:
    state = running()
    observations = heating(option="Cool")
    observations = replace(
        observations,
        outputs={**observations.outputs, SELECT: OptionState(None, LOST)},
        sent={SELECT: Sent(OptionTarget("Heat"), LOST - 1.0)},
    )
    _, desired, _ = step(PLANT, observations, state, LOST)
    assert desired.source_request is False


def test_a_request_seen_off_still_waits_its_minimum_off_time() -> None:
    state = running()
    released, desired, _ = step(PLANT, heating(health=False), state, LOST)
    assert desired.outputs[REQUEST] == OFF
    off = ("switch.living_valve", "switch.circulation_pump")
    seen_off = heating(on=off)
    seen_off = replace(
        seen_off,
        outputs={**seen_off.outputs, REQUEST: SwitchState(False, LOST + 1.0)},
    )
    state, desired, _ = step(PLANT, seen_off, released, LOST + 1.0)
    assert desired.source_request is False
    state, desired, _ = step(PLANT, seen_off, state, LOST + 5.0)
    assert desired.source_request is False
    assert desired.reasons["source"] == "held off for its minimum off time"
    assert any(hold.kind is HoldKind.MIN_OFF for hold in desired.holds)


def test_a_request_of_unknown_state_keeps_waiting_for_the_stop() -> None:
    state = running()
    released, desired, _ = step(PLANT, heating(health=False), state, LOST)
    assert desired.outputs[REQUEST] == OFF
    moving = heating()
    moving = replace(moving, outputs={**moving.outputs, REQUEST: SwitchState(None, LOST + 1.0)})
    state, desired, _ = step(PLANT, moving, released, LOST + RIDE_THROUGH + 2.0)
    assert desired.source_request is False


def test_a_withdrawn_release_records_no_start() -> None:
    state = running()
    released, desired, _ = step(PLANT, heating(health=False), state, LOST)
    assert desired.outputs[REQUEST] == OFF
    # The bridge never carried the release out, and the fault was gone after 2 s.
    back, desired, _ = step(PLANT, heating(), released, BACK + 20.0)
    assert desired.source_request is True
    assert desired.reasons["source"] == "requested"
    assert back.source_observed is True
    assert back.source_observed_changed == SINCE
    assert back.source_request is True


def test_a_release_on_evidence_stands_while_that_evidence_goes_missing() -> None:
    """The bridge loses Modbus, so health reports a fault and the OFF is refused, then dies."""
    for evidence, missing in (
        (heating(health=False), heating(health=None)),
        (heating(option="Cool"), heating(unavailable=(SELECT,))),
    ):
        state, desired, _ = step(PLANT, evidence, running(), LOST)
        assert desired.outputs[REQUEST] == OFF
        assert state.source_release_pending is True
        assert state.source_request_lost is False
        for at in (LOST + 60.0, LOST + 600.0):
            state, desired, _ = step(PLANT, missing, state, at)
            assert desired.source_request is False, "a cause gone missing has not cleared"
            assert desired.outputs[REQUEST] == OFF, "the OFF is still asked for"
            assert "source_unknown" not in desired.reasons
            assert state.source_release_pending is True

        # The evidence reads good again, the request still on: the release is withdrawn.
        state, desired, _ = step(PLANT, heating(), state, LOST + 660.0)
        assert desired.source_request is True
        assert desired.reasons["source"] == "requested"
        assert state.source_observed_changed == SINCE


def test_a_release_decided_after_a_lost_request_returns_is_a_decision() -> None:
    """The request comes back on after a long outage while health reports a fault."""
    state = running()
    for at in (LOST, LOST + 61.0, LOST + 90.0):
        state, _, _ = step(PLANT, heating(unavailable=BRIDGE, health=None), state, at)
    assert state.source_request_lost is True
    state, desired, _ = step(PLANT, heating(health=False), state, LOST + 120.0)
    assert desired.outputs[REQUEST] == OFF
    assert state.source_request_lost is False
    _, desired, _ = step(PLANT, heating(health=None), state, LOST + 130.0)
    assert desired.source_request is False, "the fault's release stands while health is missing"
