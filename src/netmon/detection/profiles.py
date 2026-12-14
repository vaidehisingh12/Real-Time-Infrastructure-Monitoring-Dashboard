"""Per-metric settings from config/detectors.yaml, and the transforms that
turn a polled series into something a detector can score.

The transforms matter more than they look. A raw CRC counter only ever goes
up, so any detector looking at it either alerts constantly or never. The
per-poll increase is the thing that actually changes when a link goes bad.
"""

from pathlib import Path

import numpy as np
import yaml

DEFAULT = Path(__file__).resolve().parents[3] / "config" / "detectors.yaml"


def load(path=DEFAULT):
    with open(path) as f:
        return yaml.safe_load(f)


def transform(kind, values):
    v = np.asarray(values, dtype=float)
    if kind == "raw" or len(v) == 0:
        return v
    out = np.zeros_like(v)
    if kind == "delta":
        # A drop means the counter was reset (reboot, clear counters). The
        # increase across a reset is unknown, so call it 0 rather than guess.
        out[1:] = np.clip(np.diff(v), 0, None)
    elif kind == "reset":
        out[1:] = (np.diff(v) < 0).astype(float)
    else:
        raise ValueError(f"unknown transform {kind!r}")
    return out


def directional(z, direction):
    """Turn a signed score into 'how bad', given which way is bad."""
    if direction == "up":
        return z
    if direction == "down":
        return -z
    return np.abs(z)
