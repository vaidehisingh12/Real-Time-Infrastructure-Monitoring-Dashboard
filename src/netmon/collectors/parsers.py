"""Turn raw Cisco IOS CLI text into numbers.

Plain regexes rather than TextFSM/ntc-templates. That's partly to keep the
dependency list short, but mostly because I want to be able to point at the
exact line that pulls each number out. Every parser takes the text exactly as
Netmiko returns it, trailing spaces and blank lines included.
"""

import hashlib
import re

# "GigabitEthernet0/0 is up, line protocol is up "  <- note the trailing space
_IF_HEADER = re.compile(
    r"^(?P<name>\S+) is (?P<status>up|down|administratively down),"
    r" line protocol is (?P<proto>up|down)",
    re.MULTILINE,
)
_IF_RATE = re.compile(r"5 minute (?P<dir>input|output) rate (?P<bps>\d+) bits/sec")
_IF_IN_ERR = re.compile(r"(?P<errors>\d+) input errors, (?P<crc>\d+) CRC")
_IF_OUT_ERR = re.compile(r"(?P<errors>\d+) output errors, \d+ collisions, (?P<resets>\d+) interface resets")


def parse_interfaces(text):
    """One dict per interface from `show interfaces`."""
    headers = list(_IF_HEADER.finditer(text))
    result = []
    for i, h in enumerate(headers):
        # Each interface's block runs until the next header (or end of text).
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        block = text[h.start():end]

        iface = {
            "name": h["name"],
            "admin_down": h["status"] == "administratively down",
            # "up" here means the link is actually passing traffic, which needs
            # both layer 1 and the line protocol up.
            "up": h["status"] == "up" and h["proto"] == "up",
            "in_bps": 0,
            "out_bps": 0,
            "in_errors": 0,
            "crc": 0,
            "out_errors": 0,
            "resets": 0,
        }
        for m in _IF_RATE.finditer(block):
            iface["in_bps" if m["dir"] == "input" else "out_bps"] = int(m["bps"])
        if m := _IF_IN_ERR.search(block):
            iface["in_errors"] = int(m["errors"])
            iface["crc"] = int(m["crc"])
        if m := _IF_OUT_ERR.search(block):
            iface["out_errors"] = int(m["errors"])
            iface["resets"] = int(m["resets"])
        result.append(iface)
    return result


_CPU = re.compile(
    r"five seconds: (?P<s5>\d+)%/\d+%; one minute: (?P<m1>\d+)%; five minutes: (?P<m5>\d+)%"
)


def parse_cpu(text):
    m = _CPU.search(text)
    if not m:
        raise ValueError("no CPU utilisation line in output")
    return {"cpu_5s": int(m["s5"]), "cpu_1m": int(m["m1"]), "cpu_5m": int(m["m5"])}


_MEM = re.compile(r"Processor Pool Total:\s+(?P<total>\d+) Used:\s+(?P<used>\d+) Free:\s+(?P<free>\d+)")


def parse_memory(text):
    m = _MEM.search(text)
    if not m:
        raise ValueError("no Processor pool line in output")
    total, used = int(m["total"]), int(m["used"])
    return {"mem_total": total, "mem_used": used, "mem_used_pct": round(100 * used / total, 2)}


_FLASH = re.compile(r"(?P<total>\d+) bytes total \((?P<free>\d+) bytes free\)")


def parse_flash(text):
    m = _FLASH.search(text)
    if not m:
        raise ValueError("no 'bytes total' line in dir output")
    total, free = int(m["total"]), int(m["free"])
    return {"flash_total": total, "flash_used_pct": round(100 * (total - free) / total, 2)}


# 10.255.0.2        1   FULL/DR         00:00:36    10.0.12.2       GigabitEthernet0/0
# 10.255.0.2        0   FULL/  -        00:00:36    10.0.12.2       GigabitEthernet0/0
# The second form is what point-to-point links print (no DR election, so the
# role is a dash with spaces in front). The first version of this regex
# choked on it.
_OSPF_ROW = re.compile(
    r"^(?P<nbr>\d+\.\d+\.\d+\.\d+)\s+\d+\s+(?P<state>[A-Z0-9-]+)(?:/\s*\S+)?\s+\S+\s+\S+\s+(?P<intf>\S+)",
    re.MULTILINE,
)


def parse_ospf_neighbors(text):
    """List of neighbours with their adjacency state (FULL, INIT, EXSTART, ...)."""
    return [{"neighbor": m["nbr"], "state": m["state"], "interface": m["intf"]}
            for m in _OSPF_ROW.finditer(text)]


_UPTIME = re.compile(r"^\S+ uptime is (?P<rest>.+)$", re.MULTILINE)
_UNIT_SECONDS = {"year": 365 * 86400, "week": 7 * 86400, "day": 86400, "hour": 3600, "minute": 60}


def parse_uptime(text):
    """Uptime from `show version` in seconds. IOS only gives minute resolution."""
    m = _UPTIME.search(text)
    if not m:
        raise ValueError("no uptime line in show version")
    seconds = 0
    for count, unit in re.findall(r"(\d+) (year|week|day|hour|minute)s?", m["rest"]):
        seconds += int(count) * _UNIT_SECONDS[unit]
    return seconds


# These lines change on every `show run` or after any `write mem`, even when
# the actual config is identical. Hashing them would flag drift constantly.
_CONFIG_NOISE = re.compile(
    r"^(Building configuration\.\.\.|Current configuration : \d+ bytes"
    r"|! Last configuration change at .*|! NVRAM config last updated at .*)$"
)


def config_fingerprint(text):
    lines = [ln.rstrip() for ln in text.splitlines()]
    kept = [ln for ln in lines if ln and not _CONFIG_NOISE.match(ln)]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()


_PING_RATE = re.compile(r"Success rate is (?P<pct>\d+) percent \((?P<ok>\d+)/(?P<sent>\d+)\)")
_PING_RTT = re.compile(r"round-trip min/avg/max = (?P<min>\d+)/(?P<avg>\d+)/(?P<max>\d+) ms")


def parse_ping(text):
    """Loss % and average RTT. RTT is None when nothing came back."""
    m = _PING_RATE.search(text)
    if not m:
        raise ValueError("no success rate line in ping output")
    rtt = _PING_RTT.search(text)
    return {
        "ping_loss_pct": 100 - int(m["pct"]),
        "ping_rtt_avg_ms": int(rtt["avg"]) if rtt else None,
    }
