"""Group consecutive metered increases without keeping a counter history."""

from datetime import timedelta
from decimal import Decimal

MAX_GAP = timedelta(seconds=90)
MAX_PERIODS = 512
MAX_COUNTER_LAG = timedelta(minutes=3)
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
        """Keep only aggregated bursts and the last report time."""
        super().__init__(at, value, reported_at)
        self.active = False
        self.last_power = None
        self.late_step = None

    def power(self, at, watts):
        """Keep sustained power in one burst even when the meter is unchanged."""
        if not self.valid:
            return
        if watts is None or (
            self.last_power is not None
            and (
                at < self.last_power or (self.active and at - self.last_power > MAX_GAP)
            )
        ):
            self.valid = False
            return
        self.last_power = at
        if watts <= ACTIVE_WATTS:
            self.stop(at)
        elif self.active:
            start, _, energy = self.periods[-1]
            self.periods[-1] = start, at, energy
        elif len(self.periods) < MAX_PERIODS:
            # A meter step can precede the first power report of a restart.
            if self.late_step is not None and at - self.late_step <= MAX_GAP:
                self.valid = False
                return
            self.late_step = None
            self.periods.append((at, at, Decimal(0)))
            self.active = True
        else:
            self.valid = False

    def stop(self, at):
        """Use the last positive report, or the stop edge for a single sample."""
        if self.active:
            start, end, energy = self.periods[-1]
            if not end <= at <= end + MAX_GAP:
                self.valid = False
            if start == end:
                self.periods[-1] = start, at, energy
            self.active = False

    def _add(self, start, at, delta, unplugged):
        # A final counter step may follow the fall in power. Never extend the
        # power window to its arrival time or split a delta across two bursts.
        if not self.periods:
            self.valid = False
            return
        first, last, energy = self.periods[-1]
        if len(self.periods) > 1:
            previous_end = self.periods[-2][1]
            # A flat report after restarting cannot settle the prior burst.
            # Its first ambiguous increase invalidates the whole breakdown.
            if start < previous_end or at <= previous_end + MAX_COUNTER_LAG:
                self.valid = False
                return
        if at < first or at - last > (MAX_GAP if self.active else MAX_COUNTER_LAG):
            self.valid = False
            return
        if not self.active:
            self.late_step = at
        self.periods[-1] = first, last, energy + delta

    def attach(self, report):
        """Omit short bursts for which the meter registered no energy."""
        self.periods = [(a, b, k) for a, b, k in self.periods if k]
        if self.active or any(a >= b for a, b, _ in self.periods):
            return
        super().attach(report)
