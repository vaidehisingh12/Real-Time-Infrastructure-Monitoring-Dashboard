"""Seasonal baseline: compare each point to what the same series did at the
same time of day on previous days.

The fleet has a daily shape (busy afternoons, quiet nights, quieter
weekends) and one big scheduled event: the 02:00 backup. Anything that only
looks at the last few minutes sees the backup as a fault every night. This
one has seen it every night before, so it doesn't.

The baseline per slot is the median of the last few days, and the spread is
the MAD (median absolute deviation, scaled to match a standard deviation
for normal data). Both are robust: one bad day in the history doesn't move
them much. The cost is that a slot has no baseline until it has `min_days`
of history, so a fresh install is blind for the first two days, and to
weekends until it has seen two.
"""

from collections import defaultdict, deque

import numpy as np

MAD_TO_SD = 1.4826
DAY = 86400


def slots(ts, slot_min=30, split_weekend=True):
    """(slot id, day number) for each UTC timestamp. Slot ids above 10000
    are weekend slots. 1 Jan 1970 was a Thursday, hence the +3."""
    ts = np.asarray(ts, dtype=np.int64)
    day = ts // DAY
    slot = (ts % DAY) // (60 * slot_min)
    if split_weekend:
        slot = slot + 10000 * (((day + 3) % 7) >= 5)
    return slot, day


def score(ts, values, floor=1.0, slot_min=30, split_weekend=True, days_kept=5, min_days=2):
    ts = np.asarray(ts, dtype=float)
    values = np.asarray(values, dtype=float)
    out = np.full(len(values), np.nan)

    history = defaultdict(lambda: deque(maxlen=days_kept))  # slot -> one array per past day
    today, today_date = defaultdict(list), None
    cache = {}

    slot_ids, days = slots(ts, slot_min, split_weekend)
    for k, (slot, date, x) in enumerate(zip(slot_ids.tolist(), days.tolist(), values.tolist())):
        if date != today_date:
            # Day rolled over: yesterday's values become history.
            for s, vals in today.items():
                history[s].append(np.array(vals))
                cache.pop(s, None)
            today, today_date = defaultdict(list), date

        past = history[slot]
        if len(past) >= min_days:
            if slot not in cache:
                allv = np.concatenate(past)
                med = np.median(allv)
                cache[slot] = (med, max(MAD_TO_SD * np.median(np.abs(allv - med)), floor))
            med, spread = cache[slot]
            out[k] = (x - med) / spread
        today[slot].append(x)
    return out
