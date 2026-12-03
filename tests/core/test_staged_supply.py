"""A heating decrease written in stages, so the source does not stop its compressor for it."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.hydronicus.core.heating_supply import HeatingSupplyState
from custom_components.hydronicus.core.model import (
    HeatingSupply,
    Mode,
    NumericTarget,
    Plant,
    SupplyControl,
)
from custom_components.hydronicus.core.plant_file import (
    PlantFileError,
    export_plant,
    read_plant_file,
)
from custom_components.hydronicus.core.step import (
    STAGE_LIMIT,
    STAGE_READING_MAX_AGE,
    NumericState,
    Observations,
    OptionState,
    Reading,
    Sent,
    State,
    SwitchState,
)
from custom_components.hydronicus.core.supply import staged_decrease

from .test_heating_supply import SUPPLY, heating
from .test_step import HEAT_PUMP, NOW, _plant, run

REQUEST = "switch.hp"
OUTLET = "sensor.outlet"
COMPRESSOR = "sensor.compressor"
BAND = f"stop_band: 5, outlet_sensor: {OUTLET}"


def plant(band: str = BAND, *, compressor: bool = True) -> Plant:
    """The heat pump Plant on a fixed 30 °C heating supply in whole degrees."""
    lines = [f"  compressor_sensor: {COMPRESSOR}"] if compressor else []
    lines.append(
        f"  supply: {{entity: {SUPPLY}, heat_temperature: 30, minimum: 16, maximum: 50, "
        f"step: 1{', ' + band if band else ''}}}"
    )
    return _plant(
        HEAT_PUMP.replace("request: switch.hp", "request: switch.hp\n" + "\n".join(lines))
    )


def running(
    value: Plant,
    *,
    setpoint: float | None = 38.0,
    outlet: float | None = 38.0,
    compressor: float | None = 40.0,
    reported: float = NOW,
    mode: Mode = Mode.HEAT,
    sent: dict[str, Sent] | None = None,
) -> Observations:
    """Zone c calls, the source is requested and shows ``setpoint``, the compressor runs."""
    observations = heating(value, curve=None, setpoint=setpoint, mode=mode, sent=sent)
    sensors = dict(observations.sensors)
    if outlet is not None:
        sensors[OUTLET] = Reading(outlet, reported)
    if compressor is not None:
        sensors[COMPRESSOR] = Reading(compressor, reported)
    outputs = {**observations.outputs, REQUEST: SwitchState(True, NOW - 600)}
    return replace(observations, outputs=outputs, sensors=sensors)


def state(**kwargs: object) -> State:
    """A heating State that requests the source and last proposed 38 °C."""
    supply: dict[str, object] = {
        "strategy": HeatingSupply.FIXED,
        "seen_setpoint": 38.0,
        "last_target": 38.0,
    }
    return State(
        live=True,
        mode=Mode.HEAT,
        source_request=True,
        heating_supply=HeatingSupplyState(**{**supply, **kwargs}),  # type: ignore[arg-type]
    )


def warm_up_over() -> State:
    """A warm-up to 38 °C whose time has just run out."""
    return state(warm_until=NOW - 1, warm_to=38.0, fixed=30.0)


# The rule


@pytest.mark.parametrize(
    ("step", "outlet", "expected"),
    [
        (1.0, 38.0, 34.0),
        (1.0, 35.2, 32.0),
        (1.0, 33.0, 30.0),
        (1.0, 45.0, 38.0),
        (None, 35.2, 31.2),
        (0.5, 35.2, 31.0),
    ],
)
def test_a_decrease_stays_one_step_inside_the_stop_band_of_the_outlet(
    step: float | None, outlet: float, expected: float
) -> None:
    config = SupplyControl(SUPPLY, step=step, stop_band=5.0, outlet_sensor=OUTLET)
    assert staged_decrease(config, 30.0, 38.0, outlet) == pytest.approx(expected)
    assert staged_decrease(replace(config, stop_band=None), 30.0, 38.0, outlet) == 30.0


def test_a_warm_up_end_lowers_the_setpoint_in_stages_as_the_outlet_falls() -> None:
    value = plant()
    staged, desired, _ = run(value, running(value), warm_up_over())
    assert desired.outputs[SUPPLY] == NumericTarget(34.0, 0.5), "4 K under the 38 °C outlet"
    assert desired.reasons["source_supply"] == (
        "supply target 34.0 °C, lowered in stages to 30.0 °C while the outlet reads 38.0 °C"
    )
    assert desired.source_request
    assert staged.heating_supply.staged_since == NOW
    assert staged.heating_supply.last_target == 34.0, "its own stage landing is no adoption"
    assert not staged.heating_supply.warming

    later = NOW + 120
    observations = running(value, setpoint=34.0, outlet=35.2, reported=later)
    lower, desired, _ = run(value, observations, staged, later)
    assert desired.outputs[SUPPLY] == NumericTarget(32.0, 0.5)
    assert lower.heating_supply.staged_since == NOW, "one staged decrease, one start"
    assert lower.heating_supply.strategy is HeatingSupply.FIXED
    assert lower.heating_supply.fixed == 30.0, "a stage is never adopted as a fixed temperature"

    end = NOW + 240
    observations = running(value, setpoint=32.0, outlet=33.0, reported=end)
    done, desired, _ = run(value, observations, lower, end)
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)
    assert desired.reasons["source_supply"] == "fixed supply target 30.0 °C"
    assert done.heating_supply.staged_since is None


def test_without_a_stop_band_the_decrease_is_written_at_once() -> None:
    value = plant("")
    _, desired, _ = run(value, running(value), warm_up_over())
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)


def test_a_stage_never_rises_above_the_setpoint_shown_or_last_proposed() -> None:
    value = plant()
    shown = state(fixed=30.0, seen_setpoint=33.0)
    _, desired, _ = run(value, running(value, setpoint=33.0, outlet=40.0), shown)
    assert desired.outputs[SUPPLY] == NumericTarget(33.0, 0.5)
    pending = state(fixed=30.0, seen_setpoint=34.0, last_target=32.0, staged_since=NOW - 60)
    _, desired, _ = run(value, running(value, setpoint=34.0, outlet=37.5), pending)
    assert desired.outputs[SUPPLY] == NumericTarget(32.0, 0.5), "never back up toward 34"


def test_an_increase_is_never_staged() -> None:
    value = plant()
    cold = state(fixed=30.0, seen_setpoint=26.0, last_target=26.0)
    _, desired, _ = run(value, running(value, setpoint=26.0, outlet=26.0), cold)
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)


def test_a_stage_under_way_is_confirmed_and_keeps_the_request() -> None:
    value = plant()
    sent = {SUPPLY: Sent(NumericTarget(34.0, 0.5), NOW - 2)}
    staged = state(fixed=30.0, last_target=34.0, staged_since=NOW - 60)
    _, desired, _ = run(value, running(value, setpoint=38.0, outlet=37.0, sent=sent), staged)
    assert desired.outputs[SUPPLY] == NumericTarget(33.0, 0.5)
    assert desired.source_request, "a stage on its way never releases a running source"
    _, desired, _ = run(value, running(value, setpoint=34.0, outlet=38.0), staged)
    assert desired.outputs[SUPPLY] == NumericTarget(34.0, 0.5)
    assert desired.source_request, "the stage it shows is the confirmed target"


# Its bound


def test_a_staged_decrease_reaches_its_target_at_its_time_limit() -> None:
    value = plant()
    since = NOW - STAGE_LIMIT + 60
    staged = state(fixed=30.0, last_target=34.0, staged_since=since)
    held, desired, due = run(value, running(value, setpoint=34.0, outlet=38.0), staged)
    assert desired.outputs[SUPPLY] == NumericTarget(34.0, 0.5)
    assert held.heating_supply.staged_since == since
    assert due is not None and due <= 60 + 1

    later = NOW + 60
    observations = running(value, setpoint=34.0, outlet=38.0, reported=later)
    done, desired, _ = run(value, observations, held, later)
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)
    assert done.heating_supply.staged_since is None
    assert desired.source_request

    again, desired, _ = run(value, running(value, setpoint=34.0, outlet=38.0), done, later + 30)
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5), "it does not start again"
    assert again.heating_supply.staged_since is None


def test_the_room_trim_holds_while_the_supply_is_lowered_in_stages() -> None:
    value = read_plant_file(
        HEAT_PUMP.replace(
            "request: switch.hp",
            "request: switch.hp\n"
            f"  compressor_sensor: {COMPRESSOR}\n"
            f"  supply: {{entity: {SUPPLY}, minimum: 16, maximum: 50, step: 1, "
            f"outdoor_sensor: sensor.outdoor, room_influence: {{zones: [c]}}, {BAND}}}",
        )
    )
    staged = state(
        strategy=HeatingSupply.CURVE, seen_setpoint=45.0, last_target=45.0, staged_since=NOW - 60
    )
    _, desired, _ = run(value, running(value, setpoint=45.0, outlet=45.0), staged)
    curve = desired.heating_curve
    assert curve is not None and curve.trim is not None
    assert curve.trim.held == "the heating supply is lowered in stages"
    assert desired.reasons["source_supply"].startswith(
        "supply target 41.0 °C, lowered in stages to 37.0 °C while the outlet reads 45.0 °C: curve"
    )


# Missing information writes the target


@pytest.mark.parametrize(
    "observations",
    [
        {"compressor": 0.0},
        {"compressor": None},
        {"outlet": None},
        {"outlet": float("nan")},
        {"reported": NOW - STAGE_READING_MAX_AGE},
        {"setpoint": None},
    ],
)
def test_missing_information_writes_the_target_and_keeps_the_source(
    observations: dict[str, float | None],
) -> None:
    value = plant()
    after, desired, _ = run(value, running(value, **observations), warm_up_over())  # type: ignore[arg-type]
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)
    assert desired.source_request
    assert after.heating_supply.staged_since is None
    assert OUTLET not in desired.blocking_sensors
    assert COMPRESSOR not in desired.blocking_sensors


# Cooling


def test_cooling_is_never_staged() -> None:
    value = plant()
    cool = State(
        live=True,
        mode=Mode.COOL,
        last_mode=Mode.COOL,
        source_request=True,
        heating_supply=HeatingSupplyState(HeatingSupply.FIXED, last_target=30.0),
    )
    observations = running(value, setpoint=30.0, outlet=30.0, mode=Mode.COOL)
    observations = replace(
        observations,
        outputs={**observations.outputs, "select.hp": OptionState("Cool", NOW)},
        sensors={**observations.sensors, "sensor.a_rh": Reading(55, NOW)},
    )
    after, desired, _ = run(value, observations, cool)
    # 55 % at 26 °C is a dew point of 16.4 °C; 16.4 + 2 + 1 + 0.5 rounds up to 20.
    assert desired.outputs[SUPPLY] == NumericTarget(20.0, 0.5)
    assert desired.reasons["source_supply"] == "supply target 20.0 °C"
    assert after.heating_supply.staged_since is None


def test_a_setpoint_that_is_not_a_number_is_no_stage() -> None:
    value = plant()
    observations = running(value)
    observations = replace(
        observations, outputs={**observations.outputs, SUPPLY: SwitchState(None, NOW)}
    )
    _, desired, _ = run(value, observations, warm_up_over())
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)


# The plant file


def test_the_stop_band_round_trips_through_the_plant_file() -> None:
    value = plant()
    assert value.source is not None and value.source.supply is not None
    assert value.source.supply.stop_band == 5.0
    assert value.source.supply.outlet_sensor == OUTLET
    exported = export_plant(value)
    assert exported["source"]["supply"]["stop_band"] == 5
    assert exported["source"]["supply"]["outlet_sensor"] == OUTLET
    assert "stop_band" not in export_plant(plant(""))["source"]["supply"]


@pytest.mark.parametrize(
    ("band", "compressor", "path", "message"),
    [
        ("stop_band: 5", True, "source.supply.stop_band", "This needs an outlet_sensor."),
        (
            f"outlet_sensor: {OUTLET}",
            True,
            "source.supply.outlet_sensor",
            "This needs a stop_band.",
        ),
        (
            f"stop_band: 1, outlet_sensor: {OUTLET}",
            True,
            "source.supply.stop_band",
            "greater than 1",
        ),
        (f"stop_band: 21, outlet_sensor: {OUTLET}", True, "source.supply.stop_band", "at most 20"),
        (f"stop_band: 0, outlet_sensor: {OUTLET}", True, "source.supply.stop_band", "positive"),
        (BAND, False, "source.supply.stop_band", "compressor_sensor"),
    ],
)
def test_the_stop_band_needs_its_outlet_its_compressor_and_room_for_a_step(
    band: str, compressor: bool, path: str, message: str
) -> None:
    with pytest.raises(PlantFileError) as error:
        plant(band, compressor=compressor)
    assert error.value.path == path
    assert message in str(error.value)


def test_a_supply_without_a_step_keeps_one_kelvin_inside_the_band() -> None:
    config = SupplyControl(SUPPLY, stop_band=5.0, outlet_sensor=OUTLET)
    assert config.stage_margin == 1.0
    assert replace(config, step=0.5).stage_margin == 0.5


def test_a_setpoint_that_shows_no_value_is_no_stage() -> None:
    value = plant()
    observations = running(value)
    observations = replace(
        observations, outputs={**observations.outputs, SUPPLY: NumericState(None, NOW)}
    )
    _, desired, _ = run(value, observations, warm_up_over())
    assert desired.outputs[SUPPLY] == NumericTarget(30.0, 0.5)
