"""Group consecutive metered increases without keeping a counter history."""

from datetime import timedelta
from decimal import Decimal
from math import isclose

MAX_GAP = timedelta(seconds=90)
MAX_PERIODS = 512
MAX_COUNTER_LAG = timedelta(minutes=3)
MAX_FINAL_LAG = timedelta(minutes=20)
ACTIVE_WATTS = 100


class Delivery:
    """Track only periods whose energy can be placed between nearby reports."""

    def __init__(self, at, value, reported_at=None):
        """Start with the same counter baseline as the plug-in total."""
        self.previous = at, value, reported_at or at
        self.periods = []
        self.valid = True

    def update(self, at, value, unplugged=None):
        """Use actual counter increments, clipping late reports at unplug."""
        if not self.valid:
            return
        start, last, reported_at = self.previous
        self.previous = at, value, at
        if value is None or value < last or at < start:
            self.valid = False
            return
        if value == last:
            return
        if at - reported_at > MAX_GAP or at == start:
            self.valid = False
            return

        self._add(start, at, value - last, unplugged)

    def _add(self, start, at, delta, unplugged):
        end = min(at, unplugged) if unplugged else at
        # A second closing report may correct the same final increment.
        if self.periods and self.periods[-1][1] == min(start, end):
            start, _, previous = self.periods.pop()
            delta += previous
        if start >= end or len(self.periods) >= MAX_PERIODS:
            self.valid = False
            return
        self.periods.append((start, end, delta))

    def attach(self, report):
        """Send a full breakdown or leave the original session intact."""
        if not self.valid or not self.periods or report["coverage"] != "complete":
            return
        total = sum((kwh for _, _, kwh in self.periods), Decimal(0))
        if float(total) != report["kwh"]:
            return
        report["periods"] = [
            {
                "started_at": start.isoformat(),
                "ended_at": end.isoformat(),
                "kwh": float(kwh),
            }
            for start, end, kwh in self.periods
        ]


class PowerDelivery(Delivery):
    """Time bursts with power reports, accounting only for measured deltas."""

    def __init__(self, at, value, reported_at=None):
        """Track the current burst and power since the last meter increase."""
        super().__init__(at, value, reported_at)
        self.burst_start = None
        self.last_power = None
        self.late_step = None
        self.stopped_at = None
        self.watts = 0
        self.since = at
        self.pending_ws = 0

    def power(self, at, watts):
        """Keep sustained power in one burst even when the meter is unchanged."""
        if not self.valid:
            return
        gap = at - self.last_power if self.last_power else timedelta(0)
        if watts is None or gap < timedelta(0) or (self.burst_start and gap > MAX_GAP):
            self.valid = False
            return
        self.last_power = at
        if watts <= ACTIVE_WATTS:
            self.stop(at)
            # Residual load or missing idle readings make a late step uncertain.
            if watts or gap > MAX_GAP:
                self.pending_ws = 0
            return

        if self.burst_start:
            self._accumulate(at)
        else:
            self.pending_ws = 0
            # The meter can advance just before power reports a restart.
            # Keep both bursts together if that step could belong to either.
            if self.late_step is None or at - self.late_step > MAX_GAP:
                if len(self.periods) >= MAX_PERIODS:
                    self.valid = False
                    return
                self.periods.append((at, at, Decimal(0)))
            self.late_step = None
            self.burst_start = at
        start, _, energy = self.periods[-1]
        self.periods[-1] = start, at, energy
        self.since = at
        self.watts = watts

    def _accumulate(self, at):
        # Hold the last active reading until the next report. This estimate
        # only checks a delayed step. All reported kWh come from the meter.
        self.pending_ws += self.watts * (at - self.since).total_seconds()

    def stop(self, at):
        """Use the last positive report, or the stop edge for a single sample."""
        if self.burst_start:
            start, end, energy = self.periods[-1]
            if not end <= at <= end + MAX_GAP:
                self.valid = False
            self._accumulate(at)
            if self.burst_start == end:
                self.periods[-1] = start, at, energy
            self.burst_start = None
            self.stopped_at = at

    def _add(self, start, at, delta, unplugged):
        # A final counter step may follow the fall in power. Never extend the
        # power window to its arrival time or split a delta across two bursts.
        if not self.periods:
            self.valid = False
            return
        first, last, energy = self.periods[-1]
        if at < (self.burst_start or first) or (
            self.burst_start and at - last > MAX_GAP
        ):
            self.valid = False
            return
        if not self.burst_start:
            if at - last > MAX_COUNTER_LAG and (
                at - self.stopped_at > MAX_FINAL_LAG
                or at - self.last_power > MAX_GAP
                or not isclose(float(delta), self.pending_ws / 3_600_000, rel_tol=0.1)
            ):
                self.valid = False
                return
            self.late_step = at
        self.pending_ws = 0
        self.since = at
        # Flat reports cannot settle a prior burst. Combine only the periods
        # that could share this increase, preserving their full metered sum.
        while len(self.periods) > 1:
            previous_end = self.periods[-2][1]
            if start >= previous_end and at > previous_end + MAX_COUNTER_LAG:
                break
            self.periods.pop()
            first, _, earlier = self.periods[-1]
            energy += earlier
        self.periods[-1] = first, last, energy + delta

    def attach(self, report):
        """Omit short bursts for which the meter registered no energy."""
        self.periods = [(a, b, k) for a, b, k in self.periods if k]
        if self.burst_start or any(a >= b for a, b, _ in self.periods):
            return
        super().attach(report)
