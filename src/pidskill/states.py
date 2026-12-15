"""Valve states as short codes: the overlay's normal position and lock, and the drawn fail action."""

from __future__ import annotations

from pidskill.plant import ItemRef
from pidskill.topology import PlantTopology

NORMAL_CODE = {"open": "NO", "closed": "NC", "throttled": "throttled"}
LOCK_CODE = {"locked_open": "LO", "locked_closed": "LC", "car_seal_open": "CSO", "car_seal_closed": "CSC"}
FAIL_CODE = {"closed": "FC", "open": "FO", "last": "FL"}

_FAIL_WORDS = {
    "closed": ("fc", "fail closed", "fail close", "failclose", "closes", "closed", "fail to close"),
    "open": ("fo", "fail open", "failopen", "opens", "open", "fail to open"),
    "last": (
        "fl",
        "fail last",
        "faillast",
        "fail locked",
        "fail lock",
        "failretainposition",
        "fail in place",
        "fail retain position",
        "fail as is",
        "fai",
        "last",
    ),
}


def fail_word(text: str | None) -> str | None:
    """`closed`, `open` or `last`: a fail action as drawn (`FailClose`) or written (`FC`), else the text."""
    t = (text or "").strip().lower().replace("_", " ").replace("-", " ")
    if not t:
        return None
    for word, spellings in _FAIL_WORDS.items():
        if t in spellings:
            return word
    if "clos" in t:
        return "closed"
    if "open" in t:
        return "open"
    if "last" in t or "retain" in t or "lock" in t:
        return "last"
    return t


def fail_code(topo: PlantTopology, ref: ItemRef) -> str | None:
    """`FC`, `FO` or `FL`: the actuator's DEXPI fail action, else the overlay's fail position."""
    act = topo.actuated_valves.get(ref.qualified_key)
    ov = topo.plant.override_for(ref)
    word = fail_word((act and act.fail_action) or (ov and ov.fail_position) or None)
    return FAIL_CODE.get(word, word) if word else None


def lock_code(topo: PlantTopology, ref: ItemRef) -> str | None:
    """`LO`, `LC`, `CSO` or `CSC` from the overlay's locked state."""
    ov = topo.plant.override_for(ref)
    return LOCK_CODE[ov.locked_state] if ov and ov.locked_state else None


def valve_state(topo: PlantTopology, ref: ItemRef) -> str:
    """`NO`, `NC, LC`, `NO, CSO`, `FC` ...: normal position, lock, then fail action."""
    ov = topo.plant.override_for(ref)
    normal = NORMAL_CODE[ov.normal_position] if ov and ov.normal_position else None
    return ", ".join(c for c in (normal, lock_code(topo, ref), fail_code(topo, ref)) if c)


def is_closed(topo: PlantTopology, ref: ItemRef) -> bool:
    """Normally closed: drawn NC, or locked or car-sealed closed."""
    ov = topo.plant.override_for(ref)
    return bool(
        ov and (ov.normal_position == "closed" or ov.locked_state in ("locked_closed", "car_seal_closed"))
    )


def secured_open(topo: PlantTopology, ref: ItemRef) -> bool:
    """Locked or car-sealed open."""
    ov = topo.plant.override_for(ref)
    return bool(ov and ov.locked_state in ("locked_open", "car_seal_open"))
