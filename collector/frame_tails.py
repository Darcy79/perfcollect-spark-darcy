"""Session frame-tail statistics over accepted, disjoint native interval windows."""
import heapq


class _Slowest:
    def __init__(self):
        self.upper = []
        self.lower = []
        self.total = 0

    def add(self, value, size):
        heapq.heappush(self.upper, value)
        self.total += value
        if len(self.upper) > size:
            moved = heapq.heappop(self.upper)
            heapq.heappush(self.lower, -moved)
            self.total -= moved
        elif self.lower and -self.lower[0] > self.upper[0]:
            moved = heapq.heapreplace(self.upper, -self.lower[0])
            self.total += -self.lower[0] - moved
            heapq.heapreplace(self.lower, -moved)


class FrameTails:
    def __init__(self):
        self.count = 0
        self.target = None
        self.mixed_targets = False
        self.one = _Slowest()
        self.five = _Slowest()

    def add(self, intervals, target=None):
        if not isinstance(intervals, list) or not intervals or any(
                type(x) is not int or not 0 < x < 2**53 for x in intervals):
            return
        if target:
            if self.target is not None and target != self.target:
                self.mixed_targets = True
            self.target = target
        for ns in intervals:
            self.count += 1
            self.one.add(ns, (self.count + 99) // 100)
            # Include the P95 boundary in addition to the strictly higher ranks.
            self.five.add(ns, self.count // 20 + 1)

    def summary(self):
        n = self.count
        if self.mixed_targets:
            return dict(count=n, p95_ms=None, low1=None, low5=None, mixed_targets=True)
        if n < 100:
            return dict(count=n, p95_ms=None, low1=None, low5=None)
        boundary = self.five.upper[0]
        five_sum = self.five.total - (boundary if n % 20 == 0 else 0)
        return dict(count=n, p95_ms=boundary / 1e6,
                    low1=1e9 * len(self.one.upper) / self.one.total,
                    low5=1e9 * ((n + 19) // 20) / five_sum)
