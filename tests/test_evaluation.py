"""The Phase 2 harness: the in-process transport, the scoring rules, and the
full two-week run (that last one is slow and marked `sim`)."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from netmon.collectors.inproc import FleetConnector
from netmon.collectors.scheduler import load_scenarios
from netmon.collectors.simulator import Fleet, SimClock, Simulator
from netmon.collectors.ssh_poller import Poller, load_config
from netmon.evaluation import harness as h

ROOT = Path(__file__).resolve().parents[1]


def _nodes():
    return load_config(ROOT / "config" / "nodes-sim.yaml")[1]


def _strip_ts(samples):
    return sorted((s["node"], s["metric"], s["label"], s["value"]) for s in samples)


def test_inproc_reproduces_f1():
    # R4 rebooting: R3's five pings to it all fail, the poll dies, and R3 is
    # marked down. Same as over SSH in Phase 1.
    fleet = Fleet.load(ROOT / "config" / "fleet-sim.yaml")
    sc = next(s for s in load_scenarios(ROOT / "scenarios") if s.slug == "reboot")
    from netmon.collectors.scheduler import Scheduler
    sched = Scheduler(fleet, [sc], run_start=fleet.epoch)
    start, _ = sched.window(sc.id)
    sched.tick(start)
    conn = FleetConnector(fleet)
    conn.t = start + 30
    r3 = next(n for n in _nodes() if n["name"] == "R3")
    out = Poller([r3], connect=conn).poll_node(r3, datetime.now(timezone.utc))
    assert {s["metric"]: s["value"] for s in out}["poll_ok"] == 0
    assert not any(s["metric"] == "ping_loss_pct" for s in out)


def test_matching_respects_labels():
    key = ("R2", "if_up", "GigabitEthernet0/0")
    assert h._matches(key, {"node": "R2", "metric": "if_up", "label": "GigabitEthernet0/0"})
    assert not h._matches(key, {"node": "R2", "metric": "if_up", "label": "GigabitEthernet0/1"})
    assert h._matches(("R2", "ospf_full_neighbors", ""), {"node": "R2", "metric": "ospf_full_neighbors"})


def test_false_alarms_skip_fault_windows_and_count_clean_days():
    eps = [(("R1", "cpu_5s", ""), 100, 130, 5.0), (("R1", "cpu_5s", ""), 500, 530, 5.0)]
    assert len(h.false_alarms(eps, 0, 1000, [(400, 600)])) == 1
    assert h.clean_days(0, 86400, [(0, 43200)]) == 0.5


@pytest.mark.sim
def test_inproc_and_ssh_give_the_same_samples(tmp_path, monkeypatch):
    """The long runs skip SSH. That's only fair if the poller sees the same
    thing either way, so poll one moment both ways and compare."""
    fleet = Fleet.load(ROOT / "config" / "fleet-sim.yaml")
    t = fleet.epoch + 15 * 3600
    clock = SimClock(t)
    with Simulator(fleet, clock, tmp_path, ports={hn: 0 for hn in fleet.devices}) as sim:
        monkeypatch.setenv("NETMON_SIM_USER", fleet.username)
        monkeypatch.setenv("NETMON_SIM_PASS", fleet.password)
        nodes = _nodes()
        for n in nodes:
            n["port"] = sim.ports[n["name"]]
            n["known_hosts"] = str(tmp_path / "known_hosts")
        over_ssh = Poller(nodes).poll_once()

    conn = FleetConnector(fleet)
    conn.t = t
    nodes = _nodes()
    conn._by_port = {n["port"]: n["name"] for n in nodes}
    in_proc = Poller(nodes, connect=conn).poll_once()
    assert _strip_ts(over_ssh) == _strip_ts(in_proc)


@pytest.mark.sim
def test_evaluation_matches_the_committed_results():
    """Everything is seeded, so a rerun has to give the published numbers.
    If this fails after a deliberate change, rerun `python -m
    netmon.evaluation` and update the write-up with it."""
    committed = json.loads((ROOT / "results" / "phase2-evaluation.json").read_text())
    series, windows, backups, scenarios, t0 = h.simulate(progress=False)
    fresh = json.loads(json.dumps(
        h.evaluate(series, windows, backups, scenarios, t0, h.profiles.load()), default=str))
    assert fresh == committed
