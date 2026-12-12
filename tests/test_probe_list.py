# Kalico's probe list: eddy-ng registers itself in it, and its static probe
# adds the axis twist compensation like Kalico's probes
import types

import pytest

from fakes import ConfigError, FakeGcmd, FakeGcode, FakePrinter
from probe_eddy_ng import probe_eddy_ng as pen
from probe_eddy_ng.params import ProbeEddyParams
from probe_eddy_ng.probe_eddy_ng import ProbeEddy


# Kalico's ProbeList.get_list and add_probe_object (klippy/extras/probe.py)
class FakeProbeList:
    @staticmethod
    def get_list(printer):
        probes = printer.lookup_object("probe_list", None)
        if probes is None:
            probes = FakeProbeList()
            printer.add_object("probe_list", probes)
        return probes

    def __init__(self):
        self.probes = {}
        self.default_probe = None

    def add_probe_object(self, obj, config):
        if obj.probe_name in self.probes:
            raise config.error(f"Duplicate probe name {obj.probe_name}")
        if obj.is_default_probe:
            obj.printer.add_object("probe", obj)
            self.default_probe = (obj.probe_name, obj)
        self.probes[obj.probe_name] = obj
        return obj


@pytest.fixture
def kalico(monkeypatch):
    monkeypatch.setattr(pen, "HAS_PROBE_LIST", True)
    monkeypatch.setattr(pen.probe, "ProbeList", FakeProbeList, raising=False)


class FakeToolhead:
    def __init__(self, pos):
        self.pos = list(pos)

    def get_position(self):
        return list(self.pos)

    def manual_move(self, coord, speed):
        self.pos = [p if c is None else c for c, p in zip(coord, self.pos)] + self.pos[len(coord) :]

    def dwell(self, t):
        pass

    def wait_moves(self):
        pass


def new_printer(**objects):
    return FakePrinter(toolhead=FakeToolhead([60.0, 70.0, 5.0]), **objects)


# A ProbeEddy with only what the code under test uses
def make_eddy(section="probe_eddy_ng eddy", printer=None):
    e = object.__new__(ProbeEddy)
    e._printer = printer or new_printer()
    e._gcode = FakeGcode()
    e._full_name = section
    e._name = section.split()[-1]
    e.probe_name = e._name
    e.params = ProbeEddyParams()
    return e


def config_for(section):
    return types.SimpleNamespace(error=ConfigError, get_name=lambda: section)


# --- registering ---


def test_registers_in_kalico_probe_list(kalico):
    e = make_eddy()
    e._register_probe(config_for(e._full_name))
    plist = e._printer.lookup_object("probe_list")
    # the last word of the section name: G-code parameters can't hold a space
    assert set(plist.probes) == {"eddy"}
    assert plist.probes["eddy"] is e
    assert plist.default_probe == ("eddy", e)
    assert e._printer.lookup_object("probe") is e


def test_registers_as_probe_without_probe_list(monkeypatch):
    monkeypatch.setattr(pen, "HAS_PROBE_LIST", False)
    e = make_eddy()
    e._register_probe(config_for(e._full_name))
    assert e._printer.lookup_object("probe") is e
    assert e._printer.lookup_object("probe_list", None) is None


def test_unnamed_section(kalico):
    e = make_eddy(section="probe_eddy_ng")
    e._register_probe(config_for(e._full_name))
    assert set(e._printer.lookup_object("probe_list").probes) == {"probe_eddy_ng"}


# --- axis twist compensation in the static probe ---


# Kalico's map-based axis_twist_compensation (v2026.12.00 and newer), with a
# map that rises along X
class FakeTwist:
    def __init__(self, per_mm=0.0, value=0.0):
        self.per_mm, self.value = per_mm, value
        self.calls = []

    def get_compensation(self, selected_probe):
        return None

    def get_z_compensation_value(self, pos, probe):
        self.calls.append((list(pos), probe))
        return self.value + self.per_mm * pos[0]


# Kalico v2026.11.00's axis_twist_compensation: one correction, for the
# default probe, without a probe argument
class OldFakeTwist:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def get_z_compensation_value(self, pos):
        self.calls.append(list(pos))
        return self.value


class Gcmd(FakeGcmd):
    def respond_info(self, msg, log=True):
        pass


def static_eddy(printer, height):
    e = make_eddy(printer=printer)
    e._tap_offset = 0.0
    e._tap_offset_pos = None
    e._z_homed = lambda: True
    e.calibrated = lambda drive_current=None: True
    e.probe_static_height = lambda duration=0.1: types.SimpleNamespace(value=height)
    return e


def test_run_probe_adds_axis_twist_compensation(kalico):
    twist = FakeTwist(value=0.04)
    e = static_eddy(new_printer(axis_twist_compensation=twist), height=1.9)
    x, y, z = e.run_probe(FakeGcmd())
    # 2.0 + (2.0 - 1.9), plus the compensation at the toolhead position
    assert (x, y, z) == (60.0, 70.0, pytest.approx(2.14))
    # Kalico adds the probe's XY offsets itself
    assert twist.calls == [([60.0, 70.0, 5.0], e)]


def test_run_probe_older_kalico_twist(kalico):
    twist = OldFakeTwist(0.04)
    e = static_eddy(new_printer(axis_twist_compensation=twist), height=1.9)
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(2.14)
    assert twist.calls == [[60.0, 70.0, 5.0]]


def test_run_probe_without_axis_twist_compensation(kalico):
    e = static_eddy(new_printer(), height=1.9)
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(2.1)


def test_run_probe_ignores_twist_without_probe_list(monkeypatch):
    # Klipper's axis_twist_compensation applies itself, and has a different
    # get_z_compensation_value
    monkeypatch.setattr(pen, "HAS_PROBE_LIST", False)
    twist = FakeTwist(value=0.04)
    e = static_eddy(new_printer(axis_twist_compensation=twist), height=1.9)
    e._tap_offset_pos = [40.0, 75.0, 2.0]
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(2.1)
    assert twist.calls == []


# --- the tap offset and the compensation at the tap point ---


def tapped_eddy(twist):
    # a tap whose reading was at toolhead X 40 measured a tap offset of 0.1
    e = static_eddy(new_printer(axis_twist_compensation=twist), height=1.9)
    e._tap_offset = 0.1
    e._tap_offset_pos = [40.0, 75.0, 2.0]
    return e


def test_tap_offset_takes_out_compensation_at_tap_point(kalico):
    twist = FakeTwist(per_mm=0.002)
    e = tapped_eddy(twist)
    # 2.0 + (2.0 - (1.9 + 0.1)), minus the map at the tap point (0.08), plus
    # the map here (0.12): only the map's change since the tap point counts
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(2.04)
    # the tap offset itself stays the sensor's error at the tap
    assert e._tap_offset == 0.1


def test_tap_offset_follows_a_new_map(kalico):
    twist = FakeTwist(per_mm=0.002)
    e = tapped_eddy(twist)
    # e.g. AXIS_TWIST_COMPENSATION_CALIBRATE replaced the map after the tap
    twist.per_mm, twist.value = -0.001, 0.05
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(2.0 - 0.02)


def test_set_tap_offset_round_trip(kalico):
    # setting the tap offset back to what the tap measured (the status
    # value) restores the tap's readings
    e = tapped_eddy(FakeTwist(per_mm=0.002))
    z = e.run_probe(FakeGcmd())[2]
    measured = e._tap_offset
    e.cmd_SET_TAP_OFFSET(Gcmd(ADJUST=0.01))
    assert e._tap_offset == pytest.approx(0.11)
    e.cmd_SET_TAP_OFFSET(Gcmd(VALUE=measured))
    assert e.run_probe(FakeGcmd())[2] == pytest.approx(z)
