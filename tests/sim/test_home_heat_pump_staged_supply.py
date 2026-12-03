"""The maintainer's house: a warm-up end lowers the heating supply in stages.

The Midea stops its compressor once its leaving water is 5 K over the setpoint
(its dT1SH) and restarts it no sooner than about 6 minutes later, and every
restart risks the E8 water flow fault. A warm-up end that dropped the setpoint
from 38 to 30 °C at once stopped it about a minute after the write in 3 of 16
warm-up ends in the home's recorder. With a ``stop_band`` the decrease follows
the outlet down instead, one setpoint step inside the band.
"""

from __future__ import annotations

from custom_components.hydronicus.core.model import HeatingSupply, Mode
from custom_components.hydronicus.core.step import STAGE_LIMIT
from tests.sim.harness import Sim
from tests.sim.heat_pump import HeatPumpHouse, HeatPumpSettings
from tests.sim.plants import HEAT_PUMP_REQUEST, HEAT_PUMP_SETPOINT, HOME_HEAT_PUMP, plant

OUTLET = "sensor.midea_heat_pump_water_outlet"
STAGED = HOME_HEAT_PUMP.replace(
    "    step: 1\n  dhw:", f"    step: 1\n    stop_band: 5\n    outlet_sensor: {OUTLET}\n  dhw:"
)
MIDEA = HeatPumpSettings(stop_above=5.0, restart_delay=360.0)
FIXED = 30.0
WARM_UP = 38.0
WRITE_INTERVAL = 300.0


class StuckOutlet(HeatPumpHouse):
    """A house whose outlet reading sticks at ``stuck`` while it still reports."""

    stuck: float | None = None

    def _report(self) -> None:
        super()._report()
        if self.stuck is not None:
            self.sim.set_sensor(OUTLET, self.stuck)


def _warmed_up(
    staged: bool, house: type[HeatPumpHouse] = HeatPumpHouse
) -> tuple[Sim, HeatPumpHouse]:
    """An hour on a fixed 30 °C, then half an hour of a warm-up to 38 °C, still running."""
    sim = Sim(plant(STAGED if staged else HOME_HEAT_PUMP), mode=Mode.HEAT)
    heat_pump = house(sim, settings=MIDEA, outdoor=0.0, temperature=20.0, follow_setpoint=True)
    sim.world.seed_number(HEAT_PUMP_SETPOINT, FIXED)
    sim.start()
    sim.command_supply(strategy=HeatingSupply.FIXED, fixed=FIXED)
    heat_pump.run_for(3600.0)
    sim.command_supply(warm_up=True, warm_to=WARM_UP, warm_for=7200.0)
    heat_pump.run_for(1800.0)
    assert sim.world.number(HEAT_PUMP_SETPOINT) == WARM_UP
    assert heat_pump.compressor and sim.is_on(HEAT_PUMP_REQUEST)
    assert heat_pump.primary >= FIXED + MIDEA.stop_above, "the outlet trips the stop band"
    return sim, heat_pump


def _writes_after(sim: Sim, t: float) -> list[float]:
    return [call.target.value for call in sim.calls_to(HEAT_PUMP_SETPOINT) if call.t >= t]  # type: ignore[union-attr]


def test_a_warm_up_end_written_at_once_stops_the_compressor() -> None:
    sim, house = _warmed_up(staged=False)
    ended, stops = sim.t, len(house.metrics.compressor_runs)
    sim.command_supply(warm_up=False)
    house.run_for(120.0)
    assert _writes_after(sim, ended) == [FIXED]
    assert len(house.metrics.compressor_runs) == stops + 1, "the band stops it within a minute"
    assert house.stopped_at - ended <= 90.0


def test_a_warm_up_end_in_stages_keeps_the_compressor_running() -> None:
    sim, house = _warmed_up(staged=True)
    ended, stops = sim.t, len(house.metrics.compressor_runs)
    sim.command_supply(warm_up=False)
    reached: float | None = None
    for _ in range(int(2 * WRITE_INTERVAL / 30) + 2):
        house.run_for(30.0)
        assert house.compressor, "the setpoint never falls 5 K under the outlet"
        if reached is None and sim.world.number(HEAT_PUMP_SETPOINT) == FIXED:
            reached = sim.t - ended
    assert reached is not None and reached <= 2 * WRITE_INTERVAL + 60.0
    # Two writes in place of one: 33 °C, 4 K under the 36.4 °C outlet, then 30 °C
    # once it has followed, one write interval later.
    assert _writes_after(sim, ended) == [33.0, FIXED]
    house.run_for(1200.0)
    assert len(house.metrics.compressor_runs) == stops, "no stop in the next 20 minutes"
    assert all(on for _, on in sim.switched(HEAT_PUMP_REQUEST)), "the request never dropped"
    assert sim.state.heating_supply.staged_since is None


def test_an_outlet_that_does_not_fall_holds_the_setpoint_no_longer_than_the_stage_limit() -> None:
    sim, house = _warmed_up(staged=True, house=StuckOutlet)
    assert isinstance(house, StuckOutlet)
    house.stuck = 38.0
    ended = sim.t
    sim.command_supply(warm_up=False)
    house.run_for(STAGE_LIMIT - 60.0)
    assert sim.world.number(HEAT_PUMP_SETPOINT) == 34.0, "4 K under the outlet it reads"
    house.run_for(WRITE_INTERVAL + 120.0)
    assert sim.world.number(HEAT_PUMP_SETPOINT) == FIXED
    assert _writes_after(sim, ended) == [34.0, FIXED]
    assert all(on for _, on in sim.switched(HEAT_PUMP_REQUEST)), "the request never dropped"
