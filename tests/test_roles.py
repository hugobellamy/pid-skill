"""Tests for DEXPI value helpers, pressure conversion, and engineering role taxonomy."""

import pytest
from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.pydexpi_classes import MultiLanguageString, PhysicalQuantity, Undefined

from pidskill.roles import matches_type, roles_of
from pidskill.values import clean_value, fmt_quantity, mls_text, pressure_barg


def test_clean_value_and_mls_text():
    assert clean_value(None) is None
    assert clean_value(Undefined()) is None
    assert clean_value("   ") is None
    assert clean_value("  P-101 ") == "P-101"
    mls = MultiLanguageString(singleLanguageStrings=[pc.SingleLanguageString(value="Feed Tank")])
    assert mls_text(mls) == "Feed Tank"
    assert mls_text("Plain") == "Plain"


def test_fmt_quantity_and_pressure_barg():
    q = PhysicalQuantity(value=9.5, unit="PressureGaugeUnit.Bar")
    assert "9.5" in (fmt_quantity(q) or "")
    assert pressure_barg("9.5 barg") == pytest.approx(9.5)
    assert pressure_barg("600 kPa g") == pytest.approx(6.0)
    assert pressure_barg("5000 mbar g") == pytest.approx(5.0)
    assert pressure_barg("1.5 MPa g") == pytest.approx(15.0)
    assert pressure_barg("not a pressure") is None


def test_equipment_and_relief_roles():
    tank = pc.Tank(id="T1", tagName="T-101")
    pump = pc.CentrifugalPump(id="P1", tagName="P-101")
    hx = pc.TubularHeatExchanger(id="E1", tagName="E-201")
    psv = pc.SpringLoadedGlobeSafetyValve(id="PSV1")

    assert {"equipment", "vessel"} <= roles_of(tank)
    assert {"equipment", "mover"} <= roles_of(pump)
    assert {"equipment", "exchanger"} <= roles_of(hx)
    assert {"relief", "valve"} <= roles_of(psv)
    assert matches_type(tank, "vessel") and matches_type(tank, "Tank")
    assert not matches_type(tank, "mover")


def test_valve_role_split():
    gate = pc.GateValve(id="V1", pipingComponentName="V-101")
    check = pc.SwingCheckValve(id="CV1", pipingComponentName="CV-101")
    fcv = pc.GlobeValve(id="FV1", pipingComponentName="FV-101")
    xv = pc.BallValve(id="XV1", pipingComponentName="XV-101")

    assert "isolation_valve" in roles_of(gate)
    assert "check_valve" in roles_of(check) and "isolation_valve" not in roles_of(check)
    assert "control_valve" in roles_of(fcv, actuated=True)
    assert "on_off_valve" not in roles_of(fcv, actuated=True)
    assert "on_off_valve" in roles_of(xv, actuated=True)
    assert "control_valve" not in roles_of(xv, actuated=True)
