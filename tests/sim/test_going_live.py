"""Control equipment turned on over a heat pump that already heats.

A Plant in Dry run sends nothing, so whatever heats then was started elsewhere:
by the heat pump's own controller before the Plant was commissioned, or by hand.
Going live starts from rest, except over a source found heating, which it takes
over without a stop. Every scenario also checks the invariants after every event,
and the last test does so on random Plants found heating, with random traces after it.
"""

from __future__ import annotations

import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from custom_components.hydronicus.core.model import Loop, MinFlow, Mode, Plant
from custom_components.hydronicus.core.step import ON
from tests.sim.harness import Sim
from tests.sim.plants import (
    BASEMENT_CEILING,
    FLOOR_PUMP,
    HEAT_PUMP_MODE,
    HEAT_PUMP_REQUEST,
    HOME_HEAT_PUMP,
    LIVING_CEILING,
    REQUEST,
    SOURCE_MODE,
    SUPPLY,
    TOWEL_PUMP,
    plant,
    reference_plant,
)
from tests.sim.strategies import SETTLE, Trace, _may_seed, plants, traces
from tests.sim.test_properties import SIM

REACTION = 15.0
MIN_ON = 1500.0
WARM = 21.5
COLD = 19.5
# The home Plant keeps heating and cooling two hours apart, and its ceilings cool.
DWELL = 7200.0
HEATING_SINCE = DWELL + 3600.0


def _found_heating(
    home: Plant, *, since: float = HEATING_SINCE, armed: set[str] | None = None
) -> Sim:
    """The house in Dry run while its own controller runs the heat pump into the basement."""
    sim = Sim(home, mode=Mode.HEAT, control=False, armed=armed)
    for zone in ("bedroom_area", "living_area"):
        sim.set_zone_temperature(zone, WARM)
    sim.set_zone_temperature("basement", COLD)
    sim.seed_on(HEAT_PUMP_REQUEST, since)
    sim.seed_option(HEAT_PUMP_MODE, "Heat", since)
    sim.seed_running("basement.ceiling")
    sim.start()
    sim.run_for(600.0)
    assert sim.world.calls == [], "Dry run sends nothing"
    assert sim.is_on(HEAT_PUMP_REQUEST)
    return sim


def test_going_live_takes_over_the_heat_pump_found_heating_without_a_stop() -> None:
    sim = _found_heating(plant(HOME_HEAT_PUMP))

    sim.set_control(True)
    sim.always_for(
        lambda: sim.is_on(HEAT_PUMP_REQUEST) and sim.is_on(FLOOR_PUMP),
        MIN_ON + DWELL,
        "the heat pump heats on through going live and after it",
    )

    assert sim.state.live and sim.desired.mode is Mode.HEAT
    assert sim.desired.reasons["source"] == "requested"
    for entity in (HEAT_PUMP_REQUEST, FLOOR_PUMP, BASEMENT_CEILING):
        assert sim.switched(entity) == [], f"going live switches {entity} neither off nor on"
        assert sim.calls_to(entity) == []


def test_a_heat_pump_taken_over_is_released_in_order_once_its_zones_are_full() -> None:
    sim = _found_heating(plant(HOME_HEAT_PUMP))
    sim.set_control(True)
    sim.run_for(600.0)

    # Every zone is over its heat sink overshoot, so the request has nothing to run into.
    went_live = sim.t
    sim.set_zone_temperature("basement", WARM)
    released = sim.run_until_true(
        lambda: not sim.is_on(HEAT_PUMP_REQUEST), 2 * REACTION, "the heat pump is released"
    )
    assert sim.is_on(FLOOR_PUMP) and sim.is_on(BASEMENT_CEILING), "its pump and path outlast it"
    assert sim.desired.mode is Mode.HEAT, "a stop in heating, with no dwell before the next call"

    sim.run_until_true(lambda: not sim.is_on(BASEMENT_CEILING), 600.0, "the loop closes")
    stops = [(t, entity) for t, entity, on in sim.world.switch_log if t >= went_live and not on]
    assert [entity for _, entity in sorted(stops)] == [
        HEAT_PUMP_REQUEST,
        FLOOR_PUMP,
        BASEMENT_CEILING,
    ]
    assert released == stops[0][0]


def test_going_live_before_the_heat_pump_is_armed_leaves_its_pump_and_path_running() -> None:
    home = plant(HOME_HEAT_PUMP)
    sim = _found_heating(home, armed=set(home.outputs()) - {HEAT_PUMP_REQUEST})

    sim.set_control(True)
    sim.always_for(
        lambda: sim.is_on(FLOOR_PUMP) and sim.is_on(BASEMENT_CEILING),
        1800.0,
        "nothing closes under a heat pump Hydronicus may not stop",
    )

    sim.set_armed(home.outputs())
    sim.run_for(MIN_ON + DWELL)
    assert sim.switched(HEAT_PUMP_REQUEST) == [], "arming it then stops nothing either"
    assert sim.calls_to(HEAT_PUMP_REQUEST) == []
    assert sim.desired.reasons["source"] == "requested"


def test_a_heat_pump_that_has_heated_for_less_than_the_dwell_starts_from_rest() -> None:
    # The ceilings cool, and an hour of heating does not rule out cooling flow within the dwell.
    sim = _found_heating(plant(HOME_HEAT_PUMP), since=3600.0)

    sim.set_control(True)
    stopped = sim.run_until_true(
        lambda: not sim.is_on(HEAT_PUMP_REQUEST) and not sim.is_on(FLOOR_PUMP),
        2 * REACTION,
        "going live stops what it finds",
    )
    assert sim.desired.reasons["mode"].startswith("commissioning")
    sim.always_for(
        lambda: not sim.is_on(HEAT_PUMP_REQUEST), DWELL - 2 * REACTION, "it waits a whole dwell"
    )
    sim.run_until_true(
        lambda: sim.is_on(HEAT_PUMP_REQUEST), 6 * REACTION, "and then heats the basement again"
    )
    assert sim.t >= stopped + DWELL


def test_a_takeover_keeps_the_min_flow_path_and_a_later_change_to_cooling_waits_its_dwell() -> None:
    """The reference plant: the heat pump's own circulator needs a path, and its ceilings cool."""
    reference = reference_plant()
    sim = Sim(reference, mode=Mode.HEAT, control=False)
    for zone in ("basement", "bedroom_area"):
        sim.set_zone_temperature(zone, WARM)
    sim.set_zone_temperature("living_area", COLD)
    sim.seed_on(REQUEST, 2 * reference.mode_dwell)
    sim.seed_option(SOURCE_MODE, "Heat", 2 * reference.mode_dwell)
    sim.seed_running("living_area.ceiling")
    sim.start()
    sim.run_for(300.0)

    sim.set_control(True)
    sim.always_for(
        lambda: sim.is_on(REQUEST) and sim.is_on(LIVING_CEILING),
        1800.0,
        "the heat pump heats on into the ceiling it was found heating",
    )
    assert sim.switched(REQUEST) == []
    assert sim.is_on(TOWEL_PUMP), "the towel dryer joins the source it now runs with"
    assert all(call.target == ON for call in sim.calls_to(LIVING_CEILING))

    # The season turns: heating stops in order, and cooling starts a dwell after its flow ended.
    sim.set_sensor(SUPPLY, 22.0)
    for zone in ("basement", "bedroom_area", "living_area"):
        sim.set_zone_temperature(zone, 26.0)
        sim.set_zone_humidity(zone, 50.0)
    sim.set_mode(Mode.COOL)
    sim.run_until_true(lambda: not sim.is_on(REQUEST), 600.0 + 2 * REACTION, "heating stops")
    sim.run_until_true(
        lambda: sim.desired.mode is Mode.COOL and sim.is_on(REQUEST),
        reference.mode_dwell + 1800.0,
        "the heat pump cools after the dwell",
    )
    assert sim.world.option(SOURCE_MODE) == "Cool"


# Random Plants found heating


def _heating_loop(generated: Plant, pump: str) -> Loop | None:
    return next((loop for loop in generated.pump_loops(pump) if Mode.HEAT in loop.modes), None)


def _may_be_found_heating(generated: Plant) -> bool:
    """A source can heat this Plant with no invariant broken before Hydronicus acts.

    A loop on a switched pump may be seeded running, every valveless loop on a
    source-driven pump heats, since it flows as soon as the source runs, and a
    source-driven pump that needs a path has a heating loop to be found open.
    """
    if generated.source is None or not any(
        _may_seed(generated, loop) for loop in generated.all_loops
    ):
        return False
    for pump in generated.pumps:
        if not pump.driven_by_source:
            continue
        loops = generated.pump_loops(pump.slug)
        if any(not loop.valves and Mode.HEAT not in loop.modes for loop in loops):
            return False
        if pump.min_flow is MinFlow.PATH and _heating_loop(generated, pump.slug) is None:
            return False
    return True


@st.composite
def _found_heating_cases(draw: st.DrawFn) -> tuple[Plant, Trace, tuple[str, ...], float]:
    generated = draw(plants().filter(_may_be_found_heating))
    seedable = [str(loop.ref) for loop in generated.all_loops if _may_seed(generated, loop)]
    running = tuple(draw(st.lists(st.sampled_from(seedable), min_size=1, unique=True)))
    return generated, draw(traces(generated)), running, draw(st.sampled_from([1.0, 300.0, 4000.0]))


@pytest.mark.filterwarnings(
    "ignore:It looks like `register_random`:hypothesis.errors.HypothesisWarning"
)
@SIM
@given(_found_heating_cases())
def test_the_invariants_hold_when_going_live_over_a_source_found_heating(
    case: tuple[Plant, Trace, tuple[str, ...], float],
) -> None:
    """A random Plant sits in Dry run over a source that heats it, goes live, and runs a trace.

    The source has heated for longer than the mode dwell into the loops found
    running, so going live takes it over wherever the Plant lets it, and starts
    from rest where it does not, such as a Plant that cools with no mode select.
    The request is armed, so that Hydronicus answers for the source from then on.
    """
    generated, trace, running, live_at = case
    source = generated.source
    assert source is not None
    sim = Sim(generated, mode=Mode.HEAT, control=False, armed=trace.armed | {source.request})
    for entity, value in trace.sensors:
        sim.set_sensor(entity, value)
    for zone, state in trace.thermostats:
        sim.set_thermostat(zone, state)
    since = generated.mode_dwell + 3600.0
    sim.seed_on(source.request, since)
    if source.mode is not None:
        sim.seed_option(source.mode.entity, source.mode.heat, since)
    for switch in source.mode_switches:
        if Mode.HEAT in switch.modes:
            sim.seed_on(switch.entity, since)
    for ref in running:
        sim.seed_running(ref)
    for pump in generated.pumps:
        if pump.driven_by_source and pump.min_flow is MinFlow.PATH:
            path = _heating_loop(generated, pump.slug)
            assert path is not None
            for valve in path.valves:
                sim.seed_on(valve.entity)
    sim.start(label=Mode.HEAT)
    sim.run_until(live_at)
    assert sim.world.calls == []

    sim.set_control(True)
    sim.run_for(0.0)
    taken_over = sim.desired.mode is Mode.HEAT
    event("taken over" if taken_over else "from rest")
    if taken_over and sim.desired.source_request:
        # Only the usual rules release a source taken over, never going live itself.
        assert sim.calls_to(source.request) == []
    for t, happening in trace.events:
        sim.run_until(live_at + t)
        happening.apply(sim)
    sim.run_until(max(sim.t, live_at + trace.end) + 1.0)
    sim.settle(generated.mode_dwell + SETTLE)
