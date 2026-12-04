"""A handover told to stop: the source's own controller runs it, so its heat sink stays open.

Hydronicus sends a handed-over source nothing, so neither the Mode select nor
Control equipment can stop it. A pump the source drives runs as long as the
source does, and only an open heat sink keeps its flow; invariant 3 holds
because that sink stays open whatever Hydronicus is told.
"""

from __future__ import annotations

import pytest

from custom_components.hydronicus.core.model import Mode
from tests.sim.harness import Sim
from tests.sim.plants import plant

REQUEST = "switch.boiler"
HANDOVER = "binary_sensor.handover"
FLOOR = "switch.floor_valve"
CEILING = "switch.ceiling_valve"
COLD = 18.0
OPENING = 30.0
REACTION = 15.0

HANDED_OVER = """
hydronicus: 2
name: Handed over
mode_dwell: 300
frost_protection: null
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
    humidity: [sensor.humidity]
    loops:
      floor: {valves: [{entity: switch.floor_valve, opening_time: 30}], pump: circulator}
      ceiling:
        valves: [{entity: switch.ceiling_valve, opening_time: 30}]
        pump: circulator
        modes: [heat, cool]
        surface_temperature: sensor.ceiling_surface
"""


def _heating() -> Sim:
    sim = Sim(plant(HANDED_OVER), mode=Mode.HEAT)
    sim.set_sensor("sensor.ceiling_surface", 22.0)
    sim.set_zone_temperature("room", COLD)
    sim.start()
    sim.run_until_true(
        lambda: sim.is_on(REQUEST), 2 * OPENING + 3 * REACTION, "the cold room starts the source"
    )
    return sim


def _stop(sim: Sim, stop: str) -> None:
    if stop in ("mode", "both"):
        sim.set_mode(Mode.OFF)
    if stop in ("control", "both"):
        sim.set_control(False)


@pytest.mark.parametrize("bridge", [False, True], ids=["handover sensor", "bridge"])
@pytest.mark.parametrize("stop", ["mode", "control", "both"])
def test_a_handover_keeps_its_heat_sink_open_when_hydronicus_is_told_to_stop(
    stop: str, bridge: bool
) -> None:
    sim = _heating()
    if bridge:
        sim.handover(True)
    else:
        sim.set_contact(HANDOVER, True)
    sim.run_for(REACTION)
    _stop(sim, stop)
    sim.run_for(600.0)
    sim.always_for(
        lambda: sim.is_on(REQUEST) and sim.is_on(FLOOR),
        7200.0,
        "the heat sink stays open while the source's own controller heats",
    )
    assert sim.desired.reasons["source"] == "handed over: the source's own controller runs it"
    assert sim.desired.reasons["room.floor"] == "heat sink while the source runs by itself"
    assert not sim.is_on(CEILING), "only the heat sink takes the heat"

    sim.switch_elsewhere(REQUEST, False)
    sim.run_until_true(
        lambda: not sim.is_on(FLOOR),
        2 * REACTION,
        "a source seen off needs no heat sink",
    )
