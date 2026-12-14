"""The three Phase 2 detectors and the alert rule they share."""

import math
from datetime import datetime, timezone

import numpy as np
import pytest

from netmon.detection import alerts, ewma, profiles, seasonal, static

DAY = 86400
MONDAY = datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp()


def test_delta_ignores_a_counter_reset():
    # 10 -> 12 -> 3 (reboot) -> 5: the drop isn't a negative error count.
    assert profiles.transform("delta", [10, 12, 3, 5]).tolist() == [0, 2, 0, 2]


def test_reset_marks_only_the_poll_where_uptime_went_down():
    assert profiles.transform("reset", [100, 130, 20, 50]).tolist() == [0, 0, 1, 0]


def test_static_rule_and_missing_rule():
    assert static.score([79, 80, 95], [">=", 80]).tolist() == [0, 1, 1]
    assert np.isnan(static.score([1, 2], None)).all()


def test_ewma_flags_a_link_drop_on_the_poll_it_happens():
    # The Phase 0 rolling z-score skipped this point (std of a flat history
    # is 0) and caught it one poll late. The floor fixes that.
    z = ewma.score([1] * 30 + [0], floor=0.1, warmup_polls=20)
    assert z[-1] <= -10


def test_ewma_is_silent_while_warming_up():
    z = ewma.score([1] * 5 + [100], floor=1, warmup_polls=20)
    assert np.isnan(z).all()


def test_ewma_holds_its_baseline_through_a_sustained_fault_then_gives_up():
    det = ewma.Ewma(alpha=0.05, floor=1, warmup=20, hold_z=3, hold_max=20)
    for _ in range(50):
        det.step(10.0)
    zs = [det.step(50.0) for _ in range(60)]
    # Still fully anomalous for the whole hold...
    assert all(z >= 30 for z in zs[:20])
    # ...then the new level is slowly accepted.
    assert zs[-1] < zs[20]


def test_seasonal_needs_history_and_then_expects_the_daily_spike():
    ts, vals = [], []
    for d in range(4):
        for k in range(0, DAY, 1800):
            t = MONDAY + d * DAY + k
            ts.append(t)
            # 02:00 every night something busy happens.
            vals.append(60.0 if k == 2 * 3600 else 5.0)
    z = seasonal.score(ts, vals, floor=1, slot_min=30, split_weekend=True, days_kept=5, min_days=2)
    per_day = DAY // 1800
    assert np.isnan(z[: 2 * per_day]).all()          # blind for two days
    spike_day3 = 3 * per_day + 4                      # 02:00 on day 4
    assert z[spike_day3] == pytest.approx(0)         # same as every other night


def test_seasonal_keeps_weekends_separate():
    sat = MONDAY + 5 * DAY
    slot_mon, _ = seasonal.slots([MONDAY + 3600])
    slot_sat, _ = seasonal.slots([sat + 3600])
    assert slot_mon[0] != slot_sat[0]
    assert slot_mon[0] == slot_sat[0] - 10000


def test_two_polls_in_a_row_hide_a_fast_flap():
    # Run 1's miss, pinned. Link down for one poll in three: the two-in-a-row
    # rule never fires, the one-poll rule fires on every bounce.
    ts = list(range(0, 30 * 30, 30))
    score = [1.0 if k % 3 == 2 else 0.0 for k in range(30)]
    assert alerts.episodes(ts, score, 0.5, for_polls=2) == []
    assert len(alerts.episodes(ts, score, 0.5, for_polls=1)) == 10


def test_episode_opens_on_the_poll_that_completes_the_run():
    ts = [0, 30, 60, 90, 120, 150, 180]
    score = [0, 5, 5, 5, 0, 0, 0]
    assert alerts.episodes(ts, score, 3, for_polls=2, clear_polls=2) == [(60, 90, 5.0)]


def test_nan_never_alerts():
    assert alerts.episodes([0, 30, 60], [math.nan] * 3, 0.0, for_polls=1) == []


def test_maintenance_window_wraps_by_day_and_is_per_node():
    w = [{"node": "R1", "daily_at": "02:00", "minutes": 20}]
    assert alerts.in_maintenance("R1", MONDAY + 3 * DAY + 2 * 3600 + 60, w)
    assert not alerts.in_maintenance("R1", MONDAY + 2 * 3600 + 20 * 60, w)
    assert not alerts.in_maintenance("R2", MONDAY + 2 * 3600 + 60, w)


def test_every_polled_metric_has_a_profile():
    cfg = profiles.load()
    polled = {"cpu_5s", "cpu_1m", "cpu_5m", "mem_used_pct", "flash_used_pct", "if_up",
              "if_in_bps", "if_out_bps", "if_in_errors", "if_crc", "if_out_errors", "if_resets",
              "ospf_full_neighbors", "uptime_s", "config_changed", "ping_loss_pct",
              "ping_rtt_avg_ms", "poll_ok"}
    assert polled == set(cfg["metrics"])
