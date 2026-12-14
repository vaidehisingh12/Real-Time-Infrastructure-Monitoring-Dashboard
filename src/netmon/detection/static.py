"""Static thresholds: the detector most networks actually run.

No learning, no warm-up. It catches exactly what someone thought to write a
rule for, at exactly the level they guessed. Its score is 1 when the rule
is broken and 0 otherwise, so it goes through the same alert logic as the
other two with any threshold between 0 and 1.
"""

import operator

import numpy as np

OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}


def score(values, rule):
    v = np.asarray(values, dtype=float)
    if not rule:
        return np.full(len(v), np.nan)
    op, limit = rule
    return OPS[op](v, limit).astype(float)
