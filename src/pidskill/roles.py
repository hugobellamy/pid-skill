"""Engineering role taxonomy over DEXPI 2.0.1 classes.

Uses `isinstance` against pyDEXPI's generated DEXPI class hierarchy directly instead
of maintaining a parallel string-class schema.
"""

from __future__ import annotations

import functools
import re

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.pydexpi_classes import PyDexpiBaseModel
from pydexpi.toolkits.base_model_utils import get_inheritance_from_dexpi_class

from pidskill.values import ObjectNotes, object_tag

# Items an exporter wrote under a fallback DEXPI class, with the class it really holds (a profile property
# `.../unclassified`, e.g. `package_unit` exported as Vessel). Filled while a plant loads.
HELD_CLASS = ObjectNotes()


def held_class(obj: PyDexpiBaseModel) -> str | None:
    return HELD_CLASS.get(obj)


VESSEL_CLASSES: tuple[type, ...] = (
    pc.Vessel,
    pc.Tank,
    pc.PressureVessel,
    pc.ProcessColumn,
    pc.TaggedColumnSection,
    pc.Silo,
    pc.Separator,
    pc.TransportableContainer,
)

EXCHANGER_CLASSES: tuple[type, ...] = (
    pc.HeatExchanger,
    pc.Heater,
    pc.Boiler,
    pc.Furnace,
    pc.CoolingTower,
    pc.AirCoolingSystem,
    pc.SprayCooler,
    pc.SteamGenerator,
    pc.ThinFilmEvaporator,
)

MOVER_CLASSES: tuple[type, ...] = (
    pc.Pump,
    pc.Compressor,
    pc.Blower,
    pc.Fan,
    pc.AirEjector,
    pc.Turbine,
)

DRIVER_CLASSES: tuple[type, ...] = (
    pc.Motor,
    pc.CombustionEngine,
    pc.ElectricGenerator,
)

FLARE_CLASSES: tuple[type, ...] = (
    pc.Flare,
    pc.Chimney,
    pc.WasteGasEmitter,
)

RELIEF_CLASSES: tuple[type, ...] = (
    pc.SpringLoadedGlobeSafetyValve,
    pc.SpringLoadedAngleGlobeSafetyValve,
    pc.RuptureDisc,
    pc.BreatherValve,
)

SAFETY_FITTING_CLASSES: tuple[type, ...] = (pc.SafetyValveOrFitting,)

OFF_PAGE_CLASSES: tuple[type, ...] = (
    pc.PipeOffPageConnector,
    pc.SignalOffPageConnector,
)

# Public role names accepted by `pid list PATH TYPE`.
KNOWN_ROLES: tuple[str, ...] = (
    "equipment",
    "vessel",
    "exchanger",
    "mover",
    "driver",
    "flare",
    "piping",
    "valve",
    "isolation_valve",
    "check_valve",
    "control_valve",
    "on_off_valve",
    "relief",
    "safety_fitting",
    "tee",
    "fitting",
    "spec_break",
    "inline_instrument",
    "off_page",
    "instrument",
    "loop",
)


def is_multiport_valve(obj: PyDexpiBaseModel) -> bool:
    """Whether *obj* is a three-way or four-way operated valve."""
    ports = getattr(obj, "numberOfPorts", None)
    return ports in (
        pc.NumberOfPortsClassification.THREEPORTVALVE,
        pc.NumberOfPortsClassification.FOURPORTVALVE,
    )


# Tag letter codes of modulating control valves and regulators (FV, PCV, LCV, TCV, HCV, PDV ...) and of
# actuated on/off valves (XV, ZV, SDV, ESDV, BDV, MOV, AOV ...). HV is hand-operated: on/off when actuated.
CONTROL_PREFIX = re.compile(r"^(?:[A-Z]{0,3}CV|[FPLTAWK]V|PDV|DPV|FFV)$")
ON_OFF_PREFIX = re.compile(
    r"^(?:XV|ZV|SDV|ESV|ESDV|EBV|BDV|EIV|ROV|USV|MSV|MOV|AOV|SOV|HOV|EV|HV|[A-Z]{0,2}XV)$"
)


def tag_prefix(obj: PyDexpiBaseModel) -> str:
    return (object_tag(obj) or "").split("-")[0].upper()


def actuated_kind(obj: PyDexpiBaseModel, modulating: bool = False) -> str:
    """`control_valve` (modulating) or `on_off_valve` for an actuated valve: the DEXPI `operation`
    (continuous or intermittent) when drawn, else the tag's letter code, else a positioner or a controller
    driving it (`modulating`); an actuated valve that says nothing stays a control valve."""
    op = getattr(obj, "operation", None)
    if op == pc.OperationClassification.CONTINUOUSOPERATION:
        return "control_valve"
    if op == pc.OperationClassification.INTERMITTENTOPERATION:
        return "on_off_valve"
    prefix = tag_prefix(obj)
    if CONTROL_PREFIX.match(prefix):
        return "control_valve"
    if ON_OFF_PREFIX.match(prefix):
        return "control_valve" if prefix == "HV" and modulating else "on_off_valve"
    return "control_valve"


def roles_of(obj: PyDexpiBaseModel, *, actuated: bool = False, modulating: bool = False) -> frozenset[str]:
    """Return every engineering role *obj* plays based on its DEXPI class (and, for a valve, whether it is
    actuated and modulating)."""
    roles: set[str] = set()

    if isinstance(obj, pc.TaggedPlantItem):
        roles.add("equipment")
        held = held_class(obj)
        if held:  # the DEXPI class is a fallback: no vessel/exchanger/mover role from it
            roles.add("package" if "package" in held else "unclassified")
            return frozenset(roles)
        if isinstance(obj, VESSEL_CLASSES):
            roles.add("vessel")
        if isinstance(obj, EXCHANGER_CLASSES):
            roles.add("exchanger")
        if isinstance(obj, MOVER_CLASSES):
            roles.add("mover")
        if isinstance(obj, DRIVER_CLASSES):
            roles.add("driver")
        if isinstance(obj, FLARE_CLASSES):
            roles.add("flare")

    if isinstance(obj, (pc.PipingComponent, pc.PipeOffPageConnector, pc.PropertyBreak)):
        roles.add("piping")

    if isinstance(obj, pc.OperatedValve):
        roles.add("valve")
        if actuated:
            roles.add(actuated_kind(obj, modulating))
        if not is_multiport_valve(obj):
            roles.add("isolation_valve")
    elif isinstance(obj, pc.CheckValve):
        roles.add("valve")
        roles.add("check_valve")
    elif isinstance(obj, RELIEF_CLASSES):
        roles.add("relief")
        roles.add("safety_fitting")
        if not isinstance(obj, pc.RuptureDisc):
            roles.add("valve")
    elif isinstance(obj, SAFETY_FITTING_CLASSES):
        roles.add("safety_fitting")
        # the generic class with a set pressure is a relief device whose kind was not drawn more precisely
        if (
            getattr(obj, "setPressureHigh", None) is not None
            or getattr(obj, "setPressureLow", None) is not None
        ):
            roles.add("relief")
            roles.add("valve")

    if isinstance(obj, pc.PipeTee):
        roles.add("tee")
    elif isinstance(obj, pc.PipeFitting):
        roles.add("fitting")

    if isinstance(obj, pc.PropertyBreak):
        roles.add("spec_break")
    if isinstance(obj, pc.InlineMeasuringElement):
        roles.add("inline_instrument")
    if isinstance(obj, OFF_PAGE_CLASSES):
        roles.add("off_page")
    if isinstance(obj, pc.ProcessInstrumentationFunction):
        roles.add("instrument")
    if isinstance(obj, pc.InstrumentationLoopFunction):
        roles.add("loop")

    return frozenset(roles)


def matches_type(
    obj: PyDexpiBaseModel, query: str, *, actuated: bool = False, modulating: bool = False
) -> bool:
    """Whether *obj* matches a role name (`relief`, `valve`) or a DEXPI class name (`BallValve`)."""
    q = query.strip().lower().replace("-", "_").replace(" ", "_")
    if not q:
        return False
    if q in roles_of(obj, actuated=actuated, modulating=modulating):
        return True
    q_flat = q.replace("_", "")
    if q in KNOWN_ROLES and held_class(obj):  # a role word, on an item whose DEXPI class is only a fallback
        return False
    return q_flat in _class_names(type(obj))


@functools.cache
def _class_names(cls: type) -> frozenset[str]:
    """The lowercased names of a DEXPI class and the classes it inherits from."""
    return frozenset(c.__name__.lower() for c in get_inheritance_from_dexpi_class(cls))
