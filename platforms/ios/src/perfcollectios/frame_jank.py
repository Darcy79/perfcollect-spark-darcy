"""Shared exact PerfDog and third-party frame-interval thresholds."""
from collections import Counter, deque
from dataclasses import dataclass

NS_PER_SECOND = 1_000_000_000


@dataclass(frozen=True)
class JankFormula:
    jank_relative: int
    jank_absolute: int
    big_jank_relative: int
    big_jank_absolute: int


THIRD_PARTY = 'perfara_py_ios_device'
PERFDOG_PUBLIC = 'perfdog_wetest_public_2019'
FORMULAS = {
    THIRD_PARTY: JankFormula(2, 2, 3, 3),
    PERFDOG_PUBLIC: JankFormula(2, 2, 2, 3),
}


def exceeds_threshold(delta, previous, timebase, relative_multiple, absolute_multiple):
    """Evaluate both strict thresholds without rounding either boundary."""
    numerator, denominator = timebase
    return (3 * delta > relative_multiple * sum(previous)
            and 24 * delta * numerator > absolute_multiple * NS_PER_SECOND * denominator)


class CandidateCadence:
    """Constant-memory diagnostics. Timing is conditional on the supplied timebase."""

    def __init__(self, timebase, *, formula=THIRD_PARTY):
        self.timebase = timebase
        self.formula = FORMULAS[formula]
        self.previous = deque(maxlen=3)
        self.last_tick = None
        self.generation = None
        self._clear_window()

    def _clear_window(self):
        self.counts = Counter()
        self.elapsed = 0
        self.jank_time = 0
        self.longest = None

    def break_sequence(self):
        self.last_tick = None
        self.previous.clear()

    def offer(self, tick, *, generation=None):
        if generation != self.generation:
            self.break_sequence()
            self.generation = generation
            self.counts['generation_changes'] += 1
        self.counts['events'] += 1
        if self.last_tick is None:
            self.last_tick = tick
            return
        delta = tick - self.last_tick
        if delta == 0:
            self.counts['equal_tick'] += 1
            return
        self.last_tick = tick
        if delta < 0:
            self.counts['regression'] += 1
            self.previous.clear()
            return
        self.counts['positive_intervals'] += 1
        self.elapsed += delta
        self.longest = delta if self.longest is None else max(delta, self.longest)
        if len(self.previous) == 3:
            self.counts['classified_intervals'] += 1
            formula = self.formula
            if exceeds_threshold(delta, self.previous, self.timebase, formula.jank_relative, formula.jank_absolute):
                self.counts['jank_like'] += 1
                self.jank_time += delta
                if exceeds_threshold(delta, self.previous, self.timebase,
                                     formula.big_jank_relative, formula.big_jank_absolute):
                    self.counts['big_jank_like'] += 1
        self.previous.append(delta)

    def report(self):
        keys = ('events', 'equal_tick', 'regression', 'generation_changes', 'positive_intervals',
                'classified_intervals', 'jank_like', 'big_jank_like')
        result = {key: self.counts[key] for key in keys}
        result['elapsed_ticks'] = self.elapsed
        result['jank_like_elapsed_ticks'] = self.jank_time
        result['longest_delta_ticks'] = self.longest
        result['stutter_like_ratio'] = (
            self.jank_time / self.elapsed if self.counts['classified_intervals'] else None
        )
        if not self.counts['classified_intervals']:
            result['jank_like'] = result['big_jank_like'] = None
        return result

    def take_window(self):
        """Close current counts, keeping the frame clock and baseline continuous."""
        result = self.report()
        self._clear_window()
        return result
