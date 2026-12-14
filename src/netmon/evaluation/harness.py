"""Phase 2: score the detectors against injected faults with known timing.

The run is two simulated weeks of the six-router fleet, polled every 30 s by
the frozen poller (in-process transport, see collectors/inproc.py):

  week 1  training. No faults, only the nightly backup. Thresholds for the
          z-score detectors are chosen here and nowhere else, and the
          seasonal detector builds its history.
  week 2  test. Faults 1-11 on the Monday, one after another, the backup
          every night. Tuesday to Sunday are left clean so there's a full
          weekend in the false-alarm count.

For every detector the harness reports, per fault: caught or not, and how
long after the fault started the first alert fired on one of that fault's
`detect_on` series. And for the whole test week, outside the fault windows:
false alarms per day, plus how many backup nights raised an alert.

All the numbers come from runs of the simulator, so they say how the
detectors compare on this model of a network. They're not a claim about a
real one (see docs/fault-scenarios.md for where the model is knowingly
wrong).
"""

import json
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from netmon.collectors.inproc import FleetConnector
from netmon.collectors.scheduler import DAY, Scheduler, load_scenarios
from netmon.collectors.simulator import Fleet
from netmon.collectors.ssh_poller import Poller, load_config
from netmon.detection import alerts, ewma, profiles, seasonal, static
from netmon.detection.zscore import rolling_zscore

ROOT = Path(__file__).resolve().parents[3]
STEP_S = 30
# A fault's own aftermath (adjacency rebuilding, counters jumping after a
# reboot) is still that fault. Alerts this long after the end aren't counted
# as false alarms; they're reported separately as "collateral".
AFTERMATH_S = 600
# Faults start this long after a poll, not exactly on one. In run 1 they were
# aligned, which meant a fault was always seen on the very first poll and
# latency left out the wait for the next poll (up to 30 s in real life).
FAULT_OFFSET_S = 17
# A backup night counts as "alerted" if an alert opens on the backup router
# during the job or in the quarter hour after it (run 1 showed the seasonal
# detector's false alarms land just after the job ends, not during it).
BACKUP_AFTER_S = 900


def simulate(days=14, fault_week=1, root=ROOT, progress=True):
    """Poll the fleet for `days` of sim time. Returns ({series: (ts, values)},
    fault windows, backup windows)."""
    fleet = Fleet.load(root / "config" / "fleet-sim.yaml")
    scenarios = load_scenarios(root / "scenarios")
    faults = [s for s in scenarios if s.repeat is None]
    daily = [s for s in scenarios if s.repeat == "daily"]

    t0 = fleet.epoch
    fault_sched = Scheduler(fleet, faults, run_start=t0 + fault_week * 7 * DAY + FAULT_OFFSET_S)
    daily_sched = Scheduler(fleet, daily, run_start=t0)

    _, nodes = load_config(root / "config" / "nodes-sim.yaml")
    conn = FleetConnector(fleet)
    poller = Poller(nodes, connect=conn)

    cols = defaultdict(lambda: ([], []))
    started = time.perf_counter()
    n_steps = days * DAY // STEP_S
    for k in range(n_steps):
        t = t0 + k * STEP_S
        fault_sched.tick(t)
        daily_sched.tick(t)
        conn.t = t
        for s in poller.poll_once(datetime.fromtimestamp(t, tz=timezone.utc)):
            ts, vs = cols[(s["node"], s["metric"], s["label"])]
            ts.append(t)
            vs.append(float(s["value"]))
        if progress and k and k % (DAY // STEP_S) == 0:
            print(f"  day {k * STEP_S // DAY} polled ({time.perf_counter() - started:.0f}s)")

    series = {key: (np.array(ts, dtype=np.int64), np.array(vs)) for key, (ts, vs) in cols.items()}
    windows = {s.id: fault_sched.window(s.id) for s in faults}
    backups = [(t0 + d * DAY + s.start_s, t0 + d * DAY + s.start_s + s.duration_s)
               for s in daily for d in range(days)]
    return series, windows, backups, scenarios, t0


def score_series(series, cfg):
    """Score every series with every detector. {detector: {series: scores}}."""
    out = defaultdict(dict)
    sea = cfg["seasonal"]
    ew = cfg["ewma"]
    for key, (ts, raw) in series.items():
        prof = cfg["metrics"][key[1]]
        v = profiles.transform(prof["transform"], raw)
        d = prof["direction"]
        out["static"][key] = static.score(v, prof.get("static"))
        out["ewma"][key] = profiles.directional(
            ewma.score(v, ew["alpha"], prof["floor"], ew["warmup_polls"], ew["hold_z"], ew["hold_max"]), d)
        out["seasonal"][key] = profiles.directional(
            seasonal.score(ts, v, prof["floor"], sea["slot_min"], sea["split_weekend"],
                           sea["days_kept"], sea["min_days"]), d)
        # The Phase 0 detector, for reference: 20-poll rolling window, no
        # floor. Same transform and alert rule as the rest, so the only
        # difference is the scoring.
        rz = rolling_zscore(pd.Series(v)).to_numpy()
        out["rolling_z"][key] = profiles.directional(rz, d)
    return out


def all_episodes(series, scores, threshold, cfg, maintenance=True):
    a = cfg["alert"]
    windows = cfg.get("maintenance", []) if maintenance else []
    rows = []
    for key, sc in scores.items():
        ts = series[key][0]
        need = cfg["metrics"][key[1]].get("for_polls", a["for_polls"])
        for opened, closed, peak in alerts.episodes(ts, sc, threshold, need, a["clear_polls"]):
            if not alerts.in_maintenance(key[0], opened, windows):
                rows.append((key, opened, closed, peak))
    return rows


def backup_nights(eps, nights, node):
    return sum(1 for lo, hi in nights
               if any(e[0][0] == node and lo <= e[1] < hi + BACKUP_AFTER_S for e in eps))


def _in_any(t, windows):
    return any(lo <= t < hi for lo, hi in windows)


def false_alarms(eps, lo, hi, excluded):
    """Episodes opened in [lo, hi) outside the excluded windows."""
    return [e for e in eps if lo <= e[1] < hi and not _in_any(e[1], excluded)]


def clean_days(lo, hi, excluded):
    gone = sum(max(0, min(b, hi) - max(a, lo)) for a, b in excluded)
    return (hi - lo - gone) / DAY


def _matches(key, spec):
    node, metric, label = key
    return node == spec["node"] and metric == spec["metric"] and label == spec.get("label", label)


def catch_table(eps, scenarios, windows):
    out = {}
    for sc in scenarios:
        if sc.id not in windows:
            continue
        start, end = windows[sc.id]
        hits = [e for e in eps if start <= e[1] < end + AFTERMATH_S
                and any(_matches(e[0], spec) for spec in sc.detect_on)]
        if hits:
            first = min(hits, key=lambda e: e[1])
            out[sc.id] = {"caught": True, "latency_s": int(first[1] - start),
                          "first_alert_on": "/".join(x for x in first[0] if x)}
        else:
            out[sc.id] = {"caught": False, "latency_s": None, "first_alert_on": None}
    return out


def evaluate(series, windows, backups, scenarios, t0, cfg):
    train = (t0, t0 + 7 * DAY)
    test = (t0 + 7 * DAY, t0 + 14 * DAY)
    fault_excl = [(lo, hi + AFTERMATH_S) for lo, hi in windows.values()]
    test_days = clean_days(*test, fault_excl)
    train_days = clean_days(*train, [])
    test_backups = [w for w in backups if test[0] <= w[0] < test[1]]

    scores = score_series(series, cfg)
    report = {"train_days": train_days, "test_clean_days": round(test_days, 2), "detectors": {}}

    for name, sc in scores.items():
        if name == "static":
            candidates = [0.5]  # scores are 0 or 1, nothing to tune
        else:
            candidates = cfg["tuning"]["thresholds"]

        sweep, chosen = [], None
        for thr in candidates:
            eps = all_episodes(series, sc, thr, cfg)
            fa_train = len(false_alarms(eps, *train, [])) / train_days
            sweep.append({"threshold": thr, "train_false_per_day": round(fa_train, 2)})
            if chosen is None and fa_train <= cfg["tuning"]["max_false_episodes_per_day"]:
                chosen = (thr, eps)
        if chosen is None:
            # Nothing in the list met the budget. Report the strictest one
            # rather than pretending.
            chosen = (candidates[-1], all_episodes(series, sc, candidates[-1], cfg))
        thr, eps = chosen

        fa = false_alarms(eps, *test, fault_excl)
        # Same threshold, no maintenance windows: what it would cost without
        # someone having declared the backup.
        raw_eps = all_episodes(series, sc, thr, cfg, maintenance=False)
        fa_raw = false_alarms(raw_eps, *test, fault_excl)
        collateral = [e for e in eps if test[0] <= e[1] < test[1] and _in_any(e[1], fault_excl)]
        caught = catch_table(eps, scenarios, windows)
        backup_node = next(s.effect["device"] for s in scenarios if s.repeat == "daily")
        by_metric = defaultdict(int)
        for e in fa:
            by_metric[e[0][1]] += 1

        lat = [c["latency_s"] for c in caught.values() if c["caught"]]
        report["detectors"][name] = {
            "threshold": thr,
            "within_budget_on_training_week": any(
                s["threshold"] == thr and s["train_false_per_day"] <= cfg["tuning"]["max_false_episodes_per_day"]
                for s in sweep),
            "sweep": sweep,
            "faults_caught": sum(1 for c in caught.values() if c["caught"]),
            "faults_total": len(caught),
            "median_latency_s": float(np.median(lat)) if lat else None,
            "false_alarms_per_day": round(len(fa) / test_days, 2),
            "false_alarms": len(fa),
            "false_alarms_by_metric": dict(sorted(by_metric.items(), key=lambda kv: -kv[1])),
            "backup_nights_alerted": f"{backup_nights(eps, test_backups, backup_node)}/{len(test_backups)}",
            "no_maintenance_windows": {
                "false_alarms_per_day": round(len(fa_raw) / test_days, 2),
                "backup_nights_alerted": f"{backup_nights(raw_eps, test_backups, backup_node)}/{len(test_backups)}",
            },
            "collateral_episodes": len(collateral),
            "per_fault": caught,
        }
    return report


def markdown(report, scenarios):
    dets = list(report["detectors"])
    names = {s.id: s.name for s in scenarios}
    lines = ["| # | Fault | " + " | ".join(dets) + " |", "|---|---|" + "---|" * len(dets)]
    ids = sorted(next(iter(report["detectors"].values()))["per_fault"])
    for i in ids:
        cells = []
        for d in dets:
            c = report["detectors"][d]["per_fault"][i]
            cells.append(f"{c['latency_s']} s" if c["caught"] else "missed")
        lines.append(f"| {i} | {names[i]} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("| | " + " | ".join(dets) + " |")
    lines.append("|---|" + "---|" * len(dets))
    for label, field in [("threshold", "threshold"), ("faults caught", None),
                         ("median latency", "median_latency_s"),
                         ("false alarms / day", "false_alarms_per_day"),
                         ("backup nights alerted", "backup_nights_alerted"),
                         ("false alarms / day, no maintenance window", "raw_fa"),
                         ("backup nights alerted, no maintenance window", "raw_bn")]:
        cells = []
        for d in dets:
            r = report["detectors"][d]
            if field == "raw_fa":
                cells.append(str(r["no_maintenance_windows"]["false_alarms_per_day"]))
            elif field == "raw_bn":
                cells.append(r["no_maintenance_windows"]["backup_nights_alerted"])
            elif field is None:
                cells.append(f"{r['faults_caught']}/{r['faults_total']}")
            elif field == "median_latency_s":
                cells.append(f"{r[field]:.0f} s" if r[field] is not None else "-")
            else:
                cells.append(str(r[field]))
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main():
    import argparse

    ap = argparse.ArgumentParser(description="Phase 2 detector evaluation on the simulated fleet.")
    ap.add_argument("--out", default=str(ROOT / "results" / "phase2-evaluation.json"))
    args = ap.parse_args()

    cfg = profiles.load()
    print("simulating 14 days...")
    series, windows, backups, scenarios, t0 = simulate()
    print(f"{len(series)} series, {sum(len(v[0]) for v in series.values()):,} samples; scoring...")
    report = evaluate(series, windows, backups, scenarios, t0, cfg)
    Path(args.out).write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(markdown(report, scenarios))
    print(f"\nwritten to {args.out}")


if __name__ == "__main__":
    main()
