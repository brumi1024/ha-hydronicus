"""Control equipment switched off while the house heats, and switched on again.

The switch keeps a live Plant running for a grace before its off sequence starts,
so an off and on in quick succession stops nothing: for the home heat pump every
stop is a cold restart. Every scenario also checks the invariants after every event.
"""

from __future__ import annotations

from custom_components.hydronicus.core.model import Mode
from custom_components.hydronicus.core.step import CONTROL_GRACE
from tests.sim.harness import Sim
from tests.sim.plants import (
    BASEMENT_CEILING,
    BEDROOM_CEILING,
    FLOOR_PUMP,
    HEAT_PUMP_CURVE,
    HEAT_PUMP_REQUEST,
    HEAT_PUMP_WATER_OUTLET,
    HOME_HEAT_PUMP,
    LIVING_CEILING,
    plant,
)

REACTION = 15.0
OPENING = 15.0
MIN_ON = 1500.0
WARM = 21.5
COLD = 19.5
CEILINGS = (BASEMENT_CEILING, BEDROOM_CEILING, LIVING_CEILING)


def _heating() -> Sim:
    """The house, live, with the heat pump heating the basement for a while."""
    sim = Sim(plant(HOME_HEAT_PUMP), mode=Mode.HEAT)
    for zone in ("bedroom_area", "living_area"):
        sim.set_zone_temperature(zone, WARM)
    sim.set_zone_temperature("basement", COLD)
    sim.start()
    sim.run_until_true(
        lambda: sim.is_on(HEAT_PUMP_REQUEST), OPENING + 3 * REACTION, "the heat pump heats"
    )
    sim.run_for(MIN_ON + 600.0)
    assert sim.is_on(HEAT_PUMP_REQUEST)
    return sim


def test_switching_control_equipment_off_and_straight_on_again_stops_nothing() -> None:
    sim = _heating()
    switched_off = sim.t

    sim.set_control(False)
    sim.run_for(3.0)
    sim.set_control(True)
    sim.always_for(
        lambda: sim.is_on(HEAT_PUMP_REQUEST) and sim.is_on(FLOOR_PUMP),
        MIN_ON,
        "the heat pump heats on through the off and on",
    )

    for entity in (HEAT_PUMP_REQUEST, FLOOR_PUMP, BASEMENT_CEILING):
        assert [on for t, on in sim.switched(entity) if t >= switched_off] == []
        assert [call for call in sim.calls_to(entity) if call.t >= switched_off] == []
    assert sim.state.live and sim.desired.reasons["source"] == "requested"


def test_control_equipment_left_off_stops_the_heat_pump_in_order_after_the_grace() -> None:
    sim = _heating()
    switched_off = sim.t

    sim.set_control(False)
    sim.always_for(
        lambda: sim.is_on(HEAT_PUMP_REQUEST) and sim.is_on(FLOOR_PUMP),
        CONTROL_GRACE - REACTION,
        "the heat pump heats on through the grace",
    )
    assert sim.desired.reasons["control"].startswith("switched off")
    sim.run_until_true(
        lambda: not sim.is_on(BASEMENT_CEILING),
        2 * REACTION + 600.0,
        "then the off sequence stops everything",
    )
    stops = [(t, entity) for t, entity, on in sim.world.switch_log if t >= switched_off and not on]
    assert [entity for _, entity in sorted(stops)] == [
        HEAT_PUMP_REQUEST,
        FLOOR_PUMP,
        BASEMENT_CEILING,
    ]
    assert stops[0][0] >= switched_off + CONTROL_GRACE
    sim.run_for(REACTION)
    assert not sim.state.live, "and the Plant is in Dry run"


def test_a_zone_that_calls_in_the_grace_starts_no_heat_pump() -> None:
    sim = Sim(plant(HOME_HEAT_PUMP), mode=Mode.HEAT)
    for zone in ("basement", "bedroom_area", "living_area"):
        sim.set_zone_temperature(zone, WARM)
    sim.start()
    sim.run_for(600.0)
    assert sim.state.live and sim.calls_to(HEAT_PUMP_REQUEST) == []

    sim.set_control(False)
    sim.run_for(5.0)
    sim.set_zone_temperature("basement", COLD)
    sim.run_until_true(
        lambda: sim.desired.reasons["source"] == "not started while Control equipment is off",
        OPENING + 2 * REACTION,
        "the basement's loop opens under the grace, but the heat pump waits",
    )
    assert sim.state.live and sim.is_on(BASEMENT_CEILING) and sim.is_on(FLOOR_PUMP)
    sim.always_for(
        lambda: not sim.is_on(HEAT_PUMP_REQUEST),
        CONTROL_GRACE + 600.0,
        "Control equipment is off, so nothing starts the heat pump",
    )
    assert sim.calls_to(HEAT_PUMP_REQUEST) == []
    assert not sim.state.live


def test_the_condensation_guard_still_stops_cooling_in_the_grace() -> None:
    sim = Sim(plant(HOME_HEAT_PUMP), mode=Mode.COOL)
    sim.seed_on(HEAT_PUMP_CURVE)
    for zone in ("basement", "bedroom_area", "living_area"):
        sim.set_zone_temperature(zone, 25.0)
        sim.set_zone_humidity(zone, 45.0)
    sim.set_sensor(HEAT_PUMP_WATER_OUTLET, 18.0)
    sim.start()
    sim.run_until_true(
        lambda: sim.is_on(HEAT_PUMP_REQUEST) and all(sim.is_on(valve) for valve in CEILINGS),
        OPENING + 6 * REACTION,
        "the ceilings cool with the heat pump",
    )
    sim.run_for(600.0)
    switched_off = sim.t

    sim.set_control(False)
    sim.run_for(5.0)
    # 18 °C water under a dew point of 16.7 °C and its margins: the guard must block.
    for zone in ("basement", "bedroom_area", "living_area"):
        sim.set_zone_humidity(zone, 60.0)
    sim.run_until_true(
        lambda: not any(sim.is_on(valve) for valve in CEILINGS),
        OPENING + 3 * REACTION,
        "the guard closes the ceilings in the grace as it does under control",
    )
    assert sim.t < switched_off + CONTROL_GRACE
    assert sim.desired.reasons["living_area.ceiling.guard"].startswith("condensation guard blocks")
    assert not sim.is_on(HEAT_PUMP_REQUEST), "the heat pump stops with them"
