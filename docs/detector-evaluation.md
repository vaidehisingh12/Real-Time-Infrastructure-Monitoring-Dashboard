# Detector evaluation (Phase 2)

Three detectors, scored against the twelve injected faults from Phase 1. The
question is the one from the top of the README: how many false alarms a day,
how fast each fault gets caught, and what gets missed. This file is about
how those numbers were produced, so they can be checked or argued with.

Reproduce: `python -m netmon.evaluation` (about 3 minutes). Output goes to
`results/phase2-evaluation.json`. Everything is seeded, and
`tests/test_evaluation.py` fails if a rerun doesn't give the committed file
exactly.

## The detectors

| | How it scores a point | Needs history | Code |
|---|---|---|---|
| **static** | Fixed rule per metric (`cpu >= 80`, `if_up < 1`). Score is 0 or 1. | none | `detection/static.py` |
| **EWMA z-score** | Distance from an exponentially weighted mean, in units of the weighted standard deviation (with a floor). Doesn't learn from points that are already anomalous, for up to 10 minutes. | ~10 min warm-up | `detection/ewma.py` |
| **seasonal** | Distance from the median of the same half hour on the last 5 days (weekdays and weekends kept apart), in units of MAD. | 2 days per slot | `detection/seasonal.py` |
| *rolling z (Phase 0)* | *Reference only: the baseline's 20-poll window, no floor.* | *10 polls* | *`detection/zscore.py`* |

They all see the same transformed series (counters as per-poll increases,
uptime as "did it just reboot") and go through the same alert rule
(`detection/alerts.py`). That way, when the numbers differ, it's because of
how each detector scores a point and not because one of them got a gentler
rule. Per-metric settings are in `config/detectors.yaml`.

## The run

Two simulated weeks of the six-router fleet, polled every 30 s by the
frozen Phase 1 poller and parsers. That's 40,320 polls per router and 6.05
million samples across 150 series.

- **Week 1, training.** No faults, only the nightly 02:00 backup. The
  z-score thresholds are chosen here: the lowest of 3, 3.5, 4, 5, 6, 8, 10
  that keeps the week under 2 false-alarm episodes a day. The seasonal
  detector builds its history here too.
- **Week 2, test.** Faults 1 to 11 one after another on the Monday, backup
  every night, Tuesday to Sunday left clean. False alarms are counted over
  everything outside the fault windows (plus 10 minutes of aftermath each),
  which comes to 6.83 days and includes a full weekend.

**Detection latency** is the time from the fault starting to the first alert
on one of that fault's `detect_on` series (listed in each scenario file:
both ends of a dead link count, an unrelated router doesn't). Faults start
17 s after a poll, so the numbers include waiting for the next poll.

**False alarm** means one alert *episode*, not one alerting poll. An episode
is a series being over its threshold, from the moment it fires until it's
been quiet for two polls.

### Why it doesn't use SSH

Polling 14 days over real SSH would take about 59 hours per run (40,320
polls × 6 routers × 0.88 s, polled one after another). The
evaluation instead hands the poller a connection object that answers from
the same device model and the same IOS renderer (`collectors/inproc.py`).
A test polls the same moment both ways and checks the samples are
identical. The one timing effect that changes results, finding F1 (five lost
pings hit Netmiko's read timeout), is reproduced explicitly.

## Results

### Run 1

| # | Fault | static | EWMA | seasonal | rolling z |
|---|---|---|---|---|---|
| 1 | Interface down | 30 s | 30 s | 30 s | missed |
| 2 | Sustained CPU at 95% | 30 s | 30 s | 30 s | 30 s |
| 3 | Slow memory leak | missed | 270 s | 120 s | 60 s |
| 4 | Disk at 92% | 30 s | 30 s | 30 s | missed |
| 5 | Packet loss / latency spike | 30 s | 30 s | 30 s | missed |
| 6 | Routing adjacency flap | 30 s | 30 s | 30 s | missed |
| 7 | Device unreachable | 30 s | 30 s | 30 s | missed |
| 8 | Config drift from baseline | 30 s | 30 s | 30 s | missed |
| 9 | Interface flapping | missed | missed | missed | missed |
| 10 | Gradual 30-minute degradation | 630 s | 180 s | 90 s | missed |
| 11 | Sudden reboot | 30 s | 30 s | 30 s | missed |
| | **caught** | 9/11 | 10/11 | 10/11 | 2/11 |
| | **false alarms / day** | 0 | 5.12 | 2.05 | 2.34 |

Three problems, none of them a bug in a detector:

1. **Everything missed the interface flap.** The link is down 30 s in every
   90 s, so at one poll per 30 s `if_up` reads 1, 1, 0, 1, 1, 0. The alert
   rule wanted two bad polls in a row, which can't happen. That rule is
   there to stop noisy gauges paging on a single spike, but on a state metric
   it hides anything shorter than a minute.
2. **Every EWMA false alarm was the nightly backup**: CPU and R1's Gi0/0
   traffic, all seven nights. The training-week sweep was 5.0 a day at every
   threshold from 3 to 10, because a 50-point CPU jump is a real change and
   no threshold makes it look normal. Since nothing met the budget, the
   harness fell back to 10, the strictest threshold.
3. **Latency was flattered.** Faults started exactly on a poll, so a fault
   was always seen on the first poll after it began.

### Run 2 (current)

**Plan change** after run 1, with the reasons above:

- State metrics (`if_up`, `if_resets`, OSPF neighbours, reboot, config
  change, `poll_ok`) alert on the first bad poll. Noisy gauges still need two.
- The nightly backup is declared as a maintenance window in
  `config/detectors.yaml`, and an alert that opens on R1 inside it is
  dropped. It applies to every detector, and the table also gives the
  numbers without it.
- Faults start 17 s after a poll.
- A backup night now counts as alerted if anything fires during the job
  *or in the 15 minutes after it*. Run 1 only looked during the job, and
  missed that the seasonal detector's false alarms all land at 02:20–02:30.

| # | Fault | static | EWMA | seasonal | rolling z |
|---|---|---|---|---|---|
| 1 | Interface down | 13 s | 13 s | 13 s | missed |
| 2 | Sustained CPU at 95% | 43 s | 43 s | 43 s | 43 s |
| 3 | Slow memory leak | missed | 133 s | 103 s | 73 s |
| 4 | Disk at 92% | 43 s | 43 s | 43 s | missed |
| 5 | Packet loss / latency spike | 43 s | 43 s | 43 s | missed |
| 6 | Routing adjacency flap | 13 s | 13 s | 13 s | missed |
| 7 | Device unreachable | 13 s | 13 s | 13 s | missed |
| 8 | Config drift from baseline | 13 s | 13 s | 13 s | missed |
| 9 | Interface flapping | 13 s | 13 s | 13 s | missed |
| 10 | Gradual 30-minute degradation | 613 s | 73 s | 73 s | missed |
| 11 | Sudden reboot | 13 s | 13 s | 13 s | missed |

| | static | EWMA | seasonal | rolling z |
|---|---|---|---|---|
| threshold (chosen on week 1) | – | 3 | 3 | 5 |
| faults caught | 10/11 | **11/11** | 11/11 | 2/11 |
| median latency | 13 s | 13 s | 13 s | 58 s |
| false alarms / day | 0 | **0** | 2.05 | 0.29 |
| backup nights alerted | 0/7 | 0/7 | 7/7 | 0/7 |
| false alarms / day, no maintenance window | 0 | 5.12 | 2.05 | 2.34 |
| backup nights alerted, no maintenance window | 0/7 | 7/7 | 7/7 | 7/7 |

## What the numbers say

- **Static thresholds** never raised a false alarm and caught everything
  someone had written a rule for at a level the fault actually reached. The
  memory leak climbed from 31% to 81%, and crossed the 80% rule only on its
  last poll. The 30-minute latency creep took 613 s to reach the 50 ms rule.
  Both are exactly the faults that slowly get worse, which is what a
  monitoring system is supposed to warn about early.
- **EWMA z-score** caught all eleven and caught the slow ones **8× faster**
  than static (73 s vs 613 s on the latency creep). All of its false alarms
  were the backup. Once the backup is declared, it had none.
- **Seasonal** matched EWMA on the faults and handles the backup without
  being told about it, but its half-hour slots are coarser than the
  20-minute job. In the 02:00 slot the median is the backup level, so
  normal traffic at 02:20 looks like a collapse, every night. It also has no
  opinion at all for the first two days, and for a weekend until it has seen
  two.
- **The Phase 0 rolling z-score** caught two of eleven. With no floor, a
  series that never moves has a standard deviation of 0, so `if_up`,
  `poll_ok`, OSPF neighbours and config changes can never score.

**EWMA z-score goes into the live pipeline.** It caught the most, it was
fastest on the faults that matter most, and it runs on a mean and a variance
per series, so it works from the first ten minutes with no history to load.
Its weak spot, scheduled work that looks like a fault, is handled by
declaring the work, which is something an operator can see and check. A
detector that learned to ignore 02:00 couldn't be checked like that.

## Caveats

- **It's a simulator.** The noise is Gaussian and the daily curve is the
  same every day. Real networks are messier, and every false-alarm figure
  here is a lower bound.
- **The EWMA threshold wasn't really tested.** Week 1 gave 0 false alarms
  at every threshold from 3 to 10 (with the window in place), so "3" was
  picked by a rule that couldn't tell the candidates apart. The floor on
  the standard deviation is doing most of the work. On real data I'd expect
  the threshold to matter, and I'd retune it there.
- **The ground truth comes from the same person as the detectors.** The
  `detect_on` lists were written from the fault model before scoring, but
  nobody independent checked them.
- **One fault of each kind, once.** A latency of 13 s vs 43 s comes down to
  the 1-poll vs 2-poll rule plus the 17 s offset, not to the detector. The
  latency differences worth quoting are the slow faults (3 and 10).
- Flapping is caught, but every bounce opens a new alert, where the
  scenario expects one grouped alert. Grouping is Phase 3 work that was
  deferred (see the README).
