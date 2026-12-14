# Where these fixtures come from

I don't have a real router to capture from, so every file here is written by
hand to match the output format in Cisco's IOS 15.x documentation for an
ISR 2911 (IOS 15.7(3)M8). The values (addresses, counters, uptime) are made up
to fit the six-router lab in `config/nodes.yaml`. The layout is meant to be
exact: column positions, blank lines, and the trailing space IOS leaves after
`line protocol is up`.

| File | Command | Format reference |
|---|---|---|
| show_interfaces.txt | `show interfaces` | IOS Interface and Hardware Component Command Reference, `show interfaces` |
| show_processes_cpu.txt | `show processes cpu \| include CPU` | IOS Configuration Fundamentals Command Reference, `show processes cpu` |
| show_processes_memory.txt | `show processes memory \| include Processor` | same reference, `show processes memory` |
| dir_flash.txt | `dir flash:` | same reference, `dir` (on a 2900, `flash:` is an alias for `flash0:`) |
| show_ip_ospf_neighbor.txt | `show ip ospf neighbor` | IP Routing: OSPF Command Reference |
| show_version.txt | `show version` | Configuration Fundamentals Command Reference, `show version` |
| show_running_config.txt | `show running-config` | trimmed lab config in standard IOS layout |
| ping_ok / ping_partial / ping_fail | `ping <target> repeat 5` | IOS `ping` output, all three outcomes |

**Known risk:** nobody has diffed these against a live device yet. If Phase 1
shows a real capture differs, the fixture is what's wrong. The parser does not
get adjusted to fit, and the difference gets written up as a finding.

## Details the simulator renders that nobody has checked yet

The simulator (`src/netmon/collectors/ios_render.py`) reproduces every file
above byte for byte (`tests/test_ios_render.py`). It also prints a few things
no fixture covers, and these are guesses until checked against a real router:

- `show ip ospf neighbor` with no neighbours at all: just the blank line, no header.
- `show interfaces` on a link that's down but not shut: `Auto Duplex, Auto Speed`.
- `show version` right after a reboot: under a minute shows as `0 minutes`.
- The process table under `show processes cpu` and `show processes memory`
  (only the summary lines are filtered out and parsed).
- `% Invalid input` caret position for commands with leading spaces.
