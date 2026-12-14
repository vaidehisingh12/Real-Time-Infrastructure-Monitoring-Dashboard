"""From a score per poll to alert episodes.

All the detectors go through this with the same settings, so the comparison
is between scoring methods and not between alert rules. The live pipeline
uses the same `Tracker`, so what it pages on is what was evaluated.

An episode opens when the score has been at or over the threshold for
`for_polls` polls in a row, and the time it opens is the time of the poll
that completed the run. That's the moment a pager would go off, and it's what
detection latency is measured to. It closes after `clear_polls` polls under
the threshold. Gaps shorter than that are bridged. Scenario 9's flap has
gaps of exactly two polls, so it isn't, and each bounce is its own episode.
"""

import math


class Tracker:
    def __init__(self, threshold, for_polls=2, clear_polls=2):
        self.threshold, self.for_polls, self.clear_polls = threshold, for_polls, clear_polls
        self.run = self.quiet = 0
        self.opened = self.last_hit = None
        self.peak = 0.0

    @property
    def open(self):
        return self.opened is not None

    def step(self, t, score):
        """Feed one poll. Returns ("open", t, score), ("close", opened,
        last_hit, peak) or None."""
        hit = not math.isnan(score) and score >= self.threshold
        if hit:
            self.run += 1
            self.quiet = 0
            if self.opened is None and self.run >= self.for_polls:
                self.opened, self.last_hit, self.peak = t, t, score
                return ("open", t, score)
            if self.opened is not None:
                self.last_hit, self.peak = t, max(self.peak, score)
            return None
        self.run = 0
        if self.opened is not None:
            self.quiet += 1
            if self.quiet >= self.clear_polls:
                done = ("close", self.opened, self.last_hit, float(self.peak))
                self.opened, self.quiet = None, 0
                return done
        return None


def episodes(ts, scores, threshold, for_polls=2, clear_polls=2):
    """List of (opened_at, closed_at, peak_score). closed_at is the last
    poll that was over the threshold."""
    tr = Tracker(threshold, for_polls, clear_polls)
    out = []
    for t, s in zip(ts, scores):
        ev = tr.step(t, float(s))
        if ev and ev[0] == "close":
            out.append(ev[1:])
    if tr.open:
        out.append((tr.opened, tr.last_hit, float(tr.peak)))
    return out


def in_maintenance(node, t, windows):
    """True if `t` (epoch seconds, UTC) is inside a declared window for `node`.

    Windows come from the `maintenance` list in config/detectors.yaml. Only
    daily ones for now, because that's the only kind of planned work this
    fleet has.
    """
    for w in windows:
        if w["node"] != node:
            continue
        hh, mm = map(int, w["daily_at"].split(":"))
        start = hh * 3600 + mm * 60
        into = (int(t) % 86400 - start) % 86400
        if into < w["minutes"] * 60:
            return True
    return False
