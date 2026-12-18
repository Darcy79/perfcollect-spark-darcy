"""Adjust one test runner's monotonic clock while preserving real-time limits."""

import time


class RunnerClock:
    def __init__(self):
        self._offset = 0.0

    def advance(self, seconds):
        self._offset += seconds

    def monotonic(self):
        return time.monotonic() + self._offset

    def __getattr__(self, name):
        return getattr(time, name)
