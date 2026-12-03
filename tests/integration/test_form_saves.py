"""A form saved with nothing changed changes nothing: every setting it does not show stays.

On 2026-12-03 a Plant form save dropped the source's DHW, weather curve, warm-up,
mode switches, inhibit sensor, and compressor sensor, and their entities went
with them on the reload.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section

from tests.integration.helpers import (
    async_choose,
    async_import,
    async_submit,
    plant_entities,
    stored,
    zone_subentry_id,
)
from tests.integration.test_reconfigure import async_reconfigure, async_save

EVERY_SOURCE_SETTING = """
hydronicus: 2
name: Flat
source:
  name: Heat pump
  request: switch.heat_pump
  mode: {entity: select.heat_pump_mode, heat: Heat, cool: Cool}
  mode_switches: {switch.backup_heater: [heat]}
  weather_curve:
    switch: switch.heat_pump_curve
    curve_number: {entity: number.heat_pump_curve_number, minimum: 1, maximum: 9}
  warm_up: {temperature: 38, duration: 3600}
  post_run: 180
  min_on: 600
  min_off: 600
  running_sensor: binary_sensor.heat_pump_running
  start_threshold: 1
  health_sensor: binary_sensor.heat_pump_healthy
  write_interval: 60
  inhibit_sensor: binary_sensor.fireplace
  compressor_sensor: sensor.compressor_frequency
  dhw:
    switch: switch.heat_pump_dhw
    setpoint: number.heat_pump_dhw_setpoint
    step: 1
    max_boost: 3600
  supply:
    entity: number.heat_pump_supply
    step: 1
    outdoor_sensor: sensor.outdoor
    outdoor_damping: 10800
pumps:
  pump: {switch: switch.pump}
loops:
  towel_dryer: {valves: [switch.towel_valve], pump: pump, runs: with_source, weight: 0.5}
zones:
  flat:
    temperature: [sensor.flat]
    humidity: [sensor.flat_humidity]
    window_detection: {change: 0.8, within: 900, max_duration: 3600}
    response_check: false
    sensor_fallback: true
    thermostat: {digital: {heat_start_delta: 0.4}}
    loops:
      radiator: {valves: [switch.valve], pump: pump, modes: [heat, cool], weight: 2,
                 surface_temperature: sensor.radiator_surface}
"""


def _world(hass: HomeAssistant) -> None:
    for entity in (
        "switch.heat_pump",
        "switch.backup_heater",
        "switch.heat_pump_curve",
        "switch.heat_pump_dhw",
        "switch.pump",
        "switch.valve",
        "switch.towel_valve",
        "binary_sensor.heat_pump_running",
        "binary_sensor.heat_pump_healthy",
        "binary_sensor.fireplace",
    ):
        hass.states.async_set(entity, "off")
    hass.states.async_set("select.heat_pump_mode", "Heat", {"options": ["Heat", "Cool"]})
    number = {"unit_of_measurement": "°C", "min": 20, "max": 60, "step": 1}
    hass.states.async_set("number.heat_pump_supply", "35", number)
    hass.states.async_set("number.heat_pump_dhw_setpoint", "50", number)
    hass.states.async_set("number.heat_pump_curve_number", "3", {"min": 1, "max": 9, "step": 1})
    hass.states.async_set("sensor.compressor_frequency", "0", {"unit_of_measurement": "Hz"})
    hass.states.async_set("sensor.flat", "21", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.radiator_surface", "25", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.flat_humidity", "50", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.outdoor", "5", {"unit_of_measurement": "°C"})


def _shown(schema: Any) -> dict[str, Any]:
    """Return what a form shows, as the frontend sends it back when nothing is changed."""
    values: dict[str, Any] = {}
    for key, value in schema.schema.items():
        if isinstance(value, section):
            values[str(key)] = _shown(value.schema)
            continue
        description = getattr(key, "description", None)
        if isinstance(description, Mapping) and "suggested_value" in description:
            values[str(key)] = description["suggested_value"]
        elif callable(default := getattr(key, "default", None)):
            values[str(key)] = default()
    return values


async def _unchanged(hass: HomeAssistant, flow: Any, result: dict[str, Any]) -> dict[str, Any]:
    assert result["type"] is FlowResultType.FORM, result
    return await async_submit(flow, result, _shown(result["data_schema"]))


async def test_a_plant_form_saved_unchanged_keeps_every_source_setting(
    hass: HomeAssistant,
) -> None:
    _world(hass)
    entry = await async_import(hass, EVERY_SOURCE_SETTING)
    before, entities = stored(entry), plant_entities(hass, entry)
    plant_id = entry.runtime_data.plant.id
    for unique_id in ("dhw", "dhw_target", "weather_curve_number", "warm_up", "compressor_starts"):
        assert f"{plant_id}_{unique_id}" in entities, unique_id

    flow = hass.config_entries.flow
    result = await async_choose(flow, await async_reconfigure(hass, entry), "plant")
    result = await _unchanged(hass, flow, result)
    assert result["step_id"] == "source_mode", result.get("errors")
    result = await _unchanged(hass, flow, result)
    await async_save(hass, result)

    assert entry.state is ConfigEntryState.LOADED
    assert stored(entry) == before
    assert plant_entities(hass, entry) == entities
    for entity_id in entities.values():
        assert hass.states.get(entity_id) is not None, entity_id


async def test_pump_and_plant_loop_forms_saved_unchanged_keep_every_setting(
    hass: HomeAssistant,
) -> None:
    _world(hass)
    entry = await async_import(hass, EVERY_SOURCE_SETTING)
    before = stored(entry)
    flow = hass.config_entries.flow
    result = await async_choose(flow, await async_reconfigure(hass, entry), "pump_pick")
    result = await async_submit(flow, result, {"pump": "pump"})
    result = await _unchanged(hass, flow, result)
    assert result["step_id"] == "reconfigure", result.get("errors")
    result = await async_choose(flow, result, "plant_loop_pick")
    result = await async_submit(flow, result, {"loop": "towel_dryer"})
    result = await _unchanged(hass, flow, result)
    assert result["step_id"] == "reconfigure", result.get("errors")
    await async_save(hass, result)
    assert stored(entry) == before


async def test_zone_forms_saved_unchanged_keep_every_setting(hass: HomeAssistant) -> None:
    _world(hass)
    entry = await async_import(hass, EVERY_SOURCE_SETTING)
    before = stored(entry)
    manager = hass.config_entries.subentries
    result = await manager.async_init(
        (entry.entry_id, "zone"),
        context={"source": "reconfigure", "subentry_id": zone_subentry_id(entry, "flat")},
    )
    result = await _unchanged(hass, manager, result)
    assert result["step_id"] == "menu", result.get("errors")
    result = await async_choose(manager, result, "loop_pick")
    result = await async_submit(manager, result, {"loop": "radiator"})
    result = await _unchanged(hass, manager, result)
    assert result["step_id"] == "menu", result.get("errors")
    result = await async_choose(manager, result, "save")
    assert result["type"] is FlowResultType.ABORT, result
    await hass.async_block_till_done()
    assert stored(entry) == before
