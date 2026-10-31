# Phase 0 answer sheet

My honest answers to the five definition-of-done questions, taken before any
evaluation work (31 Oct 2026). These are what the later phases have to beat.

1. **False positives per 24 h on a clean baseline, per detector:** Unknown,
   there's no clean baseline. The only hint is 811 z-score alerts on 2 h of
   synthetic fault-free replay (one run, seed 7), which isn't real data.
2. **Collector behaviour when a device is unreachable for 10 min:** Not
   tested against a real timeout. By reading the code: each cycle loses 10 s
   to the connect timeout, nodes after it wait, it emits `poll_ok=0` every
   30 s (about 20 samples), and it never backs off.
3. **Alerts when a node reboots:** Not tested. By reading the code: separate
   z-score hits on uptime, CPU and the counters, with nothing to group them.
   Unknown how many.
4. **Time series at 6 nodes, and at 100:** 150 at 6 nodes (25 per node,
   counted from replay, not measured on a running store). At 100 nodes,
   linear scaling gives about 2,500, but that assumes 2 interfaces per node.
   Not a real projection yet.
5. **How the anomaly detection was tested:** Unit tests on hand-made series
   (one spike, one step), plus "I looked at the graphs". No ground truth, no
   injected faults.
