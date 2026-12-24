"""Group consecutive metered increases without keeping a counter history."""

from datetime import timedelta
from decimal import Decimal

MAX_GAP = timedelta(seconds=90)
MAX_PERIODS = 512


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

        end = min(at, unplugged) if unplugged else at
        delta = value - last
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
