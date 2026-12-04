"""One pure evaluation: from configuration, observations, and state to the desired state.

``step()`` is the whole control policy. It reads a snapshot of what the runtime
observed, the State persisted by the previous evaluation, and the time, and
returns the next State, the desired state of every output, and the seconds until
the next evaluation is due. It never talks to Home Assistant; the runtime builds
``Observations`` from entity states, and the reconciler in ``reconcile`` drives
the outputs to the desired state.

The desired state already carries every hydraulic sequence: a valve stays open
while a pump that may still run needs it as its path, a pump stays on while the
source request may still be on and needs it, and the source is requested only
once its loops are ready and their pumps are observed running. The reconciler
therefore only orders the calls of one evaluation, retries, and counts failures.

Times are POSIX timestamps in seconds from the wall clock, the same clock that
stamps each observation. The clock may step backwards, so an observation can
carry a time later than ``now``; such an interval counts as not yet elapsed.
Readiness that was once observed is kept in State, so a backward step never
takes a ready loop away.

A decision never counts on a call having acted: a call sent less than
``CALL_TIMEOUT`` ago that no observation has confirmed may still act, so a pump
or the source it may start counts as possibly running, and one it may stop
counts as possibly stopped.

A valve, a switched pump, or the source request that goes unavailable for a
moment keeps its last known state for ``RIDE_THROUGH``, counted from when it
went unavailable: demand, paths, valve readiness, and the source request plan on
it as if nothing happened, and the evaluation is due again when the grace ends.
A device whose connection drops for a second, as a Shelly's does now and then,
would otherwise read as a valve that may have closed or a pump that may have
stopped, so every loop it serves loses its path and the source is released, and
a heat pump pays for that second with a compressor stop and a pump restart from
standstill. The reconciler sends an unavailable output nothing whatever the
plan, and the runtime's output memory keeps the ``since`` of an output that
returns showing what it showed before, so a valve that comes back open is still
ready. Past the grace the output is what it shows, unavailable, and every rule
that fails closed on it applies; a value it never showed, a valve still moving,
and a missing entity get no grace.

The grace trusts a pump that really stopped for up to a minute against a source
that may still run. That is shorter than the default post-run, through which a
source runs on its pumps after any release anyway, and a source keeps its own
protection against a lost flow: a heat pump's internal pump and flow switch, a
boiler's high limit.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from math import ceil, inf, isfinite
from typing import Any, Final

from .changeover import ChangeoverState, changeover
from .comfort import Away, ComfortTarget, ScheduleState, Setbacks, away_target, comfort_target
from .demand import (
    AreaSensors,
    DemandState,
    DetectedWindow,
    DigitalThermostatState,
    ExternalThermostatState,
    Reading,
    ThermostatState,
    aggregate,
    coldest_temperature,
    detect_window,
    fresh,
    frost_demand,
    unusable_sensors,
    worst_dew_point,
    zone_demand,
    zone_values,
)
from .dhw import DhwCommand, DhwResult, DhwSchedule, DhwState, dhw_step
from .heating_supply import (
    HeatingSupplyResult,
    HeatingSupplyState,
    SupplyCommand,
    clamp_fixed,
    heating_supply_step,
)
from .model import (
    FROST_CURVE_OUTDOOR,
    SETTING_ROLES,
    Demand,
    Desired,
    DigitalThermostat,
    Exercise,
    HeatingCurve,
    HeatingSupply,
    Hold,
    HoldKind,
    LearningMode,
    Loop,
    MinFlow,
    Mode,
    NumericTarget,
    OptionTarget,
    OutputTarget,
    Plant,
    Preset,
    Pump,
    RoomInfluence,
    RunKind,
    Source,
    SwitchTarget,
    Valve,
    Zone,
)
from .room_trim import RoomTrim, RoomTrimState, room_trim
from .supply import (
    DampedOutdoor,
    curve_temperature,
    outdoor_temperature,
    staged_decrease,
    supply_target,
    warm_weather,
)
from .thermal import RecoveryEstimate

__all__ = [
    "CALL_TIMEOUT",
    "CONDENSATION_MARGIN",
    "EXERCISE_GRACE",
    "GUARD_MIN_BLOCKED",
    "GUARD_REFERENCE_MAX_AGE",
    "GUARD_RELEASE",
    "HUMIDITY_RELEASE",
    "ROOM_TRIM_INTERVAL",
    "TICK",
    "AreaSensors",
    "DemandState",
    "DigitalThermostatState",
    "ExerciseState",
    "ExternalThermostatState",
    "GuardState",
    "NumericState",
    "Observations",
    "KnownOutput",
    "OptionState",
    "OutputState",
    "RIDE_THROUGH",
    "Reading",
    "Sent",
    "State",
    "SwitchState",
    "ThermostatState",
    "satisfies",
    "step",
    "value_of",
]

# The guard blocks a cooling loop below the worst-case dew point plus this margin, in kelvin.
CONDENSATION_MARGIN: Final = 2.0
# A blocked guard releases only this far above the blocking threshold, in kelvin.
GUARD_RELEASE: Final = 1.0
# A blocked guard releases only after it has blocked this long, in seconds.
GUARD_MIN_BLOCKED: Final = 300.0
# A humidity cutoff releases only this far below its limit, in percentage points.
HUMIDITY_RELEASE: Final = 5.0
# A condensation reference is stale this long after its last report, in seconds.
# Supply and surface temperatures fall fast once cooling starts, so a reference
# must be fresher than a room reading.
GUARD_REFERENCE_MAX_AGE: Final = 1800.0
# How long the runtime waits for one service call; one sent longer ago has acted or never will.
CALL_TIMEOUT: Final = 10.0
# Seconds after a deadline at which the next evaluation runs, so that it finds it passed.
TICK: Final = 0.001
# How long a valve, a switched pump, or the source request that went unavailable
# keeps its last known state, in seconds.
# Long enough for a device's connection to drop and return, which takes a second
# or two for a Shelly and up to a minute for a Wi-Fi roam or an integration's
# reconnect, and short against every timer it could mislead: a valve's opening
# time and a pump's overrun run for minutes, so a valve that really closed in it
# leaves its pump against a shut loop no longer than an overrun does, and the
# source's minimum on time runs for ten.
RIDE_THROUGH: Final = 60.0
# The longest a defrost holds a release of the source request, in seconds, counted
# from when the source's defrost sensor turned on. Three times the longest defrost
# measured on a Midea air-to-water heat pump, five minutes, so a long defrost ends
# well within it and only a sensor stuck on reaches it.
DEFROST_HOLD: Final = 900.0
# How far, in steps of the setpoint's resolution, a heating target must move
# from the last one Hydronicus proposed before the proposal changes.
SETPOINT_HYSTERESIS: Final = 0.6
# A heating decrease written in stages, to keep the setpoint within the
# source's stop band of its leaving water, reaches its target at the latest
# this long after its first stage, in seconds: a source whose lowest output
# exceeds the load never lets its outlet fall, and its setpoint must not stay
# above the target for that.
STAGE_LIMIT: Final = 1800.0
# The outlet and the compressor readings a staged decrease follows are stale
# this long after their last report, in seconds; a staged decrease needs both.
STAGE_READING_MAX_AGE: Final = 300.0
# How often the room trim is stepped while it learns, in seconds, when nothing
# else asks for an evaluation sooner.
ROOM_TRIM_INTERVAL: Final = 600.0
# An exercise gives up this long after its valves' travel and opening time and its
# pump's run time: the reconciler's ``TRAVEL_GRACE``, which three calls to a valve
# that does not respond take before its Repair.
EXERCISE_GRACE: Final = 70.0
# How long Control equipment switched off keeps a live Plant running before its
# off sequence starts, in seconds. The Plant goes on as under control but starts
# no source, so switching it straight on again stops nothing: for a heat pump
# every stop is a cold restart. Anything else that turns control off, such as an
# invalid configuration, stops at once.
CONTROL_GRACE: Final = 60.0

ON: Final = SwitchTarget(True)
OFF: Final = SwitchTarget(False)


# Observations


@dataclass(frozen=True, slots=True)
class SwitchState:
    """A switch, valve, or binary sensor as observed."""

    # None while the entity is unavailable or unknown.
    on: bool | None
    # When the observed state last changed (``last_changed``), including a
    # change to or from unavailable, and from moving to arrived.
    since: float
    # The entity reports that it is still on its way to ``on``, as a valve entity
    # does while it is opening or closing. A moving valve does not show its
    # target yet and may pass flow either way.
    moving: bool = False


@dataclass(frozen=True, slots=True)
class OptionState:
    """A select as observed."""

    option: str | None
    since: float


@dataclass(frozen=True, slots=True)
class NumericState:
    """A numeric output observed in degrees Celsius."""

    value: float | None
    since: float


type OutputState = SwitchState | OptionState | NumericState


@dataclass(frozen=True, slots=True)
class Sent:
    """A call the reconciler sent that no observation has confirmed yet."""

    target: OutputTarget
    # When it was sent; it may act until ``CALL_TIMEOUT`` after that.
    at: float


@dataclass(frozen=True, slots=True)
class Observations:
    """One snapshot of everything ``step()`` reads, taken by the runtime."""

    # The Plant mode the mode select requests.
    mode: Mode
    # Control equipment: off while its switch is, and while a Plant being
    # replaced or an invalid configuration stops the outputs.
    control: bool
    # The output entities the owner has confirmed Hydronicus may command.
    armed: frozenset[str]
    # Control equipment is off by its switch alone, so a live Plant's off
    # sequence waits ``CONTROL_GRACE``.
    switched_off: bool = False
    # Every output of ``Plant.outputs()``; a missing entity counts as unavailable.
    outputs: Mapping[str, OutputState] = field(default_factory=dict)
    # Real outputs retained when the reconciler overlays simulated Dry run states.
    physical_outputs: Mapping[str, OutputState] | None = None
    # Every binary sensor the Plant reads: valve readiness sensors, condensation
    # switches, and windows; a missing one counts as unavailable.
    readiness: Mapping[str, SwitchState] = field(default_factory=dict)
    # Every numeric sensor the Plant reads: zone temperature and humidity,
    # explicit or named by an area, pump supply, and loop surface temperatures.
    sensors: Mapping[str, Reading] = field(default_factory=dict)
    # Each covered area's current sensors, resolved by the runtime on every evaluation.
    areas: Mapping[str, AreaSensors] = field(default_factory=dict)
    # Each zone's thermostat, by zone slug.
    thermostats: Mapping[str, ThermostatState] = field(default_factory=dict)
    # The reconciler's unconfirmed calls, by output entity; ``reconcile.step_view`` fills it.
    sent: Mapping[str, Sent] = field(default_factory=dict)
    # The current state and next transition of configured Home Assistant schedules.
    schedules: Mapping[str, ScheduleState] = field(default_factory=dict)
    # The owner's current setbacks of each scheduled zone, by zone slug; a zone
    # without one uses its configured setbacks.
    setbacks: Mapping[str, Setbacks] = field(default_factory=dict)
    # Optional predictions never authorize control; comfort policy checks consent,
    # confidence, expiry, and the owner's existing early-start bound.
    recovery: Mapping[str, RecoveryEstimate] = field(default_factory=dict)
    # The owner's last command to the source's DHW through Hydronicus's entities.
    dhw_command: DhwCommand | None = None
    # The owner's heating curve offset in K, or None for the configured one.
    curve_offset: float | None = None
    # The owner's last command to the heating supply through Hydronicus's entities.
    supply_command: SupplyCommand | None = None
    # The Plant is away, or None while it is not.
    away: Away | None = None
    # The DHW schedule helper now, and whether the disinfection cycle's window is
    # open; None while it has none or it is not known.
    dhw_schedule: DhwSchedule | None = None
    disinfect_window: bool | None = None
    # The Mode select asks for auto: the changeover chooses heat or cool, and
    # ``mode`` is only what applies when the Plant has no changeover.
    auto: bool = False


def satisfies(state: OutputState | None, target: OutputTarget) -> bool:
    """Whether an observed output shows a target."""
    match target, state:
        case SwitchTarget(on=on), SwitchState(on=observed, moving=moving):
            return observed is on and not moving
        case OptionTarget(option=option), OptionState(option=observed):
            return observed == option
        case NumericTarget(value=value, tolerance=tolerance), NumericState(value=observed):
            return (
                observed is not None and isfinite(observed) and abs(observed - value) <= tolerance
            )
        case _:
            return False


def value_of(state: OutputState) -> bool | str | float | None:
    """The observed value of an output, None while it is unavailable."""
    match state:
        case SwitchState(on=on):
            return on
        case OptionState(option=option):
            return option
        case NumericState(value=value):
            return value if value is not None and isfinite(value) else None


def _shown(observed: OutputState, value: bool | str | float, since: float) -> OutputState | None:
    """``observed`` showing ``value`` since ``since``, None when the kinds do not match."""
    match observed:
        case SwitchState() if isinstance(value, bool):
            return replace(observed, on=value, since=since)
        case OptionState() if isinstance(value, str):
            return replace(observed, option=value, since=since)
        case NumericState() if isinstance(value, int | float) and not isinstance(value, bool):
            return replace(observed, value=float(value), since=since)
        case _:
            return None


# State


@dataclass(frozen=True, slots=True)
class KnownOutput:
    """An output's last known value, since when it showed it, and when it was lost."""

    value: bool | str | float
    since: float
    # When the output was first seen unavailable after showing ``value``, None
    # while it shows it.
    lost: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "since": self.since, "lost": self.lost}

    @classmethod
    def from_dict(cls, data: object) -> KnownOutput | None:
        """The stored output, None unless it has a value and a since."""
        if not isinstance(data, Mapping):
            return None
        value, since = data.get("value"), data.get("since")
        if not isinstance(value, bool | str | int | float) or not isinstance(since, int | float):
            return None
        return cls(value, float(since), _optional_float(data.get("lost")))


def _ride_through(
    outputs: Mapping[str, OutputState],
    known: Mapping[str, KnownOutput],
    now: float,
    entities: frozenset[str],
) -> tuple[dict[str, OutputState], dict[str, KnownOutput], dict[str, float]]:
    """The outputs with each of ``entities`` unavailable for less than ``RIDE_THROUGH`` as
    last known.

    Return them, what is known of each output now, and when each grace ends.
    """
    shown, kept, ends = dict(outputs), {}, {}
    for entity, observed in outputs.items():
        if entity not in entities:
            continue
        moving = isinstance(observed, SwitchState) and observed.moving
        value = value_of(observed)
        if value is not None and not moving:
            kept[entity] = KnownOutput(value, observed.since)
        if value is not None or moving or (previous := known.get(entity)) is None:
            continue
        # Counted from the first evaluation that saw it gone, never from a later
        # ``since``, so an entity that keeps reporting a fresh time is not kept forever.
        lost = min(observed.since, now) if previous.lost is None else previous.lost
        if not previous.since <= lost <= now < lost + RIDE_THROUGH:
            continue
        if (last := _shown(observed, previous.value, previous.since)) is None:
            continue
        shown[entity] = last
        kept[entity] = replace(previous, lost=lost)
        ends[entity] = lost + RIDE_THROUGH
    return shown, kept, ends


@dataclass(frozen=True, slots=True)
class GuardState:
    """A cooling loop's condensation guard and when it last changed, for its minimum time."""

    blocked: bool
    since: float


@dataclass(frozen=True, slots=True)
class ExerciseState:
    """The exercise of one pump's idle switch or valves, see ``_Plan.exercise``."""

    pump: str
    # When the exercise began, from which it gives up.
    began: float
    # When the switched pump was first seen running in the exercise.
    started: float | None = None
    # The exercise is over and its pump, still possibly running, stops without overrun.
    done: bool = False


@dataclass(frozen=True, slots=True)
class State:
    """What ``step()`` carries from one evaluation to the next.

    The runtime persists it with ``to_dict`` after every evaluation that changes
    it and restores it with ``from_dict`` before the first evaluation, so a
    reload or restart continues every timer. The runtime reads only ``live``;
    the other fields belong to ``step()``.
    """

    # Outputs are commanded: Control equipment is on, or it was turned off and
    # the off-mode sequence has not finished. False is Dry run.
    live: bool = False
    # When the off sequence of a live Plant whose Control equipment is off
    # starts: ``CONTROL_GRACE`` after its switch turned off, at once for anything
    # else. None while Control equipment is on and in Dry run.
    off_sequence_at: float | None = None
    # Sequence history produced by a Dry run cannot authorize physical actuation.
    dry_run: bool = False
    # Handover stops actual flow and waits a whole dwell, even if Mode changes to off.
    commissioning: bool = False
    # Dry run proposals never set this physical history.
    physical_flow_seen: bool = False
    # The mode the outputs run in, ``Desired.mode``: during a changeover it stays
    # the old mode until the old mode's loops have stopped, and it is off during the dwell.
    mode: Mode = Mode.OFF
    # The last heat or cool mode that ran, which labels any flow; off before any ran.
    # An exercise sets no mode, see ``_Plan.exercise``.
    last_mode: Mode = Mode.OFF
    # Whether a loop could flow at the last evaluation, and when the last such
    # flow was seen to end; the opposite mode starts ``mode_dwell`` after that.
    # The flow of an exercise counts for neither.
    flowing: bool = False
    flow_ended: float | None = None
    # The last desired source request and when that decision changed, for diagnostics.
    source_request: bool = False
    source_changed: float | None = None
    # Observed request transitions own minimum cycle timers, never desired changes.
    source_observed: bool | None = None
    source_observed_changed: float | None = None
    # The request was released and has not been observed off since: the release
    # is not carried out yet, and ``_Plan.source_request`` withdraws it once its
    # cause clears.
    source_release_pending: bool = False
    # That release came from losing the request switch past its grace, not from a
    # decision on evidence, so missing information does not keep it standing.
    source_request_lost: bool = False
    # Whether a loop called for the source at the last evaluation, and when the
    # last call was seen to end, from which ``Source.hold_after_demand`` counts.
    source_demanding: bool = False
    source_demand_ended: float | None = None
    # Each zone's demand, by zone slug.
    demands: Mapping[str, DemandState] = field(default_factory=dict)
    # Each cooling loop's condensation guard, by ``str(LoopRef)``.
    guards: Mapping[str, GuardState] = field(default_factory=dict)
    # When each switched pump's overrun started, by pump slug.
    overruns: Mapping[str, float] = field(default_factory=dict)
    # Each valve observed ready, with the observed ``since`` it was ready at, so
    # it stays ready until its observed state changes.
    ready: Mapping[str, float] = field(default_factory=dict)
    # The valves and the source request that may have been on, whose closing or
    # post-run may still go on once they are observed off.
    winding: frozenset[str] = frozenset()
    # The zones whose demand an open window turns off, by slug.
    windows_open: frozenset[str] = frozenset()
    # What window detection carries for each zone that uses it, by slug.
    detected_windows: Mapping[str, DetectedWindow] = field(default_factory=dict)
    # The zones that frost protection heats, by zone slug, until they are warm again.
    frost: frozenset[str] = frozenset()
    # Since when each switched pump and valve has not been seen on, by entity, or
    # None while it is on; the clock of a new one starts when it is first seen.
    # Only what the outputs really show moves it, never a Dry run proposal.
    idle_since: Mapping[str, float | None] = field(default_factory=dict)
    # The exercise in progress, if any.
    exercise: ExerciseState | None = None
    # When the last exercise of each pump ended, by pump slug, so that one that
    # gave up or was only proposed in Dry run does not start again within the interval.
    exercise_ended: Mapping[str, float] = field(default_factory=dict)
    # The source's owned DHW settings and its boost.
    dhw: DhwState = DhwState()
    # The owner's heating supply choice.
    heating_supply: HeatingSupplyState = HeatingSupplyState()
    # The damped outdoor temperature of the heating curve, and whether the
    # heating limit keeps the source from heating.
    outdoor_damped: DampedOutdoor | None = None
    warm_weather: bool = False
    # The room trim's filtered error and learned part.
    room_trim: RoomTrimState = RoomTrimState()
    # Since when each zone has had no usable temperature, by zone slug.
    sensorless: Mapping[str, float] = field(default_factory=dict)
    # The automatic changeover's average and the mode it chose.
    changeover: ChangeoverState = ChangeoverState()
    # Each valve's, switched pump's, and the source request's last known value,
    # which it keeps for ``RIDE_THROUGH`` once it goes unavailable, by entity.
    known_outputs: Mapping[str, KnownOutput] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-friendly data that ``from_dict`` reads back."""
        return {
            "live": self.live,
            "off_sequence_at": self.off_sequence_at,
            "dry_run": self.dry_run,
            "commissioning": self.commissioning,
            "physical_flow_seen": self.physical_flow_seen,
            "mode": self.mode.value,
            "last_mode": self.last_mode.value,
            "flowing": self.flowing,
            "flow_ended": self.flow_ended,
            "source_request": self.source_request,
            "source_changed": self.source_changed,
            "source_observed": self.source_observed,
            "source_observed_changed": self.source_observed_changed,
            "source_release_pending": self.source_release_pending,
            "source_request_lost": self.source_request_lost,
            "source_demanding": self.source_demanding,
            "source_demand_ended": self.source_demand_ended,
            "demands": {
                slug: {
                    "mode": demand.mode.value,
                    "on": demand.on,
                    "since": demand.since,
                    "early_start_event": demand.early_start_event,
                }
                for slug, demand in self.demands.items()
            },
            "guards": {
                ref: {"blocked": guard.blocked, "since": guard.since}
                for ref, guard in self.guards.items()
            },
            "overruns": dict(self.overruns),
            "ready": dict(self.ready),
            "winding": sorted(self.winding),
            "windows_open": sorted(self.windows_open),
            "detected_windows": {
                slug: {
                    "mode": window.mode.value,
                    "samples": [list(sample) for sample in window.samples],
                    "since": window.since,
                    "extreme": window.extreme,
                    "extreme_at": window.extreme_at,
                }
                for slug, window in self.detected_windows.items()
            },
            "frost": sorted(self.frost),
            "idle_since": dict(self.idle_since),
            "exercise": None
            if self.exercise is None
            else {
                "pump": self.exercise.pump,
                "began": self.exercise.began,
                "started": self.exercise.started,
                "done": self.exercise.done,
            },
            "exercise_ended": dict(self.exercise_ended),
            "dhw": self.dhw.to_dict(),
            "heating_supply": self.heating_supply.to_dict(),
            "outdoor_damped": None
            if self.outdoor_damped is None
            else {"value": self.outdoor_damped.value, "at": self.outdoor_damped.at},
            "warm_weather": self.warm_weather,
            "room_trim": self.room_trim.to_dict(),
            "sensorless": dict(self.sensorless),
            "changeover": self.changeover.to_dict(),
            "known_outputs": {
                entity: known.to_dict() for entity, known in sorted(self.known_outputs.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> State:
        """Read persisted data; a missing key takes its initial value."""
        return cls(
            live=bool(data.get("live", False)),
            off_sequence_at=_optional_float(data.get("off_sequence_at")),
            dry_run=bool(data.get("dry_run", False)),
            commissioning=bool(data.get("commissioning", False)),
            physical_flow_seen=bool(data.get("physical_flow_seen", False)),
            mode=Mode(data.get("mode", Mode.OFF)),
            last_mode=Mode(data.get("last_mode", Mode.OFF)),
            flowing=bool(data.get("flowing", False)),
            flow_ended=_optional_float(data.get("flow_ended")),
            source_request=bool(data.get("source_request", False)),
            source_changed=_optional_float(data.get("source_changed")),
            source_observed=data.get("source_observed"),
            source_observed_changed=_optional_float(data.get("source_observed_changed")),
            source_release_pending=bool(data.get("source_release_pending", False)),
            source_request_lost=bool(data.get("source_request_lost", False)),
            source_demanding=bool(data.get("source_demanding", False)),
            source_demand_ended=_optional_float(data.get("source_demand_ended")),
            demands={
                slug: DemandState(
                    Mode(value["mode"]),
                    bool(value["on"]),
                    _optional_float(value["since"]),
                    _optional_float(value.get("early_start_event")),
                )
                for slug, value in data.get("demands", {}).items()
            },
            guards={
                ref: GuardState(bool(value["blocked"]), float(value["since"]))
                for ref, value in data.get("guards", {}).items()
            },
            overruns={slug: float(value) for slug, value in data.get("overruns", {}).items()},
            ready={entity: float(value) for entity, value in data.get("ready", {}).items()},
            winding=frozenset(str(entity) for entity in data.get("winding", ())),
            windows_open=frozenset(str(zone) for zone in data.get("windows_open", ())),
            detected_windows={
                slug: DetectedWindow(
                    Mode(value["mode"]),
                    tuple((float(at), float(reading)) for at, reading in value.get("samples", ())),
                    _optional_float(value.get("since")),
                    _optional_float(value.get("extreme")),
                    _optional_float(value.get("extreme_at")),
                )
                for slug, value in data.get("detected_windows", {}).items()
            },
            frost=frozenset(str(zone) for zone in data.get("frost", ())),
            idle_since={
                entity: _optional_float(value)
                for entity, value in data.get("idle_since", {}).items()
            },
            exercise=_exercise_state(data.get("exercise")),
            exercise_ended={
                slug: float(value) for slug, value in data.get("exercise_ended", {}).items()
            },
            dhw=DhwState.from_dict(data.get("dhw", {})),
            heating_supply=HeatingSupplyState.from_dict(data.get("heating_supply", {})),
            outdoor_damped=_damped_outdoor(data.get("outdoor_damped")),
            warm_weather=bool(data.get("warm_weather", False)),
            room_trim=RoomTrimState.from_dict(data.get("room_trim", {})),
            sensorless={slug: float(at) for slug, at in data.get("sensorless", {}).items()},
            changeover=ChangeoverState.from_dict(data.get("changeover", {})),
            known_outputs={
                str(entity): known
                for entity, value in data.get("known_outputs", {}).items()
                if (known := KnownOutput.from_dict(value)) is not None
            },
        )


def _damped_outdoor(value: Any) -> DampedOutdoor | None:
    if not isinstance(value, Mapping):
        return None
    return DampedOutdoor(float(value["value"]), float(value["at"]))


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


@dataclass(frozen=True, slots=True)
class _Check:
    """One condition of a condensation guard: whether it blocks, whether it releases, and why."""

    blocks: bool
    releases: bool
    reason: str
    # The condensation inputs it found unusable.
    unusable: tuple[str, ...] = ()


def _exercise_state(value: Any) -> ExerciseState | None:
    if value is None:
        return None
    return ExerciseState(
        str(value["pump"]),
        float(value["began"]),
        _optional_float(value["started"]),
        bool(value["done"]),
    )


# Evaluation


def _physical_flow_possible(plant: Plant, obs: Observations) -> bool:
    """Real requests and feedback can show flow; virtual proposals cannot."""
    outputs = obs.outputs if obs.physical_outputs is None else obs.physical_outputs
    entities = [pump.switch for pump in plant.pumps if pump.switch is not None]
    if plant.source is not None:
        entities.append(plant.source.request)
    for entity in entities:
        observed = outputs.get(entity)
        if not isinstance(observed, SwitchState) or observed.on is not False or observed.moving:
            return True
    feedback = [
        entity
        for pump in plant.pumps
        for entity in (pump.running_sensor, pump.flow_sensor)
        if entity is not None
    ]
    if plant.source is not None and plant.source.running_sensor is not None:
        feedback.append(plant.source.running_sensor)
    return any(
        (observed := obs.readiness.get(entity)) is None or observed.on is not False
        for entity in feedback
    )


def _found_heating(plant: Plant, obs: Observations, now: float) -> bool:
    """Whether the outputs show the source heating as Hydronicus itself would run it.

    Going live from Dry run then takes it over instead of starting from rest.
    Only what the outputs show now counts, and since when: the request on with
    no call on its way, the mode select and every switch that follows the mode
    in heating, and a heating loop that is ready with its pump seen running.
    Where a loop cools, the source also needs a mode select to show its mode,
    and must have heated for the mode dwell, so that no cooling flow can have
    ended within it. Cooling is never taken over.
    """
    source = plant.source
    if source is None or obs.mode is not Mode.HEAT or obs.sent:
        return False
    shows: list[tuple[str, OutputTarget]] = [(source.request, ON)]
    if source.mode is not None:
        shows.append((source.mode.entity, OptionTarget(source.mode.heat)))
    shows.extend(
        (switch.entity, SwitchTarget(Mode.HEAT in switch.modes)) for switch in source.mode_switches
    )
    if not all(satisfies(obs.outputs.get(entity), target) for entity, target in shows):
        return False
    if any(loop.cools for loop in plant.all_loops):
        if source.mode is None:
            return False
        heating_since = max(
            obs.outputs[entity].since for entity in (source.request, source.mode.entity)
        )
        if now < heating_since + plant.mode_dwell:
            return False
    return any(_carries_heat(plant, loop, obs, now) for loop in plant.all_loops)


def _carries_heat(plant: Plant, loop: Loop, obs: Observations, now: float) -> bool:
    """A heating loop found ready, with its pump seen running and confirmed by its feedback.

    Its valves have been open for their opening time or their readiness sensors
    confirm them, as ``_Evaluation.valve_ready`` asks of a State that knows nothing.
    """
    if Mode.HEAT not in loop.modes:
        return False
    for valve in loop.valves:
        observed = obs.outputs.get(valve.entity)
        if observed is None or not satisfies(observed, ON):
            return False
        confirmed = valve.readiness is not None and (
            (readiness := obs.readiness.get(valve.readiness)) is not None and readiness.on is True
        )
        if not confirmed and now < observed.since + valve.opening_time:
            return False
    pump = plant.pump(loop.pump)
    if pump.switch is not None and not satisfies(obs.outputs.get(pump.switch), ON):
        return False
    return all(
        (seen := obs.readiness.get(entity)) is not None and seen.on is True
        for entity in (pump.running_sensor, pump.flow_sensor)
        if entity is not None
    )


def _off_sequence_at(obs: Observations, state: State, now: float) -> float | None:
    """When the off sequence starts, while a live Plant's Control equipment is off.

    The switch alone waits ``CONTROL_GRACE`` from when it was first seen off.
    Anything else starts the sequence at once, and a sequence that has started
    never waits again, even once the switch is the only thing left keeping it off.
    """
    if obs.control or not state.live:
        return None
    if state.off_sequence_at is None:
        return now + CONTROL_GRACE if obs.switched_off else now
    return state.off_sequence_at if obs.switched_off else min(state.off_sequence_at, now)


def step(
    plant: Plant, observations: Observations, state: State, now: float
) -> tuple[State, Desired, float | None]:
    """Return the next State, the desired state, and the seconds until the next evaluation.

    The seconds are None when only a change of observation needs a new
    evaluation. Safe shutdown is this same evaluation with the Plant mode
    forced to off: with Control equipment off, a live Plant runs the off-mode
    sequence and then goes to Dry run, where it evaluates the requested mode
    against the proposed outputs.
    """
    auto = (
        changeover(plant.changeover, observations.sensors, now, state.changeover)
        if observations.auto and plant.changeover is not None
        else None
    )
    if auto is not None:
        observations = replace(observations, mode=auto.state.mode)
    next_state, desired, due = _Evaluation(plant, observations, state, now).run()
    if auto is None:
        return replace(next_state, changeover=state.changeover), desired, due
    if auto.due is not None and auto.due > now:
        due = auto.due - now + TICK if due is None else min(due, auto.due - now + TICK)
    return (
        replace(next_state, changeover=auto.state),
        replace(desired, reasons={**desired.reasons, "changeover": auto.reason}),
        due,
    )


_SUPPLY_REASONS: Final = {
    HeatingSupply.SOURCE_CURVE: "the source's own weather curve",
    HeatingSupply.FIXED: "a fixed supply temperature",
    HeatingSupply.CURVE: "Hydronicus's heating curve",
}


def warm_up_reason(result: HeatingSupplyResult) -> str:
    """The temperature a warm-up holds the heating supply at least at."""
    return f"warming up to {result.warm_up:g} °C"


class _Evaluation:
    """The stages of one ``step()``, with the caches and deadlines they share."""

    def __init__(self, plant: Plant, obs: Observations, state: State, now: float) -> None:
        # Control equipment switched off keeps a live Plant under control until
        # its off sequence starts, except that nothing starts the source.
        self.off_sequence_at = _off_sequence_at(obs, state, now)
        self.grace = self.off_sequence_at is not None and now < self.off_sequence_at
        if self.grace:
            obs = replace(obs, control=True)
        kept = {valve.entity for loop in plant.all_loops for valve in loop.valves}
        kept.update(pump.switch for pump in plant.pumps if pump.switch is not None)
        if plant.source is not None:
            kept.add(plant.source.request)
        going_live = obs.control and state.dry_run
        # What a Dry run knows of an output may be its own proposal, so none of
        # it rides through going live.
        outputs, self.known_outputs, riding = _ride_through(
            obs.outputs, {} if going_live else state.known_outputs, now, frozenset(kept)
        )
        obs = replace(obs, outputs=outputs)
        physical_flow_seen = state.physical_flow_seen or _physical_flow_possible(plant, obs)
        # A State that has never observed the source, such as one that a lost
        # store replaced, finds a running source as it is: its minimum on time
        # counts from the observed start. Going live from Dry run decides below.
        self.source_unknown = state.source_observed is None and not going_live
        if going_live:
            # Nothing a Dry run recorded can authorize actuation, and what flows
            # has a history it does not know, so going live starts from rest:
            # real flow stops, and the mode starts a whole dwell after it. One
            # case is certain from the outputs alone and is taken over instead,
            # since a stop is a cold restart for a heat pump: a source found
            # heating. Its mode, its request, and its minimum on time are then
            # what the outputs show, and every later decision is the usual one.
            heating = _found_heating(plant, obs, now)
            # An output observed off since before the dwell is already safe.
            # Otherwise its real flow must stop before a new dwell can begin.
            ends: list[float] = []
            physical = [pump.switch for pump in plant.pumps if pump.switch is not None]
            if plant.source is not None:
                physical.append(plant.source.request)
            feedback = [
                entity
                for pump in plant.pumps
                for entity in (pump.running_sensor, pump.flow_sensor)
                if entity is not None
            ]
            if plant.source is not None and plant.source.running_sensor is not None:
                feedback.append(plant.source.running_sensor)
            for entity in physical + feedback:
                observed = (
                    obs.outputs.get(entity) if entity in physical else obs.readiness.get(entity)
                )
                if (
                    not isinstance(observed, SwitchState)
                    or observed.on is not False
                    or observed.moving
                ):
                    break
                post_run = (
                    plant.source.post_run
                    if plant.source is not None and entity == plant.source.request
                    else 0.0
                )
                ends.append(observed.since + post_run)
            settled = len(ends) == len(physical) + len(feedback)
            state = replace(
                state,
                mode=Mode.HEAT if heating else Mode.OFF,
                last_mode=Mode.HEAT if heating else Mode.OFF,
                flowing=not settled,
                flow_ended=max(ends, default=now) if settled and physical_flow_seen else None,
                source_request=heating,
                source_changed=None,
                source_observed=None,
                source_observed_changed=None,
                source_release_pending=False,
                source_request_lost=False,
                exercise=None,
                overruns={},
                ready={},
                commissioning=physical_flow_seen and not heating,
                winding=(
                    frozenset((plant.source.request,))
                    if plant.source is not None and physical_flow_seen
                    else frozenset()
                ),
                dry_run=False,
            )
        self.plant, self.obs, self.state, self.now = plant, obs, state, now
        # The heating supply strategy, chosen once the outputs' mode is known.
        self.heating: HeatingSupplyResult | None = None
        # The zones that call for heat this evaluation, by slug.
        self.heat_calls: tuple[str, ...] = ()
        # The room trim, stepped once the heating supply strategy is known.
        self.trim: RoomTrim | None = None
        self.commissioning = state.commissioning
        self.physical_flow_seen = physical_flow_seen
        self.source_observed = None if plant.source is None else self.switch(plant.source.request)
        self.handover = (
            plant.source is not None
            and plant.source.handover_sensor is not None
            and self.feedback(plant.source.handover_sensor) is True
        )
        supply = None if plant.source is None else plant.source.supply
        self.outdoor = (
            None
            if supply is None
            else outdoor_temperature(supply, obs.sensors, now, state.outdoor_damped)
        )
        self.warm = supply is not None and warm_weather(supply, self.outdoor, state.warm_weather)
        self.inhibited = (
            f"another source supplies the zones: {plant.source.inhibit_sensor} is on"
            if plant.source is not None
            and plant.source.inhibit_sensor is not None
            and self.feedback(plant.source.inhibit_sensor) is True
            else None
        )
        self.source_observed_changed = state.source_observed_changed
        if (
            plant.source is not None
            and self.source_observed is not None
            and (
                (self.source_observed is True and self.source_observed_changed is None)
                or (
                    self.source_observed != state.source_observed
                    and (
                        state.source_observed is not None
                        or state.source_observed_changed is not None
                    )
                )
            )
        ):
            self.source_observed_changed = self.since(plant.source.request)
        self.deadlines: list[float] = sorted(riding.values())
        self.reasons: dict[str, str] = {}
        if self.grace:
            assert self.off_sequence_at is not None
            self.deadlines.append(self.off_sequence_at)
            self.reasons["control"] = (
                f"switched off: running on for {CONTROL_GRACE:g} s, "
                "then the off sequence; nothing starts the source"
            )
        if riding:
            self.reasons["ride_through"] = (
                f"{', '.join(sorted(riding))} unavailable, kept as last seen "
                f"for up to {RIDE_THROUGH:g} s"
            )
        # The timers holding objects as they are, by target and kind.
        self.holds: dict[tuple[str, HoldKind], Hold] = {}
        self.comfort: dict[str, ComfortTarget] = {}
        # Each zone's aggregated temperature, None while it has no usable reading.
        self.temperatures: dict[str, float | None] = {}
        # The zones whose demand an open window turns off now.
        self.windows_open: set[str] = set()
        self.detected_windows: dict[str, DetectedWindow] = {}
        # The zones that frost protection heats, which the demands stage finds.
        self.frost: list[str] = []
        # The zones that frost protection heated and that have no usable reading
        # now: they keep their latch, so a returning reading below the release
        # heats again, but nothing heats them while no reading says how cold they are.
        self.frost_latched: list[str] = []
        # Since when each zone without a usable temperature has had none, and the
        # zones a sensor fallback serves now.
        self.sensorless: dict[str, float] = {}
        self.sensor_fallbacks: list[str] = []
        # This evaluation's condensation guards, and since when each output is idle.
        self.guard_states: dict[str, GuardState] = {}
        self.idle_times: dict[str, float | None] = {}
        # By cooling loop, whether its checks against condensation release, which
        # is all an exercise needs, and the condensation inputs that are not usable.
        self.condensation_released: dict[str, bool] = {}
        self.unusable_inputs: dict[str, tuple[str, ...]] = {}
        self._ready: dict[Loop, bool] = {}
        self._pumps = {pump.slug: pump for pump in plant.pumps}
        self._loops_of: dict[str, list[Loop]] = {pump.slug: [] for pump in plant.pumps}
        for loop in plant.all_loops:
            self._loops_of[loop.pump].append(loop)

    # Time

    def reached(self, deadline: float) -> bool:
        """Whether ``deadline`` has passed; if not, the evaluation is due then."""
        if self.now >= deadline:
            return True
        self.deadlines.append(deadline)
        return False

    def hold(self, target: str, kind: HoldKind, until: float | None) -> None:
        """Record a timer that holds ``target`` as it is, keyed as in the reasons."""
        self.holds[(target, kind)] = Hold(target, kind, until)

    def held(self, target: str, kind: HoldKind, deadline: float) -> bool:
        """Whether ``deadline`` is still ahead; if so, it holds ``target`` until then."""
        if self.reached(deadline):
            return False
        self.hold(target, kind, deadline)
        return True

    # Outputs as observed, with the calls that may still act

    def switch(self, entity: str) -> bool | None:
        """Whether an output is observed on; None while it is unknown or still moving."""
        observed = self.obs.outputs.get(entity)
        if not isinstance(observed, SwitchState) or observed.moving:
            return None
        return observed.on

    def since(self, entity: str) -> float:
        observed = self.obs.outputs.get(entity)
        return self.now if observed is None else observed.since

    def pending(self, entity: str) -> OutputTarget | None:
        """The target of a call to ``entity`` that may still act."""
        sent = self.obs.sent.get(entity)
        if sent is None or satisfies(self.obs.outputs.get(entity), sent.target):
            return None
        return None if self.reached(sent.at + CALL_TIMEOUT) else sent.target

    def may_be_on(self, entity: str) -> bool:
        return self.switch(entity) is not False or self.pending(entity) == ON

    def surely_on(self, entity: str) -> bool:
        return self.switch(entity) is True and self.pending(entity) != OFF

    def usable(self, entity: str) -> bool:
        """Armed and available, so a call can reach it."""
        observed = self.obs.outputs.get(entity)
        return entity in self.obs.armed and observed is not None and value_of(observed) is not None

    # Valves and loops

    def valve_ready(self, valve: Valve) -> bool:
        """Observed open for its opening time, or confirmed by its readiness sensor."""
        entity = valve.entity
        if self.switch(entity) is not True or self.pending(entity) == OFF:
            return False
        since = self.since(entity)
        if self.state.ready.get(entity) == since:
            return True
        if valve.readiness is not None:
            readiness = self.obs.readiness.get(valve.readiness)
            if readiness is not None and readiness.on is True:
                return True
        return not self.held(entity, HoldKind.VALVE_OPENING, since + valve.opening_time)

    def ready_at(self, loop: Loop) -> float | None:
        """When a loop's valves are ready by their opening times, or None until all are open."""
        ends = [self.now]
        for valve in loop.valves:
            if self.valve_ready(valve):
                continue
            if self.switch(valve.entity) is not True or self.pending(valve.entity) == OFF:
                return None
            ends.append(self.since(valve.entity) + valve.opening_time)
        return max(ends)

    def winding_down(
        self, entity: str, duration: float, kind: HoldKind, target: str | None = None
    ) -> bool:
        """Observed off for less than ``duration`` after it may have been on.

        That is a valve still closing or the source in its post-run. Only an
        output that may have been on at the last evaluation counts, so outputs
        found off when the Plant starts are not taken for still running.
        """
        return (
            entity in self.state.winding
            and self.switch(entity) is False
            and self.held(target or entity, kind, self.since(entity) + duration)
        )

    def valve_may_pass(self, valve: Valve) -> bool:
        """Possibly passing flow: on, unknown, about to open, or still closing."""
        return self.may_be_on(valve.entity) or self.winding_down(
            valve.entity, valve.opening_time, HoldKind.VALVE_CLOSING
        )

    def ready(self, loop: Loop) -> bool:
        if loop not in self._ready:
            self._ready[loop] = all(self.valve_ready(valve) for valve in loop.valves)
        return self._ready[loop]

    def valve_preparation(self, valve: Valve) -> float:
        """Budget remaining configured travel without promising physical readiness."""
        if self.valve_ready(valve):
            return 0.0
        observed = self.obs.outputs.get(valve.entity)
        if (
            isinstance(observed, SwitchState)
            and observed.on is True
            and self.pending(valve.entity) != OFF
        ):
            return max(0.0, observed.since + valve.opening_time - self.now)
        return valve.opening_time

    def may_pass(self, loop: Loop) -> bool:
        return all(self.valve_may_pass(valve) for valve in loop.valves)

    def loops_of(self, pump: Pump) -> list[Loop]:
        return self._loops_of[pump.slug]

    # The source and pumps

    def source_may_run(self) -> bool:
        """The source may be requested or in its post-run, so its pumps may run."""
        source = self.plant.source
        if source is None:
            return False
        return (
            self.may_be_on(source.request)
            or self.winding_down(source.request, source.post_run, HoldKind.POST_RUN, "source")
            or (
                source.running_sensor is not None
                and self.feedback(source.running_sensor) is not False
            )
        )

    def feedback(self, entity: str) -> bool | None:
        observed = self.obs.readiness.get(entity)
        return None if observed is None else observed.on

    def source_health(self) -> bool | None:
        """The source's health sensor: True while it reads healthy or there is none,
        False while it reports a fault, and None while it is unavailable or unknown."""
        source = self.plant.source
        if source is None or source.health_sensor is None:
            return True
        return self.feedback(source.health_sensor)

    def source_fault(self) -> str | None:
        """Why the source's health sensor forbids a start, or None while it reads healthy."""
        source = self.plant.source
        health = self.source_health()
        if source is None or source.health_sensor is None or health is True:
            return None
        state = "reports a fault" if health is False else "is unavailable"
        return f"source health sensor {source.health_sensor} {state}"

    def source_without_path(self) -> bool:
        """The request is observed on while no loop may pass flow from a pump that may run.

        ``step()`` never requests the source so, and releases a request that finds
        itself so; the runtime reports it, since equipment or a person did it.
        Which mode the flow carries is invariant 5's concern, not this one's. A
        separator or a heat exchanger gives a source-driven pump its flow, not
        the source a sink, so only an open loop counts.
        """
        if self.plant.source is None or self.source_observed is not True or self.handover:
            return False
        return not any(
            self.may_pass(loop) and self.pump_may_run(self._pumps[loop.pump])
            for loop in self.plant.all_loops
        )

    def pump_feedback(self, pump: Pump) -> tuple[str, ...]:
        return tuple(
            entity for entity in (pump.running_sensor, pump.flow_sensor) if entity is not None
        )

    def pump_may_run(self, pump: Pump) -> bool:
        inferred = self.source_may_run() if pump.switch is None else self.may_be_on(pump.switch)
        return inferred or any(
            self.feedback(entity) is not False for entity in self.pump_feedback(pump)
        )

    def pump_confirmed(self, pump: Pump) -> bool:
        return all(self.feedback(entity) is True for entity in self.pump_feedback(pump))

    # The pipeline

    def run(self) -> tuple[State, Desired, float | None]:
        plant, obs, state, now = self.plant, self.obs, self.state, self.now
        demands, demand_states = self.demands()
        self.heat_calls = tuple(
            slug for slug, demand in demands.items() if demand.on and demand.mode is Mode.HEAT
        )
        guards = self.guards()
        self.guard_states = guards
        self.idle_times = self.idle_since()
        # The loops of an exercised pump carry only the exercise's flow, which sets
        # no mode and starts no dwell, but a change of mode still waits for it.
        exercised = None if state.exercise is None else state.exercise.pump
        may_flow = {
            loop: self.pump_may_run(self._pumps[loop.pump]) and self.may_pass(loop)
            for loop in plant.all_loops
        }
        exercise_flowing = any(may_flow[loop] for loop in may_flow if loop.pump == exercised)
        flowing = self.source_may_run() or any(
            may_flow[loop] for loop in may_flow if loop.pump != exercised
        )
        flow_ended = now if state.flowing and not flowing else state.flow_ended
        mode, leaving = self.mode(flowing, exercise_flowing, flow_ended)
        self.heating = self.heating_supply(mode)
        self.trim = self.room_trim(mode, demand_states)
        label = mode if mode is not Mode.OFF else state.last_mode
        active = mode is not Mode.OFF and not leaving
        # A mode the select changed keeps the source for its minimum on time, as the
        # end of demand does; Control equipment off stops it at once.
        winding_down = leaving and not self.forced_off

        blocked_by_guard = {loop: self.guard_blocks(loop, mode) for loop in plant.all_loops}
        if mode is not Mode.COOL:
            # A guard blocks only cooling; outside it, it only follows its reference.
            for key in [f"{ref}.guard" for ref in guards]:
                self.reasons.pop(key, None)
        # With the Mode select off, the Plant heats only for frost protection.
        plan_demands = (
            demands
            if obs.mode is not Mode.OFF
            else {slug: demand for slug, demand in demands.items() if slug in self.frost}
        )
        plan = _Plan(self, mode, label, active, winding_down, plan_demands, blocked_by_guard)
        outputs = plan.outputs()
        dhw = self.dhw()
        if dhw is not None:
            outputs.update(dhw.targets)
        number = None if plant.source is None else plant.source.curve_number
        if (
            number is not None
            and self.heating is not None
            and self.heating.curve_number is not None
            and not self.forced_off
            and not self.handover
        ):
            outputs[number.entity] = NumericTarget(self.heating.curve_number, 0.5)

        live = obs.control or (state.live and not self.finished())
        ready = {
            valve.entity: self.since(valve.entity)
            for loop in plant.all_loops
            for valve in loop.valves
            if self.valve_ready(valve)
        }
        winding = {
            valve.entity
            for loop in plant.all_loops
            for valve in loop.valves
            if self.valve_may_pass(valve)
        }
        if plant.source is not None and self.source_may_run():
            winding.add(plant.source.request)
        source_changed = now if plan.request != state.source_request else state.source_changed
        # While Hydronicus sends the request nothing, during a handover or while it
        # is unarmed, the request it holds on to is the one it finds, so arming or
        # a handback takes over from there without a stop.
        source_request = (
            self.source_observed is True
            if plant.source is not None and (self.handover or not self.usable(plant.source.request))
            else plan.request
        )
        release_pending = (
            plant.source is not None
            and not source_request
            and self.source_observed is not False
            and (state.source_request or state.source_release_pending)
        )
        # A release stays lost only while the request is unusable: once it is
        # usable again, a release the plan still makes is its own decision.
        request_lost = (
            release_pending
            and plant.source is not None
            and not self.usable(plant.source.request)
            and (state.source_request or state.source_request_lost)
        )
        next_state = State(
            live=live,
            off_sequence_at=self.off_sequence_at if live else None,
            dry_run=self.proposing,
            commissioning=self.commissioning,
            physical_flow_seen=self.physical_flow_seen,
            mode=mode,
            last_mode=plan.label,
            flowing=flowing,
            flow_ended=flow_ended,
            source_request=source_request,
            source_changed=source_changed,
            source_observed=self.source_observed,
            source_observed_changed=self.source_observed_changed,
            source_release_pending=release_pending,
            source_request_lost=request_lost,
            source_demanding=plan.calling,
            source_demand_ended=plan.demand_ended,
            demands=demand_states,
            guards=guards,
            overruns=plan.overruns,
            ready=ready,
            winding=frozenset(winding),
            windows_open=frozenset(self.windows_open),
            detected_windows=self.detected_windows,
            frost=frozenset(self.frost) | frozenset(self.frost_latched),
            idle_since=self.idle_times,
            exercise=plan.next_exercise,
            exercise_ended=plan.exercise_ended,
            dhw=state.dhw if dhw is None else dhw.state,
            heating_supply=state.heating_supply
            if self.heating is None
            else replace(
                self.heating.state,
                last_target=state.heating_supply.last_target
                if plan.heating_target is None
                else plan.heating_target,
                staged_since=plan.staged_since,
            ),
            outdoor_damped=state.outdoor_damped if self.outdoor is None else self.outdoor.damped,
            warm_weather=self.warm,
            room_trim=state.room_trim if self.trim is None else self.trim.state,
            sensorless=self.sensorless,
            known_outputs=self.known_outputs,
        )
        desired = Desired(
            outputs=outputs,
            source_request=plan.request,
            mode=mode,
            reasons=self.reasons,
            demands=demands,
            blocking_sensors=self.blocking_sensors(),
            blocking_condensation_inputs=self.unusable_inputs,
            frost_protection=tuple(self.frost),
            exercise=plan.exercising,
            comfort=self.comfort,
            holds=self.current_holds(mode),
            source_fault=self.source_fault(),
            source_without_path=self.source_without_path(),
            source_handover=self.handover,
            dhw=None if dhw is None else dhw.state,
            dhw_reason=None if dhw is None else dhw.reason,
            dhw_events=() if dhw is None else dhw.events,
            source_inhibited=self.inhibited,
            heating_curve=self.heating_curve(),
            heating_supply=self.heating,
            sensor_fallback=tuple(self.sensor_fallbacks),
        )
        later = [deadline for deadline in self.deadlines if deadline > now]
        due = min(later) - now + TICK if later else None
        return next_state, desired, due

    def curve_offset(self) -> float:
        """The heating curve's offset: the owner's, else the configured one."""
        source = self.plant.source
        if source is None or source.supply is None:
            return 0.0
        offset = self.obs.curve_offset
        return source.supply.offset if offset is None else offset

    def lead_errors(self, influence: RoomInfluence) -> dict[str, float]:
        """Each lead zone's heating target minus its temperature, where it has both."""
        return {
            slug: target - temperature
            for slug in influence.zones
            if (target := self.zone_target(slug)) is not None
            and (temperature := self.temperatures.get(slug)) is not None
        }

    def lead_zone(self, influence: RoomInfluence) -> tuple[str, float] | None:
        """The lead zone and its error, its heating target minus its temperature.

        The coldest lead zone below its target leads among those calling for
        heat, or among all of them while none calls; a zone without a target or
        a reading leads nothing.
        """
        errors = self.lead_errors(influence)
        if not errors:
            return None
        calling = {slug: error for slug, error in errors.items() if slug in self.heat_calls}
        return max((calling or errors).items(), key=lambda item: item[1])

    def room_trim(self, mode: Mode, demands: Mapping[str, DemandState]) -> RoomTrim | None:
        """Step the room trim from the lead zone, holding what it learned when it cannot act."""
        source = self.plant.source
        supply = None if source is None else source.supply
        influence = None if supply is None else supply.room_influence
        if supply is None or influence is None:
            return None
        lead = self.lead_zone(influence)
        slug, error = (None, None) if lead is None else lead
        # The lead zones are one witness of the curve: the longest of their
        # current calls counts, whichever of them leads now.
        calling = min(
            (
                self.now
                if (demand := demands.get(zone)) is None or demand.since is None
                else demand.since
                for zone in influence.zones
                if zone in self.heat_calls
            ),
            default=None,
        )
        command, applied = self.obs.supply_command, self.state.heating_supply.command_at
        reset = (
            command is not None and command.reset_trim and (applied is None or command.at > applied)
        )
        curve = self.curve_base(mode)
        held = (
            self.trim_held(mode)
            or ("the heating curve has no outdoor temperature" if curve is None else None)
            or (None if slug is None or not self.zone_away(slug) else "the lead zone is away")
        )
        lowest, highest = supply.lowest(Mode.HEAT), supply.maximum
        written = self.state.heating_supply.last_target
        if held is None and influence.learn_rate > 0:
            # A still room reports nothing new, yet that is when it teaches the
            # learned part most, so the trim asks for its own evaluations.
            self.deadlines.append(self.now + ROOM_TRIM_INTERVAL)
        return room_trim(
            influence,
            self.state.room_trim,
            self.now,
            slug,
            error,
            gap=supply.max_age,
            calling=calling,
            target=None if slug is None else self.zone_target(slug),
            errors=self.lead_errors(influence),
            delivered=None if written is None or curve is None else written - curve,
            held=held,
            headroom=(-inf, inf) if curve is None else (lowest - curve, highest - curve),
            reset=reset,
        )

    def curve_value(self) -> float | None:
        """Hydronicus's heating curve before any shift, None without an outdoor temperature."""
        source = self.plant.source
        if source is None or source.supply is None or self.outdoor is None:
            return None
        value = self.outdoor.value
        if value is None and self.frost:
            value = FROST_CURVE_OUTDOOR
        return None if value is None else curve_temperature(source.supply, value)

    def curve_base(self, mode: Mode) -> float | None:
        """The heating curve with the owner's offset, before the room trim, in heating."""
        curve = self.curve_value()
        return None if mode is not Mode.HEAT or curve is None else curve + self.curve_offset()

    def curve_terms(self) -> str:
        """The heating curve's sum for a reason: its value, the offset, and the room trim."""
        curve = self.curve_value()
        if curve is None:
            return ""
        terms = f": curve {curve:.1f} °C, offset {self.curve_offset():+.1f} K"
        trim = self.trim
        if trim is not None:
            terms += f", room trim {trim.total:+.1f} K (learned {trim.learned:+.1f} K)"
        return terms

    def trim_held(self, mode: Mode) -> str | None:
        """Why the heating curve cannot act on the room trim now, None while it can."""
        source, heating = self.plant.source, self.heating
        if (
            mode is not Mode.HEAT
            or heating is None
            or heating.strategy is not HeatingSupply.CURVE
            or source is None
            or source.supply is None
        ):
            return "the Plant does not heat on Hydronicus's heating curve"
        if not self.obs.control or source.supply.entity not in self.obs.armed:
            return "the heating supply setpoint is only proposed"
        if heating.warm_up is not None:
            return "a warm-up holds the heating supply"
        if heating.state.staged_since is not None:
            # The setpoint written in the meantime is above what the curve asks.
            return "the heating supply is lowered in stages"
        dhw = self.state.dhw
        if dhw.disinfect_started is not None or (
            dhw.boost_until is not None and dhw.boost_until > self.now
        ):
            return "hot water has the source"
        if self.handover or self.inhibited is not None or self.warm:
            return "the heating request is held off"
        away = self.obs.away
        if away is not None and (away.until is None or not self.reached(away.until)):
            # The curve is set for the rooms' comfort targets, so rooms held at
            # their away level, or on an early return, say nothing about it.
            return "the Plant is away"
        return None

    def zone_away(self, slug: str) -> bool:
        """Whether a zone holds its away level, by its preset or its schedule."""
        comfort = self.comfort.get(slug)
        if comfort is not None and comfort.schedule_level == "away":
            return True
        thermostat = self.obs.thermostats.get(slug)
        config = self.plant.zone(slug).thermostat
        return (
            isinstance(thermostat, DigitalThermostatState)
            and thermostat.preset is Preset.AWAY
            and isinstance(config, DigitalThermostat)
            and Preset.AWAY in config.presets_for(thermostat.hvac_mode)
        )

    def zone_target(self, slug: str) -> float | None:
        """A digital thermostat's heating target this evaluation, None without one."""
        comfort = self.comfort.get(slug)
        return None if comfort is None else comfort.target

    def zones_warm(self, zones: tuple[str, ...]) -> bool:
        """Every zone reads at least its heating target; one without both is not warm."""
        for slug in zones:
            target, temperature = self.zone_target(slug), self.temperatures.get(slug)
            if target is None or temperature is None or temperature < target:
                return False
        return True

    def warm_reason(self) -> str:
        source = self.plant.source
        assert source is not None and source.supply is not None and self.outdoor is not None
        assert self.outdoor.value is not None and source.supply.heating_limit is not None
        return (
            f"warm weather: {self.outdoor.value:.1f} °C outdoors, "
            f"heating limit {source.supply.heating_limit:.1f} °C"
        )

    def heating_curve(self) -> HeatingCurve | None:
        if self.outdoor is None:
            return None
        return HeatingCurve(
            outdoor=self.outdoor.value,
            fallback=self.outdoor.fallback,
            warm_weather=self.warm,
            offset=self.curve_offset(),
            room_shift=0.0 if self.trim is None else self.trim.total,
            curve=self.curve_value(),
            trim=self.trim,
        )

    def dhw(self) -> DhwResult | None:
        """The source's DHW: adopt what changed elsewhere, apply the owner's command, target."""
        source = self.plant.source
        if source is None or source.dhw is None:
            return None
        config = source.dhw
        # Changes are judged on what the outputs really show, never a Dry run proposal.
        physical = (
            self.obs.outputs if self.obs.physical_outputs is None else self.obs.physical_outputs
        )

        def ours(entity: str) -> bool:
            sent = self.obs.sent.get(entity)
            return sent is not None and satisfies(physical.get(entity), sent.target)

        switch = physical.get(config.switch) if config.switch is not None else None
        setpoint = physical.get(config.setpoint) if config.setpoint is not None else None
        return dhw_step(
            config,
            switch.on if isinstance(switch, SwitchState) and not switch.moving else None,
            setpoint.value
            if isinstance(setpoint, NumericState)
            and setpoint.value is not None
            and isfinite(setpoint.value)
            else None,
            ours,
            self.state.dhw,
            self.obs.dhw_command,
            self.now,
            self.reached,
            commands=not self.forced_off and not self.handover,
            schedule=self.obs.dhw_schedule,
            tank=None
            if config.disinfect is None
            else self.tank_temperature(config.disinfect.tank_temperature),
            window=self.obs.disinfect_window,
        )

    def heating_supply(self, mode: Mode) -> HeatingSupplyResult | None:
        """The heating supply strategy: adopt what changed elsewhere, apply the owner's command."""
        source = self.plant.source
        if source is None:
            return None
        # Changes are judged on what the outputs really show, never a Dry run proposal.
        physical = (
            self.obs.outputs if self.obs.physical_outputs is None else self.obs.physical_outputs
        )

        def ours(entity: str) -> bool:
            sent = self.obs.sent.get(entity)
            return sent is not None and satisfies(physical.get(entity), sent.target)

        def value(entity: str | None) -> float | None:
            observed = None if entity is None else physical.get(entity)
            if (
                isinstance(observed, NumericState)
                and observed.value is not None
                and isfinite(observed.value)
            ):
                return observed.value
            return None

        weather = source.weather_curve
        switch = physical.get(weather.switch) if weather is not None else None
        result = heating_supply_step(
            source,
            mode,
            switch.on if isinstance(switch, SwitchState) and not switch.moving else None,
            value(None if source.supply is None else source.supply.entity),
            ours,
            self.state.heating_supply,
            self.obs.supply_command,
            number=value(None if source.curve_number is None else source.curve_number.entity),
            cools=self.obs.mode is Mode.COOL,
            now=self.now,
            reached=self.reached,
            calling=self.heat_calls,
            warm=self.zones_warm,
        )
        if result is not None:
            self.reasons["heating_supply"] = _SUPPLY_REASONS[result.strategy]
            if result.warm_up is not None:
                self.reasons["warm_up"] = warm_up_reason(result)
        return result

    def fresh(self, entity: str, max_age: float) -> float | None:
        """A numeric sensor's finite value while it reported within ``max_age``, else None."""
        reading = self.obs.sensors.get(entity)
        if reading is None or reading.value is None or not isfinite(reading.value):
            return None
        if not isfinite(reading.updated) or self.reached(reading.updated + max_age):
            return None
        return reading.value

    def tank_temperature(self, entity: str) -> float | None:
        """The DHW tank's temperature while it reports, stale like a guard reference."""
        reading = self.obs.sensors.get(entity)
        if reading is None or reading.value is None or not isfinite(reading.value):
            return None
        return None if self.reached(reading.updated + GUARD_REFERENCE_MAX_AGE) else reading.value

    def current_holds(self, mode: Mode) -> tuple[Hold, ...]:
        """The holds in force, ordered by when they end; a guard holds only in cool."""
        holds = [
            hold
            for hold in self.holds.values()
            if (hold.until is None or hold.until > self.now)
            and (mode is Mode.COOL or hold.kind is not HoldKind.GUARD_MIN_BLOCKED)
        ]
        return tuple(
            sorted(holds, key=lambda hold: (hold.until is None, hold.until or 0.0, hold.target))
        )

    def demands(self) -> tuple[dict[str, Demand], dict[str, DemandState]]:
        """Stage 2: aggregate each zone's temperature, evaluate its thermostat, then its windows."""
        obs = self.obs
        demands: dict[str, Demand] = {}
        states: dict[str, DemandState] = {}
        for zone in self.plant.zones:
            values = zone_values(zone, obs.areas, obs.sensors, self.reached)
            temperature = None if values is None else aggregate(values, zone.aggregation)
            self.temperatures[zone.slug] = temperature
            config = zone.thermostat
            thermostat = obs.thermostats.get(zone.slug)
            previous = self.state.demands.get(zone.slug)
            schedule = (
                obs.schedules.get(config.schedule.entity)
                if isinstance(config, DigitalThermostat) and config.schedule is not None
                else None
            )
            if isinstance(config, DigitalThermostat) and isinstance(
                thermostat, DigitalThermostatState
            ):
                recovery = obs.recovery.get(zone.slug)
                if (
                    config.learning is LearningMode.ASSIST
                    and recovery is not None
                    and recovery.confidence
                    and recovery.seconds is not None
                    and isfinite(recovery.seconds)
                    and recovery.seconds > 0
                ):
                    # Episodes start at observed circulation. Valves prepare in
                    # parallel before that interval, through normal sequencing.
                    preparation = max(
                        (
                            self.valve_preparation(valve)
                            for loop in self.plant.zone_loops(zone.slug)
                            if thermostat.hvac_mode in loop.modes
                            for valve in loop.valves
                        ),
                        default=0.0,
                    )
                    recovery = replace(recovery, seconds=recovery.seconds + preparation)
                comfort = comfort_target(
                    config,
                    thermostat.hvac_mode,
                    thermostat.target,
                    thermostat.preset,
                    temperature,
                    schedule,
                    self.now,
                    self.reached,
                    None
                    if previous is None or previous.mode is not thermostat.hvac_mode
                    else previous.early_start_event,
                    recovery,
                    obs.setbacks.get(zone.slug),
                )
                if obs.away is not None:
                    comfort = (
                        away_target(
                            config,
                            thermostat.hvac_mode,
                            thermostat.target,
                            temperature,
                            obs.away,
                            self.plant.away,
                            self.now,
                            self.reached,
                            None
                            if previous is None or previous.mode is not thermostat.hvac_mode
                            else previous.early_start_event,
                        )
                        or comfort
                    )
                self.comfort[zone.slug] = comfort
            state, demand = zone_demand(
                zone,
                thermostat,
                temperature,
                previous,
                self.now,
                self.reached,
                schedule=schedule,
                comfort=self.comfort.get(zone.slug),
            )
            if demand.held_until is not None:
                self.hold(
                    zone.slug,
                    HoldKind.DEMAND_MIN_ON if demand.on else HoldKind.DEMAND_MIN_OFF,
                    demand.held_until,
                )
            if (fallback := self.sensor_fallback(zone, thermostat, temperature)) is not None:
                demand = fallback
            state, demand = self.window_inhibit(zone, state, demand)
            # Frost protection overrides the thermostat and an open window alike,
            # and leaves the thermostat's decision underneath as it is.
            frost = self.frost_protection(zone)
            if frost is not None:
                demand = frost
                self.frost.append(zone.slug)
            states[zone.slug], demands[zone.slug] = state, demand
            self.reasons[zone.slug] = f"{'demands' if demand.on else 'idle'}: {demand.reason}"
        return demands, states

    def sensor_fallback(
        self, zone: Zone, thermostat: ThermostatState | None, temperature: float | None
    ) -> Demand | None:
        """A sensor fallback's demand, which replaces the thermostat's, or None.

        It acts only once the zone has had no usable temperature for its ``after``,
        only while the zone's digital thermostat and the Plant heat, and heats
        for its ``duty`` of every ``period`` counted from then. The thermostat's
        own decision stays off underneath, so a returning reading starts afresh.
        """
        if temperature is not None:
            return None
        since = self.state.sensorless.get(zone.slug, self.now)
        if since > self.now:
            since = self.now
        self.sensorless[zone.slug] = since
        config = zone.sensor_fallback
        if (
            config is None
            or not isinstance(thermostat, DigitalThermostatState)
            or thermostat.hvac_mode is not Mode.HEAT
            or self.obs.mode is not Mode.HEAT
        ):
            return None
        start = since + config.after
        if not self.reached(start):
            return None
        self.sensor_fallbacks.append(zone.slug)
        phase = (self.now - start) % config.period
        on_for = config.duty * config.period
        on = phase < on_for
        self.reached(self.now - phase + (on_for if on else config.period))
        return Demand(
            Mode.HEAT,
            on,
            f"sensor fallback: heat {config.duty:.0%} of every "
            f"{config.period / 60:g} min without a usable temperature",
        )

    def window_inhibit(
        self, zone: Zone, state: DemandState, demand: Demand
    ) -> tuple[DemandState, Demand]:
        """Turn a zone's demand off while a window is open, after its thermostat decided.

        A window is open while a window sensor says so, or while window detection
        finds one from the zone's temperature. The thermostat's own decision goes
        on underneath, so its hysteresis and minimum times are the same when the
        window closes. A decision that is on then counts its minimum on time from
        the end of the inhibit, because the zone's valves have closed meanwhile,
        so it cannot end as soon as it resumes.
        """
        was_open = zone.slug in self.state.windows_open
        detected = self.detect_window(zone, demand.mode)
        if self.window_open(zone, was_open):
            self.windows_open.add(zone.slug)
            return state, Demand(demand.mode, False, "window open")
        if detected is not None:
            self.windows_open.add(zone.slug)
            return state, Demand(demand.mode, False, detected)
        if was_open and state.on:
            state = replace(state, since=self.now)
        return state, demand

    def detect_window(self, zone: Zone, mode: Mode) -> str | None:
        """Run a zone's window detection, and return its reason while it finds a window."""
        config = zone.window_detection
        if config is None:
            return None
        window, reason, until = detect_window(
            config,
            self.state.detected_windows.get(zone.slug),
            mode,
            self.temperatures.get(zone.slug),
            self.now,
            self.reached,
        )
        if window is not None:
            self.detected_windows[zone.slug] = window
        if until is not None:
            self.hold(zone.slug, HoldKind.WINDOW_DETECTED, until)
        return reason

    def window_open(self, zone: Zone, was_open: bool) -> bool:
        """Whether a zone's windows turn its demand off.

        They do once a window has read open for the open delay, and stop once
        every window has read closed for the close delay. An unavailable or
        unknown window reads closed, so a lost sensor never stops heating.
        """
        windows = [self.obs.readiness.get(entity) for entity in zone.windows]
        if not was_open:
            opening = [
                window.since + zone.window_open_delay
                for window in windows
                if window is not None and window.on is True
            ]
            if any(self.reached(end) for end in opening):
                return True
            if opening:
                self.hold(zone.slug, HoldKind.WINDOW_OPEN_DELAY, min(opening))
            return False
        if any(window is not None and window.on is True for window in windows):
            return True
        closing = [
            window.since + zone.window_close_delay for window in windows if window is not None
        ]
        if all(self.reached(end) for end in closing):
            return False
        self.hold(zone.slug, HoldKind.WINDOW_CLOSE_DELAY, max(closing))
        return True

    def frost_protection(self, zone: Zone) -> Demand | None:
        """Frost protection's demand, which overrides the thermostat's, or None.

        It heats a zone whose coldest usable reading is below the frost protection
        temperature, whatever its thermostat and the Mode select say, when a loop
        heats the zone. It never acts while the Plant runs or is asked to run
        cool, because a zone that cold in cooling has a broken sensor, nor while
        Control equipment off or a previous configuration stops the Plant.
        """
        frost = self.plant.frost_protection
        if (
            frost is None
            or self.forced_off
            or Mode.COOL in (self.obs.mode, self.state.mode)
            or not self.heats(zone)
        ):
            return None
        obs = self.obs
        coldest = coldest_temperature(zone, obs.areas, obs.sensors, self.reached)
        active = zone.slug in self.state.frost
        if coldest is None and active:
            self.frost_latched.append(zone.slug)
        return frost_demand(frost, coldest, active)

    def heats(self, zone: Zone) -> bool:
        """A loop heats the zone: one of its own, or a plant loop that runs with it."""
        return any(Mode.HEAT in loop.modes for loop in zone.loops) or any(
            Mode.HEAT in loop.modes and zone.slug in loop.runs.zones for loop in self.plant.loops
        )

    def idle_since(self) -> dict[str, float | None]:
        """Since when each switched pump and valve has not been seen on, or None while on.

        In Dry run the outputs ``step()`` sees may be proposals, so the clocks
        stand still, and a Plant that sat in Dry run exercises its equipment soon
        after Control equipment turns on.
        """
        plant, previous = self.plant, self.state.idle_since
        entities = [pump.switch for pump in plant.pumps if pump.switch is not None]
        entities.extend(valve.entity for loop in plant.all_loops for valve in loop.valves)
        idle: dict[str, float | None] = {}
        for entity in entities:
            if not self.proposing and self.switch(entity) is True:
                idle[entity] = None
            elif entity not in previous:
                # A new output's clock starts now, so a new Plant is not overdue.
                idle[entity] = self.now
            elif self.proposing:
                idle[entity] = previous[entity]
            else:
                last = previous[entity]
                idle[entity] = self.since(entity) if last is None else last
        return idle

    def blocking_sensors(self) -> dict[str, tuple[str, ...]]:
        """Each zone's required sensors that are not usable, among the readings it needs.

        A digital thermostat needs its zone's temperature, and a condensation
        guard needs the temperature and humidity of each zone whose dew point it reads.
        """
        plant, obs = self.plant, self.obs
        guarded = {
            zone.slug
            for loop in plant.all_loops
            if loop.cools
            for zone in plant.dew_point_zones(loop)
        }
        blocking: dict[str, tuple[str, ...]] = {}
        for zone in plant.zones:
            needs = [False] if isinstance(zone.thermostat, DigitalThermostat) else []
            if zone.slug in guarded:
                needs = [False, True]
            entities = [
                entity
                for humidity in needs
                for entity in unusable_sensors(
                    zone, obs.areas, obs.sensors, self.reached, humidity=humidity
                )
            ]
            if entities:
                blocking[zone.slug] = tuple(dict.fromkeys(entities))
        return blocking

    def guards(self) -> dict[str, GuardState]:
        """The condensation guard of every loop that cools."""
        guards: dict[str, GuardState] = {}
        for loop in self.plant.all_loops:
            if loop.cools:
                guards[str(loop.ref)] = self.guard(loop)
        return guards

    def guard(self, loop: Loop) -> GuardState:
        """Block at once on any of the guard's checks; release once all of them release.

        The dew point check comes first and always applies. The condensation
        switches, the surface minimum, and the humidity cutoff only add to it. A
        new guard starts blocked unless every check already releases.
        """
        now, ref = self.now, str(loop.ref)
        condensation = [self.dew_point_check(loop), *self.switch_checks(loop)]
        checks = [*condensation, *self.surface_checks(loop), *self.humidity_checks(loop)]
        self.condensation_released[ref] = all(check.releases for check in condensation)
        if unusable := tuple(dict.fromkeys(e for check in checks for e in check.unusable)):
            self.unusable_inputs[ref] = unusable
        previous = self.state.guards.get(ref)
        blocking = any(check.blocks for check in checks)
        releasing = all(check.releases for check in checks)
        if blocking:
            reason = "; ".join(check.reason for check in checks if check.blocks)
        elif releasing:
            readings = "; ".join(check.reason for check in checks)
            reason = f"{readings}, held for its minimum blocked time"
        else:
            reason = "; ".join(check.reason for check in checks if not check.releases)
        if previous is None:
            guard = GuardState(blocking or not releasing, now)
        elif not previous.blocked:
            guard = GuardState(True, now) if blocking else previous
        elif releasing and not self.held(
            f"{ref}.guard", HoldKind.GUARD_MIN_BLOCKED, previous.since + GUARD_MIN_BLOCKED
        ):
            guard = GuardState(False, now)
        else:
            guard = previous
        if guard.blocked:
            self.reasons[f"{ref}.guard"] = f"condensation guard blocks: {reason}"
        return guard

    def guard_blocks(self, loop: Loop, label: Mode, *, exercise: bool = False) -> bool:
        """Whether a loop's condensation guard keeps it from flowing in ``label``.

        Only cooling is guarded. An exercise runs no source, so no chilled water
        flows, and it needs only the checks against condensation to release: the
        dew point and the condensation switches. The surface minimum and the
        humidity cutoff limit what cooling does to a room, which an exercise does not.
        """
        ref = str(loop.ref)
        if label is not Mode.COOL or ref not in self.guard_states:
            return False
        if exercise:
            return not self.condensation_released[ref]
        return self.guard_states[ref].blocked

    def dew_point_check(self, loop: Loop) -> _Check:
        """Block below the worst-case dew point plus the margin; release 1 K above it."""
        plant, obs = self.plant, self.obs
        pump = self._pumps[loop.pump]
        references = [e for e in (pump.supply_temperature, loop.surface_temperature) if e]
        values = [
            fresh(obs.sensors.get(entity), GUARD_REFERENCE_MAX_AGE, self.reached)
            for entity in references
        ]
        points = [
            worst_dew_point(zone, obs.areas, obs.sensors, self.reached)
            for zone in plant.dew_point_zones(loop)
        ]
        usable = [value for value in values if value is not None]
        known = [point for point in points if point is not None]
        if not usable or len(usable) < len(values) or not known or len(known) < len(points):
            missing = tuple(e for e, value in zip(references, values, strict=True) if value is None)
            return _Check(True, False, "no usable condensation reference or dew point", missing)
        threshold = max(known) + CONDENSATION_MARGIN
        reference = min(usable)
        if reference < threshold:
            return _Check(True, False, f"reference {reference:.1f} °C below {threshold:.1f} °C")
        if reference >= threshold + GUARD_RELEASE:
            return _Check(False, True, f"reference {reference:.1f} °C")
        return _Check(
            False,
            False,
            f"reference {reference:.1f} °C, releases at {threshold + GUARD_RELEASE:.1f} °C",
        )

    def switch_checks(self, loop: Loop) -> Iterator[_Check]:
        """Block at once while a condensation switch reads on or is unavailable.

        The loop's own switch and its pump's switch cover it, and each releases
        once it has read off for the guard's minimum blocked time.
        """
        pump = self._pumps[loop.pump]
        for entity in (pump.condensation_switch, loop.condensation_switch):
            if entity is None:
                continue
            switch = self.obs.readiness.get(entity)
            if switch is None or switch.on is None:
                yield _Check(True, False, f"condensation switch {entity} unavailable", (entity,))
            elif switch.on:
                yield _Check(True, False, f"condensation switch {entity} on")
            elif self.reached(switch.since + GUARD_MIN_BLOCKED):
                yield _Check(False, True, f"condensation switch {entity} off")
            else:
                yield _Check(
                    False,
                    False,
                    f"condensation switch {entity} off for less than {GUARD_MIN_BLOCKED:.0f} s",
                )

    def surface_checks(self, loop: Loop) -> Iterator[_Check]:
        """Block below the loop's surface minimum; release 1 K above it.

        Without a usable surface reading the dew point check already blocks.
        """
        minimum = loop.surface_minimum
        if loop.surface_temperature is None or minimum is None:
            return
        surface = fresh(
            self.obs.sensors.get(loop.surface_temperature), GUARD_REFERENCE_MAX_AGE, self.reached
        )
        if surface is None:
            return
        if surface < minimum:
            yield _Check(True, False, f"surface {surface:.1f} °C below its minimum {minimum:g} °C")
        elif surface >= minimum + GUARD_RELEASE:
            yield _Check(False, True, f"surface {surface:.1f} °C")
        else:
            yield _Check(
                False,
                False,
                f"surface {surface:.1f} °C, releases at {minimum + GUARD_RELEASE:g} °C",
            )

    def humidity_checks(self, loop: Loop) -> Iterator[_Check]:
        """Block while a zone whose dew point guards the loop is above its humidity limit.

        It releases 5 points below the limit. Without a usable humidity the dew
        point check already blocks.
        """
        obs = self.obs
        for zone in self.plant.dew_point_zones(loop):
            limit = zone.max_humidity
            if limit is None:
                continue
            values = zone_values(zone, obs.areas, obs.sensors, self.reached, humidity=True)
            if values is None:
                continue
            humidity = max(values)
            where = f"humidity {humidity:.1f} % in zone {zone.slug}"
            if humidity > limit:
                yield _Check(True, False, f"{where} above {limit:g} %")
            elif humidity <= limit - HUMIDITY_RELEASE:
                yield _Check(False, True, where)
            else:
                yield _Check(False, False, f"{where}, releases at {limit - HUMIDITY_RELEASE:g} %")

    @property
    def forced_off(self) -> bool:
        """Control equipment is off while outputs are still commanded: the off sequence."""
        return not self.obs.control and self.state.live

    @property
    def proposing(self) -> bool:
        """Dry run: the outputs ``step()`` sees may be proposals, not what they show."""
        return not self.obs.control and not self.state.live

    def requested(self) -> Mode:
        """The mode asked for: the Mode select's, or heat for frost protection while it is off.

        Control equipment turned off asks for off, so its off sequence runs and
        then nothing, frost protection included.
        """
        if self.forced_off:
            return Mode.OFF
        if self.obs.mode is Mode.OFF and self.frost:
            return Mode.HEAT
        return self.obs.mode

    def mode(
        self, flowing: bool, exercise_flowing: bool, flow_ended: float | None
    ) -> tuple[Mode, bool]:
        """Stage 3: the mode the outputs run in, and whether it is being left.

        ``flowing`` is whether a loop may flow outside an exercise, and
        ``exercise_flowing`` whether one may in the exercise, which a change of
        mode waits for without a dwell after it.
        """
        state = self.state
        requested = self.requested()
        if self.commissioning:
            if (
                flowing
                or flow_ended is None
                or self.held("mode", HoldKind.MODE_DWELL, flow_ended + self.plant.mode_dwell)
            ):
                self.reasons["mode"] = (
                    "commissioning: stopping physical flow and waiting for the mode dwell"
                )
                return Mode.OFF, False
            self.commissioning = False
        mode = state.mode
        if mode is not Mode.OFF and requested is not mode:
            if flowing or exercise_flowing:
                self.reasons["mode"] = f"stopping {mode.value} before {requested.value}"
                return mode, True
            mode = Mode.OFF
        if mode is Mode.OFF and requested is not Mode.OFF:
            fresh_start = (
                state.last_mode is Mode.OFF and state.flow_ended is None and not state.flowing
            )
            if state.last_mode is requested:
                mode = requested
            elif exercise_flowing:
                self.reasons["mode"] = f"stopping the exercise before {requested.value}"
            elif fresh_start or (
                not flowing
                and (
                    flow_ended is None
                    or not self.held(
                        "mode", HoldKind.MODE_DWELL, flow_ended + self.plant.mode_dwell
                    )
                )
            ):
                mode = requested
            else:
                self.reasons["mode"] = f"waiting for the mode dwell before {requested.value}"
        return mode, False

    def finished(self) -> bool:
        """The off-mode sequence is over: armed outputs are off and nothing may still act."""
        for entity, role in self.plant.outputs().items():
            if entity not in self.obs.armed:
                continue
            if self.pending(entity) is not None:
                return False
            if role not in SETTING_ROLES and self.switch(entity) is not False:
                return False
        source = self.plant.source
        return (
            source is None or self.switch(source.request) is not False or not self.source_may_run()
        )


class _Plan:
    """Stages 4 to 9: wanted loops, readiness, min flow, valves, pumps, and the source."""

    def __init__(
        self,
        ev: _Evaluation,
        mode: Mode,
        label: Mode,
        active: bool,
        winding_down: bool,
        demands: Mapping[str, Demand],
        guard_blocked: Mapping[Loop, bool],
    ) -> None:
        self.ev, self.mode, self.label, self.active = ev, mode, label, active
        # The mode is being left for another the select asked for, and a request
        # already on may be held for its minimum on time.
        self.winding_down = winding_down
        self.demands = demands
        self.guard_blocked = guard_blocked
        self.plant = ev.plant
        self.request = False
        self.overruns: dict[str, float] = {}
        source = ev.plant.source
        # Hydronicus requests the source, or lost its request switch for a while
        # and sees it on again: a source it runs. Missing information never stops
        # it, it only gates a start. A release decided on evidence stands until
        # that evidence reads good again, so it is no source that runs.
        self.running = source is not None and (
            ev.state.source_request
            or (ev.state.source_request_lost and ev.surely_on(source.request))
        )
        # The inputs that are unavailable or unknown while the source runs on.
        self.unknown: set[str] = set()
        # Since when the heating supply is lowered in stages, None while it is not.
        self.staged_since: float | None = None
        self.outlet = 0.0

    def outputs(self) -> dict[str, OutputTarget]:
        ev, plant = self.ev, self.plant
        source = plant.source
        self.surely_requested = source is not None and ev.surely_on(source.request)
        self.wanted = {loop for loop in plant.all_loops if self.is_wanted(loop)}
        self.heat_sink: set[Loop] = set()
        self.defrost_sink: set[Loop] = set()
        self.exercised: set[Loop] = set()
        self.calling = any(self.calls_source(loop) for loop in self.wanted)
        self.demand_ended = (
            None
            if self.calling
            else ev.now
            if ev.state.source_demanding
            else ev.state.source_demand_ended
        )
        self.heat_sink = self.heat_sink_loops()
        self.wanted |= self.heat_sink
        self.defrost_until = self.defrosting()
        self.defrost_sink = self.defrost_loops()
        self.wanted |= self.defrost_sink
        self.exercise()
        self.blocked = {
            pump.slug: self.pump_blocked(pump, exercise=pump.slug == self.exercising)
            for pump in plant.pumps
        }
        self.source_wanted = (
            self.active
            and source is not None
            and ev.usable(source.request)
            and any(self.calls_source(loop) and not self.blocked[loop.pump] for loop in self.wanted)
        )
        self.paths = {pump.slug: self.path(pump) for pump in plant.pumps}
        self.pumps_on = {
            pump.slug: self.pump_on(pump) for pump in plant.pumps if pump.switch is not None
        }
        self.supply_target = self.supply()
        # The heating supply target Hydronicus proposes, which it then knows as its own.
        self.heating_target = (
            self.supply_target.value
            if self.supply_target is not None and self.mode is Mode.HEAT
            else None
        )
        self.request = self.source_request()
        if self.request and self.unknown:
            ev.reasons["source_unknown"] = (
                f"{', '.join(sorted(self.unknown))} unavailable, the running source "
                "runs on and starts again only once they report"
            )
        held = self.hold_for_source()

        outputs: dict[str, OutputTarget] = {}
        # A warm-up commands neither the curve nor the setpoint once Control
        # equipment is off; the stop sequence leaves both as they are.
        quiet = ev.forced_off and ev.heating is not None and ev.heating.warm_up is not None
        if source is not None and not ev.handover:
            outputs[source.request] = SwitchTarget(self.request)
            if source.supply is not None and self.supply_target is not None and not quiet:
                outputs[source.supply.entity] = self.supply_target
            option = None if source.mode is None else source.mode.option(self.mode)
            if option is not None and source.mode is not None:
                outputs[source.mode.entity] = OptionTarget(option)
            for switch in source.mode_switches:
                if (on := switch.on(self.mode)) is not None:
                    outputs[switch.entity] = SwitchTarget(on)
            if source.weather_curve is not None and self.mode is not Mode.OFF and not quiet:
                outputs[source.weather_curve.switch] = SwitchTarget(
                    self.mode is Mode.HEAT and ev.heating is not None and ev.heating.source_curve
                )
        for pump in plant.pumps:
            if pump.switch is not None:
                outputs[pump.switch] = SwitchTarget(self.pumps_on[pump.slug])
        open_loops = {loop for loops in self.paths.values() for loop in loops} | held
        for loop in plant.all_loops:
            for valve in loop.valves:
                outputs[valve.entity] = SwitchTarget(loop in open_loops)
            if loop in open_loops:
                ev.reasons.setdefault(str(loop.ref), "held open as a path")
        return outputs

    # Stage 4: wanted loops

    def is_wanted(self, loop: Loop) -> bool:
        ev, key = self.ev, str(loop.ref)
        if not self.active or self.mode not in loop.modes:
            return False
        match loop.runs.kind:
            case RunKind.ZONE:
                assert loop.zone is not None
                wants = self.zone_demands(loop.zone)
            case RunKind.WITH_ZONES:
                wants = any(self.zone_demands(zone) for zone in loop.runs.zones)
            case _:
                wants = self.surely_requested
        if not wants:
            return False
        missing = [entity for entity in self.needs(loop) if not ev.usable(entity)]
        if missing:
            ev.reasons[key] = f"dropped: {', '.join(missing)} unarmed or unavailable"
            return False
        if self.guard_blocked[loop]:
            ev.reasons[key] = "dropped: condensation guard blocks"
            return False
        ev.reasons[key] = "wanted"
        return True

    def calls_source(self, loop: Loop) -> bool:
        """A wanted loop asks for heat, unless it runs with the source, sinks, or is exercised."""
        return (
            loop.runs.kind is not RunKind.WITH_SOURCE
            and loop not in self.heat_sink
            and loop not in self.defrost_sink
            and loop not in self.exercised
        )

    def sink_until(self) -> float | None:
        """Until when a heating request without demand is held, or None without a start.

        That is its minimum on time, or ``Source.hold_after_demand`` after the
        last call ended when that ends later.
        """
        ev, source = self.ev, self.plant.source
        if source is None or ev.source_observed is not True or ev.source_observed_changed is None:
            return None
        until = ev.source_observed_changed + source.min_on
        if source.hold_after_demand is not None and self.demand_ended is not None:
            until = max(until, self.demand_ended + source.hold_after_demand)
        return until

    def heat_sink_loops(self) -> set[Loop]:
        """The source's heat sink loops, while its request is held without demand.

        Once every calling loop is satisfied within the source's minimum on
        time, or within its hold after demand, the request is held until that
        time ends, and the loops that happened to be open would be its only
        sink. The heat sink loops open then, and the others close once a heat
        sink loop is ready, so the source runs into the loops chosen to absorb
        it. A heat sink loop never asks for heat itself, so the request is
        released when that time ends.
        """
        ev, source = self.ev, self.plant.source
        if source is not None and ev.handover:
            return self.handover_sink(source)
        if (
            source is None
            or not source.heat_sink_loops
            or not self.active
            or self.mode is not Mode.HEAT
            or not ev.state.source_request
            or (until := self.sink_until()) is None
            or ev.source_health() is False
            or ev.inhibited is not None
            or any(loop.runs.kind is not RunKind.WITH_SOURCE for loop in self.wanted)
            or ev.reached(until)
        ):
            return set()
        assert ev.source_observed_changed is not None
        bounded = ev.reached(ev.source_observed_changed + source.min_on)
        sink: set[Loop] = set()
        for ref in source.heat_sink_loops:
            loop = self.plant.loop(ref)
            key = str(loop.ref)
            missing = [entity for entity in self.needs(loop) if not ev.usable(entity)]
            if missing:
                ev.reasons[key] = f"heat sink dropped: {', '.join(missing)} unarmed or unavailable"
            elif bounded and (full := self.sink_full(loop, source.heat_sink_overshoot)):
                ev.reasons[key] = f"heat sink full: {full}"
            elif not self.guard_blocked[loop]:
                ev.reasons[key] = "heat sink while the source is held"
                sink.add(loop)
        return sink

    def defrosting(self) -> float | None:
        """Until when a defrost holds a release of the request, or None while none does.

        That is while Hydronicus requests a source that is seen on and its defrost
        sensor reads on, for at most ``DEFROST_HOLD`` from when it turned on. A
        sensor that is unavailable or unknown reads as off, and an owner's choice of
        mode waits as it does for the minimum on time; Control equipment turned off
        and a handover do not.
        """
        ev, source = self.ev, self.plant.source
        self.defrost_expired = False
        if (
            source is None
            or source.defrost_sensor is None
            or ev.handover
            or not (self.active or self.winding_down)
            or not ev.state.source_request
            or not ev.surely_on(source.request)
            or (observed := ev.obs.readiness.get(source.defrost_sensor)) is None
            or observed.on is not True
        ):
            return None
        until = observed.since + DEFROST_HOLD
        if ev.reached(until):
            self.defrost_expired = True
            return None
        return until

    def defrost_loops(self) -> set[Loop]:
        """The loops kept open while a defrost holds a release of the request.

        Once no loop calls, the loops that pass flow in the mode would close after
        the release; a defrost takes its heat from them, so those that are ready
        with their pump running stay open until it ends. None opens or starts. They
        are held only while the request is seen on, so a release that does not wait,
        such as on a fault, runs its stop sequence once the request is seen off.
        """
        ev = self.ev
        if self.defrost_until is None or self.calling:
            return set()
        sink: set[Loop] = set()
        for loop in self.plant.all_loops:
            pump = ev._pumps[loop.pump]
            if (
                loop in self.wanted
                or self.mode not in loop.modes
                or self.guard_blocked[loop]
                or not ev.ready(loop)
                or (pump.switch is not None and not ev.surely_on(pump.switch))
                or any(not ev.usable(entity) for entity in self.needs(loop))
            ):
                continue
            ev.reasons[str(loop.ref)] = "held open while the source defrosts"
            sink.add(loop)
        return sink

    def handover_sink(self, source: Source) -> set[Loop]:
        """The heat sink loops while something else controls the source and it may heat.

        Hydronicus can then neither stop the source nor wait for it, so every
        heat sink loop it may open takes the heat, however warm its zone, until
        a calling loop does or the source is seen off. Neither the Mode select
        off nor Control equipment off stops a source it sends nothing, so the
        sink stays open through a mode being left and the off sequence as long
        as heating was the last mode that ran. After cooling it opens nothing:
        the source may still cool, and a heat sink loop has no condensation
        guard of its own.
        """
        ev = self.ev
        if self.label is not Mode.HEAT or not ev.source_may_run() or self.calling:
            return set()
        sink: set[Loop] = set()
        for ref in source.heat_sink_loops:
            loop = self.plant.loop(ref)
            key = str(loop.ref)
            missing = [entity for entity in self.needs(loop) if not ev.usable(entity)]
            if missing:
                ev.reasons[key] = f"heat sink dropped: {', '.join(missing)} unarmed or unavailable"
            else:
                ev.reasons[key] = "heat sink while the source runs by itself"
                sink.add(loop)
        return sink

    def sink_full(self, loop: Loop, overshoot: float) -> str | None:
        """Why a heat sink loop takes no more heat, or None while its zones have room.

        A zone has room while it reads less than ``overshoot`` over its heating
        target; one without a usable reading or a target of its own has none.
        """
        ev = self.ev
        for zone in self.plant.dew_point_zones(loop):
            temperature = ev.temperatures.get(zone.slug)
            comfort = ev.comfort.get(zone.slug)
            if temperature is None:
                return f"{zone.slug} has no usable temperature"
            if comfort is None:
                return f"{zone.slug} has no heating target of its own"
            if temperature >= comfort.target + overshoot:
                return f"{zone.slug} reads {temperature:.1f} °C"
        return None

    def zone_demands(self, slug: str) -> bool:
        demand = self.demands.get(slug)
        return demand is not None and demand.on and demand.mode is self.mode

    def needs(self, loop: Loop) -> Iterable[str]:
        yield from (valve.entity for valve in loop.valves)
        pump = self.ev._pumps[loop.pump]
        if pump.switch is not None:
            yield pump.switch
        elif self.plant.source is not None:
            yield self.plant.source.request

    def pump_blocked(self, pump: Pump, *, exercise: bool = False) -> bool:
        """A pump must not run when a loop on it would flow where it must not.

        That is a loop that does not run in the mode, or whose condensation guard
        blocks, and that is valveless or whose valves may pass. A pump already
        running may go on while a blocked loop closes, since stopping it would
        not end that flow sooner. The pump of an exercise answers to the
        exercise's mode and guard.
        """
        ev = self.ev
        mode = self.exercise_label if exercise else self.label
        if mode is Mode.OFF:
            return True
        source = self.plant.source
        stop = pump.switch or (source.request if source is not None else None)
        running = stop is not None and ev.surely_on(stop)
        for loop in ev.loops_of(pump):
            if mode not in loop.modes:
                if not loop.valves or ev.may_pass(loop):
                    return True
            elif (
                ev.guard_blocks(loop, mode, exercise=True) if exercise else self.guard_blocked[loop]
            ) and (not loop.valves or (not running and ev.may_pass(loop))):
                return True
        return False

    # Stages 5 to 7: readiness, min flow, and the valves each pump needs open

    def path(self, pump: Pump) -> set[Loop]:
        """The loops to keep open for a pump: wanted, held as its last path, or min flow."""
        ev = self.ev
        loops = ev.loops_of(pump)
        wanted = [loop for loop in loops if loop in self.wanted]
        path = set(wanted)
        # A valveless loop is always open, and a ready wanted loop is path enough.
        if any(not loop.valves for loop in loops) or any(ev.ready(loop) for loop in wanted):
            return path
        held: list[Loop] = []
        may_run = ev.pump_may_run(pump)
        if pump.min_flow is MinFlow.PATH and may_run:
            ready = [loop for loop in loops if loop.valves and ev.ready(loop)]
            held = ready or [loop for loop in loops if loop.valves and ev.may_pass(loop)]
            path.update(held)
        if (
            pump.driven_by_source
            and pump.min_flow is MinFlow.PATH
            and (may_run or self.source_wanted)
            and not wanted
            and not any(ev.ready(loop) for loop in held)
        ):
            for ref in pump.min_flow_loops:
                loop = self.plant.loop(ref)
                if (
                    self.label in loop.modes
                    and (may_run or not self.guard_blocked[loop])
                    and all(ev.usable(valve.entity) for valve in loop.valves)
                ):
                    path.add(loop)
                    ev.reasons[str(loop.ref)] = "min-flow path"
        return path

    def carries(self, pump: Pump, loop: Loop) -> bool:
        """The loop is an open path for its pump that stays open."""
        return self.ev.ready(loop) and (not loop.valves or loop in self.paths[pump.slug])

    def path_ready(self, pump: Pump) -> bool:
        """The pump has an open path of the mode whose guard permits."""
        return any(
            self.carries(pump, loop) and self.label in loop.modes and not self.guard_blocked[loop]
            for loop in self.ev.loops_of(pump)
        )

    # Stage 8: switched pumps

    def pump_on(self, pump: Pump) -> bool:
        ev, now = self.ev, self.ev.now
        assert pump.switch is not None
        if self.blocked[pump.slug] or self.exercise_stops(pump):
            return False
        missing = [entity for entity in ev.pump_feedback(pump) if ev.feedback(entity) is None]
        if missing:
            ev.reasons[pump.switch] = f"waiting for usable pump feedback: {', '.join(missing)}"
            return False
        wanted = [loop for loop in self.paths[pump.slug] if loop in self.wanted]
        if any(ev.ready(loop) for loop in wanted):
            return True
        if wanted:
            ends = [end for loop in wanted if (end := ev.ready_at(loop)) is not None]
            ev.reasons[pump.switch] = "waiting for its valves to open"
            ev.hold(pump.switch, HoldKind.WAITING_FOR_VALVES, min(ends, default=None))
        source = self.plant.source
        if (
            source is not None
            and ev.state.source_request
            and ev.source_observed is True
            and (self.active or self.winding_down)
            and ev.surely_on(pump.switch)
            and ev.source_observed_changed is not None
            and not ev.reached(ev.source_observed_changed + source.min_on)
            and self.path_ready(pump)
            and not any(
                other.driven_by_source and not self.blocked[other.slug] and self.path_ready(other)
                for other in self.plant.pumps
            )
        ):
            ev.reasons[pump.switch] = "held for the source minimum on time"
            ev.holds.pop((pump.switch, HoldKind.WAITING_FOR_VALVES), None)
            ev.hold(pump.switch, HoldKind.SOURCE_MIN_ON, ev.source_observed_changed + source.min_on)
            return True
        started = ev.state.overruns.get(pump.slug)
        if self.label is not Mode.HEAT or pump.overrun <= 0 or ev.switch(pump.switch) is False:
            return False
        if started is None:
            if ev.switch(pump.switch) is not True:
                return False
            started = now
        self.overruns[pump.slug] = started
        if ev.reached(started + pump.overrun):
            return False
        ev.reasons[pump.switch] = "overrun"
        runs = pump.min_flow is MinFlow.GUARANTEED or any(
            self.carries(pump, loop) for loop in ev.loops_of(pump)
        )
        if runs:
            ev.holds.pop((pump.switch, HoldKind.WAITING_FOR_VALVES), None)
            ev.hold(pump.switch, HoldKind.OVERRUN, started + pump.overrun)
        return runs

    # Stage 9: the source

    def qualifies(self, loop: Loop) -> bool:
        """A loop the source may run for: ready in the mode with its pump running."""
        pump = self.ev._pumps[loop.pump]
        if (
            self.mode not in loop.modes
            or self.guard_blocked[loop]
            or self.blocked[pump.slug]
            or not self.ev.ready(loop)
        ):
            return False
        if pump.switch is None:
            return self.carries(pump, loop)
        return (
            self.pumps_on[pump.slug]
            and self.ev.surely_on(pump.switch)
            and self.ev.pump_confirmed(pump)
        )

    def supply(self) -> NumericTarget | None:
        """A bounded supply proposal; the source waits for its observed confirmation."""
        ev, source = self.ev, self.plant.source
        if source is None or source.supply is None or self.mode is Mode.OFF:
            return None
        config = source.supply
        heating = ev.heating
        assert heating is not None
        if self.mode is Mode.HEAT and heating.source_curve:
            ev.reasons["source_supply"] = "kept by the source's own weather curve"
            return None
        if not self.mode_select_set() or not self.mode_switches_set():
            # Its range and whether the source takes it may follow the mode, so
            # the setpoint waits for the select and the mode switches.
            ev.reasons["source_supply"] = "waiting for the source mode"
            return None
        if not self.weather_curve_off():
            # A source on its own curve ignores the setpoint.
            ev.reasons["source_supply"] = "waiting for the weather curve to turn off"
            return None
        if self.mode is Mode.HEAT and heating.strategy is not HeatingSupply.CURVE:
            # A fixed temperature, or a warm-up's in place of the source's own curve.
            fixed = heating.fixed if heating.strategy is HeatingSupply.FIXED else None
            wanted = [value for value in (fixed, heating.warm_up) if value is not None]
            if not wanted:
                ev.reasons["source_supply"] = "supply temperature unavailable"
                return None
            value = clamp_fixed(source, max(wanted))
            assert value is not None
            written = self.staged(value)
            ev.reasons["source_supply"] = (
                self.staged_reason(written, value)
                if written != value
                else f"fixed supply target {value:.1f} °C"
                if fixed is not None
                else f"warm-up supply target {value:.1f} °C"
            )
            return NumericTarget(written, config.tolerance)
        proposal = supply_target(
            config,
            self.mode,
            ev.obs.sensors,
            ev.now,
            outdoor=ev.outdoor,
            offset=ev.curve_offset(),
            room_shift=0.0 if ev.trim is None else ev.trim.total,
            frost_outdoor=FROST_CURVE_OUTDOOR if ev.frost else None,
        )
        if self.mode is Mode.HEAT and config.outdoor_sensor is not None:
            reading = ev.obs.sensors.get(config.outdoor_sensor)
            if reading is not None:
                ev.reached(reading.updated + config.max_age)
        value = proposal.target
        if value is None:
            ev.reasons["source_supply"] = proposal.reason or "supply temperature unavailable"
            return None
        if self.mode is Mode.HEAT and heating.warm_up is not None:
            value = max(value, heating.warm_up)
        if self.mode is Mode.COOL:
            exposed = [
                loop
                for loop in self.plant.all_loops
                if loop.cools
                and (
                    loop in self.paths[loop.pump]
                    or ev.may_pass(loop)
                    or loop.runs.kind is RunKind.WITH_SOURCE
                )
                and (
                    self.pumps_on.get(loop.pump, False)
                    or ev.pump_may_run(ev._pumps[loop.pump])
                    or (
                        self.source_wanted
                        and (
                            ev._pumps[loop.pump].driven_by_source
                            or loop.runs.kind is RunKind.WITH_SOURCE
                        )
                    )
                )
            ]
            zones = {
                zone.slug: zone for loop in exposed for zone in self.plant.dew_point_zones(loop)
            }
            points = [
                worst_dew_point(zone, ev.obs.areas, ev.obs.sensors, ev.reached)
                for zone in zones.values()
            ]
            if any(point is None for point in points):
                ev.reasons["source_supply"] = "no usable dew point for the supply target"
                return None
            # A confirmed value may be tolerance below the target; keep that
            # whole band above the condensation threshold and release margin.
            floor = max((point for point in points if point is not None), default=-273.15)
            value = max(value, floor + CONDENSATION_MARGIN + GUARD_RELEASE + config.tolerance)
        if config.step is not None:
            last = ev.state.heating_supply.last_target
            if (
                self.mode is Mode.HEAT
                and last is not None
                and abs(value - last) < SETPOINT_HYSTERESIS * config.step
                and last == config.step * round(last / config.step)
            ):
                # A heating target moves only once it has left the last one by
                # 0.6 of a step, so one near the midpoint between two steps does
                # not flip between them with every evaluation.
                value = last
            else:
                steps = value / config.step
                value = config.step * (
                    ceil(steps - 1e-9) if self.mode is Mode.COOL else round(steps)
                )
            if self.mode is Mode.HEAT:
                value = min(config.maximum, max(config.lowest(Mode.HEAT), value))
        if self.mode is Mode.COOL and value > config.maximum:
            ev.reasons["source_supply"] = "safe cooling supply temperature exceeds its maximum"
            return None
        if self.mode is Mode.COOL:
            ev.reasons["source_supply"] = f"supply target {value:.1f} °C"
            return NumericTarget(value, config.tolerance)
        written = self.staged(value)
        ev.reasons["source_supply"] = (
            self.staged_reason(written, value)
            if written != value
            else f"supply target {value:.1f} °C"
        ) + ev.curve_terms()
        return NumericTarget(written, config.tolerance)

    def staged(self, target: float) -> float:
        """The heating setpoint to write now: ``target``, or a stage on the way down to it.

        With a stop band, a decrease while the compressor is seen running is
        written only as far as keeps the setpoint within the band of the
        outlet, so the source does not stop its compressor for it, and follows
        the outlet down to the target, which it reaches at the latest
        ``STAGE_LIMIT`` after its first stage. It never rises above the setpoint
        the source shows or the last one proposed. Missing information writes
        the target at once: it never stops, releases, or blocks the source.
        """
        ev, source = self.ev, self.plant.source
        assert source is not None and source.supply is not None
        config = source.supply
        if (
            self.mode is not Mode.HEAT
            or config.stop_band is None
            or config.outlet_sensor is None
            or source.compressor_sensor is None
        ):
            return target
        observed = ev.obs.outputs.get(config.entity)
        if (
            not isinstance(observed, NumericState)
            or observed.value is None
            or not isfinite(observed.value)
        ):
            return target
        last = ev.state.heating_supply.last_target
        setpoint = observed.value if last is None else min(observed.value, last)
        if target >= setpoint:
            return target
        compressor = ev.fresh(source.compressor_sensor, STAGE_READING_MAX_AGE)
        outlet = ev.fresh(config.outlet_sensor, STAGE_READING_MAX_AGE)
        if compressor is None or compressor <= 0 or outlet is None:
            return target
        written = staged_decrease(config, target, setpoint, outlet)
        if written <= target:
            return target
        since = ev.state.heating_supply.staged_since
        since = ev.now if since is None or since > ev.now else since
        if ev.reached(since + STAGE_LIMIT):
            return target
        self.staged_since, self.outlet = since, outlet
        return written

    def staged_reason(self, written: float, target: float) -> str:
        """The supply reason while a decrease is written in stages."""
        return (
            f"supply target {written:.1f} °C, lowered in stages to {target:.1f} °C "
            f"while the outlet reads {self.outlet:.1f} °C"
        )

    def weather_curve_off(self) -> bool:
        """The source's weather curve switch shows off with no call on its way, or it has none."""
        ev, source = self.ev, self.plant.source
        if source is None or source.weather_curve is None:
            return True
        entity = source.weather_curve.switch
        return satisfies(ev.obs.outputs.get(entity), OFF) and ev.pending(entity) is None

    def supply_owned(self) -> bool:
        """Whether the request waits for Hydronicus's supply setpoint in this mode.

        In heating it does only once the weather curve shows off: a source runs
        on its own curve meanwhile, so a curve switch on its way or refused never
        holds the heating request back.
        """
        ev, source = self.ev, self.plant.source
        if source is None or source.supply is None:
            return False
        if self.mode is Mode.COOL:
            return True
        return (
            self.mode is Mode.HEAT
            and ev.heating is not None
            and not ev.heating.source_curve
            and self.weather_curve_off()
        )

    def shown(self, entity: str, target: OutputTarget) -> bool:
        """The source output shows ``target`` with no call on its way.

        While the source runs, one that is unavailable or unknown with no call on
        its way counts as showing what it showed, and is noted as unknown: a
        select or switch that reports another state, or a write still pending,
        is evidence, and missing information is not.
        """
        ev = self.ev
        observed = ev.obs.outputs.get(entity)
        if ev.pending(entity) is not None:
            return False
        if satisfies(observed, target):
            return True
        if self.running and (observed is None or value_of(observed) is None):
            self.unknown.add(entity)
            return True
        return False

    def mode_select_set(self) -> bool:
        """The mode select shows the mode's option with no call on its way, or there is none."""
        source = self.plant.source
        if source is None or source.mode is None:
            return True
        return self.shown(source.mode.entity, OptionTarget(source.mode.option(self.mode) or ""))

    def mode_switches_set(self) -> bool:
        """Every switch that follows the mode shows the mode's state, with no call on its way."""
        source = self.plant.source
        if source is None:
            return True
        return all(
            self.shown(switch.entity, SwitchTarget(on))
            for switch in source.mode_switches
            if (on := switch.on(self.mode)) is not None
        )

    def source_request(self) -> bool:
        ev, source = self.ev, self.plant.source
        if source is None:
            return False
        reasons = ev.reasons
        if ev.handover:
            reasons["source"] = "handed over: the source's own controller runs it"
            return False
        if not (self.active or self.winding_down) or not ev.usable(source.request):
            reasons["source"] = "off"
            return False
        if (fault := ev.source_fault()) is not None:
            if not self.running or ev.source_health() is False:
                reasons["source"] = fault
                return False
            assert source.health_sensor is not None
            self.unknown.add(source.health_sensor)
        if ev.inhibited is not None:
            reasons["source"] = ev.inhibited
            return False
        if self.mode is Mode.HEAT and ev.warm and not ev.frost and not ev.state.source_request:
            # A source already running is released below, after its minimum on time.
            reasons["source"] = ev.warm_reason()
            return False
        driven = [pump for pump in self.plant.pumps if pump.driven_by_source]
        proofs = [entity for pump in driven for entity in ev.pump_feedback(pump)]
        if source.running_sensor is not None:
            proofs.append(source.running_sensor)
        missing = [entity for entity in proofs if ev.feedback(entity) is None]
        if missing:
            reasons["source"] = f"waiting for usable source or pump feedback: {', '.join(missing)}"
            return False
        if (
            ev.surely_on(source.request)
            and any(ev.feedback(entity) is not True for entity in proofs)
            and not ev.held(
                "source", HoldKind.FEEDBACK, ev.since(source.request) + source.feedback_timeout
            )
        ):
            reasons["source"] = "source or pump did not confirm running or flow"
            return False
        if source.supply is not None and self.supply_owned():
            entity = source.supply.entity
            if self.supply_target is None:
                reasons["source"] = reasons.get("source_supply", "no supply temperature proposal")
                return False
            observed = ev.obs.outputs.get(entity)
            safe_observed = (
                isinstance(observed, NumericState)
                and observed.value is not None
                and isfinite(observed.value)
                and source.supply.minimum <= observed.value <= source.supply.maximum
            )
            confirmed = (
                safe_observed and satisfies(observed, self.supply_target) and not ev.pending(entity)
            )
            # Routine weather-curve adjustments must not stop a running source.
            # Heating may continue within its configured band; cooling must keep
            # the entire currently required lower safety bound.
            adjusting = (
                ev.state.source_request
                and self.surely_requested
                and isinstance(observed, NumericState)
                and observed.value is not None
                and isfinite(observed.value)
                and source.supply.minimum <= observed.value <= source.supply.maximum
                and (
                    self.mode is Mode.HEAT
                    or observed.value >= self.supply_target.value - self.supply_target.tolerance
                )
            )
            # A setpoint that is unavailable only gates a heating start; cooling
            # keeps its whole lower bound, since condensation is a damage risk.
            unknown = (
                self.running
                and self.mode is Mode.HEAT
                and entity in ev.obs.armed
                and (observed is None or value_of(observed) is None)
            )
            if unknown:
                self.unknown.add(entity)
            elif not ev.usable(entity) or not (confirmed or adjusting):
                reasons["source"] = "waiting for the source supply temperature"
                return False
        if not self.mode_select_set():
            reasons["source"] = "waiting for the source mode"
            return False
        if not self.mode_switches_set():
            reasons["source"] = "waiting for the source's mode switches"
            return False
        if self.mode is Mode.COOL and not self.weather_curve_off():
            # The source's own cooling curve knows no dew point.
            reasons["source"] = "waiting for the weather curve to turn off"
            return False
        if any(self.blocked[pump.slug] for pump in driven):
            wrong_mode = any(
                self.label not in loop.modes and (not loop.valves or ev.may_pass(loop))
                for pump in driven
                for loop in ev.loops_of(pump)
            )
            reasons["source"] = (
                "a source-driven pump would run a loop in the wrong mode"
                if wrong_mode
                else "a condensation guard blocks a loop the source drives"
            )
            return False
        if any(
            self.guard_blocked[loop] and (not loop.valves or loop in self.paths[pump.slug])
            for pump in driven
            for loop in ev.loops_of(pump)
        ):
            reasons["source"] = "a condensation guard blocks a loop the source drives"
            return False
        if any(pump.min_flow is MinFlow.PATH and not self.path_ready(pump) for pump in driven):
            reasons["source"] = "waiting for a path for every source-driven pump"
            return False
        qualifying = [loop for loop in self.plant.all_loops if self.qualifies(loop)]
        demanded = any(loop in self.wanted and self.calls_source(loop) for loop in qualifying)
        # Above the heating limit the zones still circulate, but the source does
        # not heat for them; frost protection heats whatever the weather.
        warm = self.mode is Mode.HEAT and ev.warm and not ev.frost
        if warm:
            demanded = False
        state = ev.state
        if state.source_request:
            changed = ev.source_observed_changed if ev.source_observed is True else ev.now
            if changed is None:
                changed = ev.now
            if qualifying and demanded:
                reasons["source"] = "requested"
                return True
            if qualifying and ev.held("source", HoldKind.MIN_ON, changed + source.min_on):
                reasons["source"] = "held for its minimum on time"
                return True
            if qualifying and source.hold_after_demand is not None and self.calling and not warm:
                # A new call keeps a held request while its loops open.
                reasons["source"] = "requested while the calling loops open"
                return True
            if (
                qualifying
                and not warm
                and self.heat_sink
                and source.hold_after_demand is not None
                and self.demand_ended is not None
                and ev.held(
                    "source",
                    HoldKind.HOLD_AFTER_DEMAND,
                    self.demand_ended + source.hold_after_demand,
                )
            ):
                reasons["source"] = "held after demand, into its heat sink"
                return True
            if qualifying and self.defrost_until is not None:
                # A release for an ordinary reason waits for the defrost to end,
                # since a stop now cuts it short and restarts from a frosted coil.
                ev.hold("source", HoldKind.DEFROST, self.defrost_until)
                reasons["source"] = "held while the source defrosts"
                return True
            reasons["source"] = ev.warm_reason() if warm else "released"
            if self.defrost_expired:
                assert source.defrost_sensor is not None
                reasons["source"] += (
                    f"; {source.defrost_sensor} has read on for over "
                    f"{DEFROST_HOLD / 60:g} min, so the defrost holds it no longer"
                )
            return False
        if (
            not demanded
            and qualifying
            and ev.source_unknown
            and ev.source_observed is True
            and ev.source_observed_changed is not None
            and ev.held("source", HoldKind.MIN_ON, ev.source_observed_changed + source.min_on)
        ):
            reasons["source"] = "found running, held for its minimum on time"
            return True
        if not demanded:
            reasons["source"] = ev.warm_reason() if warm else "no ready loop calls"
            return False
        if state.source_release_pending and ev.surely_on(source.request):
            # The release was never carried out and its cause has cleared: the
            # source runs on, a continuation rather than a start, so the start
            # threshold does not apply.
            reasons["source"] = "requested"
            return True
        if ev.grace:
            reasons["source"] = "not started while Control equipment is off"
            return False
        if source.start_threshold is not None:
            weight = sum(loop.weight for loop in self.wanted if self.calls_source(loop))
            if weight < source.start_threshold:
                reasons["source"] = (
                    f"demand {weight:g} below the start threshold {source.start_threshold:g}"
                )
                return False
        if ev.source_observed is not False and state.source_observed is not None:
            reasons["source"] = "waiting for the source request to stop"
            return False
        reasons["source"] = "requested"
        return True

    def hold_for_source(self) -> set[Loop]:
        """Keep a running pump and its path while a released request may still be on."""
        ev, source = self.ev, self.plant.source
        if source is None or self.request:
            return set()
        actual_running = (
            source.running_sensor is not None and ev.feedback(source.running_sensor) is not False
        )
        if not ev.may_be_on(source.request) and not actual_running:
            return set()
        label = self.label
        if any(
            pump.driven_by_source and not self.blocked[pump.slug] and self.path_ready(pump)
            for pump in self.plant.pumps
        ):
            return set()
        held: set[Loop] = set()
        for pump in self.plant.pumps:
            if pump.switch is None or self.blocked[pump.slug] or not ev.surely_on(pump.switch):
                continue
            loops = [
                loop
                for loop in ev.loops_of(pump)
                if ev.ready(loop) and label in loop.modes and not self.guard_blocked[loop]
            ]
            if loops:
                self.pumps_on[pump.slug] = True
                ev.reasons[pump.switch] = (
                    "held until the source request and running feedback are off"
                    if source.running_sensor is not None
                    else "held until the source request is off"
                )
                held.update(loops)
        return held

    # The exercise: an idle pump or valve runs now and then, so it does not seize

    def exercise(self) -> None:
        """Go on with the exercise in progress, finish it, or start the next one that is due.

        One pump is exercised at a time, once its switch or a valve of its loops
        has not been seen on for the exercise interval. Its loops that may carry
        the exercise's mode open, and once one of them is ready its switched
        pump runs for the exercise's run time. The exercise is over once the
        pump has run and every loop is ready, or it gives up once twice its
        valves' longest opening time, the run time, and ``EXERCISE_GRACE`` have
        passed since it began, so that a valve that never opens does not hold it. The
        pump then stops without overrun, and the valves close once it is seen
        off, as at the end of demand. A source-driven pump is never commanded,
        so its loops only open until they are ready. An exercise never asks the
        source for heat, and it yields at once to any wanted loop.

        The exercise runs in the mode that labels any flow, and in heat when no
        mode ever ran. It sets no mode and starts no mode dwell, since it
        carries only water that no source heats or cools.
        """
        ev, state = self.ev, self.ev.state
        self.exercised = set()
        self.exercise_runs = False
        self.next_exercise: ExerciseState | None = None
        self.exercise_label = Mode.HEAT if self.label is Mode.OFF else self.label
        # An exercise proposed in Dry run never moved the equipment, so turning
        # Control equipment on forgets when it ended.
        going_live = ev.obs.control and not state.live
        self.exercise_ended = {
            slug: ended
            for slug, ended in ({} if going_live else state.exercise_ended).items()
            if slug in ev._pumps
        }
        settings = self.plant.exercise
        idle = self.exercise_idle()
        previous = state.exercise
        pump = None if previous is None else ev._pumps.get(previous.pump)
        if pump is not None and previous is not None:
            if (
                idle
                and settings is not None
                and not previous.done
                and self.continue_exercise(pump, previous, settings)
            ):
                return
            if self.finish_exercise(pump, previous):
                return
        if idle and settings is not None:
            self.start_exercise(settings)

    def continue_exercise(self, pump: Pump, previous: ExerciseState, settings: Exercise) -> bool:
        """Go on with an exercise, or end it once it is over or gives up."""
        ev = self.ev
        loops, runs = self.exercise_loops(pump)
        if not loops:
            return False
        started = previous.started
        if runs and started is None and pump.switch is not None and ev.surely_on(pump.switch):
            started = ev.now
        ran = not runs or (
            started is not None
            and not ev.held(pump.switch or pump.slug, HoldKind.EXERCISE, started + settings.run)
        )
        # A valve entity may show that it opens for its opening time, which then
        # counts from when it shows open.
        opening = max((valve.opening_time for loop in loops for valve in loop.valves), default=0.0)
        if (ran and all(ev.ready(loop) for loop in loops)) or ev.reached(
            previous.began + 2 * opening + settings.run + EXERCISE_GRACE
        ):
            self.exercise_ended[pump.slug] = ev.now
            return False
        self.begin_exercise(pump, loops, runs, replace(previous, started=started))
        return True

    def finish_exercise(self, pump: Pump, previous: ExerciseState) -> bool:
        """Stop the pump of an exercise that ended without overrun, while it may still run.

        A pump that a wanted loop needs runs on for it, and a switch that is not
        observed shows nothing to wait for.
        """
        ev = self.ev
        if pump.switch is None or any(loop in self.wanted for loop in ev.loops_of(pump)):
            return False
        if ev.switch(pump.switch) is not True and ev.pending(pump.switch) != ON:
            return False
        self.next_exercise = replace(previous, done=True)
        ev.reasons[pump.switch] = "exercise over"
        return True

    def start_exercise(self, settings: Exercise) -> None:
        """Start the exercise of the first pump that is due.

        A switched pump whose switch is not observed may be running, so it is not
        exercised, and a pump whose last exercise ended within the interval, having
        given up or only been proposed in Dry run, waits for the others.
        """
        ev = self.ev
        for pump in self.plant.pumps:
            if pump.switch is not None and ev.switch(pump.switch) is None:
                continue
            ended = self.exercise_ended.get(pump.slug)
            if ended is not None and not ev.reached(ended + settings.interval):
                continue
            loops, runs = self.exercise_loops(pump)
            if loops and (
                (runs and pump.switch is not None and self.due(pump.switch, settings))
                or any(self.due(valve.entity, settings) for loop in loops for valve in loop.valves)
            ):
                self.begin_exercise(pump, loops, runs, ExerciseState(pump.slug, ev.now))
                return

    def exercise_idle(self) -> bool:
        """Nothing else runs: no loop is wanted, the source is at rest, and no other pump runs."""
        ev = self.ev
        if ev.forced_off or self.wanted or "mode" in ev.reasons:
            return False
        if ev.state.source_request or ev.source_may_run():
            return False
        exercised = ev.state.exercise.pump if ev.state.exercise is not None else None
        return not any(
            pump.switch is not None
            and pump.slug != exercised
            and (ev.switch(pump.switch) is True or ev.pending(pump.switch) == ON)
            for pump in self.plant.pumps
        )

    def exercise_loops(self, pump: Pump) -> tuple[list[Loop], bool]:
        """The loops of a pump to open in an exercise, and whether its switched pump runs.

        A loop opens when it runs in the exercise's mode, its valves are armed
        and available, and in cooling its checks against condensation release.
        The pump runs only when it is armed and available and no other loop of
        it may pass flow, and without it only loops with valves are exercised.
        """
        ev, label = self.ev, self.exercise_label

        def carries(loop: Loop) -> bool:
            return label in loop.modes and not ev.guard_blocks(loop, label, exercise=True)

        loops = ev.loops_of(pump)
        chosen = [
            loop
            for loop in loops
            if carries(loop) and all(ev.usable(valve.entity) for valve in loop.valves)
        ]
        runs = (
            pump.switch is not None
            and ev.usable(pump.switch)
            and not self.pump_blocked(pump, exercise=True)
            and not any(
                not carries(loop) and (not loop.valves or ev.may_pass(loop)) for loop in loops
            )
        )
        if not runs:
            chosen = [loop for loop in chosen if loop.valves]
        return chosen, runs

    def due(self, entity: str, settings: Exercise) -> bool:
        """An output has not been seen on for the exercise interval."""
        since = self.ev.idle_times.get(entity)
        return since is not None and self.ev.reached(since + settings.interval)

    def begin_exercise(
        self, pump: Pump, loops: list[Loop], runs: bool, exercise: ExerciseState
    ) -> None:
        """Run an exercise now: its loops are wanted, and its pump runs only if ``runs``."""
        ev = self.ev
        self.exercised = set(loops)
        self.exercise_runs = runs
        self.wanted |= self.exercised
        self.next_exercise = exercise
        for loop in loops:
            ev.reasons[str(loop.ref)] = "exercise"
        if runs and pump.switch is not None:
            ev.reasons[pump.switch] = "exercise"

    @property
    def exercising(self) -> str | None:
        """The slug of the pump whose exercise runs now, not one that is stopping."""
        exercise = self.next_exercise
        return None if exercise is None or exercise.done else exercise.pump

    def exercise_stops(self, pump: Pump) -> bool:
        """The pump belongs to an exercise that must not run it, or that is over."""
        exercise = self.next_exercise
        return (
            exercise is not None
            and exercise.pump == pump.slug
            and (exercise.done or not self.exercise_runs)
        )
