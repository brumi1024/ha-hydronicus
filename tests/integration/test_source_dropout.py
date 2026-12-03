"""A heat pump bridge that drops out for a moment stops nothing through the runtime."""

from __future__ import annotations

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from tests.integration.helpers import (
    Actuators,
    async_advance,
    async_call,
    async_import,
    async_set_options,
    set_temperature,
)
from tests.integration.test_review_regressions import PLANT

SOURCE = """name: Review
source:
  request: switch.source
  mode: {entity: select.hp_mode, heat: Heat, cool: Cool}
  min_on: 3600
  min_off: 600
  post_run: 0
  health_sensor: binary_sensor.link
  supply: {entity: number.supply, heat_temperature: 35}"""
BRIDGE = ("binary_sensor.link", "select.hp_mode", "number.supply")
CELSIUS = {"unit_of_measurement": "°C", "min": 16, "max": 50, "step": 1}
MODES = {"options": ["Heat", "Cool"]}


def report(hass: HomeAssistant) -> None:
    """The bridge reports a healthy heat pump in heating with its setpoint at 35 °C."""
    hass.states.async_set("binary_sensor.link", "on")
    hass.states.async_set("select.hp_mode", "Heat", MODES)
    hass.states.async_set("number.supply", "35", CELSIUS)


async def test_a_moment_of_unavailability_never_turns_the_request_off(
    hass: HomeAssistant, actuators: Actuators, freezer: FrozenDateTimeFactory
) -> None:
    for entity in ("switch.pump", "switch.valve", "switch.source"):
        hass.states.async_set(entity, "off")
    report(hass)
    set_temperature(hass, "sensor.room", 18.0)
    entry = await async_import(hass, PLANT.replace("name: Review", SOURCE))
    await async_set_options(hass, entry, armed=entry.runtime_data.plant.outputs(), control=True)
    await async_call(hass, "select", "select_option", entity_id="select.review_mode", option="heat")
    await async_call(hass, "climate", "set_hvac_mode", entity_id="climate.room", hvac_mode="heat")
    for _ in range(10):
        set_temperature(hass, "sensor.room", 18.0)
        await async_advance(hass, freezer, 20, step=10)
    assert hass.states.get("switch.source").state == "on"
    actuators.clear()

    for entity in BRIDGE:
        hass.states.async_set(entity, "unavailable")
    await hass.async_block_till_done()
    view = entry.runtime_data.view
    assert view.desired.source_request is True
    assert "binary_sensor.link" in view.desired.reasons["source_unknown"]
    await async_advance(hass, freezer, 2, step=1)
    report(hass)
    set_temperature(hass, "sensor.room", 18.0)
    await hass.async_block_till_done()
    await async_advance(hass, freezer, 20, step=10)

    assert [call.short for call in actuators.to("switch.source")] == []
    assert hass.states.get("switch.source").state == "on"
    assert entry.runtime_data.view.desired.reasons["source"] == "requested"
