"""Parsers and pass criteria of the EVSE board tests, driven with canned DUT output."""

import importlib.util
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from pytest_mes_core.transports.base import CommandResult

EVSE_DIR = Path(__file__).resolve().parents[2] / "projects" / "evse-board-pytest"
pytestmark = pytest.mark.filterwarnings("ignore:Unknown pytest.mark.host_hardware")


def _load(name: str):
    if not EVSE_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")
    spec = importlib.util.spec_from_file_location(f"evse_{name}", EVSE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules.setdefault("manifest", importlib.import_module("pytest_mes_core.manifest"))
    spec.loader.exec_module(mod)
    return mod


class FakeDut:
    """Maps a command substring to one output, or to a list consumed one call at a time."""

    is_connected = True

    def __init__(self, replies: dict):
        self.replies = {k: list(v) if isinstance(v, list) else v for k, v in replies.items()}
        self.commands: list[str] = []

    def safe_run(self, cmd, timeout_s=30.0, check_exit_code=False, **kw):
        self.commands.append(cmd)
        for key, out in self.replies.items():
            if key in cmd:
                if isinstance(out, list):
                    out = out.pop(0)
                if isinstance(out, CommandResult):
                    return out
                return CommandResult(cmd, out, "", 0, True, 0.01)
        return CommandResult(cmd, "", "not found", 127, False, 0.01)


def _rec():
    rec = SimpleNamespace(metrics={}, context={})
    rec.absorb = lambda result, prefix="": rec.metrics.update({f"{prefix}_{k}": v for k, v in result.metrics.items()})
    return rec


CAN_OK = """3: verdin-can1: <NOARP,UP,LOWER_UP,ECHO> mtu 16 qdisc pfifo_fast state UP
    can <BERR-REPORTING> state ERROR-ACTIVE (berr-counter tx 0 rx 0) restart-ms 0
\t  bitrate 125000 sample-point 0.875
\t  re-started bus-errors arbit-lost error-warn error-pass bus-off
\t  0          {busx}          0          0          0          0         numtxqueues 1
"""


def test_can_health_parses_iproute2_details():
    from pytest_mes_core.protocols.can_bus import read_can_health

    h = read_can_health(FakeDut({"ip -details": CAN_OK.format(busx=3)}), "verdin-can1")
    assert h == {"state": "ERROR-ACTIVE", "bitrate": 125000, "berr_tx": 0, "berr_rx": 0, "bus-errors": 3,
                 "error-warn": 0, "error-pass": 0, "bus-off": 0}


def test_can_bus_errors_during_loopback_fail():
    mod = _load("test_05_evse_networks")
    dut = FakeDut({"ip -details": [CAN_OK.format(busx=0), CAN_OK.format(busx=0), CAN_OK.format(busx=5), CAN_OK.format(busx=0)]})
    env = SimpleNamespace(can_bus={"onboard_can_0": SimpleNamespace(dut_interface="verdin-can1"),
                                   "onboard_can_1": SimpleNamespace(dut_interface="verdin-can2")})
    router = SimpleNamespace(validate_topology=lambda *a, **k: True)
    with pytest.raises(AssertionError, match="bus-errors increased by 5"):
        mod.test_can_topologies(router, env, dut, _rec())


@pytest.mark.parametrize("carrier_speed, ok", [("1\n1000\n", True), ("1\n100\n", False), ("0\n-1\n", False)])
def test_ethernet_speed_from_sysfs(carrier_speed, ok):
    mod = _load("test_06_evse_peripherals")
    dut = FakeDut({"for iface in": "uplink0\n", "cat /sys/class/net/uplink0/carrier": carrier_speed})
    if ok:
        mod.test_ethernet_phy_link(dut, _rec(), ("uplink0", "end0"), 1000)
    else:
        with pytest.raises(AssertionError):
            mod.test_ethernet_phy_link(dut, _rec(), ("uplink0", "end0"), 1000)


@pytest.mark.parametrize("ticks, ok", [(["1797417715\n", "1797417717\n"], True), (["1797417715\n", "1797417715\n"], False)])
def test_rtc_must_tick(monkeypatch, ticks, ok):
    mod = _load("test_06_evse_peripherals")
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    dut = FakeDut({"rtc0/name": "rtc-ds1307 0-0032\n", "since_epoch": ticks})
    if ok:
        mod.test_rtc_running(dut, _rec())
    else:
        with pytest.raises(AssertionError, match="oscillator"):
            mod.test_rtc_running(dut, _rec())


@pytest.mark.parametrize("line, ok", [("mmcblk2 0x01 0x01 0x01", True), ("mmcblk2 0x01 0x03 0x01", False),
                                      ("mmcblk2 0x01 0x01 0x02", False), ("", False)])
def test_emmc_wear(line, ok):
    mod = _load("test_04_evse_memory")
    dut = FakeDut({"/sys/block/mmcblk?": line})
    if ok:
        mod.test_emmc_wear(dut, _rec())
    else:
        with pytest.raises(AssertionError):
            mod.test_emmc_wear(dut, _rec())


def test_carrier_eeprom_is_only_read_and_fram_restored(tmp_path):
    mod = _load("test_04_evse_memory")
    env = SimpleNamespace(i2c_eeprom={"carrier": SimpleNamespace(dut_device="/dev/evse-eeprom")},
                          telemetry=SimpleNamespace(log_directory=str(tmp_path)))
    dut = FakeDut({
        "xxd -p -l 32 /sys/bus/i2c/devices/0-0050/eeprom": "0102030405060708090a0b0c0d0e0f10" * 2,
        "xxd -p /dev/evse-eeprom": "ab" * 256,
        "mtd0/size": "16384\n",
        "xxd -p -l 16384 /dev/mtdblock0": "5a" * 16384,
        "": "",  # validator's test/dd/cat/cmp commands all succeed
    })
    mod.test_universal_memory_integrity(env, dut, _rec())
    assert not any("/dev/evse-eeprom" in c and (">" in c or "dd of" in c) for c in dut.commands)
    assert any("cat /tmp/original_backup.bin > /dev/mtdblock0" in c for c in dut.commands)
    assert not list((tmp_path / "fram_backups").iterdir())


def _tezi_tar(tmp_path, folder):
    src = tmp_path / folder
    src.mkdir()
    (src / "image.json").write_text("{}")
    tar = tmp_path / "image-Tezi.tar"
    with tarfile.open(tar, "w") as t:
        t.add(src, arcname=folder)
    return tar


@pytest.mark.parametrize("booted, ok", [("1.1.1", True), ("1.0.9", False)])
def test_booted_rootfs_must_match_flashed_image(tmp_path, booted, ok):
    mod = _load("test_01_flash_som")
    tar = _tezi_tar(tmp_path, "evse-image-debug-1.1.1+app1.4.1-Tezi_7.3.0-devel-20261216093032+build.0")
    dut = FakeDut({"evse-rootfs-info": f"EVSE_ROOT_VERSION = {booted}\nDATETIME = 20261216093032\nMACHINE = verdin-imx8mp-evse\n"})
    rec = _rec()
    if ok:
        mod._verify_booted_rootfs_matches(tar, dut, rec)
        assert rec.metrics["rootfs_build_datetime"] == "20261216093032"
    else:
        with pytest.raises(AssertionError, match="did not take effect"):
            mod._verify_booted_rootfs_matches(tar, dut, rec)
