"""Every form saved with its own values keeps every key of the full example plant file.

The full example names every key the plant file reads, so a key added to the
format without a form that shows it still survives each form's save. The forms
edit the canonical plant file, as the flows do, where a default is left out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from custom_components.hydronicus.core.model import LoopRef, title_from_slug
from custom_components.hydronicus.core.plant_file import export_plant, parse_plant
from custom_components.hydronicus.flows import documents as docs

FULL_EXAMPLE = Path(__file__).parents[1] / "docs" / "examples" / "full-plant.yaml"


def _canonical() -> dict[str, Any]:
    """The full example as the flows hold it: exported, with names only where they differ.

    A form stores a name only when it reads differently from its slug, so a loop
    named Ceiling with the slug ceiling loses its name and keeps its title.
    """
    document = export_plant(parse_plant(yaml.safe_load(FULL_EXAMPLE.read_text(encoding="utf-8"))))
    tables = [document["loops"], *(zone["loops"] for zone in document["zones"].values())]
    for table in tables:
        for slug, loop in table.items():
            if loop.get("name") == title_from_slug(slug):
                del loop["name"]
    return document


FULL = _canonical()

type Save = Callable[[dict[str, Any]], dict[str, Any]]


def _paths(value: object, prefix: str = "") -> Iterator[str]:
    """Every key path of a document, down through mappings."""
    if isinstance(value, Mapping):
        for key, inner in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield path
            yield from _paths(inner, path)


def _plant(document: dict[str, Any]) -> dict[str, Any]:
    edited = docs.with_plant(document, docs.plant_values(document))
    mode = document["source"]["mode"]
    return docs.with_mode(edited, mode["entity"], mode["heat"], mode["cool"])


def _plant_without_sections(document: dict[str, Any]) -> dict[str, Any]:
    """The Plant form as it is sent with its collapsed sections left out."""
    values = docs.plant_values(document)
    shown = {key: value for key, value in values.items() if not isinstance(value, dict)}
    return docs.with_plant(document, shown)


def _pump(slug: str) -> Save:
    return lambda document: docs.with_pump(document, slug, docs.pump_values(document, slug))[0]


def _loop(zone: str | None, slug: str) -> Save:
    return lambda document: docs.with_loop(
        document, zone, slug, docs.loop_values(document, zone, slug)
    )[0]


def _zone(slug: str) -> Save:
    def save(document: dict[str, Any]) -> dict[str, Any]:
        name = docs.title(docs.zones(document)[slug], slug)
        return docs.with_zone(document, slug, docs.zone_values(document, slug), name)[0]

    return save


SAVES: dict[str, Save] = {
    "plant": _plant,
    "plant without sections": _plant_without_sections,
    **{f"pump {slug}": _pump(slug) for slug in FULL["pumps"]},
    **{f"plant loop {slug}": _loop(None, slug) for slug in FULL["loops"]},
    **{f"zone {slug}": _zone(slug) for slug in FULL["zones"]},
    **{
        f"loop {LoopRef(zone, slug)}": _loop(zone, slug)
        for zone, settings in FULL["zones"].items()
        for slug in settings["loops"]
    },
}


@pytest.mark.parametrize("save", SAVES.values(), ids=SAVES.keys())
def test_a_form_saved_with_its_own_values_keeps_every_key(save: Save) -> None:
    edited = save(deepcopy(FULL))
    assert sorted(set(_paths(FULL)) - set(_paths(edited))) == []
    assert parse_plant(edited) == parse_plant(FULL)
