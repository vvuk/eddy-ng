# EDDY-ng
#
# Copyright (C) 2025  Vladimir Vukicevic <vladimir@pobox.com>
#
# Tap results, the tap filter, and combining multiple taps
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple, final, TYPE_CHECKING

import numpy as np

from .compat import GCodeCommand, manual_probe, HAS_PROBE_RESULT_TYPE
from .liftoff import LiftoffFit

if TYPE_CHECKING:
    from .params import ProbeEddyParams
    from .probe_eddy_ng import ProbeEddy

try:
    import scipy  # noqa
except ImportError:
    scipy = None


@dataclass
class TapResult:
    error: Optional[Exception] = None
    probe_z: float = 0.0
    toolhead_z: float = 0.0
    overshoot: float = 0.0
    tap_time: float = 0.0
    tap_start_time: float = 0.0
    tap_end_time: float = 0.0
    # The move ended without a tap being detected
    missed: bool = False
    # The largest tap signal (drop from a peak, in Hz, the value compared to
    # the threshold) while the toolhead moved at the tap speed, if known
    signal_peak: Optional[float] = None
    # Where the tap was detected on the way down; probe_z, unless the tap
    # position is the lift-off point
    descent_z: float = 0.0
    # Where the nozzle left the bed as the toolhead lifted afterwards
    liftoff: Optional[LiftoffFit] = None


# Where the toolhead was at print time t during a tap, from the toolhead's
# move history. When a tap triggers, the steppers stop, but the history
# still has the whole planned move down to target_z until homing sets the
# halt position (where the toolhead really stopped, tap.toolhead_z) at the
# end of the move; so until the lift, the toolhead was never below that.
def tap_toolhead_z(eddy: ProbeEddy, tap: TapResult, lift_start_time: Optional[float], t: float) -> Optional[float]:
    z = eddy._get_trapq_height(t)
    if z is not None and not tap.missed and lift_start_time is not None and t < lift_start_time:
        z = max(z, tap.toolhead_z)
    return z


@dataclass
class TapConfig:
    threshold: float
    sos: List[List[float]]
    # The frequencies to pass through before a tap is looked for, when
    # they don't come from the calibration (see run_taps)
    safe_freq: Optional[float] = None
    trigger_freq: Optional[float] = None


# The `samples` taps with the lowest standard deviation of probe_z, sorted
# by probe_z, and that standard deviation. Needs at least `samples` taps.
def tap_cluster(taps: List[TapResult], samples: int) -> Tuple[List[TapResult], float]:
    # The lowest-stddev subset of a given size is always a run of
    # consecutive values once they're sorted, so only those need checking.
    taps = sorted(taps, key=lambda t: t.probe_z)
    tap_zs = np.array([t.probe_z for t in taps])
    start = min(range(len(taps) - samples + 1), key=lambda i: np.std(tap_zs[i : i + samples]))
    return taps[start : start + samples], float(np.std(tap_zs[start : start + samples]))


# Compute the average tap_z from a set of tap results, taking the cluster of
# `samples` taps with the lowest standard deviation
def compute_tap_z(taps: List[TapResult], samples: int, req_stddev: float, use_median: bool) -> Tuple[float, float, float]:
    if len(taps) < samples:
        return None, None, None

    cluster, std_min = tap_cluster(taps, samples)

    if std_min > req_stddev:
        return None, std_min, None
    if use_median:
        # the cluster is sorted; use the overshoot of the same tap
        mid = cluster[samples // 2]
        return float(mid.probe_z), std_min, float(mid.overshoot)
    return float(np.mean([t.probe_z for t in cluster])), std_min, float(np.mean([t.overshoot for t in cluster]))


# The tap filter's second-order sections. The default filter at the common
# data rates is precomputed so scipy isn't needed.
def tap_filter_sos(params: ProbeEddyParams, data_rate: int, config_error) -> List[List[float]]:
    # fmt: off
    if params.is_default_butter_config() and data_rate == 250:
        return [
            [ 0.046131802093312926, 0.09226360418662585, 0.046131802093312926, 1.0, -1.3297767184682712, 0.5693902189294331, ],
            [ 1.0, -2.0, 1.0, 1.0, -1.845000600983779, 0.8637525213328747, ],
        ]
    if params.is_default_butter_config() and data_rate == 500:
        return [
            [ 0.013359200027856505, 0.02671840005571301, 0.013359200027856505, 1.0, -1.686278256753083, 0.753714473246724, ],
            [ 1.0, -2.0, 1.0, 1.0, -1.9250515947328444, 0.9299234737648037, ],
        ]
    # fmt: on
    if not scipy:
        raise config_error(
            "ProbeEddy: a custom tap filter (tap_butter_* settings) or a samples_per_second other than 250 or 500 "
            "requires scipy, which is not available; please install scipy or use the defaults"
        )
    return scipy.signal.butter(
        params.tap_butter_order,
        [params.tap_butter_lowcut, params.tap_butter_highcut],
        btype="bandpass",
        fs=data_rate,
        output="sos",
    ).tolist()


# The sensor firmware's tap detection (check_sos_tap), replayed on samples:
# returns, for each sample, the tap signal the firmware compares to the
# threshold (how far the filtered value has dropped from its last peak), or
# None while the tap isn't armed yet or for error (nan) samples, which the
# firmware skips. The filter starts at the first sample at or above
# safe_freq, relative to that sample, and the signal is tracked from the
# first sample at or above trigger_freq.
#
# The firmware filters raw sample values in float32; this filters the same
# differences in Hz, which only scales them (the threshold is scaled the same
# way), so the results match up to rounding.
def replay_tap_signal(sos: List[List[float]], freqs: List[float], safe_freq: float, trigger_freq: float) -> List[Optional[float]]:
    signal: List[Optional[float]] = [None] * len(freqs)
    state = [[0.0, 0.0] for _ in sos]
    offset = None
    armed = False
    start_value = last_value = 0.0

    for i, freq in enumerate(freqs):
        if freq != freq:  # nan
            continue
        if offset is None:
            if freq >= safe_freq:
                offset = freq
            continue

        # direct form II transposed, section by section
        val = freq - offset
        for (b0, b1, b2, _, a1, a2), z in zip(sos, state):
            out = b0 * val + z[0]
            z[0] = b1 * val - a1 * out + z[1]
            z[1] = b2 * val - a2 * out
            val = out

        if not armed:
            if freq < trigger_freq:
                continue
            armed = True

        if val > last_value:
            start_value = val
        signal[i] = start_value - val
        last_value = val

    return signal


# Klipper's probe commands (PROBE, QUAD_GANTRY_LEVEL etc.) select a tap
# with METHOD=tap
def is_tap_request(gcmd: Optional[GCodeCommand]) -> bool:
    return gcmd is not None and gcmd.get("METHOD", "automatic").lower() == "tap"


# Tap at the current XY position, with the same parameters as
# PROBE_EDDY_NG_TAP. Returns the toolhead Z of the tap and the Z where the
# nozzle touched the bed (the tap plus tap_adjust_z). Unlike
# PROBE_EDDY_NG_TAP, it doesn't change the Z position, the gcode offset or
# the sensor tap offset.
#
# z_base: the tap starts relative to it (START_Z), floor_base: it dives
# relative to it (TARGET_Z); both default to Z=0.
def tap_contact(eddy: ProbeEddy, gcmd: GCodeCommand, z_base: float = 0.0, floor_base: Optional[float] = None) -> Tuple[float, float]:
    tap_z, _, _ = eddy.run_taps(gcmd, eddy._sensor.get_drive_current(), z_base=z_base, floor_base=floor_base)
    contact_z = float(tap_z + gcmd.get_float("ADJUST_Z", eddy._tap_adjust_z))
    eddy._log_msg(f"Tap contact at z={contact_z:.3f} (tap at z={tap_z:.3f})")
    return float(tap_z), contact_z


# Probe session for METHOD=tap: taps at the current XY position (taking the
# same parameters as PROBE_EDDY_NG_TAP) and reports where the nozzle touched
# the bed, plus tap_adjust_z. Unlike PROBE_EDDY_NG_TAP, it doesn't change the
# Z position, the gcode offset or the sensor tap offset.
@final
class ProbeEddyTapSession:
    def __init__(self, eddy: ProbeEddy):
        self.eddy = eddy
        self._toolhead = eddy._printer.lookup_object("toolhead")
        self._results = []

    def run_probe(self, gcmd: GCodeCommand, *args: Any, **kwargs: Any):
        th_pos = self._toolhead.get_position()
        tap_z, contact_z = tap_contact(self.eddy, gcmd)

        # The nozzle is the probe, so the bed position is the toolhead position
        if HAS_PROBE_RESULT_TYPE:
            res = manual_probe.ProbeResult(th_pos[0], th_pos[1], contact_z, th_pos[0], th_pos[1], float(tap_z))
        else:
            res = [th_pos[0], th_pos[1], contact_z]
        self._results.append(res)

    def pull_probed_results(self):
        res = self._results
        self._results = []
        return res

    def end_probe_session(self):
        self._results = []


# How far from Z=0 the tap probe accepts the sensor's reading of the bed
TAP_PROBE_MAX_BED_OFFSET = 1.0


# On Kalico, a second probe in its probe list, "<sensor>_tap", that probes
# by tapping at the current XY position, like METHOD=tap on Klipper, but
# first reads the bed there with the sensor and dives relative to it. Kalico's
# probe commands take it as PROBE=<sensor>_tap, and calibrations that compare
# against a reference probe as REFERENCE_PROBE=<sensor>_tap, e.g.
# AXIS_TWIST_COMPENSATION_CALIBRATE: the nozzle touching the bed is the
# reference for the sensor's readings.
@final
class ProbeEddyTapProbe:
    def __init__(self, eddy: ProbeEddy):
        self.eddy = eddy
        self.printer = eddy._printer
        self.name = f"{eddy._full_name} tap"
        self.probe_name = f"{eddy.probe_name}_tap"
        self.is_default_probe = False
        # no rapid scans
        self.mcu_probe = None
        self.last_z_result = 0.0

    @property
    def speed(self) -> float:
        return self.eddy.params.tap_speed

    def get_offsets(self, *args: Any, **kwargs: Any):
        # The nozzle is the probe
        return (0.0, 0.0, 0.0)

    def get_lift_speed(self, gcmd: Optional[GCodeCommand] = None) -> float:
        return self.eddy.get_lift_speed(gcmd)

    def multi_probe_begin(self, *args: Any) -> None:
        pass

    def multi_probe_end(self, *args: Any) -> None:
        pass

    def run_probe(self, gcmd: GCodeCommand, *args: Any, **kwargs: Any) -> List[float]:
        # before anything moves
        if not self.eddy._z_homed():
            raise self.printer.command_error("Z axis must be homed before tapping")
        if not self.eddy.calibrated():
            raise self.printer.command_error("EDDYng not calibrated!")
        toolhead = self.printer.lookup_object("toolhead")
        th_pos = toolhead.get_position()
        bed_z = self._bed_z(gcmd, toolhead, th_pos)
        # Only ever start higher and dive deeper than a tap from Z=0: a high
        # reading raises the start, a low one lowers the floor, by at most
        # TAP_PROBE_MAX_BED_OFFSET. A reading that's wrong the other way then
        # leaves the tap no worse than one from Z=0.
        _, contact_z = tap_contact(self.eddy, gcmd, z_base=max(bed_z, 0.0), floor_base=min(bed_z, 0.0))
        self.last_z_result = contact_z
        return [th_pos[0], th_pos[1], contact_z]

    # Where the bed is under the nozzle, read with the sensor. A tap starts
    # and dives a fixed distance relative to Z=0, which is only right near
    # where Z=0 was set; with a tilted bed, it can end before touching a low
    # corner, or start too close to a high one. Calibrations like axis twist
    # compensation tap across the whole bed, so run_probe widens the window
    # by this reading (the floor over a high spot stays where a tap from Z=0
    # has it). The tap itself still decides the contact.
    def _bed_z(self, gcmd: GCodeCommand, toolhead, th_pos) -> float:
        eddy = self.eddy
        x, y = th_pos[0] - eddy.offset["x"], th_pos[1] - eddy.offset["y"]
        status = toolhead.get_status(eddy._reactor.monotonic())
        lo, hi = status["axis_minimum"], status["axis_maximum"]
        if not (lo[0] <= x <= hi[0] and lo[1] <= y <= hi[1]):
            # the sensor can't get over this point: tap as from Z=0, like
            # METHOD=tap
            eddy._log_msg(f"Tap probe: the sensor can't reach ({th_pos[0]:.1f}, {th_pos[1]:.1f}), diving relative to Z=0")
            return 0.0
        # off the bed before moving sideways, as the other probes do
        th_z = th_pos[2]
        if th_z < eddy.params.tap_start_z:
            toolhead.manual_move([None, None, eddy.params.tap_start_z], eddy.params.lift_speed)
        toolhead.manual_move([x, y, None], eddy.params.move_speed)
        # Kalico's probe result: the toolhead Z where the sensor reads home_trigger_height
        bed_z = float(eddy.run_probe(gcmd)[2]) - eddy.params.home_trigger_height
        # The tap's start and floor move with this reading, so a wrong one
        # (the coil past the plate's edge, over a hole) could start the tap
        # below the bed or put its floor far under it. A bed this far from
        # Z=0 needs leveling anyway.
        if not math.isfinite(bed_z) or abs(bed_z) > TAP_PROBE_MAX_BED_OFFSET:
            raise self.printer.command_error(
                f"Tap probe: the sensor reads the bed at z={bed_z:.3f} at ({th_pos[0]:.1f}, {th_pos[1]:.1f}), "
                f"more than {TAP_PROBE_MAX_BED_OFFSET:.1f}mm from Z=0. Level the bed, or check that the sensor "
                "is over the build plate there."
            )
        toolhead.manual_move([None, None, eddy.params.tap_start_z + max(bed_z, 0.0)], eddy.params.lift_speed)
        toolhead.manual_move([th_pos[0], th_pos[1], None], eddy.params.move_speed)
        eddy._log_msg(f"Tap probe: the sensor reads the bed at z={bed_z:.3f} here")
        return bed_z

    def get_status(self, eventtime: float):
        return {"name": self.name, "last_z_result": self.last_z_result}
