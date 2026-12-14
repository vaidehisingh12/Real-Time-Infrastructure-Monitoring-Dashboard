# netmon

Network monitoring for a small Cisco IOS fleet. A Netmiko poller logs into
each router over SSH **every 30 seconds**, parses the show-command output,
runs anomaly detection, and shows the result in a Dash dashboard.

The dashboard isn't really the point. The goal is to be able to say, with
measured numbers, how well the detection works: how many false alarms per
day, how fast it catches each type of fault, and what it misses. To get there
I'm building a simulated fleet that can inject twelve known faults, then
scoring three detectors against them.

> **Status:** Phase 1 done: a simulated six-router fleet that the real
> poller logs into over SSH, and twelve fault scenarios it has been checked
> against. Detection hasn't been scored yet (Phase 2).

## Running it

```bash
python -m venv .venv
.venv/Scripts/activate      # or source .venv/bin/activate
pip install -e ".[dev]"

pytest -m "not sim"          # fast tests, a few seconds
pytest -m sim                # simulator over real SSH, about 6 minutes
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
src/netmon/detection/zscore.py rolling z-score, the only detector so far
src/netmon/storage/memory.py   in-memory store (Phase 5 swaps this out)
src/netmon/ui/app.py           Dash app
tests/fixtures/cli/            IOS output, see SOURCES.md for where it's from
docs/                          architecture, audit notes, threat model
```

## Plan

| Phase | What | Status |
|---|---|---|
| 0 | Audit the baseline: architecture, coverage, honest answers | done |
| 1 | SSH simulator (paramiko) + 12 fault scenarios | done |
| 2 | Compare static / EWMA / seasonal detectors | next |
| 3 | Alert pipeline: dedup, grouping, inhibition, maintenance windows | |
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
