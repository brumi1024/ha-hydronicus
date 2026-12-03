"""Plant file documents as the flows edit them.

A flow holds the whole plant file as plain data. Each form reads its values
from the document and writes them back into a copy, and keeps every setting it
does not show: a valve's readiness sensor, a sensor's maximum age, or a digital
thermostat's deltas survive an edit of the zone. The flows then check the copy
as a whole Plant before they keep it.

Slugs are made from names when an object is created and never change; a name
is stored only when it reads differently from its slug.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from copy import deepcopy
from typing import Any, Final
from uuid import uuid4

from homeassistant.util import slugify

from ..core.model import (
    DEFAULT_EXERCISE_INTERVAL,
    DEFAULT_EXERCISE_RUN,
    DEFAULT_FROST_PROTECTION,
    DEFAULT_MAX_HUMIDITY,
    DEFAULT_MIN_OFF,
    DEFAULT_MIN_ON,
    DEFAULT_MODE_DWELL,
    DEFAULT_OPENING_TIME,
    DEFAULT_OVERRUN,
    DEFAULT_POST_RUN,
    DEFAULT_SOURCE_TITLE,
    DEFAULT_SURFACE_MINIMUM,
    DEFAULT_WINDOW_CLOSE_DELAY,
    DEFAULT_WINDOW_OPEN_DELAY,
    DigitalThermostat,
    LoopRef,
    MinFlow,
    Mode,
    Plant,
    Preset,
    RunKind,
    title_from_slug,
)
from ..core.plant_file import PLANT_FILE_FORMAT, SLUG_PATTERN, export_plant

type Document = dict[str, Any]

# The pick option that adds a new pump or loop. A slug never holds a hyphen, and
# the value is a valid translation key, which translates the option's label.
NEW: Final = "add-new"
DEFAULT_PLANT_NAME: Final = "Home"
DEFAULT_LOOP_NAME: Final = "Loop"
_MODES: Final = (Mode.HEAT.value, Mode.COOL.value)
_STRUCTURE: Final = (
    "name",
    "mode_dwell",
    "exercise",
    "frost_protection",
    "source",
    "weather",
    "pumps",
    "loops",
)
_STRUCTURE_WORDS: Final = {
    "name": "name",
    "mode_dwell": "mode dwell",
    "exercise": "exercise",
    "frost_protection": "frost protection",
    "source": "source",
    "weather": "weather forecast",
    "pumps": "pumps",
    "loops": "plant loops",
}


def new_document() -> Document:
    """Return the document of a new Plant, with its ID."""
    return {"hydronicus": PLANT_FILE_FORMAT, "id": str(uuid4()), "name": DEFAULT_PLANT_NAME}


def new_slug(name: str, taken: Collection[str], fallback: str) -> str:
    """Return a slug for a new object named ``name`` that no object in ``taken`` has."""
    base = slugify(name) if name.strip() else ""
    if base == "unknown" or not base:
        base = fallback
    elif not SLUG_PATTERN.fullmatch(base):
        base = f"{fallback}_{base}"
    slug, number = base, 2
    while slug in taken:
        slug, number = f"{base}_{number}", number + 1
    return slug


def title(item: object, slug: str) -> str:
    """Return an object's name, or its slug in words."""
    name = item.get("name") if isinstance(item, Mapping) else None
    return name if isinstance(name, str) and name.strip() else title_from_slug(slug)


def _named(name: str, slug: str) -> dict[str, Any]:
    name = name.strip()
    return {"name": name} if name and name != title_from_slug(slug) else {}


def _mapping(document: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Return a mapping under a key, or an empty one when there is none."""
    value = document.get(key)
    return value if isinstance(value, dict) else {}


def _entity(item: object, key: str = "entity") -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping) and isinstance(value := item.get(key), str):
        return value
    return None


def _entities(items: object, key: str = "entity") -> list[str]:
    if not isinstance(items, list):
        return []
    return [entity for item in items if (entity := _entity(item, key)) is not None]


def _kept(items: object, chosen: Iterable[str], key: str = "entity") -> list[Any]:
    """Return the chosen entities or areas, each with its stored settings kept."""
    stored = {}
    if isinstance(items, list):
        stored = {entity: item for item in items if (entity := _entity(item, key)) is not None}
    return [deepcopy(stored.get(value, value)) for value in dict.fromkeys(chosen)]


def _unshown(old: object, owned: Collection[str]) -> dict[str, Any]:
    """Return a copy of the stored settings a form does not own, which it keeps as they are.

    A form names the keys it writes, so a key it does not know, such as one a
    newer plant file format adds, survives every save of that form.
    """
    if not isinstance(old, Mapping):
        return {}
    return {key: deepcopy(value) for key, value in old.items() if key not in owned}


def _put(target: dict[str, Any], key: str, value: Any) -> None:
    """Set a key, or drop it when the value is empty."""
    if value in (None, "", [], {}):
        target.pop(key, None)
    else:
        target[key] = value


def _put_setting(target: dict[str, Any], key: str, value: Any, old: Mapping[str, Any]) -> None:
    """Set a setting that ``null`` turns off, from a form that shows its value.

    An empty field leaves the key out, which is its default, except where the
    stored document turns the setting off: the form shows that as empty, and
    leaving it empty keeps it off. Only the plant file turns a setting off.
    """
    if value is not None:
        target[key] = value
    elif key in old and old[key] is None:
        target[key] = None


def zones(document: Mapping[str, Any]) -> dict[str, Any]:
    return _mapping(document, "zones")


def pumps(document: Mapping[str, Any]) -> dict[str, Any]:
    return _mapping(document, "pumps")


def plant_loops(document: Mapping[str, Any]) -> dict[str, Any]:
    return _mapping(document, "loops")


# The Plant and its source


def plant_values(document: Mapping[str, Any]) -> dict[str, Any]:
    source = _mapping(document, "source")
    mode = _mapping(source, "mode")
    return {
        "name": document.get("name") or DEFAULT_PLANT_NAME,
        "source_name": source.get("name", DEFAULT_SOURCE_TITLE),
        "request": source.get("request"),
        "mode_select": mode.get("entity"),
        "running_sensor": source.get("running_sensor"),
        "supply": dict(_mapping(source, "supply")),
        "weather": dict(_mapping(document, "weather")),
        "timing": {
            "mode_dwell": document.get("mode_dwell", DEFAULT_MODE_DWELL),
            "post_run": source.get("post_run", DEFAULT_POST_RUN),
            "min_on": source.get("min_on", DEFAULT_MIN_ON),
            "min_off": source.get("min_off", DEFAULT_MIN_OFF),
            "feedback_timeout": source.get("feedback_timeout", 300.0),
        },
        "protection": _protection_values(document),
        "cycling": {key: deepcopy(source[key]) for key in _SOURCE_FILE_KEYS if key in source},
    }


def _protection_values(document: Mapping[str, Any]) -> dict[str, Any]:
    """The exercise and frost protection as the form shows them, on or off with their settings."""
    exercise = document.get("exercise", {})
    settings = exercise if isinstance(exercise, Mapping) else {}
    frost = document.get("frost_protection", DEFAULT_FROST_PROTECTION)
    frost_on = frost not in (None, False)
    return {
        "exercise": exercise not in (None, False),
        "exercise_interval": settings.get("interval", DEFAULT_EXERCISE_INTERVAL),
        "exercise_run": settings.get("run", DEFAULT_EXERCISE_RUN),
        "frost_protection": frost_on,
        "frost_temperature": frost if frost_on else DEFAULT_FROST_PROTECTION,
    }


# The supply keys the Plant form's supply section shows; it keeps every other one.
SUPPLY_FORM_KEYS: Final = (
    "entity",
    "outdoor_sensor",
    "heat_temperature",
    "cool_temperature",
    "minimum",
    "maximum",
    "outdoor_cold",
    "outdoor_warm",
    "heat_cold",
    "heat_warm",
    "heat_minimum",
    "tolerance",
    "max_age",
)
# The source's cycling protection, which the Plant form's cycling section edits
# and every other form keeps as it is.
_SOURCE_FILE_KEYS: Final = (
    "start_threshold",
    "heat_sink_loops",
    "hold_after_demand",
    "heat_sink_overshoot",
    "health_sensor",
    "handover_sensor",
)


# The source keys the Plant form writes; it keeps every other one, such as DHW.
_SOURCE_FORM_KEYS: Final = (
    "name",
    "request",
    "mode",
    "post_run",
    "min_on",
    "min_off",
    "feedback_timeout",
    "running_sensor",
    "supply",
)
# The weather keys the Plant form's weather section shows.
_WEATHER_FORM_KEYS: Final = ("entity", "outdoor_sensor", "max_age")


def with_plant(document: Mapping[str, Any], values: Mapping[str, Any]) -> Document:
    """Return the document with the Plant's name, timing, and source from the form.

    The source's mode select is left out here; the source mode step adds it
    with its options.
    """
    result = deepcopy(dict(document))
    old = _mapping(document, "source")
    # Without the timing section the stored timing stays.
    timing = {
        "mode_dwell": document.get("mode_dwell", DEFAULT_MODE_DWELL),
        "post_run": old.get("post_run", DEFAULT_POST_RUN),
        "min_on": old.get("min_on", DEFAULT_MIN_ON),
        "min_off": old.get("min_off", DEFAULT_MIN_OFF),
        "feedback_timeout": old.get("feedback_timeout", 300.0),
        **(values.get("timing") or {}),
    }
    result["name"] = str(values.get("name", "")).strip()
    result["mode_dwell"] = timing["mode_dwell"]
    # Without the protection section the stored exercise and frost protection stay.
    protection = {**_protection_values(document), **(values.get("protection") or {})}
    result["exercise"] = (
        {"interval": protection["exercise_interval"], "run": protection["exercise_run"]}
        if protection["exercise"]
        else False
    )
    result["frost_protection"] = (
        protection["frost_temperature"] if protection["frost_protection"] else False
    )
    old_weather = _mapping(document, "weather")
    weather = dict(values.get("weather", old_weather) or {})
    if "weather" in values:
        weather = {**_unshown(old_weather, _WEATHER_FORM_KEYS), **weather}
    _put(
        result,
        "weather",
        {key: value for key, value in weather.items() if value is not None}
        if weather.get("entity")
        else None,
    )
    request = values.get("request")
    if not request:
        result.pop("source", None)
        return result
    # Without the cycling section the stored cycling protection stays.
    cycling = values.get("cycling")
    owned = (*_SOURCE_FORM_KEYS, *(_SOURCE_FILE_KEYS if cycling is not None else ()))
    source: dict[str, Any] = {}
    name = str(values.get("source_name") or "").strip()
    if name and name != DEFAULT_SOURCE_TITLE:
        source["name"] = name
    source["request"] = request
    if isinstance(mode := old.get("mode"), Mapping) and mode.get("entity") == values.get(
        "mode_select"
    ):
        source["mode"] = deepcopy(dict(mode))
    source["post_run"] = timing["post_run"]
    source["min_on"] = timing["min_on"]
    source["min_off"] = timing["min_off"]
    if timing["feedback_timeout"] != 300.0:
        source["feedback_timeout"] = timing["feedback_timeout"]
    _put(source, "running_sensor", values.get("running_sensor", old.get("running_sensor")))
    supply = dict(_mapping(old, "supply"))
    if "supply" in values:
        # The form shows only some keys; the others, such as modes, step, and the
        # heating curve's offset, damping, fallback, and limit, stay as they were.
        shown = values.get("supply") or {}
        supply = {key: value for key, value in supply.items() if key not in SUPPLY_FORM_KEYS}
        supply.update(shown)
    if supply.get("entity"):
        source["supply"] = {key: value for key, value in supply.items() if value is not None}
    if cycling is not None:
        _put(source, "start_threshold", cycling.get("start_threshold"))
        _put(source, "heat_sink_loops", list(cycling.get("heat_sink_loops") or []))
        _put(source, "hold_after_demand", cycling.get("hold_after_demand"))
        _put(source, "heat_sink_overshoot", cycling.get("heat_sink_overshoot"))
        _put(source, "health_sensor", cycling.get("health_sensor"))
        _put(source, "handover_sensor", cycling.get("handover_sensor"))
    result["source"] = _source_order({**source, **_unshown(old, owned)})
    return result


def _source_order(source: Mapping[str, Any]) -> dict[str, Any]:
    """Return the source with its keys in the plant file's order where the forms rely on it.

    The name, request, and mode lead; every other key follows in its own order.
    """
    lead = ("name", "request", "mode")
    return {
        **{key: source[key] for key in lead if key in source},
        **{key: value for key, value in source.items() if key not in lead},
    }


def mode_values(document: Mapping[str, Any], entity: str) -> dict[str, Any]:
    mode = _mapping(_mapping(document, "source"), "mode")
    if mode.get("entity") != entity:
        return {}
    return {"heat": mode.get("heat"), "cool": mode.get("cool")}


def with_mode(document: Mapping[str, Any], entity: str, heat: str, cool: str) -> Document:
    result = deepcopy(dict(document))
    source = result.setdefault("source", {})
    source["mode"] = {"entity": entity, "heat": heat, "cool": cool}
    result["source"] = _source_order(source)
    return result


# Pumps


def pump_values(document: Mapping[str, Any], slug: str | None) -> dict[str, Any]:
    if slug is None:
        return {"overrun": DEFAULT_OVERRUN, "min_flow": MinFlow.PATH.value}
    pump = pumps(document).get(slug, {})
    return {
        "name": title(pump, slug),
        "switch": pump.get("switch"),
        "overrun": pump.get("overrun", DEFAULT_OVERRUN),
        "min_flow": pump.get("min_flow", MinFlow.PATH.value),
        "min_flow_loops": list(pump.get("min_flow_loops", [])),
        "supply_temperature": pump.get("supply_temperature"),
        "condensation_switch": pump.get("condensation_switch"),
        "running_sensor": pump.get("running_sensor"),
        "flow_sensor": pump.get("flow_sensor"),
    }


# The pump keys the pump form writes; it keeps every other one.
_PUMP_FORM_KEYS: Final = (
    "name",
    "switch",
    "overrun",
    "driven_by",
    "min_flow",
    "min_flow_loops",
    "supply_temperature",
    "condensation_switch",
    "running_sensor",
    "flow_sensor",
)


def with_pump(
    document: Mapping[str, Any], slug: str | None, values: Mapping[str, Any]
) -> tuple[Document, str]:
    """Return the document with a new or edited pump, and the pump's slug.

    A pump without a switch is driven by the source. Min-flow loops count only
    for a source-driven pump that needs a path, so they are dropped otherwise.
    """
    result = deepcopy(dict(document))
    table = result.setdefault("pumps", {})
    name = str(values.get("name", ""))
    if slug is None:
        slug = new_slug(name, table, "pump")
    pump: dict[str, Any] = _named(name, slug)
    min_flow = values.get("min_flow", MinFlow.PATH.value)
    if switch := values.get("switch"):
        pump["switch"] = switch
        pump["overrun"] = values.get("overrun", DEFAULT_OVERRUN)
    else:
        pump["driven_by"] = "source"
    pump["min_flow"] = min_flow
    if not switch and min_flow == MinFlow.PATH.value:
        _put(pump, "min_flow_loops", list(values.get("min_flow_loops") or []))
    _put(pump, "supply_temperature", values.get("supply_temperature"))
    _put(pump, "condensation_switch", values.get("condensation_switch"))
    old = table.get(slug, {})
    for key in ("running_sensor", "flow_sensor"):
        _put(pump, key, values.get(key, old.get(key)))
    table[slug] = {**pump, **_unshown(old, _PUMP_FORM_KEYS)}
    return result, slug


def with_min_flow(
    document: Mapping[str, Any], slug: str, loops: list[str], *, guaranteed: bool
) -> Document:
    result = deepcopy(dict(document))
    pump = result["pumps"][slug]
    if guaranteed:
        pump["min_flow"] = MinFlow.GUARANTEED.value
        pump.pop("min_flow_loops", None)
    else:
        pump["min_flow"] = MinFlow.PATH.value
        _put(pump, "min_flow_loops", loops)
    return result


def without_pump(document: Mapping[str, Any], slug: str) -> Document:
    result = deepcopy(dict(document))
    pumps(result).pop(slug, None)
    if not result.get("pumps"):
        result.pop("pumps", None)
    return result


def pending_min_flow(document: Mapping[str, Any], slugs: Iterable[str]) -> Document:
    """Return the document as if the pumps whose min-flow loops are still to come had a separator.

    The flows ask for a source-driven pump's min-flow loops only once the loops
    exist, so until then the rest of the Plant is checked without them.
    """
    result = deepcopy(dict(document))
    for slug in slugs:
        pump = pumps(result).get(slug)
        if isinstance(pump, dict):
            pump["min_flow"] = MinFlow.GUARANTEED.value
            pump.pop("min_flow_loops", None)
    return result


def needs_min_flow_loops(document: Mapping[str, Any], slug: str) -> bool:
    pump = pumps(document).get(slug, {})
    return "switch" not in pump and pump.get("min_flow", MinFlow.PATH.value) == MinFlow.PATH.value


def unresolved_min_flow(document: Mapping[str, Any]) -> list[str]:
    """Return the pumps that need min-flow loops and do not name only loops of their own.

    A new source-driven pump has no loops, and a removed loop or one moved to
    another pump leaves a reference behind; the flows ask for these pumps'
    min-flow loops at the end, once the loops exist.
    """
    unresolved = []
    for slug, pump in pumps(document).items():
        if needs_min_flow_loops(document, slug):
            refs = pump.get("min_flow_loops")
            if not refs or own_min_flow_loops(document, slug) != refs:
                unresolved.append(slug)
    return unresolved


def own_min_flow_loops(document: Mapping[str, Any], slug: str) -> list[str]:
    """Return the min-flow loops a pump names that are still loops of that pump."""
    refs = pumps(document).get(slug, {}).get("min_flow_loops")
    if not isinstance(refs, list):
        return []
    own = loop_refs(document, slug)
    return [ref for ref in refs if isinstance(ref, str) and ref in own]


# Loops


def heat_sink_choices(document: Mapping[str, Any]) -> dict[str, str]:
    """Return the loops that may be a heat sink: they heat and do not run with the source."""
    choices: dict[str, str] = {}
    for ref, label in loop_refs(document).items():
        parsed = LoopRef.parse(ref)
        owner = document if parsed.zone is None else zones(document).get(parsed.zone, {})
        loop = _mapping(owner, "loops").get(parsed.loop, {})
        if Mode.HEAT.value in loop.get("modes", [Mode.HEAT.value]) and loop.get("runs") != (
            RunKind.WITH_SOURCE.value
        ):
            choices[ref] = label
    return choices


def loop_refs(document: Mapping[str, Any], pump: str | None = None) -> dict[str, str]:
    """Return every loop's reference with its label, or only the loops of one pump."""
    refs: dict[str, str] = {}
    for zone_slug, zone in zones(document).items():
        loops = zone.get("loops") if isinstance(zone, Mapping) else None
        for slug, loop in (loops if isinstance(loops, Mapping) else {}).items():
            if pump is None or loop.get("pump") == pump:
                refs[str(LoopRef(zone_slug, slug))] = (
                    f"{title(zone, zone_slug)} / {title(loop, slug)}"
                )
    for slug, loop in plant_loops(document).items():
        if pump is None or loop.get("pump") == pump:
            refs[slug] = f"{title(loop, slug)} (plant loop)"
    return refs


def _loop_table(document: Document, zone: str | None) -> dict[str, Any]:
    owner = document if zone is None else document.setdefault("zones", {})[zone]
    loops = owner.setdefault("loops", {})
    assert isinstance(loops, dict)
    return loops


def loop_values(document: Mapping[str, Any], zone: str | None, slug: str | None) -> dict[str, Any]:
    if slug is None:
        return {
            "modes": [Mode.HEAT.value],
            "opening_time": DEFAULT_OPENING_TIME,
            "surface_minimum": DEFAULT_SURFACE_MINIMUM,
            "weight": 1.0,
        }
    owner = document if zone is None else zones(document).get(zone, {})
    loop = _mapping(owner, "loops").get(slug, {})
    valves = loop.get("valves", [])
    opening = [
        item["opening_time"]
        for item in valves
        if isinstance(item, Mapping) and "opening_time" in item
    ]
    runs = loop.get("runs")
    values = {
        "name": title(loop, slug),
        "valves": _entities(valves),
        "pump": loop.get("pump"),
        "modes": [mode for mode in _MODES if mode in loop.get("modes", [Mode.HEAT.value])],
        "surface_temperature": loop.get("surface_temperature"),
        "opening_time": opening[0] if opening else DEFAULT_OPENING_TIME,
        "surface_minimum": loop.get("surface_minimum", DEFAULT_SURFACE_MINIMUM),
        "condensation_switch": loop.get("condensation_switch"),
        "weight": loop.get("weight", 1.0),
    }
    if zone is None:
        values["runs"] = (
            RunKind.WITH_ZONES.value if isinstance(runs, Mapping) else RunKind.WITH_SOURCE.value
        )
        values["with_zones"] = list(runs.get("with_zones", [])) if isinstance(runs, Mapping) else []
    return values


# The loop keys the loop form writes; it keeps every other one.
_LOOP_FORM_KEYS: Final = (
    "name",
    "valves",
    "pump",
    "runs",
    "modes",
    "surface_temperature",
    "surface_minimum",
    "condensation_switch",
    "weight",
)


def with_loop(
    document: Mapping[str, Any], zone: str | None, slug: str | None, values: Mapping[str, Any]
) -> tuple[Document, str]:
    """Return the document with a new or edited loop of a zone, or a plant loop, and its slug."""
    result = deepcopy(dict(document))
    table = _loop_table(result, zone)
    name = str(values.get("name") or "").strip()
    old = table.get(slug, {}) if slug is not None else {}
    if slug is None:
        slug = new_slug(name or DEFAULT_LOOP_NAME, table, "loop")
    # A loop left unnamed reads as its slug, such as Loop 2 for loop_2.
    loop: dict[str, Any] = _named(name, slug)
    opening_time = values.get("opening_time", DEFAULT_OPENING_TIME)
    valves = []
    for item in _kept(old.get("valves"), values.get("valves") or []):
        valve = dict(item) if isinstance(item, Mapping) else {"entity": item}
        _put(valve, "opening_time", None if opening_time == DEFAULT_OPENING_TIME else opening_time)
        valves.append(valve["entity"] if len(valve) == 1 else valve)
    _put(loop, "valves", valves)
    loop["pump"] = values.get("pump")
    if zone is None:
        if values.get("runs") == RunKind.WITH_ZONES.value:
            loop["runs"] = {"with_zones": list(values.get("with_zones") or [])}
        else:
            loop["runs"] = RunKind.WITH_SOURCE.value
    modes = values.get("modes") or [Mode.HEAT.value]
    loop["modes"] = [mode for mode in _MODES if mode in modes]
    _put(loop, "surface_temperature", values.get("surface_temperature"))
    # A surface minimum reads the surface sensor, so it goes with it.
    if "surface_temperature" in loop:
        _put_setting(loop, "surface_minimum", values.get("surface_minimum"), old)
    _put(loop, "condensation_switch", values.get("condensation_switch"))
    weight = values.get("weight", old.get("weight", 1.0))
    _put(loop, "weight", None if weight == 1.0 else weight)
    table[slug] = {**loop, **_unshown(old, _LOOP_FORM_KEYS)}
    return result, slug


def without_loop(document: Mapping[str, Any], zone: str | None, slug: str) -> Document:
    result = deepcopy(dict(document))
    owner = result if zone is None else result["zones"][zone]
    loops = owner.get("loops", {})
    loops.pop(slug, None)
    if not loops:
        owner.pop("loops", None)
    source = result.get("source")
    if isinstance(source, dict) and isinstance(sinks := source.get("heat_sink_loops"), list):
        ref = str(LoopRef(zone, slug))
        _put(source, "heat_sink_loops", [item for item in sinks if item != ref] or None)
    return result


def loops_using(document: Mapping[str, Any], pump: str) -> list[str]:
    """Return the labels of the loops a pump drives."""
    return list(loop_refs(document, pump).values())


# Zones


def zone_values(document: Mapping[str, Any], slug: str | None) -> dict[str, Any]:
    if slug is None:
        return {
            "aggregation": "mean",
            "window_open_delay": DEFAULT_WINDOW_OPEN_DELAY,
            "window_close_delay": DEFAULT_WINDOW_CLOSE_DELAY,
            "max_humidity": DEFAULT_MAX_HUMIDITY,
        }
    zone = zones(document).get(slug, {})
    thermostat = _mapping(zone, "thermostat")
    digital = _mapping(thermostat, "digital")
    presets = _mapping(digital, "presets")
    return {
        "name": title(zone, slug),
        "areas": _entities(zone.get("areas"), "area"),
        "temperature": _entities(zone.get("temperature")),
        "humidity": _entities(zone.get("humidity")),
        "aggregation": zone.get("aggregation", "mean"),
        "thermostat": thermostat.get("external"),
        "presets": {preset.value: presets[preset.value] for preset in Preset if preset in presets},
        "cool_presets": dict(_mapping(digital, "cool_presets")),
        "comfort": {
            "target": digital.get("target", DigitalThermostat().target),
            "cool_target": digital.get("cool_target", DigitalThermostat().cool_target),
        },
        "schedule": dict(_mapping(digital, "schedule")),
        "learning": {
            "mode": digital.get("learning", "off"),
            "weather_aware": digital.get("weather_aware", False),
        },
        "windows": list(zone.get("windows", [])),
        "window_open_delay": zone.get("window_open_delay", DEFAULT_WINDOW_OPEN_DELAY),
        "window_close_delay": zone.get("window_close_delay", DEFAULT_WINDOW_CLOSE_DELAY),
        "max_humidity": zone.get("max_humidity", DEFAULT_MAX_HUMIDITY),
    }


# The zone keys the zone form writes; it keeps every other one, such as its
# window detection, and the zone's loops, which the loop form edits.
_ZONE_FORM_KEYS: Final = (
    "name",
    "areas",
    "temperature",
    "humidity",
    "aggregation",
    "thermostat",
    "windows",
    "window_open_delay",
    "window_close_delay",
    "max_humidity",
)


def with_zone(
    document: Mapping[str, Any], slug: str | None, values: Mapping[str, Any], name: str
) -> tuple[Document, str]:
    """Return the document with a new or edited zone named ``name``, and the zone's slug."""
    result = deepcopy(dict(document))
    table = result.setdefault("zones", {})
    old = table.get(slug, {}) if slug is not None else {}
    if slug is None:
        slug = new_slug(name, table, "zone")
    zone: dict[str, Any] = _named(name, slug)
    _put(zone, "areas", _kept(old.get("areas"), values.get("areas") or [], "area"))
    _put(zone, "temperature", _kept(old.get("temperature"), values.get("temperature") or []))
    _put(zone, "humidity", _kept(old.get("humidity"), values.get("humidity") or []))
    if (aggregation := values.get("aggregation", "mean")) != "mean":
        zone["aggregation"] = aggregation
    if external := values.get("thermostat"):
        zone["thermostat"] = {"external": external}
    else:
        digital = dict(_mapping(_mapping(old, "thermostat"), "digital"))
        for key in ("presets", "cool_presets"):
            presets = values.get(key, digital.get(key)) or {}
            _put(
                digital,
                key,
                {
                    preset.value: presets[preset.value]
                    for preset in Preset
                    if preset is not Preset.SCHEDULE and presets.get(preset.value) is not None
                },
            )
        digital.update(values.get("comfort") or {})
        schedule = dict(values.get("schedule", _mapping(digital, "schedule")) or {})
        _put(digital, "schedule", schedule if schedule.get("entity") else None)
        if "learning" in values:
            learning = values["learning"] or {}
            mode = learning.get("mode", "off")
            _put(digital, "learning", mode if mode != "off" else None)
            _put(digital, "weather_aware", True if learning.get("weather_aware") else None)
        if digital:
            zone["thermostat"] = {"digital": digital}
    _put(zone, "windows", list(dict.fromkeys(values.get("windows") or [])))
    _put(zone, "window_open_delay", values.get("window_open_delay"))
    _put(zone, "window_close_delay", values.get("window_close_delay"))
    _put_setting(zone, "max_humidity", values.get("max_humidity"), old)
    table[slug] = {**zone, **_unshown(old, _ZONE_FORM_KEYS)}
    return result, slug


# Changes


def change_summary(
    old: Mapping[str, Any], old_outputs: Collection[str] | None, plant: Plant
) -> str:
    """Describe what storing ``plant`` over the stored document ``old`` changes.

    It names the zones added, removed, and changed, the outputs added and
    removed, and which Plant settings change, not each field.
    """
    data = export_plant(plant)
    new_zones = zones(data)
    old_zones = {slug: zone for slug, zone in zones(old).items() if isinstance(zone, dict)}
    lines: list[str] = []

    def names(slugs: Iterable[str], table: Mapping[str, Any]) -> str:
        return ", ".join(title(table[slug], slug) for slug in slugs)

    added = [slug for slug in new_zones if slug not in old_zones]
    removed = [slug for slug in old_zones if slug not in new_zones]
    changed = [
        slug for slug in new_zones if slug in old_zones and new_zones[slug] != old_zones[slug]
    ]
    if added:
        lines.append(f"Zones added: {names(added, new_zones)}")
    if removed:
        lines.append(f"Zones removed: {names(removed, old_zones)}")
    if changed:
        lines.append(f"Zones changed: {names(changed, new_zones)}")
    settings = [_STRUCTURE_WORDS[key] for key in _STRUCTURE if data.get(key) != old.get(key)]
    if settings:
        lines.append(f"Plant settings changed: {', '.join(settings)}")
    outputs = set(plant.outputs())
    if old_outputs is None:
        lines.append("The stored Plant is not valid, so every output is listed as new.")
        old_outputs = ()
    if new := sorted(outputs - set(old_outputs)):
        lines.append(f"Outputs added: {', '.join(new)}")
    if gone := sorted(set(old_outputs) - outputs):
        lines.append(f"Outputs removed: {', '.join(gone)}")
    return "\n".join(f"- {line}" for line in lines) if lines else "Nothing changes."
