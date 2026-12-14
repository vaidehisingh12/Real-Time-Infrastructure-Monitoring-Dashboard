"""A fake fleet of IOS routers that the real poller can SSH into.

Two halves:

* `Fleet` is the device model. Given a hostname and a moment in (simulated)
  time, it works out what that router would report: CPU, interfaces, OSPF
  neighbours, and so on. Faults are `effects` (see scheduler.py) that the
  fleet consults while working that out.
* `Simulator` is a paramiko SSH server per router. It answers Netmiko the way
  IOS does: prompt, command echo, CRLF line endings, `% Invalid input` for
  anything it doesn't know. Output comes from ios_render.

Time comes from a `SimClock`, not the wall clock. That lets a test jump
straight to minute 25 of a 30-minute fault without waiting 25 minutes. The
SSH conversation itself still happens in real time, timeouts included,
because that's where real collectors break.
"""

import ipaddress
import logging
import math
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import paramiko
import yaml

from netmon.collectors import ios_render as r

log = logging.getLogger(__name__)

MEM_TOTAL = 407386408
IO_TOTAL = 33554432
FLASH_TOTAL = 255744000
FLASH_OVERHEAD = 19332        # filesystem overhead on a 2900's flash, from the fixture's numbers
AVG_PACKET_BYTES = 840
SECRET_HASH = "$9$8H0jVmjqwQkM2E$0bXq3wTnP5n1yJ8VZ9wKcLdF3s2mUe4aHrT7oiGxB1Q"

# Reboot timings, in seconds after power loss. These are rough figures for a
# 2911, not measured: links come back first, then OSPF, then SSH.
BOOT_LINK_S = 90
BOOT_OSPF_S = 120
BOOT_SSH_S = 150


@dataclass
class IfSpec:
    name: str
    ip: str | None = None
    peer: str | None = None
    description: str | None = None
    shutdown: bool = False
    traffic_bps: int = 0


@dataclass
class DeviceSpec:
    hostname: str
    port: int
    loopback: str
    ping_target: str
    uptime_at_epoch_s: int
    cpu_base: float
    mem_used_pct: float
    last_config_change: str
    interfaces: list[IfSpec] = field(default_factory=list)
    index: int = 0


class SimClock:
    """Fixed time you move by hand, or wall-clock time sped up by `speed`."""

    def __init__(self, start: float, speed: float | None = None):
        self._t = start
        self.speed = speed
        self._mono = time.monotonic()

    def now(self):
        if self.speed is None:
            return self._t
        return self._t + (time.monotonic() - self._mono) * self.speed

    def set(self, t):
        self._t = t
        self._mono = time.monotonic()


def _ts(t):
    return datetime.fromtimestamp(t, tz=timezone.utc)


def generate_config(spec: DeviceSpec, last_change: str):
    """Running config body (everything after the 'Current configuration' line)."""
    lines = [
        "!",
        f"! Last configuration change at {last_change} by netadmin",
        "!",
        "version 15.7",
        "service timestamps debug datetime msec",
        "service timestamps log datetime msec",
        "service password-encryption",
        "!",
        f"hostname {spec.hostname}",
        "!",
        "boot-start-marker",
        "boot-end-marker",
        "!",
        "no aaa new-model",
        "!",
        "ip domain name lab.local",
        "ip cef",
        "no ipv6 cef",
        "!",
        f"username netadmin privilege 15 secret 9 {SECRET_HASH}",
        "!",
        "interface Loopback0",
        f" ip address {spec.loopback} 255.255.255.255",
        "!",
    ]
    networks = []
    for i in spec.interfaces:
        lines.append(f"interface {i.name}")
        if i.description:
            lines.append(f" description {i.description}")
        if i.ip:
            iface = ipaddress.ip_interface(i.ip)
            lines.append(f" ip address {iface.ip} {iface.netmask}")
            lines.append(" ip ospf network point-to-point")
            networks.append(f" network {iface.network.network_address} {iface.network.hostmask} area 0")
        else:
            lines.append(" no ip address")
        if i.shutdown:
            lines.append(" shutdown")
        lines += [" duplex auto", " speed auto", "!"]
    lines += ["router ospf 1", f" router-id {spec.loopback}", *networks,
              f" network {spec.loopback} 0.0.0.0 area 0", "!"]
    lines += [
        "ip forward-protocol nd",
        "no ip http server",
        "no ip http secure-server",
        "!",
        "ip ssh version 2",
        "!",
        "line con 0",
        "line aux 0",
        "line vty 0 4",
        " login local",
        " transport input ssh",
        "!",
        "end",
    ]
    return "\n".join(lines) + "\n"


class Fleet:
    def __init__(self, registry: dict):
        self.seed = registry.get("seed", 0)
        self.username = registry["username"]
        self.password = registry["password"]
        self.listen = registry.get("listen", "127.0.0.1")
        epoch = registry["epoch"]
        if isinstance(epoch, str):
            epoch = datetime.fromisoformat(epoch.replace("Z", "+00:00"))
        self.epoch = epoch.timestamp()
        self.devices: dict[str, DeviceSpec] = {}
        for idx, d in enumerate(registry["devices"]):
            ifs = [IfSpec(**i) for i in d.pop("interfaces")]
            self.devices[d["hostname"]] = DeviceSpec(**d, interfaces=ifs, index=idx)
        self.effects = []
        self._lock = threading.Lock()

    @classmethod
    def load(cls, path):
        with open(path) as f:
            return cls(yaml.safe_load(f))

    # -- plumbing --------------------------------------------------------------

    def add_effect(self, effect):
        with self._lock:
            self.effects.append(effect)

    def _noise(self, *key):
        # Same key, same number, every run. Seeding Random with a string is
        # stable across processes (unlike hash(), which is salted).
        return random.Random("|".join(map(str, (self.seed, *key)))).gauss(0, 1)

    def peer_of(self, host, ifname):
        spec = next(i for i in self.devices[host].interfaces if i.name == ifname)
        if not spec.peer:
            return None, None
        peer_if = next(i for i in self.devices[spec.peer].interfaces if i.peer == host)
        return spec.peer, peer_if.name

    def iface_toward(self, host, peer):
        return next((i for i in self.devices[host].interfaces if i.peer == peer), None)

    # -- device-wide state -----------------------------------------------------

    def boot_time(self, host, t):
        bt = self.epoch - self.devices[host].uptime_at_epoch_s
        for e in self.effects:
            b = e.boot_time(host, t)
            if b is not None and b > bt:
                bt = b
        return bt

    def since_boot(self, host, t):
        return t - self.boot_time(host, t)

    def powered(self, host, t):
        return all(e.power(host, t) is not False for e in self.effects)

    def reachability(self, host, t):
        """What happens when something connects to this router's SSH port."""
        for e in self.effects:
            if e.reachability(host, t) == "hang":
                return "hang"
        if not self.powered(host, t) or self.since_boot(host, t) < BOOT_SSH_S:
            return "refuse"
        return "up"

    # -- metrics -----------------------------------------------------------------

    def _diurnal(self, t):
        # Busy afternoon, quiet small hours, quieter weekends.
        dt = _ts(t)
        hour = dt.hour + dt.minute / 60
        day = 0.6 + 0.4 * math.sin(2 * math.pi * (hour - 9) / 24)
        return day * (0.7 if dt.weekday() >= 5 else 1.0)

    def cpu_at(self, host, t):
        spec = self.devices[host]
        v = spec.cpu_base * (0.8 + 0.4 * self._diurnal(t)) + 1.2 * self._noise(host, "cpu", int(t // 5))
        for e in self.effects:
            v = e.cpu(host, t, v)
        return min(100.0, max(1.0, v))

    def mem_pct(self, host, t):
        v = self.devices[host].mem_used_pct + 0.15 * self._noise(host, "mem", int(t // 30))
        for e in self.effects:
            v = e.mem_pct(host, t, v)
        return min(99.5, max(1.0, v))

    def link_up(self, host, ifname, t):
        spec = next(i for i in self.devices[host].interfaces if i.name == ifname)
        if spec.shutdown:
            return False
        peer, peer_if = self.peer_of(host, ifname)
        for h in (host, peer):
            # A router that's off, or still early in its boot, has no carrier.
            if h and (not self.powered(h, t) or self.since_boot(h, t) < BOOT_LINK_S):
                return False
        for e in self.effects:
            if e.link_down(host, ifname, t) or (peer and e.link_down(peer, peer_if, t)):
                return False
        return True

    def link_transitions(self, host, ifname, t):
        """How many times this link has dropped since this router booted."""
        peer, peer_if = self.peer_of(host, ifname)
        boot = self.boot_time(host, t)
        n = 0
        for e in self.effects:
            n += e.link_transitions(host, ifname, t, boot)
            if peer:
                n += e.link_transitions(peer, peer_if, t, boot)
            # The far end rebooting after we booted is one carrier loss for us.
            if peer and e.kind == "reboot" and e.device == peer and boot <= e.start <= t:
                n += 1
        return n

    def traffic(self, host, iface: IfSpec, t):
        base = iface.traffic_bps * self._diurnal(t)
        in_bps = base * (1 + 0.08 * self._noise(host, iface.name, "in", int(t // 30)))
        out_bps = base * 0.95 * (1 + 0.08 * self._noise(host, iface.name, "out", int(t // 30)))
        for e in self.effects:
            in_bps, out_bps = e.traffic(host, iface.name, t, in_bps, out_bps)
        return max(0, int(in_bps)), max(0, int(out_bps))

    def ospf_ready(self, host, t):
        return self.powered(host, t) and self.since_boot(host, t) >= BOOT_OSPF_S

    def ospf_neighbors(self, host, t):
        out = []
        for i in self.devices[host].interfaces:
            if not i.peer or not self.link_up(host, i.name, t):
                continue
            if not (self.ospf_ready(host, t) and self.ospf_ready(i.peer, t)):
                continue
            state = "FULL"
            for e in self.effects:
                s = e.ospf_state(host, i.name, t)
                if s:
                    state = s
            if state == "absent":
                continue
            peer_spec = self.devices[i.peer]
            peer_if = self.iface_toward(i.peer, host)
            dead = 31 + int(abs(self._noise(host, i.name, "dead", int(t))) * 3) % 9
            out.append(r.OspfNbr(
                neighbor_id=peer_spec.loopback,
                address=str(ipaddress.ip_interface(peer_if.ip).ip),
                interface=i.name, state=state, dead=f"00:00:{dead:02d}",
            ))
        return out

    def ping(self, host, t):
        spec = self.devices[host]
        target = next(d for d in self.devices.values() if d.loopback == spec.ping_target)
        direct = self.iface_toward(host, target.hostname)
        base_rtt = 2 + abs(self._noise(host, "rtt", int(t // 30)))
        loss = 0.0
        if not self.powered(target.hostname, t) or self.since_boot(target.hostname, t) < BOOT_OSPF_S:
            loss = 1.0
        elif direct and not self.link_up(host, direct.name, t):
            base_rtt += 4  # OSPF has rerouted the long way round the ring
        for e in self.effects:
            loss, base_rtt = e.ping(host, t, loss, base_rtt)
        # Spread the losses through the run, the way "!.!.!" looks on a real box.
        lost = round(5 * loss)
        pattern = ["!"] * 5
        for k in range(lost):
            pattern[(1 + 2 * k) % 5 if lost < 5 else k] = "."
        pattern = "".join(pattern)
        rtt = None
        if "!" in pattern:
            avg = max(1, round(base_rtt))
            rtt = (max(1, avg - 1 - int(base_rtt // 10)), avg, avg + 2 + int(base_rtt // 3))
        return r.PingResult(spec.ping_target, pattern, rtt)

    # -- full snapshot -------------------------------------------------------------

    def snapshot(self, host, t) -> r.DeviceSnap:
        spec = self.devices[host]
        boot = self.boot_time(host, t)
        up_s = max(0, int(t - boot))

        cpu_now = self.cpu_at(host, t)
        cpu_1m = sum(self.cpu_at(host, t - 5 * k) for k in range(12)) / 12
        cpu_5m = sum(self.cpu_at(host, t - 30 * k) for k in range(10)) / 10

        files = [
            r.FlashFile(106993380, "Mar 14 2024 09:12:44 +00:00", "c2900-universalk9-mz.SPA.157-3.M8.bin"),
            r.FlashFile(3064, "Mar 14 2024 09:20:10 +00:00", "cpconfig-29xx.cfg"),
            r.FlashFile(2464, "Oct 30 2026 18:02:31 +00:00", f"{host}-backup.cfg"),
        ]
        used = sum(f.size for f in files) + FLASH_OVERHEAD
        for e in self.effects:
            files += e.flash_files(host, t, used, FLASH_TOTAL)
        used = sum(f.size for f in files) + FLASH_OVERHEAD

        ifaces = []
        for k, i in enumerate(spec.interfaces):
            mac = f"0026.99{12 + spec.index:02d}.3a{k:02d}"
            if i.shutdown:
                ifaces.append(r.IfSnap(name=i.name, mac=mac, admin_up=False, link_up=False,
                                       last_input="never", last_output="never"))
                continue
            up = self.link_up(host, i.name, t)
            in_bps, out_bps = self.traffic(host, i, t) if up else (0, 0)
            # Counters: average rate since boot. Not exact, but monotonic,
            # and they reset on reboot like the real thing.
            avg_bytes = i.traffic_bps * 0.6 / 8
            bytes_in = int(avg_bytes * up_s)
            bytes_out = int(avg_bytes * 0.95 * up_s)
            pkts_in, pkts_out = bytes_in // AVG_PACKET_BYTES, bytes_out // AVG_PACKET_BYTES
            crc = sum(e.crc(host, i.name, t, boot) for e in self.effects)
            flaps = self.link_transitions(host, i.name, t)
            ifaces.append(r.IfSnap(
                name=i.name, mac=mac, ip=i.ip, description=i.description, link_up=up,
                in_bps=in_bps, in_pps=in_bps // (8 * AVG_PACKET_BYTES),
                out_bps=out_bps, out_pps=out_bps // (8 * AVG_PACKET_BYTES),
                pkts_in=pkts_in, bytes_in=bytes_in, broadcasts=pkts_in // 150,
                input_errors=crc, crc=crc, multicast=pkts_in // 400,
                pkts_out=pkts_out, bytes_out=bytes_out,
                resets=flaps, lost_carrier=flaps,
                last_input="00:00:00" if up else "00:00:41",
                last_output="00:00:00" if up else "00:00:41",
            ))

        body = generate_config(spec, spec.last_config_change)
        for e in self.effects:
            body = e.config(host, t, body)

        mem_used = int(MEM_TOTAL * self.mem_pct(host, t) / 100)
        return r.DeviceSnap(
            hostname=host, uptime_s=up_s, restarted_at=_ts(boot),
            cpu_5s=round(cpu_now), cpu_5s_irq=round(cpu_now) // 10,
            cpu_1m=round(cpu_1m), cpu_5m=round(cpu_5m),
            mem_total=MEM_TOTAL, mem_used=mem_used,
            io_total=IO_TOTAL, io_used=12943704,
            flash_total=FLASH_TOTAL, flash_free=FLASH_TOTAL - used, flash_files=files,
            interfaces=ifaces, ospf=self.ospf_neighbors(host, t), config_body=body,
        )


# -- SSH side ------------------------------------------------------------------

COMMANDS = {
    "show interfaces": r.show_interfaces,
    "show processes cpu": r.show_processes_cpu,
    "show processes memory": r.show_processes_memory,
    "dir flash:": r.dir_flash,
    "show ip ospf neighbor": r.show_ip_ospf_neighbor,
    "show version": r.show_version,
    "show running-config": r.show_running_config,
}


def apply_pipe(text, pipe):
    """IOS output filters: include / exclude / begin, plain substring match.

    (IOS actually takes a regex. Substrings are enough for the commands the
    poller sends.)
    """
    verb, _, arg = pipe.strip().partition(" ")
    lines = text.splitlines()
    if verb in ("include", "i", "inc"):
        lines = [ln for ln in lines if arg in ln]
    elif verb in ("exclude", "e", "exc"):
        lines = [ln for ln in lines if arg not in ln]
    elif verb in ("begin", "b"):
        start = next((k for k, ln in enumerate(lines) if arg in ln), len(lines))
        lines = lines[start:]
    else:
        return None
    return "".join(ln + "\n" for ln in lines)


class _Server(paramiko.ServerInterface):
    def __init__(self, username, password):
        self.username, self.password = username, password
        self.shell = threading.Event()

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        if username == self.username and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_shell_request(self, channel):
        self.shell.set()
        return True


class Simulator:
    def __init__(self, fleet: Fleet, clock: SimClock, key_dir, ping_time_scale=1.0, ports=None):
        """`ports` overrides the registry's ports (pass {host: 0} in tests to get free ones)."""
        self.fleet = fleet
        self.clock = clock
        self.key_dir = Path(key_dir)
        self.ping_time_scale = ping_time_scale
        self.port_override = ports or {}
        self.ports = {}
        self._socks = {}
        self._stop = threading.Event()
        self._threads = []
        self.keys = {}

    # Host keys persist between runs so the known_hosts file stays valid.
    def _host_key(self, host):
        path = self.key_dir / f"{host}.key"
        if path.exists():
            return paramiko.RSAKey(filename=str(path))
        key = paramiko.RSAKey.generate(2048)
        key.write_private_key_file(str(path))
        return key

    def start(self):
        self.key_dir.mkdir(parents=True, exist_ok=True)
        known = []
        for host, spec in self.fleet.devices.items():
            self.keys[host] = self._host_key(host)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((self.fleet.listen, self.port_override.get(host, spec.port)))
            s.listen(16)
            s.settimeout(0.2)
            self._socks[host] = s
            self.ports[host] = s.getsockname()[1]
            key = self.keys[host]
            known.append(f"[{self.fleet.listen}]:{self.ports[host]} {key.get_name()} {key.get_base64()}")
            th = threading.Thread(target=self._listen, args=(host, s), daemon=True, name=f"sim-{host}")
            th.start()
            self._threads.append(th)
        (self.key_dir / "known_hosts").write_text("\n".join(known) + "\n")
        return self

    def stop(self):
        self._stop.set()
        for s in self._socks.values():
            s.close()
        for th in self._threads:
            th.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def _listen(self, host, sock):
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._handle, args=(host, conn), daemon=True).start()

    def _handle(self, host, conn):
        state = self.fleet.reachability(host, self.clock.now())
        if state == "refuse":
            # Abortive close, so the client gets a reset rather than a clean
            # EOF. Closest thing to "connection refused" once the kernel has
            # already accepted the TCP handshake.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()
            return
        if state == "hang":
            # TCP is up but nothing ever answers: no SSH banner. The client
            # waits out its own timeout.
            conn.settimeout(0.5)
            while not self._stop.is_set():
                try:
                    if not conn.recv(1024):
                        break
                except socket.timeout:
                    continue
                except OSError:
                    break
            conn.close()
            return

        transport = paramiko.Transport(conn)
        transport.local_version = "SSH-2.0-Cisco-1.25"
        transport.add_server_key(self.keys[host])
        server = _Server(self.fleet.username, self.fleet.password)
        try:
            transport.start_server(server=server)
            chan = transport.accept(20)
            if chan is None or not server.shell.wait(10):
                return
            self._shell(host, chan)
        except Exception as exc:  # client went away mid-handshake etc.
            log.debug("%s: session ended: %s", host, exc)
        finally:
            transport.close()

    def _shell(self, host, chan):
        prompt = f"{host}#"
        chan.sendall(("\r\n" + prompt).encode())
        buf, last_cr = "", False
        while True:
            data = chan.recv(4096)
            if not data:
                return
            for ch in data.decode("ascii", errors="replace"):
                if ch in "\r\n":
                    if ch == "\n" and last_cr:
                        last_cr = False
                        continue
                    last_cr = ch == "\r"
                    chan.sendall(b"\r\n")
                    line, buf = buf, ""
                    if not self._run(host, chan, prompt, line):
                        chan.close()
                        return
                    chan.sendall(prompt.encode())
                elif ch in "\x08\x7f":
                    buf = buf[:-1]
                else:
                    last_cr = False
                    buf += ch
                    chan.sendall(ch.encode())  # IOS echoes as you type

    def _send(self, chan, text):
        chan.sendall(text.replace("\n", "\r\n").encode())

    def _invalid(self, chan, prompt, line, pos=0):
        self._send(chan, " " * (len(prompt) + pos) + "^\n% Invalid input detected at '^' marker.\n\n")

    def _run(self, host, chan, prompt, line):
        """Run one command. Returns False when the session should end."""
        cmd = line.strip()
        if not cmd:
            return True
        if cmd in ("exit", "logout", "quit"):
            return False
        if cmd.startswith("terminal width ") or cmd.startswith("terminal length "):
            return True

        base, _, pipe = cmd.partition("|")
        base = base.strip()
        now = self.clock.now()

        if base.startswith("ping "):
            self._ping(host, chan, base, now)
            return True

        render = COMMANDS.get(base)
        if render is None:
            self._invalid(chan, prompt, line, pos=len(line) - len(line.lstrip()))
            return True
        text = render(self.fleet.snapshot(host, now))
        if pipe:
            filtered = apply_pipe(text, pipe)
            if filtered is None:
                self._invalid(chan, prompt, line, pos=line.index("|") + 2)
                return True
            text = filtered
        self._send(chan, text)
        return True

    def _ping(self, host, chan, cmd, now):
        parts = cmd.split()
        result = self.fleet.ping(host, now)
        if len(parts) >= 2:
            result.target = parts[1]
        self._send(chan, r.ping_header(result))
        # Real timing: a reply arrives after its RTT, a lost packet costs the
        # full 2 s timeout. Five lost packets is ten seconds, which happens to
        # be Netmiko's default read timeout.
        for mark in result.pattern:
            delay = (result.rtt[1] / 1000 if mark == "!" and result.rtt else 2.0) * self.ping_time_scale
            time.sleep(delay)
            chan.sendall(mark.encode())
        self._send(chan, "\n" + r.ping_summary(result))


def main():
    import argparse

    from netmon.collectors.scheduler import Scheduler, load_scenarios

    ap = argparse.ArgumentParser(description="Run the simulated fleet over SSH.")
    ap.add_argument("--fleet", default="config/fleet-sim.yaml")
    ap.add_argument("--scenarios", default=None, help="directory of scenario YAML files to schedule")
    ap.add_argument("--keys", default=".sim")
    ap.add_argument("--speed", type=float, default=1.0, help="sim seconds per real second")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    fleet = Fleet.load(args.fleet)
    start = time.time()
    clock = SimClock(start, speed=args.speed)
    sched = Scheduler(fleet, load_scenarios(args.scenarios) if args.scenarios else [], run_start=start)
    with Simulator(fleet, clock, args.keys) as sim:
        log.info("fleet up: %s", ", ".join(f"{h}:{p}" for h, p in sim.ports.items()))
        while True:
            sched.tick(clock.now())
            time.sleep(1)


if __name__ == "__main__":
    main()
