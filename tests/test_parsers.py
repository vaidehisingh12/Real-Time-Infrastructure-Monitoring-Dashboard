from pathlib import Path

import pytest

from netmon.collectors import parsers

FIX = Path(__file__).parent / "fixtures" / "cli"


def fixture(name):
    return (FIX / name).read_text()


def test_interfaces_reads_all_three():
    ifs = parsers.parse_interfaces(fixture("show_interfaces.txt"))
    assert [i["name"] for i in ifs] == ["GigabitEthernet0/0", "GigabitEthernet0/1", "GigabitEthernet0/2"]


def test_interface_counters_land_on_the_right_interface():
    # Gi0/0 is the only one with errors in the fixture. If the block splitting
    # is off by one, they show up on Gi0/1 instead.
    gi0, gi1, _ = parsers.parse_interfaces(fixture("show_interfaces.txt"))
    assert gi0["up"] and gi0["in_bps"] == 412000 and gi0["out_bps"] == 389000
    assert gi0["in_errors"] == 3 and gi0["crc"] == 2 and gi0["resets"] == 1
    assert gi1["in_errors"] == 0 and gi1["in_bps"] == 96000


def test_admin_down_is_not_the_same_as_down():
    gi2 = parsers.parse_interfaces(fixture("show_interfaces.txt"))[2]
    assert gi2["admin_down"] and not gi2["up"]


def test_line_protocol_down_counts_as_down():
    text = "GigabitEthernet0/0 is up, line protocol is down \n  5 minute input rate 0 bits/sec, 0 packets/sec\n"
    (iface,) = parsers.parse_interfaces(text)
    assert not iface["up"] and not iface["admin_down"]


def test_trailing_space_in_fixture_is_still_there():
    # Editors love stripping this. Real IOS output has it, so the fixture should too.
    assert "line protocol is up \n" in fixture("show_interfaces.txt")


def test_cpu():
    assert parsers.parse_cpu(fixture("show_processes_cpu.txt")) == {"cpu_5s": 4, "cpu_1m": 3, "cpu_5m": 3}


def test_memory():
    m = parsers.parse_memory(fixture("show_processes_memory.txt"))
    assert m["mem_total"] == 407386408
    assert m["mem_used_pct"] == pytest.approx(23.93, abs=0.01)


def test_flash():
    f = parsers.parse_flash(fixture("dir_flash.txt"))
    assert f["flash_total"] == 255744000
    assert f["flash_used_pct"] == pytest.approx(41.85, abs=0.01)


def test_ospf_neighbors():
    nbrs = parsers.parse_ospf_neighbors(fixture("show_ip_ospf_neighbor.txt"))
    assert [(n["neighbor"], n["state"]) for n in nbrs] == [("10.255.0.2", "FULL"), ("10.255.0.6", "FULL")]
    assert nbrs[0]["interface"] == "GigabitEthernet0/0"


def test_ospf_neighbor_stuck_in_exstart():
    row = "10.255.0.2        1   EXSTART/DR      00:00:36    10.0.12.2       GigabitEthernet0/0\n"
    assert parsers.parse_ospf_neighbors(row)[0]["state"] == "EXSTART"


def test_ospf_neighbor_on_point_to_point_has_no_role():
    # Point-to-point links print "FULL/  -", with a space before the dash.
    row = "10.255.0.2        0   FULL/  -        00:00:36    10.0.12.2       GigabitEthernet0/0\n"
    nbrs = parsers.parse_ospf_neighbors(row)
    assert nbrs and nbrs[0]["state"] == "FULL" and nbrs[0]["interface"] == "GigabitEthernet0/0"


def test_uptime():
    assert parsers.parse_uptime(fixture("show_version.txt")) == 2 * 86400 + 4 * 3600 + 17 * 60


def test_uptime_right_after_reboot():
    assert parsers.parse_uptime("R1 uptime is 1 minute\n") == 60


def test_config_fingerprint_ignores_timestamps():
    base = fixture("show_running_config.txt")
    touched = base.replace("18:02:31 UTC Fri Oct 30 2026", "09:00:00 UTC Sat Oct 31 2026")
    assert parsers.config_fingerprint(base) == parsers.config_fingerprint(touched)


def test_config_fingerprint_catches_a_real_change():
    base = fixture("show_running_config.txt")
    drifted = base.replace(" transport input ssh", " transport input telnet ssh")
    assert parsers.config_fingerprint(base) != parsers.config_fingerprint(drifted)


@pytest.mark.parametrize("name, loss, rtt", [
    ("ping_ok.txt", 0, 2),
    ("ping_partial.txt", 40, 38),
    ("ping_fail.txt", 100, None),
])
def test_ping(name, loss, rtt):
    assert parsers.parse_ping(fixture(name)) == {"ping_loss_pct": loss, "ping_rtt_avg_ms": rtt}


@pytest.mark.parametrize("fn", [parsers.parse_cpu, parsers.parse_memory, parsers.parse_flash,
                                parsers.parse_uptime, parsers.parse_ping])
def test_garbage_raises(fn):
    with pytest.raises(ValueError):
        fn("% Invalid input detected at '^' marker.\n")
