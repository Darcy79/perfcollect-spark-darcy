"""Exact cumulative tails stay stable across capture batches and display eviction."""
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from frame_tails import FrameTails


class FrameTailTests(unittest.TestCase):
    def test_incremental_matches_sorted_reference_at_rank_boundaries(self):
        rng = random.Random(7)
        data = []
        tails = FrameTails()
        for n in range(1, 1204):
            ns = rng.choice((16_666_667, 33_333_333, rng.randrange(1, 400_000_001)))
            data.append(ns)
            tails.add([ns])
            if n in (99, 100, 101, 119, 120, 199, 200, 999, 1000, 1203):
                result = tails.summary()
                if n < 100:
                    self.assertIsNone(result['low1'])
                    continue
                ordered = sorted(data, reverse=True)
                self.assertEqual(result['p95_ms'], ordered[n // 20] / 1e6)
                for key, divisor in [('low1', 100), ('low5', 20)]:
                    k = math.ceil(n/divisor)
                    self.assertAlmostEqual(result[key], 1e9*k/sum(ordered[:k]))
        for bad in (None, [], [True], [100, -1], [1.2], [2**53]):
            tails.add(bad)
        self.assertEqual(tails.summary()['count'], len(data))
