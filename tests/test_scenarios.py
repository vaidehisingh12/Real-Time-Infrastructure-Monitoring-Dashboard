"""Phase 1 gate: the frozen poller, talking SSH to the simulator, sees every
injected fault.

For each scenario: wipe the fleet's faults, let the scheduler switch this one
on, step the sim clock from a minute before the fault to three minutes after,
and run a real poll at each step. Then check the scenario's `observe` rules
against the samples the poller actually produced.

This checks *observation*, not *detection*: the raw telemetry has to show
the fault. Whether a detector then notices is Phase 2's question.

Timings go to results/phase1-scenarios.json. Ping runs at real IOS speed
(a lost packet costs 2 s), on purpose, so slow failure paths aren't hidden.
"""

import json
import operator
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from netmon.collectors.scheduler import Scheduler, load_scenarios
from netmon.collectors.simulator import Fleet, SimClock, Simulator
from netmon.collectors.ssh_poller import Poller, load_config

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = load_scenarios(ROOT / "scenarios")
RESULTS = ROOT / "results" / "phase1-scenarios.json"

OPS = {"==": operator.eq, ">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}

pytestmark = pytest.mark.sim


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    fleet = Fleet.load(ROOT / "config" / "fleet-sim.yaml")
    clock = SimClock(fleet.epoch)
    keys = tmp_path_factory.mktemp("simkeys")
    with Simulator(fleet, clock, keys, ports={h: 0 for h in fleet.devices}) as s:
        s.known_hosts = keys / "known_hosts"
        yield s


@pytest.fixture(scope="module")
def report():
    out = {}
    yield out
    if out:
        RESULTS.parent.mkdir(exist_ok=True)
        old = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
        old.update(out)
        RESULTS.write_text(json.dumps(old, indent=2, sort_keys=True) + "\n")


def nodes_for(sim, names):
    # Same file the poller uses for the sim in normal running, just with the
    # throwaway ports and known_hosts from this test run.
    _, nodes = load_config(ROOT / "config" / "nodes-sim.yaml")
    picked = [n for n in nodes if n["name"] in names]
    for n in picked:
        n["port"] = sim.ports[n["name"]]
        n["known_hosts"] = str(sim.known_hosts)
    return picked


def check(rule, samples, start, end):
    """None if the rule holds, otherwise a message saying what was seen."""
    lo, hi = (start, end) if rule["window"] == "during" else (end, float("inf"))
    label = rule.get("label", "")
    vals = [s["value"] for s in sorted(samples, key=lambda s: s["ts"])
            if s["node"] == rule["node"] and s["metric"] == rule["metric"] and s["label"] == label
            and lo <= s["ts"].timestamp() < hi]
    what = f"{rule['node']} {rule['metric']}{'[' + label + ']' if label else ''} {rule['window']}"
    if not vals:
        return f"{what}: no samples"
    op, want = OPS[rule["op"]], rule["value"]
    if rule["match"] == "all":
        ok = all(op(v, want) for v in vals)
    elif rule["match"] == "any":
        ok = any(op(v, want) for v in vals)
    else:  # change from first to last sample in the window
        ok = op(vals[-1] - vals[0], want)
    return None if ok else f"{what}: wanted {rule['match']} {rule['op']} {want}, saw {vals}"


@pytest.mark.parametrize("sc", SCENARIOS, ids=[f"{s.id:02d}-{s.slug}" for s in SCENARIOS])
def test_fault_is_observed(sim, report, sc, monkeypatch):
    monkeypatch.setenv("NETMON_SIM_USER", sim.fleet.username)
    monkeypatch.setenv("NETMON_SIM_PASS", sim.fleet.password)
    sim.fleet.effects.clear()
    sched = Scheduler(sim.fleet, [sc], run_start=sim.fleet.epoch)
    start, end = sched.window(sc.id)
    poller = Poller(nodes_for(sim, sc.poll))

    samples, per_node = [], {}
    wall0 = time.perf_counter()
    t = start - 60
    while t <= end + 180:
        sim.clock.set(t)
        sched.tick(t)
        ts = datetime.fromtimestamp(t, tz=timezone.utc)
        for node in poller.nodes:
            t0 = time.perf_counter()
            samples += poller.poll_node(node, ts)
            per_node.setdefault(node["name"], []).append(round(time.perf_counter() - t0, 2))
        t += sc.test_step_s

    # Rules tagged with a finding are known to fail with the frozen poller.
    # They're reported, not hidden, and if one starts passing the test fails,
    # because then the README is out of date.
    failures, findings = [], {}
    for rule in sc.observe:
        msg = check(rule, samples, start, end)
        if rule.get("finding"):
            if msg is None:
                failures.append(f"{rule['finding']} no longer reproduces ({rule['node']} {rule['metric']}); update the README")
            else:
                findings.setdefault(rule["finding"], []).append(msg)
        elif msg:
            failures.append(msg)

    report[f"{sc.id:02d}-{sc.slug}"] = {
        "rules": len(sc.observe),
        "rules_failed": failures,
        "known_findings": findings,
        "polls": sum(len(v) for v in per_node.values()),
        "wall_s": round(time.perf_counter() - wall0, 1),
        "poll_seconds": per_node,
        "poll_ok_0": sum(1 for s in samples if s["metric"] == "poll_ok" and s["value"] == 0),
    }
    assert not failures, "\n".join(failures)


def test_twelve_scenarios_with_distinct_ids():
    assert [s.id for s in SCENARIOS] == list(range(1, 13))
