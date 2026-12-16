"""Unit tests for pytest-mes-core MCP server and station manager."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pytest_mes_core.mcp.server import (
    board_expect,
    board_file_exists,
    board_raw_write,
    board_read_file,
    board_run,
    board_run_serial,
    board_run_ssh,
    board_write_file,
    device_tree_read,
    fsm_boot_to_bootloader,
    fsm_boot_to_os,
    fsm_boot_to_recovery,
    fsm_energize,
    fsm_mark_dirty,
    fsm_power_off,
    fsm_state,
    i2c_read_byte,
    i2c_write_byte,
    kernel_config_check,
    kernel_dmesg,
    manager,
    psu_disable_output,
    psu_enable_output,
    psu_measure,
    psu_set_current_limit,
    psu_set_voltage,
    resource_station_state,
    resource_stations_list,
    station_connect,
    station_disconnect,
    station_list,
    station_status,
    sysfs_read,
    sysfs_write,
    uboot_env_get,
    uboot_env_set,
    uboot_save_env,
    validate_i2c_bus,
    watchdog_status,
)
from pytest_mes_core.mcp.station_manager import StationManager
from pytest_mes_core.transports.base import CommandResult
from pytest_mes_core.transports.mock import MockTransport

# -- Fixtures ----------------------------------------------------

@pytest.fixture(autouse=True)
def clean_manager():
    """Ensure the global server station manager is clean between tests."""
    manager._stations.clear()
    yield
    manager._stations.clear()


@pytest.fixture
def minimal_toml_path(tmp_path: Path) -> Path:
    """Creates a valid minimal station_env.toml file."""
    content = """
[station_meta]
facility = "factory-floor-1"
jig_id = "jig-001"

[telemetry]
enabled = false
"""
    p = tmp_path / "station_env.toml"
    p.write_text(content)
    return p


# -- StationManager Tests ----------------------------------------

def test_station_manager_empty():
    mgr = StationManager()
    assert mgr.list_stations() == []
    assert "error" in mgr.disconnect("non_existent")

    with pytest.raises(ValueError, match="not connected"):
        mgr.get_station("non_existent")


def test_station_manager_connect_missing_file():
    mgr = StationManager()
    res = mgr.connect("station1", Path("/tmp/does_not_exist_station.toml"))
    assert "error" in res
    assert "not found" in res["error"]


def test_station_manager_connect_mock_transport(minimal_toml_path: Path):
    mgr = StationManager()
    mock_t = MockTransport()
    res = mgr.connect("station_mock", minimal_toml_path, mock_transport=mock_t)

    assert "error" not in res
    assert res["station_id"] == "station_mock"
    assert res["transport_type"] == "MockTransport"

    # Already connected error
    res_dup = mgr.connect("station_mock", minimal_toml_path)
    assert "error" in res_dup

    # List
    stations = mgr.list_stations()
    assert len(stations) == 1
    assert stations[0]["station_id"] == "station_mock"

    # Status
    status = mgr.get_status("station_mock")
    assert status["station_id"] == "station_mock"

    # Disconnect
    disc = mgr.disconnect("station_mock")
    assert disc.get("success") is True
    assert mgr.list_stations() == []


def test_station_manager_discover():
    mgr = StationManager()
    disc = mgr.discover()
    assert "serial_ports" in disc
    assert "recovery_devices" in disc
    assert isinstance(disc["serial_ports"], list)
    assert isinstance(disc["recovery_devices"], list)


# -- MCP Server Tool Tests ---------------------------------------

def test_server_station_lifecycle_tools(minimal_toml_path: Path):
    # Connect
    res = station_connect("st1", str(minimal_toml_path))
    # It might fail with "No enabled serial or SSH transport" because minimal TOML has none
    assert "error" in res

    # Manually populate station with mock
    mock_t = MockTransport()
    manager._stations["st1"] = {
        "config": MagicMock(),
        "config_path": minimal_toml_path,
        "fsm": None,
        "transport": mock_t,
        "serial": None,
        "ssh": None,
        "psu": None,
        "watchdog": None,
    }

    assert len(station_list()) == 1
    status = station_status("st1")
    assert status["station_id"] == "st1"

    disc = station_disconnect("st1")
    assert disc.get("success") is True


def test_server_board_run_commands():
    mock_t = MockTransport()
    mock_t.register_mock_response("echo hello", "hello")
    mock_t.register_mock_response("wc -c < /etc/version", "6")
    mock_t.register_mock_response("cat /etc/version", "1.0.0")
    mock_t.register_mock_response(": > /tmp/test.txt.mcp_tmp", "")
    mock_t.register_mock_response(">> /tmp/test.txt.mcp_tmp", "")
    mock_t.register_mock_response("mv /tmp/test.txt.mcp_tmp /tmp/test.txt", "")
    mock_t.register_mock_response("test -e /etc/hosts", "")
    manager._stations["st_cmd"] = {
        "config": MagicMock(),
        "transport": mock_t,
        "serial": None,
        "ssh": None,
    }

    res = board_run("st_cmd", "echo hello")
    assert res["command"] == "echo hello"
    assert res["ok"] is True
    assert res["exit_code"] == 0

    read_res = board_read_file("st_cmd", "/etc/version")
    assert read_res["path"] == "/etc/version"
    assert read_res["ok"] is True

    write_res = board_write_file("st_cmd", "/tmp/test.txt", "my payload")
    assert write_res["path"] == "/tmp/test.txt"
    assert write_res["success"] is True

    exists_res = board_file_exists("st_cmd", "/etc/hosts")
    assert exists_res["path"] == "/etc/hosts"
    assert exists_res["exists"] is True


def test_server_transport_isolated_runs():
    mock_ssh = MagicMock()
    mock_ssh.is_connected = True
    mock_ssh.safe_run.return_value = CommandResult(
        command="ssh cmd", stdout="ssh out", stderr="", exited=0, ok=True, duration_s=0.1
    )

    mock_serial = MagicMock()
    mock_serial.is_connected = True
    mock_serial.safe_run.return_value = CommandResult(
        command="serial cmd", stdout="serial out", stderr="", exited=0, ok=True, duration_s=0.2
    )
    mock_serial.expect.return_value = True

    manager._stations["st_iso"] = {
        "config": MagicMock(),
        "transport": mock_ssh,
        "ssh": mock_ssh,
        "serial": mock_serial,
    }

    # SSH run
    res_ssh = board_run_ssh("st_iso", "ssh cmd")
    assert res_ssh["stdout"] == "ssh out"

    # Serial run
    res_ser = board_run_serial("st_iso", "serial cmd")
    assert res_ser["stdout"] == "serial out"

    # Expect
    exp = board_expect("st_iso", "prompt#")
    assert exp["matched"] is True

    # Raw write
    raw = board_raw_write("st_iso", "reboot\n")
    assert raw["success"] is True
    assert mock_serial.raw_write.called


def test_server_fsm_tools():
    mock_fsm = MagicMock()
    mock_fsm.state.name = "OS_USERLAND"
    mock_fsm.verify_heartbeat.return_value = True

    manager._stations["st_fsm"] = {
        "config": MagicMock(),
        "fsm": mock_fsm,
        "transport": MagicMock(),
    }

    st = fsm_state("st_fsm")
    assert st["state"] == "OS_USERLAND"
    assert st["is_alive"] is True

    assert fsm_boot_to_os("st_fsm")["success"] is True
    assert mock_fsm.boot_to_os.called

    assert fsm_boot_to_bootloader("st_fsm")["success"] is True
    assert mock_fsm.boot_to_bootloader.called

    assert fsm_boot_to_recovery("st_fsm")["success"] is True
    assert mock_fsm.boot_to_recovery.called

    assert fsm_power_off("st_fsm")["success"] is True
    assert mock_fsm.power_off.called

    assert fsm_energize("st_fsm")["success"] is True
    assert mock_fsm.energize.called

    assert fsm_mark_dirty("st_fsm")["state"] == "DIRTY"
    assert mock_fsm.mark_dirty.called


def test_server_psu_tools():
    mock_psu = MagicMock()
    mock_psu.measure_voltage.return_value = 12.0
    mock_psu.measure_current.return_value = 1.25

    from types import SimpleNamespace

    psu_cfg = SimpleNamespace(default_voltage=12.0, default_current=2.0)
    manager._stations["st_psu"] = {
        "config": SimpleNamespace(psu_hardware=psu_cfg, state_machine=None),
        "psu": mock_psu,
        "transport": MagicMock(),
    }

    assert psu_enable_output("st_psu")["success"] is True
    assert mock_psu.enable_output.called

    assert psu_disable_output("st_psu")["success"] is True
    assert mock_psu.disable_output.called

    assert psu_set_voltage("st_psu", 12.5)["voltage_v"] == 12.5
    mock_psu.set_voltage.assert_called_with(12.5)

    assert psu_set_current_limit("st_psu", 2.0)["current_a"] == 2.0

    # Caps: configured value + 10 %; force overrides; unknown limits need force.
    mock_psu.set_voltage.reset_mock()
    refused = psu_set_voltage("st_psu", 24.0)
    assert refused["ok"] is False and "13.20V" in refused["error"]
    assert not mock_psu.set_voltage.called
    assert psu_set_voltage("st_psu", 24.0, force=True)["ok"] is True
    assert psu_set_current_limit("st_psu", 5.0)["ok"] is False
    assert psu_set_voltage("st_psu", -1.0, force=True)["ok"] is False
    psu_cfg.default_current = None
    assert "No default_current" in psu_set_current_limit("st_psu", 0.5)["error"]

    meas = psu_measure("st_psu")
    assert meas["voltage_v"] == 12.0
    assert meas["current_a"] == 1.25


def test_server_i2c_tools():
    mock_t = MockTransport()
    mock_t.register_mock_response(
        "i2cdetect -y 1",
        "     0  1  2  3  4\n00:          -- --\n40: -- -- 42 -- --\n",
    )
    mock_t.register_mock_response("i2cget -y 1 0x42 0x00", "0x55")
    mock_t.register_mock_response("i2cset -y 1 0x42 0x00 0xFF", "")
    manager._stations["st_i2c"] = {
        "config": MagicMock(),
        "transport": mock_t,
    }

    # Detect
    det = validate_i2c_bus("st_i2c", bus=1)
    assert det["bus"] == 1
    assert isinstance(det["devices"], list)

    # Read byte
    rb = i2c_read_byte("st_i2c", bus=1, chip_addr="0x42", reg_addr="0x00")
    assert rb["bus"] == 1
    assert "value" in rb

    # Write byte
    wb = i2c_write_byte("st_i2c", bus=1, chip_addr="0x42", reg_addr="0x00", value="0xFF")
    assert wb["success"] is True


def test_server_sysfs_and_kernel_tools():
    mock_t = MockTransport()
    mock_t.register_mock_response("echo '1' > /sys/class/leds/status/brightness", "")
    mock_t.register_mock_response("zcat /proc/config.gz | grep -w -- CONFIG_CAN", "CONFIG_CAN=y")
    manager._stations["st_kern"] = {
        "config": MagicMock(),
        "transport": mock_t,
    }

    # Sysfs read/write
    sr = sysfs_read("st_kern", "/sys/class/thermal/thermal_zone0/temp")
    assert sr["value"] == "45000"
    assert sr["ok"] is True

    sw = sysfs_write("st_kern", "/sys/class/leds/status/brightness", "1")
    assert sw["success"] is True

    # Kernel dmesg
    kd = kernel_dmesg("st_kern", filter_pattern="error", lines=10)
    assert "output" in kd

    # Device tree read
    dt = device_tree_read("st_kern", "serial-number")
    assert dt["value"] == "MOCK-TORADEX-9999"

    # Config check
    cfg = kernel_config_check("st_kern", "CONFIG_CAN")
    assert "present" in cfg


def test_server_watchdog_tool():
    mock_wd = MagicMock()
    mock_wd.is_panicked.return_value = False
    mock_wd._muted = False

    manager._stations["st_wd"] = {
        "config": MagicMock(),
        "watchdog": mock_wd,
        "transport": MagicMock(),
    }

    status = watchdog_status("st_wd")
    assert status["active"] is True
    assert status["is_panicked"] is False
    assert status["is_muted"] is False


def test_server_uboot_tools():
    mock_serial = MagicMock()
    mock_serial.safe_run.return_value = CommandResult(
        command="printenv bootcmd",
        stdout="bootcmd=run distro_bootcmd",
        stderr="",
        exited=0,
        ok=True,
        duration_s=0.1,
    )

    manager._stations["st_uboot"] = {
        "config": MagicMock(),
        "serial": mock_serial,
        "transport": mock_serial,
    }

    var = uboot_env_get("st_uboot", "bootcmd")
    assert var["value"] == "run distro_bootcmd"

    set_res = uboot_env_set("st_uboot", "bootcmd", "run mmcboot")
    assert set_res["success"] is True

    save_res = uboot_save_env("st_uboot")
    assert save_res["success"] is True


def test_server_resources():
    mock_fsm = MagicMock()
    mock_fsm.state.name = "ENERGIZED"
    mock_t = MockTransport()

    manager._stations["st_res"] = {
        "config": MagicMock(),
        "fsm": mock_fsm,
        "transport": mock_t,
    }

    # stations list resource
    raw_list = resource_stations_list()
    data = json.loads(raw_list)
    assert len(data) == 1
    assert data[0]["station_id"] == "st_res"

    # station state resource
    raw_state = resource_station_state("st_res")
    state_data = json.loads(raw_state)
    assert state_data["state"] == "ENERGIZED"


def test_server_sd_mux_and_flash_tezi(monkeypatch, tmp_path):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))  # SD-Mux hardware lock files stay out of /tmp/mes_locks
    from pytest_mes_core.mcp.server import flash_tezi, sd_mux_set_mode

    mock_mux = MagicMock()
    mock_mux.device_path = "/dev/usb-sd-mux/id-00048.00717"

    mock_cfg = MagicMock()
    mock_tezi_cfg = MagicMock()
    mock_tezi_cfg.usb_recovery_timeout_s = 60
    mock_tezi_cfg.flash_timeout_s = 300
    mock_tezi_cfg.tezi_folder_path = "/fake/tezi"
    mock_cfg.tezi_provisioning = {"os_ram_loader": mock_tezi_cfg}

    manager._stations["st_flash"] = {
        "config": mock_cfg,
        "sd_mux": mock_mux,
        "serial": MagicMock(),
        "fsm": MagicMock(),
    }

    # Test SD mux switching
    mux_res = sd_mux_set_mode("st_flash", "dut")
    assert mux_res["status"] == "ok"
    assert mux_res["mode"] == "dut"
    mock_mux._set_mux_state.assert_called_with("dut")

    # Mock UuuTeziProvisioner
    mock_prov_instance = MagicMock()
    mock_prov_instance.provision.return_value = True
    mock_prov_cls = MagicMock(return_value=mock_prov_instance)
    monkeypatch.setattr("pytest_mes_core.provisioning.tezi_uuu.UuuTeziProvisioner", mock_prov_cls)

    flash_res = flash_tezi("st_flash", image_path="/fake/tezi")
    assert flash_res["success"] is True
    mock_prov_instance.provision.assert_called_once()


def test_dps150_parse_resync_and_disconnect_all():
    from pytest_mes_core.instruments.fnirsi_dps150 import (
        CMD_READ,
        DPS150,
        HEADER_RX,
        REG_OUTPUT_STATE,
        build_packet,
        parse_responses,
    )

    valid_pkt = build_packet(HEADER_RX, CMD_READ, REG_OUTPUT_STATE, b"\x01")
    # Prepend truncated mid-packet bytes (including a false 0xF0 byte with bad checksum)
    garbled = b"\xaa\xbb\xf0\xa1\xff\x01\x00\x99" + valid_pkt
    parsed = parse_responses(garbled)
    assert parsed == [valid_pkt]

    psu = DPS150("/dev/null")
    psu._write_byte = MagicMock()
    psu.output_on()
    assert psu._write_byte.call_count == 2
    psu.read_state = MagicMock(return_value=None)
    with pytest.raises(IOError):
        psu.measure_current()

    mock_psu = MagicMock()
    mock_failover = MagicMock()
    manager._stations.clear()
    manager._stations["st_teardown"] = {
        "config": MagicMock(),
        "psu": mock_psu,
        "transport": mock_failover,
        "ssh": MagicMock(),
        "serial": MagicMock(),
    }
    manager.disconnect_all()
    mock_psu.disable_output.assert_called_once()
    mock_failover.disconnect.assert_called_once()
    assert "st_teardown" not in manager._stations


def test_station_manager_offline_ssh_starts_in_failover_and_reuses_watchdog(
    minimal_toml_path: Path, monkeypatch
):
    from unittest.mock import patch

    cfg_text = minimal_toml_path.read_text() + """
[host_serial.debug_port]
port = "/dev/null"
baudrate = 115200

[ssh_targets.primary]
ip_address = "192.0.2.10"
user = "root"
"""
    minimal_toml_path.write_text(cfg_text)

    mock_watchdog = MagicMock()
    mock_serial = MagicMock()
    mock_serial.watchdog = mock_watchdog
    mock_serial.is_connected = True
    mock_serial.safe_run.return_value = CommandResult(
        command="uname -a", stdout="Linux", stderr="", exited=0, ok=True, duration_s=0.05
    )

    mock_ssh = MagicMock()
    mock_ssh.is_connected = False
    mock_ssh.connect.side_effect = ConnectionError("SSH offline")

    mgr = StationManager()
    with (
        patch("pytest_mes_core.transports.serial_client.EphemeralSerialClient", return_value=mock_serial),
        patch("pytest_mes_core.transports.ssh.EphemeralSSHClient", return_value=mock_ssh),
        patch("pytest_mes_core.transports.failover.FailoverTransport._start_recovery_thread"),
    ):
        res = mgr.connect("st_offline", minimal_toml_path)
    try:
        assert "error" not in res
        st = mgr.get_station("st_offline")
        assert st["transport"].is_failed_over is True
        assert st["watchdog"] is mock_watchdog
        manager._stations["st_offline"] = st
        out = board_run("st_offline", "uname -a")
        assert out["ok"] is True
        assert out["stdout"] == "Linux"
    finally:
        manager._stations.pop("st_offline", None)


def test_server_board_expect_timeout_and_string_output():
    from pytest_mes_core.transports.base import TransportTimeoutError

    mock_serial = MagicMock()
    mock_serial.expect.return_value = "login: "
    manager._stations["st_exp"] = {"config": MagicMock(), "serial": mock_serial, "transport": mock_serial}
    res_ok = board_expect("st_exp", "login:", timeout=1.0)
    assert res_ok["matched"] is True
    assert res_ok["output"] == "login: "

    mock_serial.expect.side_effect = TransportTimeoutError("timed out")
    res_to = board_expect("st_exp", "login:", timeout=0.1)
    assert res_to["matched"] is False
    assert "timed out" in res_to["error"]


def test_tezi_provisioner_mutes_and_unmutes_watchdog(tmp_path: Path, monkeypatch):
    from pytest_mes_core.provisioning.tezi_uuu import UuuTeziProvisioner
    from pytest_mes_core.utils.process import LiveProcess

    tezi_dir = tmp_path / "tezi"
    tezi_dir.mkdir()
    (tezi_dir / "uuu.auto").write_text("uuu_version 1.4.149\n")

    calls = []
    mock_wd = MagicMock()
    mock_wd._muted = False
    mock_wd.mute.side_effect = lambda: calls.append("mute")
    mock_wd.unmute.side_effect = lambda: calls.append("unmute")
    mock_serial = MagicMock()
    mock_serial.watchdog = mock_wd
    mock_serial.is_connected = True

    prov = UuuTeziProvisioner(wait_for_recovery_s=1)
    monkeypatch.setattr(prov, "_is_device_in_recovery", lambda: True)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: MagicMock(stdout="", returncode=0))

    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.stdout = "Success 1 Failure 0\n"
    fake_proc.duration_s = 0.1
    monkeypatch.setattr(LiveProcess, "execute", lambda self: fake_proc)
    monkeypatch.setattr("pytest_mes_core.state_machine.UartEventStream.open", lambda *a, **kw: iter([]))

    prov.provision(image_path=tezi_dir, serial_client=mock_serial)
    assert calls == ["mute", "unmute"]


def test_station_connect_applies_image_profile_and_rejects_unknown(tmp_path: Path):
    toml_path = tmp_path / "station_profiles.toml"
    toml_path.write_text(
        """
[station_meta]
facility = "bench"
jig_id = "JIG-01"

[telemetry]
enabled = false

[state_machine]
enabled = false

[tezi_provisioning.os_ram_loader]
enabled = true
tezi_folder_path = "/opt/tezi/recovery"
payload_uri = "/opt/images/debug-Tezi.tar"

[image_profiles.emc-test]
payload_uri = "/opt/images/evse-image-emc-test-Tezi.tar"
immutable_rootfs = false
storage_data_encrypted = ""
require_password = false
"""
    )

    mgr = StationManager()
    res = mgr.connect(
        "st_emc",
        toml_path,
        mock_transport=MockTransport(),
        image_mode="emc-test",
    )
    try:
        assert "error" not in res
        assert res["image_mode"] == "emc-test"
        st = mgr.get_station("st_emc")
        assert (
            st["config"].tezi_provisioning["os_ram_loader"].payload_uri
            == "/opt/images/evse-image-emc-test-Tezi.tar"
        )
        assert mgr.get_status("st_emc")["image_mode"] == "emc-test"
    finally:
        mgr.disconnect("st_emc")

    res_bad = mgr.connect(
        "st_bad",
        toml_path,
        mock_transport=MockTransport(),
        image_mode="unknown",
    )
    assert "error" in res_bad


def test_flash_tezi_profile_resolution_and_usb_ncm_fallback(monkeypatch, tmp_path: Path):
    import tarfile

    from pytest_mes_core.config import StationEnvironment
    from pytest_mes_core.mcp.server import flash_tezi
    from pytest_mes_core.provisioning.base import ProvisioningError

    tarball = tmp_path / "emc-Tezi.tar"
    payload_file = tmp_path / "image.json"
    payload_file.write_text('{"autoinstall": false}\n')
    with tarfile.open(tarball, "w") as tf:
        tf.add(payload_file, arcname="emc/image.json")

    tezi_dir = tmp_path / "recovery"
    tezi_dir.mkdir()

    bom = StationEnvironment.model_validate(
        {
            "station_meta": {"facility": "bench", "jig_id": "JIG-01"},
            "tezi_provisioning": {
                "os_ram_loader": {
                    "enabled": True,
                    "tezi_folder_path": str(tezi_dir),
                    "payload_uri": "/opt/images/debug-Tezi.tar",
                }
            },
            "image_profiles": {
                "emc-test": {
                    "payload_uri": str(tarball),
                    "immutable_rootfs": False,
                    "storage_data_encrypted": "",
                    "require_password": False,
                }
            },
        }
    )

    mock_serial = MagicMock()
    mock_serial.is_connected = False
    mock_serial.watchdog = None
    mock_fsm = MagicMock()

    manager._stations["st_emc_flash"] = {
        "config": bom,
        "fsm": mock_fsm,
        "serial": mock_serial,
        "transport": mock_serial,
        "watchdog": None,
    }

    def _fail_media(self, **kwargs):
        raise ProvisioningError(
            "No removable media detected (e.g. USB-SD-Mux is missing or not fully plugged in)!"
        )

    monkeypatch.setattr("pytest_mes_core.provisioning.tezi_uuu.UuuTeziProvisioner.provision", _fail_media)
    monkeypatch.setattr("pytest_mes_core.mcp.server._flash_tezi_via_usb_ncm_http", lambda **kw: True)

    res = flash_tezi("st_emc_flash", image_path="emc-test")
    assert res["success"] is True
    assert res["method"] == "usb_ncm_http"
    assert mock_serial.connect.called


def test_flash_microchip_ipecmd_and_pk2cmd(monkeypatch, tmp_path: Path):
    from pytest_mes_core.config import StationEnvironment
    from pytest_mes_core.mcp.server import flash_microchip

    fw = tmp_path / "bl.hex"
    fw.write_text(":00000001FF\n")

    bom = StationEnvironment.model_validate(
        {
            "station_meta": {"facility": "bench", "jig_id": "JIG-01"},
            "microchip_targets": {
                "pic_ipe": {
                    "flasher": "ipecmd",
                    "device": "18F57Q43",
                    "tool_serial": "BUR1",
                    "firmware_path": str(fw),
                },
                "pic_pk2": {
                    "flasher": "pk2cmd",
                    "pk2cmd_path": "pk2cmd",
                    "extra_flags": ["-A3.3"],
                    "device": "18F57Q43",
                    "tool_serial": "BUR2",
                    "firmware_path": str(fw),
                },
            },
        }
    )

    mock_fsm = MagicMock()
    manager._stations["st_mchp"] = {
        "config": bom,
        "fsm": mock_fsm,
        "transport": MagicMock(),
    }

    mock_pickit = MagicMock()
    monkeypatch.setattr("pytest_mes_core.host_adapters.microchip.HostPickitAdapter", lambda **kw: mock_pickit)
    monkeypatch.setattr("pytest_mes_core.provisioning.microchip.MicrochipIpeProvisioner.provision", lambda self, p: True)
    monkeypatch.setattr("pytest_mes_core.provisioning.pk2cmd.Pk2cmdProvisioner.provision", lambda self, p: True)

    res_ipe = flash_microchip("st_mchp", target_key="pic_ipe")
    assert res_ipe["success"] is True
    assert res_ipe["flasher"] == "ipecmd"

    res_pk2 = flash_microchip("st_mchp", target_key="pic_pk2")
    assert res_pk2["success"] is True
    assert res_pk2["flasher"] == "pk2cmd"
    assert mock_fsm.power_off.called


def test_stage_tezi_payload_waits_for_udev_and_udisks2(monkeypatch, tmp_path: Path):
    import subprocess

    from pytest_mes_core.mcp import server

    part = tmp_path / "sdb1"
    part.write_text("")
    tarball = tmp_path / "emc-Tezi.tar"
    tarball.write_bytes(b"fake-tar")
    mnt_dir = tmp_path / "mnt"
    mnt_dir.mkdir()
    stat = tarball.stat()
    (mnt_dir / ".mes_image_stamp").write_text(f"{stat.st_mtime_ns}:{stat.st_size}\n", encoding="utf-8")

    mock_mux = MagicMock()
    mock_mux.cfg.resolved_block_device = str(tmp_path / "sdb")

    calls: list[list[str]] = []
    info_attempts = 0

    def _fake_run(cmd, *args, **kwargs):
        nonlocal info_attempts
        calls.append(list(cmd))
        if cmd[:2] == ["udevadm", "settle"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["udisksctl", "info", "-b"]:
            info_attempts += 1
            if info_attempts == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "Object does not exist")
            return subprocess.CompletedProcess(
                cmd,
                0,
                "  /org/freedesktop/UDisks2/block_devices/sdb1:\n    IdType:             vfat\n",
                "",
            )
        if cmd[:3] == ["lsblk", "-no", "FSTYPE"]:
            return subprocess.CompletedProcess(cmd, 0, "vfat\n" if info_attempts >= 2 else "\n", "")
        if cmd[:2] == ["gdbus", "call"]:
            raise AssertionError("Block.Format must not run when UDisks2 reports vfat after settling")
        if cmd[:3] == ["udisksctl", "mount", "-b"]:
            return subprocess.CompletedProcess(cmd, 0, f"Mounted {part} at {mnt_dir}.\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(server.subprocess, "run", _fake_run)
    monkeypatch.setattr(server.time, "sleep", lambda _: None)
    if hasattr(server, "_SAFE_MOUNT_PREFIXES"):
        monkeypatch.setattr(server, "_SAFE_MOUNT_PREFIXES", (str(tmp_path),))

    res = server._stage_tezi_payload_to_sd_mux(mock_mux, tarball)
    assert res["cached"] is True
    assert any(c[:2] == ["udevadm", "settle"] for c in calls)
    assert sum(1 for c in calls if c[:3] == ["udisksctl", "info", "-b"]) >= 2
    assert not any(c[0] == "gdbus" for c in calls)


def test_second_session_on_same_bench_is_refused_until_disconnect(tmp_path: Path):
    port = f"/dev/null-mes-test-{tmp_path.name}"  # unique per test: the lock files are host-wide
    toml = tmp_path / "station_env.toml"
    toml.write_text(
        '[station_meta]\nfacility = "f"\njig_id = "j"\n[telemetry]\nenabled = false\n'
        f'[host_serial.debug_port]\nport = "{port}"\nbaudrate = 115200\n'
    )
    first, second = StationManager(), StationManager()
    assert "error" not in first.connect("a", toml)
    busy = second.connect("b", toml)
    assert "Bench busy" in busy["error"] and port in busy["error"]
    first.disconnect("a")
    assert "error" not in second.connect("b", toml)
    second.disconnect("b")


@pytest.mark.parametrize("shell", [["dash", "-c"], ["busybox", "sh", "-c"]])
def test_board_write_file_round_trips_through_posix_printf(tmp_path: Path, shell: list[str]):
    import shutil
    import subprocess

    if shutil.which(shell[0]) is None:
        pytest.skip(f"{shell[0]} not installed")

    class ShellTransport:
        def safe_run(self, cmd: str, check_exit_code: bool = False, **kw: object) -> CommandResult:
            p = subprocess.run([*shell, cmd], capture_output=True, text=True)
            return CommandResult(cmd, p.stdout, p.stderr, p.returncode, p.returncode == 0, 0.0)

    manager._stations["st_sh"] = {"transport": ShellTransport()}
    content = "50% 'quoted' \"dq\" \\n \\\\ $HOME `x`\n" * 40 + "ünïcode ✓\n"
    target = tmp_path / "out.ini"
    res = board_write_file("st_sh", str(target), content)
    assert res["success"], res
    assert target.read_text(encoding="utf-8") == content
    assert not (tmp_path / "out.ini.mcp_tmp").exists()


@pytest.mark.parametrize("retry", [False, True])
def test_board_run_only_reruns_on_uart_when_asked(retry: bool):
    from pytest_mes_core.transports.base import TransportConnectionError
    from pytest_mes_core.transports.failover import FailoverTransport

    ssh, uart = MagicMock(), MagicMock()
    ssh.is_connected = uart.is_connected = True
    ssh.safe_run.side_effect = TransportConnectionError("SSH reset")
    uart.safe_run.return_value = CommandResult("x", "done", "", 0, True, 0.0)
    manager._stations["st_fo"] = {"transport": FailoverTransport(primary=ssh, fallback=uart)}

    res = board_run("st_fo", "evse-nvmem-tool serial set X", retry_on_failover=retry)

    ran_on_uart = [c.args[0] for c in uart.safe_run.call_args_list if c.args[0] != "\n"]
    if retry:
        assert res["ok"] and ran_on_uart == ["evse-nvmem-tool serial set X"]
    else:
        assert not res["ok"] and "may or may not have run" in res["error"] and ran_on_uart == []
