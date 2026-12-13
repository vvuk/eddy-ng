# Kalico's probe list: eddy-ng registers itself and a tap probe, "<name>_tap",
# and its static probe adds the axis twist compensation like Kalico's probes
import types

import pytest

from fakes import CommandError, ConfigError, FakeGcmd, FakeGcode, FakePrinter
from probe_eddy_ng import probe_eddy_ng as pen
from probe_eddy_ng.params import ProbeEddyParams
from probe_eddy_ng.probe_eddy_ng import ProbeEddy
from probe_eddy_ng.tap import ProbeEddyTapProbe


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


class FakeSensor:
    def get_drive_current(self):
        return 16


class FakeToolhead:
    def __init__(self, pos):
        self.pos = list(pos)
        self.moves = []

    def get_position(self):
        return list(self.pos)

    def get_status(self, eventtime):
        return {"axis_minimum": [-10.0, -2.0, -5.0, 0.0], "axis_maximum": [155.0, 152.5, 155.0, 0.0]}

    def manual_move(self, coord, speed):
        self.pos = [p if c is None else c for c, p in zip(coord, self.pos)] + self.pos[len(coord) :]
        self.moves.append(list(self.pos[:3]))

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


# What the tap probe uses of ProbeEddy. The sensor reads the bed at bed_z
# (in toolhead Z) under its coil; taps touch the bed tap_z above z_base.
def tap_eddy(tap_z=0.25, tap_adjust_z=0.03, bed_z=0.0):
    e = types.SimpleNamespace(
        _printer=new_printer(),
        _reactor=types.SimpleNamespace(monotonic=lambda: 0.0),
        _full_name="probe_eddy_ng eddy",
        probe_name="eddy",
        params=ProbeEddyParams(),
        offset={"x": -19.8, "y": -0.75},
        _sensor=FakeSensor(),
        _tap_adjust_z=tap_adjust_z,
        taps=[],
        reads=[],
        messages=[],
    )
    toolhead = e._printer.lookup_object("toolhead")

    # the bed is at bed_z; a tap touches it (tap_z above it) if its window,
    # from START_Z above z_base down to TARGET_Z above floor_base, reaches it
    def run_taps(gcmd, orig_drive_current, *args, z_base=0.0, floor_base=None, **kwargs):
        floor_base = z_base if floor_base is None else floor_base
        e.taps.append((gcmd, orig_drive_current, z_base, floor_base, toolhead.get_position()[:2]))
        contact = bed_z + tap_z
        if contact < floor_base + gcmd.get_float("TARGET_Z", e.params.tap_target_z):
            raise CommandError("Tap failed: the dive ended before the bed")
        return contact, 0.002, 0.0

    def run_probe(gcmd=None):
        x, y = toolhead.get_position()[:2]
        e.reads.append((x, y))
        return [x, y, e.params.home_trigger_height + bed_z]

    e.run_taps = run_taps
    e.run_probe = run_probe
    e._z_homed = lambda: True
    e.calibrated = lambda drive_current=None: True
    e._log_msg = e.messages.append
    e.get_lift_speed = lambda gcmd=None: e.params.lift_speed
    return e


def config_for(section):
    return types.SimpleNamespace(error=ConfigError, get_name=lambda: section)


# --- registering ---


def test_registers_in_kalico_probe_list(kalico):
    e = make_eddy()
    e._register_probe(config_for(e._full_name))
    plist = e._printer.lookup_object("probe_list")
    # the last word of the section name: G-code parameters can't hold a space
    assert set(plist.probes) == {"eddy", "eddy_tap"}
    assert plist.probes["eddy"] is e
    assert plist.default_probe == ("eddy", e)
    assert e._printer.lookup_object("probe") is e
    tap_probe = plist.probes["eddy_tap"]
    assert isinstance(tap_probe, ProbeEddyTapProbe)
    assert not tap_probe.is_default_probe


def test_registers_as_probe_without_probe_list(monkeypatch):
    monkeypatch.setattr(pen, "HAS_PROBE_LIST", False)
    e = make_eddy()
    e._register_probe(config_for(e._full_name))
    assert e._printer.lookup_object("probe") is e
    assert e._printer.lookup_object("probe_list", None) is None


def test_unnamed_section(kalico):
    e = make_eddy(section="probe_eddy_ng")
    e._register_probe(config_for(e._full_name))
    assert set(e._printer.lookup_object("probe_list").probes) == {"probe_eddy_ng", "probe_eddy_ng_tap"}


# --- the tap probe ---


def test_tap_probe_reports_contact():
    e = tap_eddy(tap_z=0.25, tap_adjust_z=0.03)
    p = ProbeEddyTapProbe(e)
    assert p.probe_name == "eddy_tap"
    # the nozzle is the probe
    assert p.get_offsets() == (0.0, 0.0, 0.0)
    gcmd = FakeGcmd(SAMPLES=3)
    assert p.run_probe(gcmd, None) == [60.0, 70.0, pytest.approx(0.28)]
    assert p.last_z_result == pytest.approx(0.28)
    # the tap gets the command's parameters, and the drive current to
    # restore after it, at the requested position
    assert e.taps == [(gcmd, 16, 0.0, 0.0, [60.0, 70.0])]
    assert e.messages[-1] == "Tap contact at z=0.280 (tap at z=0.250)"


def test_tap_probe_dives_deeper_over_a_low_bed():
    # a low corner: the bed is 0.575 below where Z=0 was set, past the floor
    # of a tap from Z=0 (tap_target_z -0.25)
    e = tap_eddy(tap_z=0.0, tap_adjust_z=0.0, bed_z=-0.575)
    p = ProbeEddyTapProbe(e)
    assert p.run_probe(FakeGcmd()) == [60.0, 70.0, pytest.approx(-0.575)]
    # the sensor read with its coil over the tap point
    assert e.reads == [(pytest.approx(79.8), pytest.approx(70.75))]
    # the floor follows the reading, the start stays where a tap from Z=0
    # starts; back over the point
    _, _, z_base, floor_base, xy = e.taps[0]
    assert (z_base, floor_base) == (0.0, pytest.approx(-0.575))
    assert xy == [60.0, 70.0]


def test_tap_probe_starts_higher_over_a_high_bed():
    e = tap_eddy(tap_z=0.0, tap_adjust_z=0.0, bed_z=0.8)
    assert ProbeEddyTapProbe(e).run_probe(FakeGcmd())[2] == pytest.approx(0.8)
    # the start follows the reading, the floor stays where a tap from Z=0 has it
    _, _, z_base, floor_base, _ = e.taps[0]
    assert (z_base, floor_base) == (pytest.approx(0.8), 0.0)


def test_tap_probe_lifts_before_moving_sideways():
    # e.g. after a paper check at Z 0.1: the first move is straight up
    e = tap_eddy()
    toolhead = e._printer.lookup_object("toolhead")
    toolhead.pos = [60.0, 70.0, 0.1]
    ProbeEddyTapProbe(e).run_probe(FakeGcmd())
    assert toolhead.moves[0] == [60.0, 70.0, e.params.tap_start_z]


def test_tap_probe_refuses_nan():
    e = tap_eddy(bed_z=float("nan"))
    with pytest.raises(CommandError, match="more than 1.0mm from Z=0"):
        ProbeEddyTapProbe(e).run_probe(FakeGcmd())
    assert e.taps == []


@pytest.mark.parametrize("bed_z", [-1.5, 2.0])
def test_tap_probe_refuses_a_bed_far_from_z0(bed_z):
    # a wrong reading would move the tap's start and floor with it
    e = tap_eddy(bed_z=bed_z)
    p = ProbeEddyTapProbe(e)
    with pytest.raises(CommandError, match="more than 1.0mm from Z=0"):
        p.run_probe(FakeGcmd())
    assert e.taps == []
    # no move below the read height
    assert all(m[2] >= e.params.home_trigger_height for m in e._printer.lookup_object("toolhead").moves)


@pytest.mark.parametrize("state", ["unhomed", "uncalibrated"])
def test_tap_probe_checks_state_before_moving(state):
    e = tap_eddy()
    if state == "unhomed":
        e._z_homed = lambda: False
    else:
        e.calibrated = lambda drive_current=None: False
    with pytest.raises(CommandError):
        ProbeEddyTapProbe(e).run_probe(FakeGcmd())
    assert e._printer.lookup_object("toolhead").moves == []
    assert e.reads == [] and e.taps == []


def test_tap_probe_sensor_out_of_reach():
    # the coil would be past X max: tap from Z=0 as before
    e = tap_eddy(tap_z=0.1, bed_z=-0.1)
    e._printer.lookup_object("toolhead").pos = [150.0, 70.0, 5.0]
    p = ProbeEddyTapProbe(e)
    assert p.run_probe(FakeGcmd())[:2] == [150.0, 70.0]
    assert e.reads == []
    assert e.taps[0][2:4] == (0.0, 0.0)


def test_tap_probe_adjust_z():
    p = ProbeEddyTapProbe(tap_eddy(tap_z=0.25, tap_adjust_z=0.03))
    assert p.run_probe(FakeGcmd(ADJUST_Z=-0.01))[2] == pytest.approx(0.24)


def test_tap_probe_multi_probe_takes_kalico_context():
    p = ProbeEddyTapProbe(tap_eddy())
    p.multi_probe_begin(object())
    p.multi_probe_end(object())
    p.multi_probe_begin()
    p.multi_probe_end()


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
