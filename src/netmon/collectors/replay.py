"""Fixture replay: the hand-written IOS output pushed through the real poller.

This is what the dashboard ran on before the Phase 1 simulator existed. Now
only the tests use it, as a quick check of the poller-to-store path.

Being upfront about what this is: every node returns the same R1 fixture
text, and the numbers are jittered with random noise afterwards so the graphs
aren't flat lines. It goes through the real Poller and parsers, which makes it
a decent smoke test of that path. It says nothing about how the system
behaves against real devices, and nothing that comes out of it should be
quoted as a result.
"""

import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from netmon.collectors import ssh_poller as sp

COMMAND_FILES = {
    sp.CMD_INTERFACES: "show_interfaces.txt",
    sp.CMD_CPU: "show_processes_cpu.txt",
    sp.CMD_MEMORY: "show_processes_memory.txt",
    sp.CMD_FLASH: "dir_flash.txt",
    sp.CMD_OSPF: "show_ip_ospf_neighbor.txt",
    sp.CMD_VERSION: "show_version.txt",
    sp.CMD_CONFIG: "show_running_config.txt",
}

DEFAULT_FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "cli"

# How much each metric gets wiggled, as a fraction of its value.
_JITTER = {
    "cpu_5s": 0.5, "cpu_1m": 0.3, "cpu_5m": 0.2,
    "mem_used_pct": 0.02, "if_in_bps": 0.25, "if_out_bps": 0.25,
    "ping_rtt_avg_ms": 0.4,
}


class FixtureConnection:
    """Quacks like a Netmiko connection, answers from fixture files."""

    def __init__(self, fixture_dir=DEFAULT_FIXTURES, ping_file="ping_ok.txt", **_ignored):
        self.dir = Path(fixture_dir)
        self.ping_file = ping_file

    def send_command(self, command):
        if command.startswith("ping "):
            fname = self.ping_file
        else:
            fname = COMMAND_FILES[command]  # KeyError on anything unknown, on purpose
        return (self.dir / fname).read_text()

    def disconnect(self):
        pass


def build_history(nodes, steps=240, interval_s=30, seed=7, fixture_dir=DEFAULT_FIXTURES):
    rng = random.Random(seed)
    poller = sp.Poller(nodes, connect=lambda **kw: FixtureConnection(fixture_dir))
    start = datetime.now(timezone.utc) - timedelta(seconds=steps * interval_s)
    samples = []
    for i in range(steps):
        ts = start + timedelta(seconds=i * interval_s)
        for s in poller.poll_once(ts):
            spread = _JITTER.get(s["metric"])
            if spread:
                s["value"] = max(0.0, s["value"] * (1 + rng.gauss(0, spread)))
            elif s["metric"] == "uptime_s":
                s["value"] += i * interval_s
            samples.append(s)
    return samples
