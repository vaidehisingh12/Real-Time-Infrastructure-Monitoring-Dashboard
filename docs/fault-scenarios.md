# Fault scenarios and the simulator

Phase 1 output. The simulator and these twelve scenarios are meant to be
reusable on their own: anything that polls IOS over SSH can be pointed at
them.

## How it fits together

```
 config/fleet-sim.yaml ──▶ Fleet (device model) ◀── effects ◀── Scheduler ◀── scenarios/*.yaml
                              │ snapshot(host, t)
                              ▼
                         ios_render  (IOS 15.7 text, byte-identical to the fixtures)
                              │
                     paramiko SSH server, one port per router
                              │  prompt, echo, CRLF, "% Invalid input", real ping timing
                              ▼
                 frozen poller (Netmiko)  ── config/nodes-sim.yaml
```

- **Sim time vs wall time.** Device state is worked out from a `SimClock`,
  so a test can jump to minute 25 of a fault. The SSH exchange is still
  real: real sockets, real timeouts, real ping delays (2 s per lost packet).
  That's where collectors actually fail, so it isn't faked.
- **Deterministic.** All noise is seeded from (seed, device, metric, time
  bucket). The same scenario gives the same telemetry every run.
- **Baseline behaviour.** Traffic follows a day curve (busy afternoon, quiet
  around 03:00, 30% lower at weekends), and CPU follows traffic loosely.
  That's there for the seasonal detector in Phase 2.

Running it by hand:

```bash
python -m netmon.collectors.simulator --scenarios scenarios     # routers on 127.0.0.1:2201-2206
NETMON_SIM_USER=netmon NETMON_SIM_PASS=sim-only-not-a-real-secret \
  python -m netmon.collectors.ssh_poller --config config/nodes-sim.yaml
```

## The twelve

Start times are relative to Monday 00:00 sim time. They don't overlap, so
all twelve can run on one timeline in Phase 2.

| # | Scenario | Where | What the simulator changes | Ground truth the poller sees | Expected response |
|---|---|---|---|---|---|
| 1 | Interface down | R2 Gi0/0 ↔ R3 Gi0/1, 09:00, 5 min | Carrier lost on both ends | `if_up`=0 both ends, R2 `ospf_full_neighbors` 2→1, `if_resets` +1 | Critical, immediate |
| 2 | Sustained CPU 95% | R4, 10:00, 5 min | CPU pinned at 94–96% | `cpu_5s` ≥ 90 every poll, `cpu_5m` climbs | High, within 60 s |
| 3 | Slow memory leak | R3, 11:00, 20 min | Processor pool +2.5%/min (31% → 81%) | `mem_used_pct` rises ≥ 40 points | High, before exhaustion |
| 4 | Disk at 92% | R5, 12:00, 10 min | A crashinfo file appears on flash | `flash_used_pct` ≥ 91.5 | High, within one poll |
| 5 | Packet loss / latency | R5 → R6 path, 13:00, 10 min | 40% loss, +30 ms, CRC errors on Gi0/0 | `ping_loss_pct` 40, RTT ≥ 30 ms, `if_crc` climbing | Medium |
| 6 | Adjacency flap | R3–R4 OSPF, 14:00, 10 min | Adjacency cycles absent → INIT → … → FULL every 2 min; link stays up | `ospf_full_neighbors` toggles 2↔1 while `if_up` stays 1 | Medium, deduplicated |
| 7 | Device unreachable | R6, 15:00, 10 min | TCP accepts, SSH never answers. R6 keeps routing. | R6 `poll_ok`=0, neighbours unaffected | No downstream alerts for that node |
| 8 | Config drift | R1, 16:00, 10 min | `transport input telnet ssh` on the vty lines, then rolled back | `config_changed`=1, back to 0 after | High |
| 9 | Interface flapping | R4 Gi0/0, 17:00, 10 min | Down 30 s in every 90 s | `if_up` toggles, `if_resets` +7 | One grouped alert |
| 10 | Gradual degradation | R2 → R3 path, 18:00, 30 min | RTT climbs linearly 2 → 150 ms, no loss | `ping_rtt_avg_ms` rises ≥ 100 | Alert before a static threshold |
| 11 | Sudden reboot | R4, 20:00 | Power blip: SSH refused for 150 s, links down 90 s, OSPF back at 120 s, counters and uptime reset | R4 `poll_ok`=0 then `uptime_s` small; R3 and R5 lose a link and an adjacency | One root-cause alert |
| 12 | Nightly backup | R1, 02:00 daily, 20 min | CPU +50 points, 80 Mbit/s out of Gi0/0 at the quietest time of day | `cpu_5s` ≥ 40, `if_out_bps` ≥ 50 M | No alert |

Each YAML file has an `observe` list: the exact conditions
`tests/test_scenarios.py` checks against what the poller collected. Those
lists are the ground truth Phase 2 scores detectors against.

## Where the model is knowingly wrong

These are modelling choices. A real network would differ, and I'm writing
them down so nobody quotes a number without knowing about them:

- **Unreachable means "TCP up, no SSH".** A real router that's gone from the
  network doesn't answer the TCP SYN at all. On localhost I can't simulate
  that, so the client hits Netmiko's 10 s timeout during the banner read
  instead of during connect. The cost per poll (≈10 s) comes out about the
  same, but the error message is different.
- **A router that's booting resets the connection** (connection refused,
  instantly). Real hardware that's powered off would also cost the full
  connect timeout.
- **Boot timings are guesses.** Link at 90 s, OSPF at 120 s, SSH at 150 s
  after power loss. Plausible for a 2911, not measured.
- **OSPF comes back instantly** when a link returns. On a real router it
  takes several seconds of hellos and database exchange.
- **Counters are an average rate × uptime.** They only go up and they reset
  on reboot, but they don't track the day curve exactly.
- **IOS output filters are substring matches.** Real IOS `| include` takes a
  regex. The poller only uses plain words, so the two behave the same here.
