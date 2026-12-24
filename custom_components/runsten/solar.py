"""Estimate solar surplus locally from synchronized cumulative counters."""

from datetime import timedelta
from decimal import Decimal

MAX_SKEW = timedelta(seconds=10)
MAX_GAP = timedelta(seconds=90)


class Solar:
    """Hold only the last counter readings and the charger's energy breakdown."""

    def __init__(self):
        """Start without a baseline."""
        self.previous = None
        self.latest = None
        self.intervals = []

    def update(self, at, samples):
        """Match one fresh report per counter, never bridging a missing sample."""
        if any(value is None for _, value in samples):
            self.previous = None
            return
        times = tuple(t for t, _ in samples)
        values = tuple(v for _, v in samples)
        # A reset can be followed by a catch-up before the other meters report.
        # Compare every update, including samples too far apart to allocate.
        if self.latest and any(
            v < old for v, old in zip(values, self.latest, strict=True)
        ):
            self.previous = None
        self.latest = values
        if max(times) > at or at - min(times) > MAX_SKEW:
            return
        before = self.previous
        if before and any(t <= old for t, old in zip(times, before[1], strict=True)):
            return
        # The grid reports can arrive a few seconds later. Date the energy
        # at the charger sample, keeping the initial baseline at plug-in.
        if before:
            at = times[0]
        self.previous = at, times, values
        if not before or at <= before[0] or at - before[0] > MAX_GAP:
            return
        delivered, imported, exported = (
            v - old for v, old in zip(values, before[2], strict=True)
        )
        if delivered <= 0 or imported < 0 or exported < 0:
            return
        # Both directions in one window hide the order of consumption and generation.
        if imported and exported:
            return
        grid = min(delivered, imported)
        solar = delivered - grid
        # Bound payload size. Never combine across a gap or a five-minute boundary.
        start = before[0]
        if (
            self.intervals
            and self.intervals[-1][1] == start
            and int(self.intervals[-1][0].timestamp()) // 300
            == int(start.timestamp()) // 300
            and at
            <= start.replace(minute=start.minute // 5 * 5, second=0, microsecond=0)
            + timedelta(minutes=5)
        ):
            start, _, g, s = self.intervals.pop()
            grid += g
            solar += s
        if len(self.intervals) < 288:
            self.intervals.append((start, at, grid, solar))

    def attach(self, report, periods=None):
        """Keep ordinary session coverage independent of the optional estimate."""
        if not self.intervals or report["coverage"] != "complete":
            return
        total = sum((g + s for _, _, g, s in self.intervals), Decimal(0))
        if total > Decimal(str(report["kwh"])) or total > 100000:
            return
        report["supply"] = {
            "method": "estimated",
            "valuation": None,
            "storage_or_other_generation": False,
            "intervals": [
                {
                    "started_at": start.isoformat(),
                    "ended_at": end.isoformat(),
                    "grid_kwh": float(grid),
                    "solar_kwh": float(solar),
                }
                for start, end, grid, solar in self.intervals
                # A grid reading can span a pause seen only by the charger.
                # Leave that energy unattributed instead of guessing a split.
                if periods is None
                or any(a <= start and end <= b for a, b, _ in periods)
            ],
        }
