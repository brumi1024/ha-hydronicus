"""Control equipment switched off: a grace before the off sequence.

The switch keeps a live Plant under control for ``CONTROL_GRACE``, starting no
source, so that switching it straight on again stops nothing. Only the switch
gets the grace: a Plant being replaced or an invalid configuration stops at once,
and an off sequence that has started never waits again.
"""

from __future__ import annotations

import json
from dataclasses import replace

from custom_components.hydronicus.core.model import Mode
from custom_components.hydronicus.core.step import (
    CONTROL_GRACE,
    TICK,
    Observations,
    State,
    step,
)

from .test_going_live import OUTPUTS, PLANT, REQUEST, dry_run, found
from .test_step import NOW, OFF, ON, targets

T = NOW + 600.0


def heating() -> State:
    """A live Plant heating the calling zone with its heat pump."""
    state, desired, _ = step(PLANT, found(), dry_run(), NOW)
    state, desired, _ = step(PLANT, found(), state, T - 1.0)
    assert state.live and desired.reasons["source"] == "requested"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]
    return state


def switched_off(observations: Observations | None = None) -> Observations:
    return replace(observations or found(), control=False, switched_off=True)


def forced_off(observations: Observations | None = None) -> Observations:
    """Control off for something other than its switch, such as an invalid configuration."""
    return replace(observations or found(), control=False, switched_off=False)


def test_control_equipment_switched_off_runs_on_through_its_grace() -> None:
    state, desired, due = step(PLANT, switched_off(), heating(), T)

    assert state.live and state.off_sequence_at == T + CONTROL_GRACE
    assert desired.mode is Mode.HEAT and "mode" not in desired.reasons
    assert desired.reasons["source"] == "requested"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]
    assert desired.reasons["control"].startswith("switched off")
    assert due is not None and due <= CONTROL_GRACE + TICK, "it wakes when the grace ends"

    # Later in the grace, and after a restart in it, nothing changes either.
    state, desired, _ = step(PLANT, switched_off(), state, T + 30.0)
    restored = State.from_dict(json.loads(json.dumps(state.to_dict())))
    state, desired, _ = step(PLANT, switched_off(), restored, T + 31.0)
    assert state.off_sequence_at == T + CONTROL_GRACE
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]


def test_switched_on_again_in_the_grace_the_plant_goes_on_as_before() -> None:
    state, _, _ = step(PLANT, switched_off(), heating(), T)
    state, desired, _ = step(PLANT, found(), state, T + 3.0)

    assert state.live and state.off_sequence_at is None
    assert "control" not in desired.reasons
    assert desired.reasons["source"] == "requested"
    assert targets(desired, *OUTPUTS) == [ON, ON, ON]

    # Switched off again, it gets a whole grace anew.
    state, _, _ = step(PLANT, switched_off(), state, T + 10.0)
    assert state.off_sequence_at == T + 10.0 + CONTROL_GRACE


def test_the_off_sequence_starts_when_the_grace_ends() -> None:
    state, _, _ = step(PLANT, switched_off(), heating(), T)
    state, desired, _ = step(PLANT, switched_off(), state, T + CONTROL_GRACE)

    assert desired.reasons["mode"] == "stopping heat before off"
    assert desired.outputs[REQUEST] == OFF, "at once, without the minimum on time"
    assert "control" not in desired.reasons
    assert state.live and state.off_sequence_at == T + CONTROL_GRACE


def test_anything_but_the_switch_starts_the_off_sequence_at_once() -> None:
    state, desired, _ = step(PLANT, forced_off(), heating(), T)

    assert state.off_sequence_at == T
    assert desired.reasons["mode"] == "stopping heat before off"
    assert desired.outputs[REQUEST] == OFF

    # Once started, the off sequence never waits again, even when only the switch keeps it off.
    state, desired, _ = step(PLANT, switched_off(), state, T + 5.0)
    assert state.off_sequence_at == T
    assert desired.outputs[REQUEST] == OFF


def test_a_problem_in_the_grace_ends_it_at_once() -> None:
    state, _, _ = step(PLANT, switched_off(), heating(), T)
    state, desired, _ = step(PLANT, forced_off(), state, T + 10.0)

    assert state.off_sequence_at == T + 10.0
    assert desired.outputs[REQUEST] == OFF


def test_the_grace_starts_no_source() -> None:
    # The zone was full and the heat pump off; it calls again just after the switch went off.
    idle = found(on=(), temperatures={"living": 22.0})
    state, desired, _ = step(PLANT, idle, heating(), T - 600.0 + 1.0)
    state, desired, _ = step(PLANT, idle, state, T - 1.0)
    assert desired.outputs[REQUEST] == OFF

    state, desired, _ = step(PLANT, switched_off(idle), state, T)
    open_loop = found(on=OUTPUTS[:2], since={OUTPUTS[0]: T - 3600.0, OUTPUTS[1]: T - 600.0})
    state, desired, _ = step(PLANT, switched_off(open_loop), state, T + 30.0)

    assert desired.reasons["source"] == "not started while Control equipment is off"
    assert desired.outputs[REQUEST] == OFF
    assert not state.source_request


def test_dry_run_has_no_grace() -> None:
    state, desired, _ = step(PLANT, switched_off(), dry_run(), T)

    assert not state.live and state.dry_run
    assert state.off_sequence_at is None
    assert "control" not in desired.reasons
