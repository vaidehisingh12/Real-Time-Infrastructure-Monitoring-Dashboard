"""The simulator's device model and SSH behaviour, separate from the scenarios."""

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from netmiko import ConnectHandler

from netmon.collectors.scheduler import Scheduler, load_scenarios
from netmon.collectors.simulator import Fleet, SimClock, Simulator, apply_pipe, generate_config
from netmon.collectors.ssh_poller import Poller, load_config

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "cli"


@pytest.fixture
def fleet():
    return Fleet.load(ROOT / "config" / "fleet-sim.yaml")


def scenario(n):
    return next(s for s in load_scenarios(ROOT / "scenarios") if s.id == n)


def test_r1_config_matches_the_fixture(fleet):
    spec = fleet.devices["R1"]
    body = (FIX / "show_running_config.txt").read_text().split("bytes\n", 1)[1]
    assert generate_config(spec, spec.last_config_change) == body


def test_registry_and_poller_config_agree(fleet):
    _, nodes = load_config(ROOT / "config" / "nodes-sim.yaml")
    assert {n["name"]: n["port"] for n in nodes} == {h: d.port for h, d in fleet.devices.items()}
    assert {n["name"]: n["ping_target"] for n in nodes} == {h: d.ping_target for h, d in fleet.devices.items()}


def test_every_link_has_a_matching_far_end(fleet):
    for host, spec in fleet.devices.items():
        for i in spec.interfaces:
            if i.peer:
                peer, peer_if = fleet.peer_of(host, i.name)
                assert fleet.peer_of(peer, peer_if) == (host, i.name)


def test_noise_is_repeatable(fleet):
    t = fleet.epoch + 12345
    assert fleet.cpu_at("R3", t) == Fleet.load(ROOT / "config" / "fleet-sim.yaml").cpu_at("R3", t)


def test_quiet_night_busy_afternoon(fleet):
    night = fleet.traffic("R1", fleet.devices["R1"].interfaces[0], fleet.epoch + 3 * 3600)[0]
    day = fleet.traffic("R1", fleet.devices["R1"].interfaces[0], fleet.epoch + 15 * 3600)[0]
    assert day > 3 * night


def test_flap_counts_one_reset_per_bounce(fleet):
    sc = scenario(9)
    sched = Scheduler(fleet, [sc], fleet.epoch)
    start, end = sched.window(9)
    sched.tick(start)
    # period 90 s over 600 s: bounces start at 0, 90, ..., 540 -> 7 of them
    assert fleet.link_transitions("R4", "GigabitEthernet0/0", end + 60) == 7
    assert fleet.link_transitions("R5", "GigabitEthernet0/1", end + 60) == 7


def test_reboot_resets_uptime_and_drops_neighbours(fleet):
    sc = scenario(11)
    sched = Scheduler(fleet, [sc], fleet.epoch)
    start, _ = sched.window(11)
    sched.tick(start)
    assert fleet.reachability("R4", start + 60) == "refuse"
    assert not fleet.link_up("R3", "GigabitEthernet0/0", start + 60)
    assert fleet.reachability("R4", start + 200) == "up"
    assert fleet.snapshot("R4", start + 200).uptime_s == 200
    assert len(fleet.ospf_neighbors("R3", start + 200)) == 2


def test_pipe_filters():
    text = "alpha\nbeta\ngamma\n"
    assert apply_pipe(text, " include a") == "alpha\nbeta\ngamma\n"
    assert apply_pipe(text, " include mm") == "gamma\n"
    assert apply_pipe(text, " exclude a") == ""
    assert apply_pipe(text, " begin beta") == "beta\ngamma\n"
    assert apply_pipe(text, " count") is None


@pytest.fixture
def running(fleet, tmp_path):
    clock = SimClock(fleet.epoch + 3600)
    with Simulator(fleet, clock, tmp_path, ports={h: 0 for h in fleet.devices}) as sim:
        yield sim


def _netmiko(sim, **extra):
    return ConnectHandler(device_type="cisco_ios", host="127.0.0.1", port=sim.ports["R2"],
                          username=sim.fleet.username, password=sim.fleet.password, **extra)


@pytest.mark.sim
def test_unknown_command_gets_the_ios_error(running):
    conn = _netmiko(running)
    try:
        assert conn.find_prompt() == "R2#"
        out = conn.send_command("show clock")
        assert "% Invalid input detected at '^' marker." in out
    finally:
        conn.disconnect()


@pytest.mark.sim
def test_wrong_password_is_rejected(running):
    with pytest.raises(Exception):
        ConnectHandler(device_type="cisco_ios", host="127.0.0.1", port=running.ports["R2"],
                       username=running.fleet.username, password="nope")


@pytest.mark.sim
def test_poller_refuses_an_unknown_host_key(running, tmp_path, monkeypatch):
    # Same host and port as the running R2, but a different key on file. That's
    # what the poller would see if something in the path were posing as R2.
    import paramiko

    impostor = paramiko.RSAKey.generate(2048)
    kh = tmp_path / "known_hosts_wrong"
    kh.write_text(f"[127.0.0.1]:{running.ports['R2']} ssh-rsa {impostor.get_base64()}\n")
    monkeypatch.setenv("NETMON_SIM_USER", running.fleet.username)
    monkeypatch.setenv("NETMON_SIM_PASS", running.fleet.password)
    _, nodes = load_config(ROOT / "config" / "nodes-sim.yaml")
    node = {**nodes[1], "port": running.ports["R2"], "known_hosts": str(kh)}
    samples = Poller([node]).poll_node(node, datetime.now(timezone.utc))
    assert [(s["metric"], s["value"]) for s in samples] == [("poll_ok", 0)]
