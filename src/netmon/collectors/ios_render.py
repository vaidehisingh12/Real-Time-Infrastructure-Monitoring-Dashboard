"""Render Cisco IOS 15.x show-command output from plain numbers.

The simulator's device model decides what the numbers are, and this file
decides what they look like on the wire. They're kept apart so the layout
can be tested on its own: feed in the values from the hand-written fixtures,
and the output has to match those files byte for byte. If it doesn't, either
the fixture or this file is wrong about IOS, and the parser has been tested
against something no router prints.

Everything here returns LF text. The SSH layer turns it into CRLF, the way a
real terminal session delivers it.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class IfSnap:
    name: str
    mac: str
    admin_up: bool = True
    link_up: bool = True
    ip: str | None = None            # "10.0.12.1/30"
    description: str | None = None
    in_bps: int = 0
    in_pps: int = 0
    out_bps: int = 0
    out_pps: int = 0
    pkts_in: int = 0
    bytes_in: int = 0
    broadcasts: int = 0
    input_errors: int = 0
    crc: int = 0
    frame: int = 0
    multicast: int = 0
    pkts_out: int = 0
    bytes_out: int = 0
    output_errors: int = 0
    resets: int = 0
    lost_carrier: int = 0
    last_input: str = "00:00:00"
    last_output: str = "00:00:00"


@dataclass
class OspfNbr:
    neighbor_id: str
    address: str
    interface: str
    state: str = "FULL"
    role: str = "  -"     # point-to-point: no DR/BDR, IOS prints "FULL/  -"
    priority: int = 0
    dead: str = "00:00:36"


@dataclass
class FlashFile:
    size: int
    date: str            # "Mar 14 2024 09:12:44 +00:00"
    name: str
    perms: str = "-rw-"


@dataclass
class PingResult:
    target: str
    pattern: str                    # e.g. "!!!!!" or "!.!.!"
    rtt: tuple[int, int, int] | None = None   # min/avg/max ms, None if all lost

    @property
    def ok(self):
        return self.pattern.count("!")


@dataclass
class DeviceSnap:
    hostname: str
    uptime_s: int
    restarted_at: datetime
    cpu_5s: int
    cpu_5s_irq: int
    cpu_1m: int
    cpu_5m: int
    mem_total: int
    mem_used: int
    io_total: int
    io_used: int
    flash_total: int
    flash_free: int
    flash_files: list[FlashFile] = field(default_factory=list)
    interfaces: list[IfSnap] = field(default_factory=list)
    ospf: list[OspfNbr] = field(default_factory=list)
    config_body: str = ""
    reload_reason: str = "power-on"


# --- show interfaces ------------------------------------------------------

def _load(bps):
    # IOS reports load out of 255 and never shows 0 on a working link.
    return max(1, round(255 * bps / 1_000_000_000))


def _interface(i: IfSnap):
    if not i.admin_up:
        status, proto = "administratively down", "down"
    elif not i.link_up:
        status, proto = "down", "down"
    else:
        status, proto = "up", "up"
    lines = [
        f"{i.name} is {status}, line protocol is {proto} ",
        f"  Hardware is CN Gigabit Ethernet, address is {i.mac} (bia {i.mac})",
    ]
    if i.description:
        lines.append(f"  Description: {i.description}")
    if i.ip:
        lines.append(f"  Internet address is {i.ip}")
    negotiated = i.admin_up and i.link_up
    lines += [
        "  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec, ",
        f"     reliability 255/255, txload {_load(i.out_bps)}/255, rxload {_load(i.in_bps)}/255",
        "  Encapsulation ARPA, loopback not set",
        "  Keepalive set (10 sec)",
        "  Full Duplex, 1Gbps, media type is RJ45" if negotiated else "  Auto Duplex, Auto Speed, media type is RJ45",
        "  output flow-control is unsupported, input flow-control is unsupported",
        "  ARP type: ARPA, ARP Timeout 04:00:00",
        f"  Last input {i.last_input}, output {i.last_output}, output hang never",
        '  Last clearing of "show interface" counters never',
        "  Input queue: 0/75/0/0 (size/max/drops/flushes); Total output drops: 0",
        "  Queueing strategy: fifo",
        "  Output queue: 0/40 (size/max)",
        f"  5 minute input rate {i.in_bps} bits/sec, {i.in_pps} packets/sec",
        f"  5 minute output rate {i.out_bps} bits/sec, {i.out_pps} packets/sec",
        f"     {i.pkts_in} packets input, {i.bytes_in} bytes, 0 no buffer",
        f"     Received {i.broadcasts} broadcasts (0 IP multicasts)",
        "     0 runts, 0 giants, 0 throttles ",
        f"     {i.input_errors} input errors, {i.crc} CRC, {i.frame} frame, 0 overrun, 0 ignored",
        f"     0 watchdog, {i.multicast} multicast, 0 pause input",
        f"     {i.pkts_out} packets output, {i.bytes_out} bytes, 0 underruns",
        f"     {i.output_errors} output errors, 0 collisions, {i.resets} interface resets",
        "     0 unknown protocol drops",
        "     0 babbles, 0 late collision, 0 deferred",
        f"     {i.lost_carrier} lost carrier, 0 no carrier, 0 pause output",
        "     0 output buffer failures, 0 output buffers swapped out",
    ]
    return lines


def show_interfaces(d: DeviceSnap):
    out = []
    for i in d.interfaces:
        out += _interface(i)
    return "\n".join(out) + "\n"


# --- CPU and memory ---------------------------------------------------------

# A handful of real IOS process names so the output looks like a process
# table. None of them contain "CPU", so `| include CPU` leaves just the
# summary line, same as on a router.
_PROCESSES = ["Chunk Manager", "Load Meter", "Check heaps", "Pool Manager",
              "ARP Input", "IP Input", "SSH Process", "OSPF-1 Router", "OSPF-1 Hello"]


def show_processes_cpu(d: DeviceSnap):
    lines = [
        f"CPU utilization for five seconds: {d.cpu_5s}%/{d.cpu_5s_irq}%; "
        f"one minute: {d.cpu_1m}%; five minutes: {d.cpu_5m}%",
        " PID Runtime(ms)     Invoked      uSecs   5Sec   1Min   5Min TTY Process ",
    ]
    for pid, name in enumerate(_PROCESSES, start=1):
        lines.append(f"{pid:>4}{pid * 37:>12}{pid * 211:>12}{175:>11}  0.00%  0.00%  0.00%   0 {name:<17}")
    return "\n".join(lines) + "\n"


def show_processes_memory(d: DeviceSnap):
    lines = [
        f"Processor Pool Total: {d.mem_total:>10} Used: {d.mem_used:>10} Free: {d.mem_total - d.mem_used:>10}",
        f"      I/O Pool Total: {d.io_total:>10} Used: {d.io_used:>10} Free: {d.io_total - d.io_used:>10}",
        "",
        " PID TTY  Allocated      Freed    Holding    Getbufs    Retbufs Process",
    ]
    for pid, name in enumerate(_PROCESSES, start=1):
        lines.append(f"{pid:>4}{0:>4}{pid * 9120:>11}{pid * 1830:>11}{pid * 7290:>11}{0:>11}{0:>11} {name}")
    return "\n".join(lines) + "\n"


# --- flash ------------------------------------------------------------------

def dir_flash(d: DeviceSnap):
    lines = ["Directory of flash0:/", ""]
    for idx, f in enumerate(d.flash_files, start=1):
        lines.append(f"{idx:>5}  {f.perms}  {f.size:>10}  {f.date}  {f.name}")
    lines += ["", f"{d.flash_total} bytes total ({d.flash_free} bytes free)"]
    return "\n".join(lines) + "\n"


# --- OSPF -------------------------------------------------------------------

def show_ip_ospf_neighbor(d: DeviceSnap):
    # Leading blank line is real. With no neighbours at all, I'm printing just
    # that blank line. I haven't been able to confirm from the docs whether
    # IOS still prints the header in that case, so it's on the
    # SOURCES.md list of unverified details.
    if not d.ospf:
        return "\n"
    lines = ["", "Neighbor ID     Pri   State           Dead Time   Address         Interface"]
    for n in d.ospf:
        state = f"{n.state}/{n.role}"
        lines.append(f"{n.neighbor_id:<15} {n.priority:>3}   {state:<15} {n.dead:<11} {n.address:<15} {n.interface}")
    return "\n".join(lines) + "\n"


# --- show version -------------------------------------------------------------

def format_uptime(seconds):
    """IOS style: '2 days, 4 hours, 17 minutes'. Zero units are left out."""
    parts = []
    for unit, size in (("year", 365 * 86400), ("week", 7 * 86400), ("day", 86400),
                       ("hour", 3600), ("minute", 60)):
        n, seconds = divmod(seconds, size)
        if n:
            parts.append(f"{n} {unit}{'s' if n != 1 else ''}")
    return ", ".join(parts) or "0 minutes"


def show_version(d: DeviceSnap):
    restarted = d.restarted_at.astimezone(timezone.utc).strftime("%H:%M:%S UTC %a %b %d %Y")
    return "\n".join([
        "Cisco IOS Software, C2900 Software (C2900-UNIVERSALK9-M), Version 15.7(3)M8, RELEASE SOFTWARE (fc2)",
        "Technical Support: http://www.cisco.com/techsupport",
        "Copyright (c) 1986-2021 by Cisco Systems, Inc.",
        "Compiled Fri 19-Feb-21 09:51 by prod_rel_team",
        "",
        "ROM: System Bootstrap, Version 15.0(1r)M16, RELEASE SOFTWARE (fc1)",
        "",
        f"{d.hostname} uptime is {format_uptime(d.uptime_s)}",
        f"System returned to ROM by {d.reload_reason}",
        f"System restarted at {restarted}",
        'System image file is "flash0:c2900-universalk9-mz.SPA.157-3.M8.bin"',
        "Last reload type: Normal Reload",
        "",
        "Cisco CISCO2911/K9 (revision 1.0) with 491520K/32768K bytes of memory.",
        "Processor board ID FTX1514A0BC",
        f"{sum(1 for i in d.interfaces)} Gigabit Ethernet interfaces",
        "1 terminal line",
        "DRAM configuration is 64 bits wide with parity disabled.",
        "255K bytes of non-volatile configuration memory.",
        "250880K bytes of ATA System CompactFlash 0 (Read/Write)",
        "",
        "Configuration register is 0x2102",
    ]) + "\n"


# --- running-config -----------------------------------------------------------

def show_running_config(d: DeviceSnap):
    body = d.config_body
    return f"Building configuration...\n\nCurrent configuration : {len(body.encode())} bytes\n{body}"


# --- ping ---------------------------------------------------------------------

def ping_header(p: PingResult):
    return (
        "Type escape sequence to abort.\n"
        f"Sending {len(p.pattern)}, 100-byte ICMP Echos to {p.target}, timeout is 2 seconds:\n"
    )


def ping_summary(p: PingResult):
    sent = len(p.pattern)
    pct = round(100 * p.ok / sent)
    line = f"Success rate is {pct} percent ({p.ok}/{sent})"
    if p.rtt:
        line += f", round-trip min/avg/max = {p.rtt[0]}/{p.rtt[1]}/{p.rtt[2]} ms"
    return line + "\n"


def ping(p: PingResult):
    return ping_header(p) + p.pattern + "\n" + ping_summary(p)


def utc(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
