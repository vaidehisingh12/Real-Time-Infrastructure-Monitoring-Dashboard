"""The simulator's output layout, checked against the fixtures byte for byte.

The values below are copied out of the fixture files by hand. If rendering
them doesn't give back exactly the fixture, one of the two is wrong about
what IOS prints.
"""

from pathlib import Path

import pytest

from netmon.collectors import ios_render as r

FIX = Path(__file__).parent / "fixtures" / "cli"


def fixture(name):
    return (FIX / name).read_text()


def r1():
    gi0 = r.IfSnap(
        name="GigabitEthernet0/0", mac="0026.9912.3a00", ip="10.0.12.1/30", description="to R2",
        in_bps=412000, in_pps=61, out_bps=389000, out_pps=58,
        pkts_in=18823410, bytes_in=2961124872, broadcasts=120934,
        input_errors=3, crc=2, frame=1, multicast=48211,
        pkts_out=17550123, bytes_out=2774430011, resets=1, lost_carrier=1,
        last_output="00:00:01",
    )
    gi1 = r.IfSnap(
        name="GigabitEthernet0/1", mac="0026.9912.3a01", ip="10.0.16.1/30", description="to R6",
        in_bps=96000, in_pps=14, out_bps=101000, out_pps=15,
        pkts_in=4420981, bytes_in=611204533, broadcasts=30211, multicast=12044,
        pkts_out=4398102, bytes_out=640991207,
    )
    gi2 = r.IfSnap(name="GigabitEthernet0/2", mac="0026.9912.3a02", admin_up=False, link_up=False,
                   last_input="never", last_output="never")
    body = fixture("show_running_config.txt").split("bytes\n", 1)[1]
    return r.DeviceSnap(
        hostname="R1", uptime_s=2 * 86400 + 4 * 3600 + 17 * 60,
        restarted_at=r.utc(2026, 10, 28, 13, 44, 2),
        cpu_5s=4, cpu_5s_irq=0, cpu_1m=3, cpu_5m=3,
        mem_total=407386408, mem_used=97482864, io_total=33554432, io_used=12943704,
        flash_total=255744000, flash_free=148725760,
        flash_files=[
            r.FlashFile(106993380, "Mar 14 2024 09:12:44 +00:00", "c2900-universalk9-mz.SPA.157-3.M8.bin"),
            r.FlashFile(3064, "Mar 14 2024 09:20:10 +00:00", "cpconfig-29xx.cfg"),
            r.FlashFile(2464, "Oct 30 2026 18:02:31 +00:00", "R1-backup.cfg"),
        ],
        interfaces=[gi0, gi1, gi2],
        ospf=[
            r.OspfNbr("10.255.0.2", "10.0.12.2", "GigabitEthernet0/0", dead="00:00:36"),
            r.OspfNbr("10.255.0.6", "10.0.16.2", "GigabitEthernet0/1", dead="00:00:31"),
        ],
        config_body=body,
    )


def include(text, word):
    return "".join(ln + "\n" for ln in text.splitlines() if word in ln)


@pytest.mark.parametrize("render, name", [
    (r.show_interfaces, "show_interfaces.txt"),
    (r.dir_flash, "dir_flash.txt"),
    (r.show_ip_ospf_neighbor, "show_ip_ospf_neighbor.txt"),
    (r.show_version, "show_version.txt"),
    (r.show_running_config, "show_running_config.txt"),
])
def test_matches_fixture_exactly(render, name):
    assert render(r1()) == fixture(name)


def test_cpu_after_include_matches_fixture():
    assert include(r.show_processes_cpu(r1()), "CPU") == fixture("show_processes_cpu.txt")


def test_memory_after_include_matches_fixture():
    assert include(r.show_processes_memory(r1()), "Processor") == fixture("show_processes_memory.txt")


@pytest.mark.parametrize("result, name", [
    (r.PingResult("10.255.0.2", "!!!!!", (1, 2, 4)), "ping_ok.txt"),
    (r.PingResult("10.255.0.2", "!.!.!", (1, 38, 112)), "ping_partial.txt"),
    (r.PingResult("10.255.0.2", ".....", None), "ping_fail.txt"),
])
def test_ping_matches_fixture(result, name):
    assert r.ping(result) == fixture(name)


@pytest.mark.parametrize("seconds, text", [
    (60, "1 minute"),
    (150, "2 minutes"),
    (3600 + 60, "1 hour, 1 minute"),
    (8 * 86400, "1 week, 1 day"),
    (30, "0 minutes"),
])
def test_uptime_wording(seconds, text):
    assert r.format_uptime(seconds) == text


def test_link_down_but_not_shut():
    gi = r.IfSnap(name="GigabitEthernet0/0", mac="0026.9912.3a00", link_up=False)
    first, *rest = r._interface(gi)
    assert first == "GigabitEthernet0/0 is down, line protocol is down "
    assert "  Auto Duplex, Auto Speed, media type is RJ45" in rest
