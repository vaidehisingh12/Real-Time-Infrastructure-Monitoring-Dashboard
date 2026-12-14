# Architecture, as it is right now (Phase 0 baseline)

This describes the system honestly at the point the audit was taken,
31 Oct 2026, before any of the evaluation work. Later phases will change most
of it. This file is the "before" picture.

## What runs

```
 config/nodes.yaml (6 Cisco IOS routers, 30 s interval)
        │
        ▼
 ┌──────────────────┐  Netmiko SSH, one node at a time
 │ ssh_poller.py    │──────────────────────────────▶  routers   (none exist yet)
 │  Poller          │
 │  └ parsers.py    │◀─ or ─ FixtureConnection (replay.py): canned IOS text + noise
 └────────┬─────────┘
          │ samples {ts, node, metric, label, value}
          ▼
 ┌──────────────────┐
 │ MemoryStore      │  Python list → pandas DataFrame, nothing persisted
 └────────┬─────────┘
          ▼
 ┌──────────────────┐      ┌───────────────────────┐
 │ zscore.detect_all│ ───▶ │ ui/app.py (Dash)       │  graph per node/metric,
 │ window 20, 2σ/3σ │      │ alerts table           │  alert table
 └──────────────────┘      └───────────────────────┘
```

**Poll interval: 30 s.** Every node is polled once per 30 s cycle over SSH.
Nothing shorter than that is visible, so "real-time" in the project title means
"30 s polling".

## Per poll, per node

| Command | Metrics | Label |
|---|---|---|
| `show interfaces` | if_up, if_in_bps, if_out_bps, if_in_errors, if_crc, if_out_errors, if_resets | interface (admin-down ones skipped) |
| `show processes cpu \| include CPU` | cpu_5s, cpu_1m, cpu_5m | |
| `show processes memory \| include Processor` | mem_used_pct | |
| `dir flash:` | flash_used_pct | |
| `show ip ospf neighbor` | ospf_full_neighbors | |
| `show version` | uptime_s | |
| `show running-config` | config_changed (hash vs first poll) | |
| `ping <target> repeat 5` | ping_loss_pct, ping_rtt_avg_ms | |
| (none) | poll_ok (1/0) | |

At 6 nodes with 2 active interfaces each, that is **25 series per node and 150
in total** (counted from fixture replay, not measured on a running system).

## What's mocked

- **Devices.** There are no routers. Nothing answers on the addresses in
  `nodes.yaml`. The real Netmiko path (`ConnectHandler`) has never connected
  to anything.
- **CLI output.** Hand-written to match the IOS 15.7 docs format. Never
  diffed against a real capture (see `tests/fixtures/cli/SOURCES.md`).
- **Data in the dashboard.** `replay.py` feeds the same R1 output to all six
  nodes and adds Gaussian noise. Every node looks the same, and no faults are
  ever present.

## Test coverage

`pytest --cov=netmon`: **37 tests, 81% line coverage** (278 statements, 54
missed).

| Module | Cover | What isn't covered |
|---|---|---|
| parsers.py | 100% | |
| replay.py | 100% | |
| zscore.py | 100% | |
| ssh_poller.py | 82% | `run_forever` loop, CLI entry point, disconnect error path |
| memory.py | 93% | `__len__` |
| ui/app.py | 0% | no UI tests at all |

The 82% on the poller is flattering. Every poller test swaps in
`FixtureConnection`, so **none of the coverage touches SSH**. That's where
timeouts, half-open sessions and prompt detection go wrong.

## Known weaknesses

1. **Sequential polling.** One unreachable node costs `conn_timeout` (10 s)
   of the 30 s cycle, and every node after it waits. Three dead nodes and
   the cycle overruns. Not measured yet.
2. **No retries, backoff or circuit breaker.** An unreachable node is
   retried at full cost every cycle, forever, and each failure produces a
   `poll_ok=0` sample.
3. **All failures look the same.** Timeout, auth failure and refused
   connection all become `poll_ok=0`, so the cause is only visible in the log.
4. **The config drift baseline is in memory.** Restarting the poller makes
   the current config the new baseline, which silently accepts any drift
   that happened while it was down.
5. **No persistence and no retention.** `MemoryStore` grows without limit
   and is lost on exit.
6. **One detector, never evaluated.** The rolling z-score (window 20, warn
   2σ, crit 3σ) has unit tests but no ground truth. Known behaviours:
   - A step change on a flat series (interface down, neighbour lost) is
     **missed on the poll where it happens** and flagged one poll (30 s)
     later. The alert then fades as the window fills with the new value.
   - On fault-free replay data (2 h, 6 nodes, Gaussian jitter, seed 7, one
     run) it raised **811 alerts**. Synthetic, so this isn't a false
     positive rate, but a 2σ warning tier on noisy metrics is going to be
     loud.
   - It has no idea of schedules, so a nightly backup looks the same as an
     incident.
7. **No alert handling.** No deduplication, grouping or suppression. A
   reboot shows up as a separate anomaly on every metric that jumps.
8. **Counters vs rates.** Error counters (`if_in_errors`, `if_crc`) are
   stored as raw cumulative totals, not as deltas. A z-score on a cumulative
   counter mostly measures how fast it grows, and a counter reset after a
   reboot looks like a big negative anomaly.
9. **One fixed ping target per node.** Loss and latency are only measured
   along one path per node, so a far-end failure shows up as loss on
   whichever node happens to point at it, and nowhere else.

## Fixed during Step A (before the audit snapshot)

- The OSPF neighbour parser didn't handle `FULL/  -`, which is what
  point-to-point links print. The fixture had `FULL/DR`, which contradicted
  its own `ip ospf network point-to-point` config. Both fixed, and a test was
  added. Recorded here because it's exactly the kind of fixture/parser
  mismatch the Phase 1 gate is about.

## Where those nine stand now (14 Dec 2026)

This file describes the Phase 0 baseline and is kept as it was. What has
happened to each weakness since:

| # | Weakness | Now |
|---|---|---|
| 1 | Sequential polling | **Open, now measured.** An unreachable node costs 10 s per cycle (Phase 1). Phase 4 was deferred. |
| 2 | No retries / backoff | **Open.** Phase 4. |
| 3 | All failures look the same | **Open, and made worse by F1**, where a healthy node is marked down because a ping took 10 s. |
| 4 | Drift baseline in memory | **Open.** |
| 5 | No persistence or retention | **Fixed.** `storage/postgres.py`, with `prune()` for retention. |
| 6 | One detector, never evaluated | **Fixed.** Three detectors scored against injected faults, EWMA z-score is live (`docs/detector-evaluation.md`). The 811-alert rolling z-score caught 2 of 11 faults. |
| 7 | No alert handling | **Partly.** Maintenance windows exist. Grouping and dedup don't: a flapping link opens a new alert per bounce. |
| 8 | Counters vs rates | **Fixed.** Detectors see per-poll increases, and counter resets count as 0, not as a negative spike. |
| 9 | One ping target per node | **Open.** |

The pipeline now runs: poller → `PostgresStore` (or `MemoryStore`) and an
optional JSON-lines file → `LiveDetector` (EWMA) → alerts table. See
`src/netmon/pipeline.py`.
