"""The live loop: poll, store, detect, alert.

    python -m netmon.pipeline --config config/nodes.yaml --pg "$NETMON_PG_DSN"

Each cycle the poller's samples go three places: the store (PostgreSQL or
memory), an optional JSON-lines file (one object per sample, for anything
downstream that would rather not read Postgres), and the live detector.
The detector is the EWMA z-score that won the Phase 2 evaluation, with the
same transforms, alert rule and maintenance windows that were scored there.
`tests/test_pipeline.py` checks it opens alerts at the same moments the
evaluation's batch scoring does.

`--sim-days N` runs against the in-process simulated fleet instead, with
the fault scenarios on its Monday, as fast as the machine allows. That's
the way to fill a database with something worth looking at.
"""

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from netmon.collectors.ssh_poller import Poller, load_config
from netmon.detection import alerts, profiles
from netmon.detection.ewma import Ewma

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]


class _Series:
    __slots__ = ("prev", "ewma", "tracker", "muted", "last_value")

    def __init__(self, prof, ew, threshold, for_polls, clear_polls):
        self.prev = None
        self.ewma = Ewma(ew["alpha"], prof["floor"], ew["warmup_polls"], ew["hold_z"], ew["hold_max"])
        self.tracker = alerts.Tracker(threshold, for_polls, clear_polls)
        self.muted = False  # current episode opened in a maintenance window
        self.last_value = None


class LiveDetector:
    name = "ewma"

    def __init__(self, cfg=None, threshold=None):
        self.cfg = cfg or profiles.load()
        self.threshold = threshold if threshold is not None else self.cfg["live"]["threshold"]
        self.windows = self.cfg.get("maintenance", [])
        self._series = {}

    def _transform(self, st, kind, x):
        # Online version of profiles.transform: same answers, one value at a time.
        prev, st.prev = st.prev, x
        if kind == "raw":
            return x
        if prev is None:
            return 0.0
        if kind == "delta":
            return max(0.0, x - prev)
        return float(x < prev)  # reset

    def observe(self, samples):
        """Feed one cycle of samples. Returns alert events (dicts)."""
        events = []
        a = self.cfg["alert"]
        for s in samples:
            key = (s["node"], s["metric"], s["label"])
            prof = self.cfg["metrics"].get(s["metric"])
            if prof is None:
                continue
            st = self._series.get(key)
            if st is None:
                st = self._series[key] = _Series(prof, self.cfg["ewma"], self.threshold,
                                                 prof.get("for_polls", a["for_polls"]), a["clear_polls"])
            x = self._transform(st, prof["transform"], float(s["value"]))
            st.last_value = s["value"]
            score = float(profiles.directional(st.ewma.step(x), prof["direction"]))
            t = s["ts"].timestamp()
            ev = st.tracker.step(t, score)
            if ev is None:
                continue
            if ev[0] == "open":
                st.muted = alerts.in_maintenance(s["node"], t, self.windows)
                if not st.muted:
                    events.append({"event": "alert_open", "detector": self.name, "ts": s["ts"],
                                   "node": key[0], "metric": key[1], "label": key[2],
                                   "score": round(score, 2), "value": s["value"]})
            elif not st.muted:
                events.append({"event": "alert_close", "detector": self.name, "ts": s["ts"],
                               "node": key[0], "metric": key[1], "label": key[2],
                               "opened_at": datetime.fromtimestamp(ev[1], tz=timezone.utc),
                               "peak": round(ev[3], 2)})
        return events


def to_json(obj):
    return json.dumps({k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in obj.items()})


class Pipeline:
    def __init__(self, poller, store, detector, jsonl=None):
        self.poller, self.store, self.detector = poller, store, detector
        self.jsonl = jsonl

    def cycle(self, ts=None):
        samples = self.poller.poll_once(ts)
        self.store.append(samples)
        events = self.detector.observe(samples)
        for e in events:
            key = (e["detector"], e["node"], e["metric"], e["label"])
            if e["event"] == "alert_open":
                self.store.open_alert(*key, e["ts"], e["score"], e["value"])
                log.warning("ALERT %s/%s%s score %.1f", e["node"], e["metric"],
                            f"[{e['label']}]" if e["label"] else "", e["score"])
            else:
                self.store.close_alert(*key, e["ts"], e["peak"])
                log.info("cleared %s/%s%s", e["node"], e["metric"], f"[{e['label']}]" if e["label"] else "")
        if self.jsonl:
            for s in samples:
                self.jsonl.write(to_json(s) + "\n")
            for e in events:
                self.jsonl.write(to_json(e) + "\n")
        return samples, events

    def run_forever(self, interval_s):
        while True:
            started = time.monotonic()
            self.cycle()
            elapsed = time.monotonic() - started
            if elapsed > interval_s:
                log.warning("poll cycle took %.1fs, longer than the %ss interval", elapsed, interval_s)
            time.sleep(max(0.0, interval_s - elapsed))


def simulated(days, store, jsonl=None, root=ROOT):
    """Run the pipeline over `days` of the simulated fleet, faults on day 1."""
    from netmon.collectors.inproc import FleetConnector
    from netmon.collectors.scheduler import DAY, Scheduler, load_scenarios
    from netmon.collectors.simulator import Fleet

    fleet = Fleet.load(root / "config" / "fleet-sim.yaml")
    sched = Scheduler(fleet, load_scenarios(root / "scenarios"), run_start=fleet.epoch)
    _, nodes = load_config(root / "config" / "nodes-sim.yaml")
    conn = FleetConnector(fleet)
    pipe = Pipeline(Poller(nodes, connect=conn), store, LiveDetector(), jsonl)
    opened = 0
    for k in range(int(days * DAY // 30)):
        t = fleet.epoch + k * 30
        sched.tick(t)
        conn.t = t
        _, events = pipe.cycle(datetime.fromtimestamp(t, tz=timezone.utc))
        opened += sum(1 for e in events if e["event"] == "alert_open")
    return opened


def main():
    import argparse
    import os

    from netmon.storage.memory import MemoryStore

    ap = argparse.ArgumentParser(description="Poll, store, detect.")
    ap.add_argument("--config", default="config/nodes.yaml")
    ap.add_argument("--pg", default=os.environ.get("NETMON_PG_DSN"),
                    help="PostgreSQL DSN (default: $NETMON_PG_DSN; memory if unset)")
    ap.add_argument("--jsonl", help="also write samples and alerts here, one JSON object per line")
    ap.add_argument("--sim-days", type=float, help="run on the in-process simulated fleet instead")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("netmon.collectors.ssh_poller").setLevel(logging.ERROR if args.sim_days else logging.INFO)

    if args.pg:
        from netmon.storage.postgres import PostgresStore
        store = PostgresStore(args.pg)
    else:
        log.warning("no --pg / NETMON_PG_DSN: keeping everything in memory")
        store = MemoryStore()
    out = open(args.jsonl, "a") if args.jsonl else None

    try:
        if args.sim_days:
            n = simulated(args.sim_days, store, out)
            log.info("%s sim days: %d samples stored, %d alerts opened", args.sim_days, len(store), n)
        else:
            interval, nodes = load_config(args.config)
            log.info("polling %d nodes every %ss", len(nodes), interval)
            Pipeline(Poller(nodes), store, LiveDetector(), out).run_forever(interval)
    finally:
        if out:
            out.close()


if __name__ == "__main__":
    main()
