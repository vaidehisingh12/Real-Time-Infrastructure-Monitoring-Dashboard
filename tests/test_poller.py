"""Poller plumbing, using the fixture connection instead of real SSH.

None of this exercises the network layer. That's what the Phase 1 simulator
is for.
"""

from pathlib import Path

import pytest

from netmon.collectors.replay import FixtureConnection, build_history
from netmon.collectors.ssh_poller import Poller, load_config
from netmon.storage.memory import MemoryStore

ROOT = Path(__file__).resolve().parents[1]
NODE = {"name": "R1", "device_type": "cisco_ios", "host": "10.255.0.1",
        "username_env": "X", "password_env": "Y", "ping_target": "10.255.0.2"}


def metrics(samples):
    return {(s["metric"], s["label"]): s["value"] for s in samples}


def test_full_poll_from_fixtures():
    got = metrics(Poller([NODE], connect=lambda **kw: FixtureConnection()).poll_node(NODE))
    assert got[("poll_ok", "")] == 1
    assert got[("cpu_5s", "")] == 4
    assert got[("ospf_full_neighbors", "")] == 2
    assert got[("if_up", "GigabitEthernet0/0")] == 1
    assert got[("ping_rtt_avg_ms", "")] == 2
    assert got[("config_changed", "")] == 0
    # Gi0/2 is shut, so it shouldn't produce series at all
    assert not any(label == "GigabitEthernet0/2" for _, label in got)


def test_unreachable_node_reports_poll_failure():
    def refuse(**kw):
        raise TimeoutError("connect timed out")

    got = Poller([NODE], connect=refuse).poll_node(NODE)
    assert got == [{**got[0], "metric": "poll_ok", "value": 0}]


class DropsMidSession(FixtureConnection):
    def send_command(self, command):
        if command.startswith("show ip ospf"):
            raise OSError("Socket is closed")
        return super().send_command(command)


def test_mid_session_drop_keeps_what_it_had():
    got = metrics(Poller([NODE], connect=lambda **kw: DropsMidSession()).poll_node(NODE))
    assert got[("poll_ok", "")] == 0
    assert ("cpu_5s", "") in got
    assert ("uptime_s", "") not in got


class Drifts(FixtureConnection):
    calls = 0

    def send_command(self, command):
        text = super().send_command(command)
        if command == "show running-config":
            Drifts.calls += 1
            if Drifts.calls > 1:
                text = text.replace("hostname R1", "hostname R1-new")
        return text


def test_config_drift_after_first_poll():
    p = Poller([NODE], connect=lambda **kw: Drifts())
    first, second = metrics(p.poll_node(NODE)), metrics(p.poll_node(NODE))
    assert first[("config_changed", "")] == 0
    assert second[("config_changed", "")] == 1


def test_loss_without_rtt_skips_rtt_metric():
    got = metrics(Poller([NODE], connect=lambda **kw: FixtureConnection(ping_file="ping_fail.txt")).poll_node(NODE))
    assert got[("ping_loss_pct", "")] == 100
    assert ("ping_rtt_avg_ms", "") not in got


def test_load_config_merges_defaults():
    interval, nodes = load_config(ROOT / "config" / "nodes.yaml")
    assert interval == 30
    assert len(nodes) == 6
    assert all(n["device_type"] == "cisco_ios" and n["conn_timeout_s"] == 10 for n in nodes)


def test_replay_history_fills_store():
    _, nodes = load_config(ROOT / "config" / "nodes.yaml")
    store = MemoryStore()
    store.append(build_history(nodes, steps=5))
    df = store.frame()
    assert set(df.node) == {f"R{i}" for i in range(1, 7)}
    assert len(store.series("R1", "cpu_5s")) == 5


def test_unknown_command_is_loud():
    with pytest.raises(KeyError):
        FixtureConnection().send_command("show clock")


def test_host_keys_are_checked_by_default():
    from netmon.collectors.ssh_poller import _connect_args

    args = _connect_args(NODE)
    assert args["ssh_strict"] is True and args["system_host_keys"] is False


def test_known_hosts_path_is_relative_to_the_config_file():
    from netmon.collectors.ssh_poller import _connect_args

    _, nodes = load_config(ROOT / "config" / "nodes.yaml")
    args = _connect_args(nodes[0])
    assert args["alt_host_keys"] is True
    assert Path(args["alt_key_file"]) == (ROOT / "config" / "known_hosts").resolve()


def test_strict_can_be_turned_off_per_node():
    from netmon.collectors.ssh_poller import _connect_args

    assert "ssh_strict" not in _connect_args({**NODE, "ssh_strict": False})
