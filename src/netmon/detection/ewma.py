"""EWMA z-score: compare each point to an exponentially weighted mean and
variance of what came before.

This replaces the Phase 0 rolling window. Three things are different, and
each one is there because of something Phase 0 or Phase 1 showed:

* The spread has a floor. With a perfectly flat history the rolling version
  divided by zero and skipped the point, so an interface going down was
  flagged one poll late. Here if_up dropping from 1 to 0 scores 10 straight
  away (floor 0.1).
* Points that score high don't update the baseline for a while (hold). A
  20-point window absorbs a sustained fault within ten minutes and the alert
  goes quiet while the fault is still there.
* It only needs a running mean and variance per series, no window of
  history. That's what makes it cheap enough to run live on every poll.
"""

import math

import numpy as np


class Ewma:
    def __init__(self, alpha=0.05, floor=1.0, warmup=20, hold_z=3.0, hold_max=20):
        self.alpha, self.floor = alpha, floor
        self.warmup, self.hold_z, self.hold_max = warmup, hold_z, hold_max
        self.mean = None
        self.var = 0.0
        self.n = 0
        self.held = 0

    def step(self, x):
        """Signed z for x against the baseline so far, then fold x in.
        NaN while warming up."""
        if self.mean is None:
            self.mean, self.n = x, 1
            return math.nan
        sd = max(math.sqrt(self.var), self.floor)
        z = (x - self.mean) / sd
        self.n += 1

        if abs(z) >= self.hold_z and self.held < self.hold_max and self.n > self.warmup:
            self.held += 1
        else:
            self.held = 0
            d = x - self.mean
            self.mean += self.alpha * d
            # West's incremental form for an exponentially weighted variance.
            self.var = (1 - self.alpha) * (self.var + self.alpha * d * d)

        return z if self.n > self.warmup else math.nan


def score(values, alpha=0.05, floor=1.0, warmup_polls=20, hold_z=3.0, hold_max=20):
    det = Ewma(alpha, floor, warmup_polls, hold_z, hold_max)
    return np.array([det.step(float(x)) for x in values])
