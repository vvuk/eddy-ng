# The unhomed start check (ProbeEddy._probe_to_start_position_unhomed) when
# the sensor gives no reading: amplitude-high means the bed is far, so homing
# goes ahead; amplitude-low means too close; no flag at all is an error.

import pytest

from fakes import CommandError, FakePrinter
from probe_eddy_ng.params import ProbeEddyParams
from probe_eddy_ng.probe_eddy_ng import ProbeEddy

CONVERSION = 1.0 / 246  # 250 samples/s
QUERY = 0.002  # one latched status query


class Sensor:
    """The latched status a far bed gives: `empty` reads between each that shows the flag."""

    def __init__(self, flag, empty=0):
        self.flag, self.empty = flag, empty
        self.reads = 0
        self.t = 0.0

    def get_rcount_sec(self):
        return CONVERSION

    def latched_status_str(self):
        self.t += QUERY
        self.reads += 1
        if self.flag and self.reads % (self.empty + 1) == 0:
            return f"UNREADCONV0 {self.flag}"
        return ""


class Toolhead:
    def __init__(self):
        self.pos = [75.0, 75.0, 231.5, 0.0]
        self.moves = []
        self.set_z = None

    def get_position(self):
        return list(self.pos)

    def set_position(self, pos, homing_axes=""):
        self.pos = list(pos)
        self.set_z = pos[2]

    def get_kinematics(self):
        return type("Kin", (), {"limits": [(0, -1), (0, -1), (1.0, -1.0)],
                                "rails": [None, None, type("Rail", (), {"get_range": lambda self: (-5.0, 155.0)})()]})()

    def manual_move(self, coord, speed):
        self.moves.append(coord[2])
        self.pos[2] = coord[2]

    def get_last_move_time(self):
        return 0.0


def unhomed_start(sensor):
    th = Toolhead()
    e = object.__new__(ProbeEddy)
    e._printer = FakePrinter(toolhead=th)
    e._toolhead = th
    e._reactor = type("Reactor", (), {"monotonic": lambda self: sensor.t})()
    e._name = "probe_eddy_ng test"
    e.params = ProbeEddyParams()
    e._sensor = sensor
    e._sampler = type("Sampler", (), {"get_height_now": lambda self, max_wait_time=1.0: None,
                                      "wait_for_sample_at_time": lambda self, *a, **k: True})()
    e._home_start_height = 4.0
    e._xy_homed = lambda: True
    e.sampler_is_active = lambda: True
    e.calibrated = lambda drive_current=None: True
    e._probe_to_start_position_unhomed()
    return th


@pytest.mark.parametrize("empty", [0, 1, 4, 5, 7, 10])
def test_amplitude_high_between_empty_reads_lets_homing_go_ahead(empty):
    # far from the bed every conversion flags AHE, but the polls in between
    # read the latched status empty
    th = unhomed_start(Sensor("ERR_AHE", empty))
    assert th.moves == []


def test_the_status_is_read_across_several_conversions():
    s = Sensor("ERR_AHE")
    unhomed_start(s)
    assert s.reads >= 5 and s.t >= 4 * CONVERSION


def test_amplitude_low_means_too_close():
    th = unhomed_start(Sensor("ERR_ALE", 3))
    # moves the bed away by the start height before homing
    assert len(th.moves) == 1 and th.moves[0] - th.set_z == pytest.approx(4.0)


def test_no_flag_at_all_is_an_error():
    with pytest.raises(CommandError, match="Got errors from sensor during homing"):
        unhomed_start(Sensor(None))
