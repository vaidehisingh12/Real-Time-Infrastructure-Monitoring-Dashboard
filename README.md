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
> The live pipeline (poll → PostgreSQL + JSON lines → EWMA → alerts) runs
> on that detector. Alert grouping and collector hardening were deferred.

## Running it

```bash
python -m venv .venv
.venv/Scripts/activate      # or source .venv/bin/activate
pip install -e ".[dev]"

docker compose up -d         # PostgreSQL on 127.0.0.1:5433
export NETMON_PG_DSN=postgresql://netmon:netmon-local-dev@127.0.0.1:5433/netmon

pytest -m "not sim"          # fast tests, a few seconds (Postgres ones skip without the DSN)
pytest -m sim                # simulator end to end, about 10 minutes
python -m netmon.evaluation  # the Phase 2 detector comparison, about 3 minutes

python -m netmon.pipeline --sim-days 2 --jsonl samples.jsonl   # fill Postgres from the simulator
python -m netmon.ui.app      # http://127.0.0.1:8050
```

There are no real routers here, so everything runs against the simulated
fleet, and every number it shows is synthetic. Without `NETMON_PG_DSN` the
pipeline keeps everything in memory, and the dashboard simulates a day at
startup.

To poll real routers, set `NETMON_USER` and `NETMON_PASS`, list them in
`config/nodes.yaml` with their host keys in `config/known_hosts`, and run
`python -m netmon.pipeline`. To poll the simulator over real SSH instead,
start `python -m netmon.collectors.simulator` and pass
`--config config/nodes-sim.yaml` (see `docs/fault-scenarios.md`).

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
src/netmon/pipeline.py         the live loop: poll, store, detect (EWMA), alert, JSON lines
src/netmon/storage/            postgres.py (samples + alerts), memory.py (tests, quick runs)
src/netmon/ui/app.py           Dash app
docker-compose.yml             local PostgreSQL
tests/fixtures/cli/            IOS output, see SOURCES.md for where it's from
docs/                          architecture, fault scenarios, detector evaluation,
                               audit notes, threat model
results/                       measured output of Phase 1 and Phase 2 runs
```

## Plan

| Phase | What | Status |
|---|---|---|
| 0 | Audit the baseline: architecture, coverage, honest answers | done |
| 1 | SSH simulator (paramiko) + 12 fault scenarios | done |
| 2 | Compare static / EWMA / seasonal detectors | done |
| 3 | Alert pipeline: dedup, grouping, inhibition, maintenance windows | maintenance windows only, rest deferred |
| 4 | Collector reliability: timeouts, backoff, circuit breaker | deferred |
| 5 | TimescaleDB + cardinality budget | done as plain PostgreSQL |
| 6 | docker-compose, write-up | done (Postgres only) |

Phases 3 and 4 were cut back on 14 Dec 2026, see the progress log.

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

**14 Dec 2026: live pipeline and PostgreSQL**

`python -m netmon.pipeline` runs the whole loop. Each cycle's samples go to
PostgreSQL (`storage/postgres.py`, one narrow table written with COPY), to
an optional JSON-lines file, and through the EWMA detector, which opens and
closes alerts in an `alerts` table. It uses the same `Tracker`, transforms
and maintenance windows as the evaluation, and a test checks that over a
simulated day the live alerts open at exactly the moments the batch scoring
says they should. The dashboard now reads from Postgres (or simulates a day
in memory) and plots the EWMA score under each series.

Measured on one simulated day of the six-router fleet (Postgres 16 in
Docker, on this laptop):
- 150 rows per cycle, **432,000 a day**. Writing a cycle takes 3.5 ms
  median, 7.5 ms p99. EWMA on a cycle takes 0.22 ms. Against a 30 s
  interval both are noise. SSH polling (0.88 s per router, in sequence) is
  where the time goes.
- **73 MB a day** on disk, and the indexes (43 MB) are bigger than the data
  (30 MB), because every row repeats node, metric and label as text. That's
  about 2.2 GB a month at this size, without retention.
- Reading one series for a day: 6.9 ms.

**Plan change:** plain PostgreSQL instead of TimescaleDB. At 432k rows a
day, one composite index is enough for every query the dashboard makes,
and it's one less extension to install and explain. The size numbers above
show where that stops being true: the next step would be a series table
(an integer id instead of three text columns per row) and then Timescale
compression. `prune()` exists for retention, but nothing schedules it yet.

**Plan change:** Phases 3 and 4 are cut back. The point of the project was
to measure detection, and that's done. What's left of them is real work,
but it doesn't change any of the numbers above:
- Phase 3: maintenance windows are in, because the evaluation needed them.
  Grouping and dedup aren't, so a flapping link opens a new alert per
  bounce, and a reboot alerts on every metric that moves.
- Phase 4: nothing. The poller is still sequential with no backoff, an
  unreachable router still costs 10 s per cycle, and F1 is still open.
  `docs/architecture.md` now has a table of where each Phase 0 weakness
  stands.
- Phase 6 shrank to a compose file for Postgres. The pipeline and
  dashboard run from the venv.

