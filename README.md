# netmon

Network monitoring for a small Cisco IOS fleet. A Netmiko poller logs into
each router over SSH **every 30 seconds**, parses the show-command output,
runs anomaly detection, and shows the result in a Dash dashboard.

The dashboard isn't really the point. The goal is to be able to say, with
measured numbers, how well the detection works: how many false alarms per
day, how fast it catches each type of fault, and what it misses. To get there
I'm building a simulated fleet that can inject twelve known faults, then
scoring three detectors against them.

> **Status:** Phase 2 done. Three detectors scored against twelve injected
> faults over two simulated weeks. EWMA z-score caught 11 of 11 with no
> false alarms once the nightly backup was declared, and caught slow
> degradation 8× faster than a static threshold. All of it is measured on a
> simulator, not a real network: see `docs/detector-evaluation.md`.

## Running it

```bash
python -m venv .venv
.venv/Scripts/activate      # or source .venv/bin/activate
pip install -e ".[dev]"

pytest -m "not sim"          # fast tests, a few seconds
pytest -m sim                # simulator end to end, about 10 minutes
python -m netmon.evaluation  # the Phase 2 detector comparison, about 3 minutes
python -m netmon.ui.app      # http://127.0.0.1:8050
```

There are no devices yet, so the dashboard runs on **fixture replay**: canned
IOS output pushed through the real poller and parsers, with random noise
added. Every number it shows is synthetic.

To poll real routers, set `NETMON_USER` and `NETMON_PASS`, edit
`config/nodes.yaml`, and run `python -m netmon.collectors.ssh_poller`.

## Layout

```
config/nodes.yaml              six routers, poll interval, timeouts
config/fleet-sim.yaml          the simulated fleet; nodes-sim.yaml points the poller at it
scenarios/                     the twelve faults, with the ground truth for each
src/netmon/collectors/         ssh_poller.py, parsers.py, replay.py,
                               simulator.py, ios_render.py, scheduler.py
src/netmon/detection/          static.py, ewma.py, seasonal.py, and zscore.py (Phase 0)
src/netmon/evaluation/         the two-week scoring run (python -m netmon.evaluation)
config/detectors.yaml          per-metric detector settings, maintenance windows
src/netmon/storage/memory.py   in-memory store (Phase 5 swaps this out)
src/netmon/ui/app.py           Dash app
tests/fixtures/cli/            IOS output, see SOURCES.md for where it's from
docs/                          architecture, fault scenarios, detector evaluation,
                               audit notes, threat model
```

## Plan

| Phase | What | Status |
|---|---|---|
| 0 | Audit the baseline: architecture, coverage, honest answers | done |
| 1 | SSH simulator (paramiko) + 12 fault scenarios | done |
| 2 | Compare static / EWMA / seasonal detectors | done |
| 3 | Alert pipeline: dedup, grouping, inhibition, maintenance windows | next |
| 4 | Collector reliability: timeouts, backoff, circuit breaker | |
| 5 | TimescaleDB + cardinality budget | |
| 6 | docker-compose, write-up | |

## Progress log

**31 Oct 2026: baseline (Step A)**

**Plan change:** the original plan started with auditing "the existing
poller". There wasn't one. The project had only existed as a CV line and a
plan. So the first job was writing a deliberately plain baseline: a
sequential Netmiko poller, hand-written regex parsers for 8 IOS commands, a
rolling z-score detector, an in-memory store and a Dash UI. The point is
that Phase 0 measures something real and the later phases have a baseline
to improve on. I haven't added retries, backoff or alert grouping yet,
because those belong to later phases and should show up as measured
improvements.

Fixtures are written from Cisco IOS 15.7 documentation, since I don't have
real device captures. That's a known risk, noted in
`tests/fixtures/cli/SOURCES.md`.

The tests caught two things on the first run:
- The OSPF parser couldn't read `FULL/  -`, the format point-to-point links
  print, and the fixture itself was inconsistent with its own config. Both
  fixed.
- I'd assumed z-score would never flag an interface going down after a flat
  history (std = 0). It does, one poll late, then the alert fades. The test
  now pins that behaviour.

**31 Oct 2026: Phase 0 audit**

- 37 tests, **81% line coverage**. None of it touches real SSH: the poller
  tests all use a fake connection. The UI has 0%.
- 150 series at 6 nodes, counted from replay.
- Z-score raised 811 alerts on 2 h of fault-free synthetic replay (one run).
  Not a false positive rate, but a warning sign.
- Nine known weaknesses are listed in `docs/architecture.md`. The big ones:
  sequential polling with no backoff, every failure collapsed into one
  `poll_ok=0`, and a drift baseline that resets on restart.

Next: the Phase 1 simulator. The poller is frozen from here. If it can't
parse the simulator's output, that's a finding, not a reason to edit it.

**2 Nov 2026: threat model**

**Plan change:** added `docs/threat-model.md`, which wasn't in the original
six phases. A monitoring box that holds login credentials for every router
is a security problem in its own right, and it's cheaper to think it through
before the database and API exist than after. It covers assets, entry points,
trust boundaries, three specific threats and one mitigation each, with the
trade-off stated.

Writing it turned up something I hadn't noticed: Netmiko doesn't check SSH
host keys by default (`ssh_strict=False` accepts any key). So anyone sitting
between the poller and a router can pretend to be the router and collect the
shared admin password. Fixing it is on the list before the Phase 1 poller
freeze, so the simulator can be built with stable host keys.

**5 Nov 2026: Phase 1, simulator and fault scenarios**

The simulator is six fake ISR 2911s, each a paramiko SSH server on its own
port, rendering IOS 15.7 output from a device model. The renderer reproduces
every hand-written fixture byte for byte, so the parsers are tested against
the same text either way. Twelve scenarios sit on top (`scenarios/`,
explained in `docs/fault-scenarios.md`), each with an `observe` list of what
the poller should see.

Results (`results/phase1-scenarios.json`, `pytest -m sim`):
- The frozen poller, over real SSH, satisfied 44 of 44 ground-truth rules
  across all 12 scenarios, in 278 polls. The parsers needed no changes.
- A normal poll takes **0.88 s** (median). With 2 of 5 pings lost it takes
  5 s, and an unreachable router costs the full **10 s** timeout every
  cycle, which delays every router after it in the sequential loop.

**Finding F1.** When R4 reboots, R3's five pings to it are all lost. On IOS
that takes 2 s × 5 = 10 s, which is exactly Netmiko's default read timeout.
So R3's poll dies halfway, R3 gets marked `poll_ok=0` for four polls even
though it's healthy, and the 100% ping loss (the one signal that says R4 is
gone) is never recorded. The scenario test keeps these two rules failing on
purpose and fails if they ever start passing, so this can't be quietly
fixed without the write-up changing. The fix (a longer timeout on the ping
command, or a shorter ping) belongs with Phase 4's collector work.

The poller and parsers are frozen by hash (`tests/test_freeze.py`). Netmiko
host-key checking was switched on before the freeze (threat model T1), so
the simulator writes its own host keys and the poller verifies them.

**14 Dec 2026: Phase 2, detector evaluation**

Static thresholds, an EWMA z-score and a seasonal baseline, plus the Phase 0
rolling z-score for reference. They were scored over two simulated weeks:
week 1 to pick thresholds and build history, week 2 with the eleven faults
on the Monday and six clean days after. The full method and both runs are
in `docs/detector-evaluation.md`. Numbers from run 2:

| | static | EWMA | seasonal | rolling z |
|---|---|---|---|---|
| faults caught | 10/11 | 11/11 | 11/11 | 2/11 |
| latency, 30-min RTT creep | 613 s | 73 s | 73 s | missed |
| false alarms / day | 0 | 0 | 2.05 | 0.29 |
| same, backup not declared | 0 | 5.12 | 2.05 | 2.34 |

**Plan change:** the long runs don't go through SSH. Fourteen days at 30 s
would mean about 59 hours of polling per run. `collectors/inproc.py` gives
the frozen poller a connection that answers from the same device model and
renderer, and a test checks it gives the same samples as SSH. F1 is
reproduced by hand, because it's a timing effect.

**Plan change** after run 1, which found three things:
- All detectors missed the interface flap. At one poll per 30 s a link
  that's down 30 s in 90 reads 1, 1, 0, and the "two bad polls in a row"
  rule can never fire. State metrics (link, adjacency, reboot, config,
  reachability) now alert on the first bad poll.
- Every EWMA false alarm was the 02:00 backup, at every threshold tried.
  It's now declared as a maintenance window that applies to all detectors,
  and both numbers are reported.
- Faults started exactly on a poll, which made latency look better than it
  is. They now start 17 s after one.

EWMA z-score goes into the live pipeline. It caught the most faults and was
fastest on the slow ones. It keeps one mean and one variance per series,
so there's no history to load. The seasonal detector was the runner-up and
handles the backup on its own, but its half-hour slots are coarser than the
20-minute job, so it false-alarms right after it every night. The biggest
caveat is the simulator itself: Gaussian noise and an identical day every
day, so the false-alarm figures are lower bounds. The training week couldn't
tell EWMA thresholds 3 and 10 apart, which says more about the simulator
than about the detector.
