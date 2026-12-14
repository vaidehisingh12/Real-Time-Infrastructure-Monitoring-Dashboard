"""Fault scenarios: load them from YAML, and switch them on and off in the fleet.

A scenario is "this goes wrong on that router, starting at T, for D
seconds". The scheduler turns each one into an `Effect` and adds it to the
fleet when the start time arrives, then reverts it when the end time
arrives. Every start and end is logged with its real timestamp. That log is
the ground truth the detectors get scored against in Phase 2.

Each effect only changes the handful of things a real fault would change.
Everything else falls through the base class untouched.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from netmon.collectors.ios_render import FlashFile

DAY = 86400


@dataclass
class Scenario:
    id: int
    slug: str
    name: str
    expected: str
    severity: str
    start_s: int
    duration_s: int
    effect: dict
    poll: list = field(default_factory=list)
    observe: list = field(default_factory=list)
    # Series where an alert counts as having caught this fault. Separate
    # from `observe`, which also checks that neighbours were left alone.
    detect_on: list = field(default_factory=list)
    repeat: str | None = None
    notes: str = ""
    # How often tests/test_scenarios.py polls during this scenario. The real
    # interval is 30 s; slow faults don't need that resolution to be seen,
    # and an unreachable node costs a full SSH timeout per poll.
    test_step_s: int = 30


def load_scenarios(directory):
    out = []
    for p in sorted(Path(directory).glob("*.yaml")):
        with open(p) as f:
            out.append(Scenario(**yaml.safe_load(f)))
    return sorted(out, key=lambda s: s.id)


def _ios_time(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%H:%M:%S UTC %a %b %d %Y")


class Effect:
    kind = "none"

    def __init__(self, fleet, start, end, device, **params):
        self.fleet = fleet
        self.start, self.end = start, end
        self.device = device
        self.params = params
        self.reverted = False

    def active(self, t):
        return self.start <= t < self.end

    def revert(self, now):
        self.end = min(self.end, now)
        self.reverted = True

    def _on(self, host, t):
        return host == self.device and self.active(t)

    # Hooks the fleet calls. Defaults change nothing.
    def boot_time(self, host, t): return None
    def power(self, host, t): return None
    def reachability(self, host, t): return None
    def cpu(self, host, t, v): return v
    def mem_pct(self, host, t, v): return v
    def link_down(self, host, ifname, t): return False
    def link_transitions(self, host, ifname, t, boot): return 0
    def traffic(self, host, ifname, t, i, o): return i, o
    def ospf_state(self, host, ifname, t): return None
    def ping(self, host, t, loss, rtt): return loss, rtt
    def flash_files(self, host, t, used, total): return []
    def crc(self, host, ifname, t, boot): return 0
    def config(self, host, t, body): return body


class InterfaceDown(Effect):
    """Cable pulled or optic dead. Both ends lose carrier."""
    kind = "interface_down"

    def link_down(self, host, ifname, t):
        return self._on(host, t) and ifname == self.params["interface"]

    def link_transitions(self, host, ifname, t, boot):
        hit = host == self.device and ifname == self.params["interface"]
        return int(hit and boot <= self.start <= t)


class CpuHigh(Effect):
    kind = "cpu_high"

    def cpu(self, host, t, v):
        if not self._on(host, t):
            return v
        return self.params.get("level", 95) + (int(t // 5) % 3) - 1


class MemoryLeak(Effect):
    """A process that never frees: used memory climbs in a straight line."""
    kind = "memory_leak"

    def mem_pct(self, host, t, v):
        if not self._on(host, t):
            return v
        return v + self.params["pct_per_min"] * (t - self.start) / 60


class DiskFill(Effect):
    """Something big lands on flash, a crashinfo dump or a second image."""
    kind = "disk_fill"

    def flash_files(self, host, t, used, total):
        if not self._on(host, t):
            return []
        size = int(total * self.params.get("target_pct", 92) / 100) - used
        stamp = datetime.fromtimestamp(self.start, tz=timezone.utc).strftime("%b %d %Y %H:%M:%S +00:00")
        return [FlashFile(size, stamp, self.params.get("filename", "crashinfo_20261102-000000"))]


class PacketLoss(Effect):
    """A dirty link toward the ping target: drops, extra latency, CRC errors."""
    kind = "packet_loss"

    def _iface(self):
        spec = self.fleet.devices[self.device]
        target = next(d for d in self.fleet.devices.values() if d.loopback == spec.ping_target)
        return self.fleet.iface_toward(self.device, target.hostname).name

    def ping(self, host, t, loss, rtt):
        if not self._on(host, t):
            return loss, rtt
        return max(loss, self.params.get("loss", 0.4)), rtt + self.params.get("extra_rtt_ms", 30)

    def crc(self, host, ifname, t, boot):
        if host != self.device or ifname != self._iface() or t < self.start:
            return 0
        span = min(t, self.end) - max(self.start, boot)
        return max(0, int(self.params.get("crc_per_min", 6) * span / 60))


class OspfFlap(Effect):
    """Adjacency keeps dropping and rebuilding while the link stays up."""
    kind = "ospf_flap"
    PHASES = [(40, "absent"), (46, "INIT"), (52, "EXSTART"), (58, "EXCHANGE"), (64, "LOADING")]

    def ospf_state(self, host, ifname, t):
        if not self.active(t):
            return None
        ifname_here = self.params["interface"]
        peer, peer_if = self.fleet.peer_of(self.device, ifname_here)
        if (host, ifname) not in ((self.device, ifname_here), (peer, peer_if)):
            return None
        phase = (t - self.start) % self.params.get("period_s", 120)
        for limit, state in self.PHASES:
            if phase < limit:
                return state
        return None


class Unreachable(Effect):
    """The poller can't reach the router. The router itself is fine and keeps routing."""
    kind = "unreachable"

    def reachability(self, host, t):
        return "hang" if self._on(host, t) else None


class ConfigDrift(Effect):
    """Someone edits the config by hand. Reverting is also an edit, so the
    'last change' line moves on again when it's undone."""
    kind = "config_drift"

    def config(self, host, t, body):
        if host != self.device or t < self.start:
            return body
        lines = body.split("\n")
        when = self.start if self.active(t) else self.end
        lines[1] = f"! Last configuration change at {_ios_time(when)} by netadmin"
        body = "\n".join(lines)
        if self.active(t):
            body = body.replace(self.params["find"], self.params["replace"])
        return body


class InterfaceFlap(Effect):
    """Link bounces: down for `down_s` at the start of every `period_s`."""
    kind = "interface_flap"

    def _mine(self, host, ifname):
        return host == self.device and ifname == self.params["interface"]

    def link_down(self, host, ifname, t):
        if not (self._mine(host, ifname) and self.active(t)):
            return False
        return (t - self.start) % self.params["period_s"] < self.params["down_s"]

    def link_transitions(self, host, ifname, t, boot):
        if not self._mine(host, ifname) or t < self.start:
            return 0
        first = max(self.start, boot)
        last = min(t, self.end - 1e-9)
        if last < first:
            return 0
        period = self.params["period_s"]
        return int((last - self.start) // period) - int((first - self.start - 1e-9) // period)


class GradualLatency(Effect):
    """A path slowly getting worse (congestion building, a failing optic).
    RTT climbs in a straight line from normal to `to_ms` over the scenario."""
    kind = "gradual_latency"

    def ping(self, host, t, loss, rtt):
        if not self._on(host, t):
            return loss, rtt
        frac = (t - self.start) / (self.end - self.start)
        return loss, rtt + (self.params["to_ms"] - rtt) * frac


class Reboot(Effect):
    """Power blip. The router boots from scratch: counters zero, uptime
    restarts, neighbours lose their links and adjacencies until it's back."""
    kind = "reboot"

    def boot_time(self, host, t):
        if host == self.device and t >= self.start:
            return self.start
        return None


class BackupLoad(Effect):
    """The nightly config/archive backup. Expected, every day, same time."""
    kind = "backup_load"

    def active(self, t):
        if t < self.start or self.reverted and t >= self.end:
            return False
        return (t - self.start) % DAY < self.params["duration_s"]

    def cpu(self, host, t, v):
        return v + self.params.get("cpu_add", 50) if self._on(host, t) else v

    def traffic(self, host, ifname, t, i, o):
        if self._on(host, t) and ifname == self.params["interface"]:
            return i + self.params.get("in_bps", 2_000_000), o + self.params.get("out_bps", 80_000_000)
        return i, o


EFFECTS = {cls.kind: cls for cls in (
    InterfaceDown, CpuHigh, MemoryLeak, DiskFill, PacketLoss, OspfFlap,
    Unreachable, ConfigDrift, InterfaceFlap, GradualLatency, Reboot, BackupLoad,
)}


def make_effect(fleet, scenario: Scenario, start):
    params = dict(scenario.effect)
    kind = params.pop("type")
    device = params.pop("device")
    end = start + scenario.duration_s
    if scenario.repeat == "daily":
        params.setdefault("duration_s", scenario.duration_s)
        end = float("inf")
    return EFFECTS[kind](fleet, start, end, device, **params)


class Scheduler:
    def __init__(self, fleet, scenarios, run_start):
        self.fleet = fleet
        self.run_start = run_start
        self._items = [{"scenario": s, "start": run_start + s.start_s, "effect": None} for s in scenarios]
        self.events = []   # ground truth: (time, scenario id, "start"/"end", device)

    def tick(self, now):
        for item in self._items:
            sc = item["scenario"]
            if item["effect"] is None and now >= item["start"]:
                eff = make_effect(self.fleet, sc, item["start"])
                self.fleet.add_effect(eff)
                item["effect"] = eff
                self.events.append((item["start"], sc.id, "start", eff.device))
            eff = item["effect"]
            if eff and not eff.reverted and sc.repeat is None and now >= eff.end:
                eff.revert(now)
                self.events.append((eff.end, sc.id, "end", eff.device))

    def window(self, scenario_id):
        """(start, end) of a scenario's first occurrence, in sim seconds."""
        item = next(i for i in self._items if i["scenario"].id == scenario_id)
        return item["start"], item["start"] + item["scenario"].duration_s
