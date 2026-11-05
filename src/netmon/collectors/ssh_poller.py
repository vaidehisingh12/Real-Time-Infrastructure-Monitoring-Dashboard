"""SSH poller: log into each router with Netmiko, run the show commands, and
turn the output into samples.

This is interval polling, not streaming. With the default config each node is
polled once every 30 s, so nothing faster than that can be seen.

Each sample is a plain dict: {ts, node, metric, label, value}. `label` is the
interface or neighbour name for metrics that have one, otherwise "".
"""

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml
from netmiko import ConnectHandler

from netmon.collectors import parsers

log = logging.getLogger(__name__)

CMD_INTERFACES = "show interfaces"
CMD_CPU = "show processes cpu | include CPU"
CMD_MEMORY = "show processes memory | include Processor"
CMD_FLASH = "dir flash:"
CMD_OSPF = "show ip ospf neighbor"
CMD_VERSION = "show version"
CMD_CONFIG = "show running-config"


def ping_command(target):
    return f"ping {target} repeat 5"


def load_config(path):
    path = Path(path)
    with open(path) as f:
        cfg = yaml.safe_load(f)
    defaults = cfg.get("defaults", {})
    nodes = [{**defaults, **n} for n in cfg["nodes"]]
    for n in nodes:
        # Relative to the config file, not to wherever the poller was started from.
        if n.get("known_hosts"):
            n["known_hosts"] = str((path.parent / n["known_hosts"]).resolve())
    return cfg["poll_interval_s"], nodes


def _connect_args(node):
    args = {
        "device_type": node["device_type"],
        "host": node["host"],
        "port": node.get("port", 22),
        "username": os.environ.get(node["username_env"], ""),
        "password": os.environ.get(node["password_env"], ""),
        "conn_timeout": node.get("conn_timeout_s", 10),
    }
    # Netmiko's default is to accept whatever host key the other end shows,
    # which lets anything in the path pose as a router and collect the
    # password (threat model, T1). Strict is the default here. A node with no
    # matching entry in known_hosts simply fails to connect.
    if node.get("ssh_strict", True):
        args["ssh_strict"] = True
        args["system_host_keys"] = False
        if node.get("known_hosts"):
            args["alt_host_keys"] = True
            args["alt_key_file"] = node["known_hosts"]
    return args


class Poller:
    def __init__(self, nodes, connect=ConnectHandler):
        self.nodes = nodes
        # `connect` is swappable so the tests (and fixture replay) can hand in
        # something that isn't a real SSH session.
        self.connect = connect
        # First config hash seen per node. Only lives in memory, so restarting
        # the poller quietly resets the drift baseline.
        self.config_baseline = {}

    def poll_node(self, node, ts=None):
        ts = ts or datetime.now(timezone.utc)
        name = node["name"]
        samples = []

        def add(metric, value, label=""):
            samples.append({"ts": ts, "node": name, "metric": metric, "label": label, "value": value})

        try:
            conn = self.connect(**_connect_args(node))
        except Exception as exc:
            # Unreachable, wrong password, timeout: all end up here and all
            # look the same downstream. No retry, we just try again next cycle.
            log.warning("%s: connect failed: %s", name, exc)
            add("poll_ok", 0)
            return samples

        try:
            for iface in parsers.parse_interfaces(conn.send_command(CMD_INTERFACES)):
                if iface["admin_down"]:
                    continue  # shut on purpose, nothing to watch
                n = iface["name"]
                add("if_up", int(iface["up"]), n)
                add("if_in_bps", iface["in_bps"], n)
                add("if_out_bps", iface["out_bps"], n)
                add("if_in_errors", iface["in_errors"], n)
                add("if_crc", iface["crc"], n)
                add("if_out_errors", iface["out_errors"], n)
                add("if_resets", iface["resets"], n)

            for k, v in parsers.parse_cpu(conn.send_command(CMD_CPU)).items():
                add(k, v)

            add("mem_used_pct", parsers.parse_memory(conn.send_command(CMD_MEMORY))["mem_used_pct"])
            add("flash_used_pct", parsers.parse_flash(conn.send_command(CMD_FLASH))["flash_used_pct"])

            nbrs = parsers.parse_ospf_neighbors(conn.send_command(CMD_OSPF))
            add("ospf_full_neighbors", sum(1 for nb in nbrs if nb["state"] == "FULL"))

            add("uptime_s", parsers.parse_uptime(conn.send_command(CMD_VERSION)))

            fp = parsers.config_fingerprint(conn.send_command(CMD_CONFIG))
            baseline = self.config_baseline.setdefault(name, fp)
            add("config_changed", int(fp != baseline))

            if node.get("ping_target"):
                p = parsers.parse_ping(conn.send_command(ping_command(node["ping_target"])))
                add("ping_loss_pct", p["ping_loss_pct"])
                if p["ping_rtt_avg_ms"] is not None:
                    add("ping_rtt_avg_ms", p["ping_rtt_avg_ms"])

            add("poll_ok", 1)
        except Exception as exc:
            # A session dropping halfway through lands here. Whatever was
            # collected before the drop is kept; the rest of this cycle is lost.
            log.warning("%s: poll failed part way: %s", name, exc)
            add("poll_ok", 0)
        finally:
            try:
                conn.disconnect()
            except Exception:
                pass
        return samples

    def poll_once(self, ts=None):
        # One node after another. A node that hangs until conn_timeout holds up
        # every node after it in the list. Fine for six routers, but it's on
        # the Phase 4 list.
        samples = []
        for node in self.nodes:
            samples.extend(self.poll_node(node, ts))
        return samples

    def run_forever(self, store, interval_s):
        while True:
            started = time.monotonic()
            store.append(self.poll_once())
            elapsed = time.monotonic() - started
            if elapsed > interval_s:
                log.warning("poll cycle took %.1fs, longer than the %ss interval", elapsed, interval_s)
            time.sleep(max(0.0, interval_s - elapsed))


if __name__ == "__main__":
    import argparse

    from netmon.storage.memory import MemoryStore

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/nodes.yaml")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    interval, nodes = load_config(args.config)
    log.info("polling %d nodes every %ss", len(nodes), interval)
    Poller(nodes).run_forever(MemoryStore(), interval)
