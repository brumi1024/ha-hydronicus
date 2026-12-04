"""Going live from Dry run: a source found heating is taken over, anything else starts from rest.

A Dry run proposes instead of sending, so everything its State holds may be
fiction, and the outputs it finds on have a history Hydronicus does not know.
Going live therefore starts from rest: it stops what flows and waits the mode
dwell. On a heat pump that stop is a cold restart, so one case is taken over
instead, on what the outputs show alone: the source itself shows that it heats,
and a heating loop is ready with its pump running. Nothing else changes, and
cooling is never taken over.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from custom_components.hydronicus.core.model import Mode, Plant
from custom_components.hydronicus.core.step import (
    Observations,
    Sent,
    State,
    SwitchState,
    satisfies,
    step,
)

from .test_step import NOW, OFF, ON, _plant, observe, targets

# A heat pump with its mode select, and one heating loop on a switched pump.
HOUSE = """
hydronicus: 2
name: House
mode_dwell: 600
source:
  request: switch.hp
  mode: {entity: select.hp_mode, heat: Heat, cool: Cool}
  post_run: 0
  min_on: 1500
pumps:
  circulation: {switch: switch.circulation_pump, overrun: 180, supply_temperature: sensor.supply}
zones:
  living:
    temperature: [sensor.living]
    humidity: [sensor.living_rh]
    loops:
      ceiling:
        valves: [{entity: switch.living_valve, opening_time: 60}]
        pump: circulation
        modes: [heat]
"""
PLANT = _plant(HOUSE)
# The same house with a ceiling that also cools, so a mode dwell has something to keep apart.
COOLS = _plant(HOUSE.replace("modes: [heat]", "modes: [heat, cool]"))
REQUEST = "switch.hp"
SELECT = "select.hp_mode"
VALVE = "switch.living_valve"
PUMP = "switch.circulation_pump"
OUTPUTS = (VALVE, PUMP, REQUEST)
COLD = {"living": 20.0}
SINCE = NOW - 3600.0


def found(
    plant: Plant = PLANT,
    *,
    mode: Mode = Mode.HEAT,
    on: tuple[str, ...] = OUTPUTS,
    since: dict[str, float] | None = None,
    unavailable: tuple[str, ...] = (),
    option: str = "Heat",
    temperatures: dict[str, float] | None = None,
    armed: tuple[str, ...] | None = None,
    sent: dict[str, Sent] | None = None,
    readiness: dict[str, bool] | None = None,
) -> Observations:
    """What going live finds: by default the heat pump heating the calling zone for an hour."""
    return observe(
        plant,
        mode=mode,
        on=on,
        since=dict.fromkeys((*plant.outputs(),), SINCE) | (since or {}),
        unavailable=unavailable,
        option=option,
        temperatures=COLD if temperatures is None else temperatures,
        armed=armed,
        sent=sent,
        readiness=readiness,
    )


def dry_run(plant: Plant = PLANT, seen: Observations | None = None) -> State:
    """The State of a Plant that has sat in Dry run in front of ``seen``."""
    state = State()
    for at in (NOW - 1200.0, NOW - 600.0):
        state, _, _ = step(plant, replace(seen or found(plant), control=False), state, at)
    assert state.dry_run and not state.live
    return state


def from_rest(plant: Plant, observations: Observations, state: State | None = None) -> State:
    """Go live and check that the Plant starts from rest; return the next State."""
    state, desired, _ = step(plant, observations, state or dry_run(plant), NOW)
    assert state.live and not state.dry_run
    assert desired.mode is Mode.OFF
    assert desired.reasons["mode"].startswith("commissioning")
    assert not desired.source_request
    assert desired.outputs[REQUEST] == OFF
    return state


def test_going_live_takes_over_a_heat_pump_found_heating() -> None:
    observations = found()
    state, desired, _ = step(PLANT, observations, dry_run(), NOW)
    assert state.live and not state.dry_run and not state.commissioning
    assert desired.mode is Mode.HEAT and "mode" not in desired.reasons
    assert desired.source_request and desired.reasons["source"] == "requested"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]
    assert all(
        satisfies(observations.outputs[entity], target)
        for entity, target in desired.outputs.items()
    ), "a Plant found as Hydronicus would run it is sent nothing"
    assert state.source_observed_changed == SINCE, "its minimum on time counts from its real start"

    # A restart right after it finds the same Plant and decides the same.
    restored = State.from_dict(json.loads(json.dumps(state.to_dict())))
    assert step(PLANT, observations, restored, NOW + 1)[1].outputs == desired.outputs


def test_going_live_trusts_no_history_of_the_dry_run() -> None:
    # The Dry run proposed cooling and saw its proposals as followed.
    cooled = State(live=False, dry_run=True, mode=Mode.COOL, last_mode=Mode.COOL, flow_ended=NOW)
    state, desired, _ = step(PLANT, found(), cooled, NOW)
    assert desired.mode is Mode.HEAT and desired.source_request
    assert state.last_mode is Mode.HEAT


def test_a_heat_pump_taken_over_with_no_call_stops_in_order_after_its_minimum_on_time() -> None:
    warm = found(temperatures={"living": 22.0}, since={REQUEST: NOW - 600.0})
    state, desired, _ = step(PLANT, warm, dry_run(PLANT, warm), NOW)
    assert desired.mode is Mode.HEAT and desired.source_request
    assert desired.reasons["source"] == "held for its minimum on time"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]

    assert step(PLANT, warm, state, NOW + 899)[1].source_request
    state, desired, _ = step(PLANT, warm, state, NOW + 900)
    assert desired.mode is Mode.HEAT, "the release is a stop in heating, not a commissioning stop"
    assert desired.reasons["source"] == "released"
    assert targets(desired, *OUTPUTS) == [ON, ON, OFF], "the pump and its path outlast the request"


def test_going_live_with_the_request_unarmed_keeps_the_path_of_a_heat_pump_found_heating() -> None:
    unarmed = found(armed=(VALVE, PUMP, SELECT))
    state, desired, _ = step(PLANT, unarmed, dry_run(PLANT, unarmed), NOW)
    assert desired.mode is Mode.HEAT
    assert targets(desired, VALVE, PUMP) == [ON, ON], "nothing closes under a source it cannot stop"
    assert state.source_request, "the request it finds is the one it holds on to"

    # Arming the request then takes the heat pump over where it runs.
    state, desired, _ = step(PLANT, found(), state, NOW + 60)
    assert desired.source_request and desired.reasons["source"] == "requested"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"on": (VALVE, PUMP)}, id="the request is off"),
        pytest.param({"unavailable": (REQUEST,)}, id="the request is unavailable"),
        pytest.param({"option": "Cool"}, id="the mode select shows cooling"),
        pytest.param({"unavailable": (SELECT,)}, id="the mode select is unavailable"),
        pytest.param({"on": (PUMP, REQUEST)}, id="the valve is closed"),
        pytest.param({"since": {VALVE: NOW - 30.0}}, id="the valve is still opening"),
        pytest.param({"on": (VALVE, REQUEST)}, id="the pump is off"),
        pytest.param({"unavailable": (PUMP,)}, id="the pump is unavailable"),
        pytest.param({"sent": {PUMP: Sent(OFF, NOW - 1.0)}}, id="a call is still on its way"),
        pytest.param({"mode": Mode.OFF}, id="the Mode select asks for off"),
    ],
)
def test_going_live_starts_from_rest_unless_the_source_is_found_heating(
    changes: dict[str, object],
) -> None:
    from_rest(PLANT, found(**changes))  # type: ignore[arg-type]


def test_going_live_never_takes_over_a_heat_pump_found_cooling() -> None:
    cooling = found(COOLS, mode=Mode.COOL, option="Cool", temperatures={"living": 26.0})
    state = from_rest(COOLS, cooling, dry_run(COOLS, cooling))
    assert state.commissioning
    # Neither does a heat pump found heating while the Plant is asked to cool.
    from_rest(COOLS, found(COOLS, mode=Mode.COOL, temperatures={"living": 26.0}))


def test_where_a_loop_cools_the_heat_pump_must_have_heated_for_the_mode_dwell() -> None:
    _, desired, _ = step(COOLS, found(COOLS), dry_run(COOLS), NOW)
    assert desired.mode is Mode.HEAT and desired.source_request, "an hour of heating, dwell 600 s"

    # Cooling flow may have ended within the dwell: the old rule applies.
    from_rest(COOLS, found(COOLS, since={REQUEST: NOW - 599.0}))
    from_rest(COOLS, found(COOLS, since={SELECT: NOW - 599.0}))
    _, desired, _ = step(COOLS, found(COOLS, since={REQUEST: NOW - 600.0}), dry_run(COOLS), NOW)
    assert desired.source_request

    # A Plant that only heats has no other mode to wait for.
    _, desired, _ = step(PLANT, found(since={REQUEST: NOW - 1.0}), dry_run(), NOW)
    assert desired.source_request


def test_where_a_loop_cools_a_source_without_a_mode_select_starts_from_rest() -> None:
    select = "  mode: {entity: select.hp_mode, heat: Heat, cool: Cool}\n"
    cools = _plant(HOUSE.replace(select, "").replace("modes: [heat]", "modes: [heat, cool]"))
    from_rest(cools, found(cools))
    # Without a loop that cools, the request alone says that it heats.
    heats = _plant(HOUSE.replace(select, ""))
    assert step(heats, found(heats), dry_run(heats), NOW)[1].source_request


def test_a_mode_switch_in_the_wrong_state_starts_from_rest() -> None:
    plant = _plant(
        HOUSE.replace("  post_run: 0", "  mode_switches: {switch.backup: [heat]}\n  post_run: 0")
    )
    from_rest(plant, found(plant))
    following = found(plant, on=(*OUTPUTS, "switch.backup"))
    assert step(plant, following, dry_run(plant, following), NOW)[1].source_request


def test_a_loop_that_does_not_heat_is_no_path_for_a_source_found_heating() -> None:
    panel = "      panel: {valves: [switch.panel_valve], pump: circulation, modes: [cool]}\n"
    plant = _plant(HOUSE + panel)
    # Only the cooling panel is open under the pump: the heat pump heats into the wrong loop.
    from_rest(plant, found(plant, on=("switch.panel_valve", PUMP, REQUEST)))


def test_going_live_during_a_handover_keeps_a_heat_sink_open_under_the_source() -> None:
    handover = "  handover_sensor: binary_sensor.handover\n  heat_sink_loops: [living.ceiling]\n"
    plant = _plant(HOUSE.replace("  post_run: 0\n", handover + "  post_run: 0\n"))
    handed = found(plant, temperatures={"living": 22.0}, readiness={"binary_sensor.handover": True})
    state, desired, _ = step(plant, handed, dry_run(plant, handed), NOW)
    assert desired.mode is Mode.HEAT and desired.source_handover
    assert REQUEST not in desired.outputs, "its own controller runs the source"
    assert targets(desired, VALVE, PUMP) == [ON, ON], "which keeps the sink it was found with"
    assert state.source_request


def test_a_pump_whose_feedback_does_not_confirm_it_starts_from_rest() -> None:
    plant = _plant(HOUSE.replace("overrun: 180", "overrun: 180, flow_sensor: binary_sensor.flow"))
    for flow in (False, None):
        from_rest(plant, found(plant, readiness={"binary_sensor.flow": flow}))  # type: ignore[dict-item]
    from_rest(plant, found(plant))
    proved = found(plant, readiness={"binary_sensor.flow": True})
    assert step(plant, proved, dry_run(plant, proved), NOW)[1].source_request


def test_a_valve_its_readiness_sensor_confirms_needs_no_opening_time() -> None:
    plant = _plant(
        HOUSE.replace("opening_time: 60", "opening_time: 60, readiness: binary_sensor.open")
    )
    opened = found(plant, since={VALVE: NOW - 30.0}, readiness={"binary_sensor.open": True})
    assert step(plant, opened, dry_run(plant, opened), NOW)[1].source_request
    from_rest(plant, found(plant, since={VALVE: NOW - 30.0}))


def test_a_dry_run_proposal_never_rides_through_going_live() -> None:
    # The Dry run saw its own proposal, the request on, and the real one drops out as it ends.
    state = dry_run()
    assert state.known_outputs[REQUEST].value is True
    gone = found(unavailable=(REQUEST,), since={REQUEST: NOW - 10.0})
    state, desired, _ = step(PLANT, gone, state, NOW)
    assert "ride_through" not in desired.reasons, "what it knew of the request was a proposal"
    assert desired.mode is Mode.OFF and not desired.source_request
    assert REQUEST not in state.known_outputs

    # Live, the same dropout rides through as ever.
    live, _, _ = step(PLANT, found(), State(), NOW - 60.0)
    assert "ride_through" in step(PLANT, gone, live, NOW)[1].reasons


def test_a_plant_found_at_rest_still_counts_its_dwell_from_when_it_stopped() -> None:
    rested = found(on=(), since={PUMP: NOW - 100.0})
    state = from_rest(PLANT, rested, dry_run(PLANT, found()))
    assert step(PLANT, rested, state, NOW + 499)[1].mode is Mode.OFF
    assert step(PLANT, rested, state, NOW + 501)[1].mode is Mode.HEAT


def test_a_moving_valve_is_not_a_ready_path() -> None:
    moving = found()
    moving = replace(
        moving, outputs={**moving.outputs, VALVE: SwitchState(True, SINCE, moving=True)}
    )
    from_rest(PLANT, moving)
