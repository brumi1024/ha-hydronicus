"""A defrost holds the end of demand, run through its scenario.

Every scenario also checks the invariants after every event.
"""

from __future__ import annotations

from typing import Final

from custom_components.hydronicus.core.model import Mode
from custom_components.hydronicus.core.step import DEFROST_HOLD
from tests.sim.harness import Sim
from tests.sim.plants import BOILER, plant

# Seconds for a change of observation to become a physical change.
REACTION: Final = 15.0
OPENING: Final = 180.0
# Longer than the zone's minimum on time and the pump's overrun together, and
# shorter than the defrost hold's cap.
SATISFIED: Final = 800.0

DEFROST: Final = "binary_sensor.boiler_defrost"
REQUEST: Final = "switch.boiler_request"
VALVE: Final = "switch.flat_radiator_valve"
PUMP: Final = "switch.circulator_pump"
TEXT: Final = BOILER.replace("min_on: 0}", f"min_on: 0, defrost_sensor: {DEFROST}}}")


def heated() -> Sim:
    sim = Sim(plant(TEXT), mode=Mode.HEAT)
    sim.set_zone_temperature("flat", 19.0)
    sim.start()
    sim.run_until_true(
        lambda: sim.flowing("flat.radiators") and sim.is_on(REQUEST),
        OPENING + 2 * REACTION,
        "the flat is heated",
    )
    return sim


def test_the_end_of_demand_waits_for_the_defrost_with_its_loop_open() -> None:
    sim = heated()
    sim.set_contact(DEFROST, True)
    sim.set_zone_temperature("flat", 23.0)
    sim.always_for(
        lambda: sim.is_on(REQUEST) and sim.is_on(VALVE) and sim.is_on(PUMP),
        SATISFIED,
        "the request, the pump, and the valve stay on through the defrost",
    )
    assert sim.desired.reasons["source"] == "held while the source defrosts"

    sim.set_contact(DEFROST, False)
    sim.run_until_true(lambda: not sim.is_on(REQUEST), REACTION, "the defrost ends the hold")
    sim.run_until_true(
        lambda: not sim.is_on(VALVE), SATISFIED, "the stop sequence follows as usual"
    )
    sim.settle(600.0)


def test_a_defrost_sensor_stuck_on_holds_the_request_no_longer_than_its_cap() -> None:
    sim = heated()
    sim.set_contact(DEFROST, True)
    stuck = sim.t
    sim.set_zone_temperature("flat", 23.0)
    sim.run_until_true(
        lambda: "holds it no longer" in sim.desired.reasons["source"],
        DEFROST_HOLD + REACTION,
        "the cap ends the hold, and the status says so",
    )
    assert sim.t >= stuck + DEFROST_HOLD - REACTION
    sim.run_until_true(lambda: not sim.is_on(REQUEST), REACTION, "the request is released")
    sim.run_until_true(lambda: not sim.is_on(VALVE), SATISFIED, "and the loop closes")
    sim.settle(600.0)


def test_an_unavailable_defrost_sensor_holds_nothing() -> None:
    sim = heated()
    sim.set_contact(DEFROST, None)
    sim.set_zone_temperature("flat", 23.0)
    sim.run_until_true(
        lambda: not sim.is_on(REQUEST), SATISFIED, "the end of demand releases the request"
    )
    sim.settle(600.0)
