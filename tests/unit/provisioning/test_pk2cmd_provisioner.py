from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from pytest_mes_core.config.instruments import MicrochipIcpConfig
from pytest_mes_core.host_adapters.microchip import KNOWN_PROBES, HostPickitAdapter
from pytest_mes_core.provisioning.base import ImageVerificationError, ProvisioningError
from pytest_mes_core.provisioning.pk2cmd import Pk2cmdProvisioner, pk2cmd_part_name

ID_OK = "Device ID = 74C0\nRevision  = A043\nDevice Name = PIC18F57Q43\n\nOperation Succeeded\n"
FLASH_OK = "PICkit Program Report\nProgram Succeeded.\nPICkit 2 Verify Report\nVerify Succeeded.\nOperation Succeeded\n"


@pytest.fixture
def pk2cmd_dir(tmp_path):
    exe = tmp_path / "pk2cmd"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (tmp_path / "PK2DeviceFile.dat").touch()
    fw = tmp_path / "fw.hex"
    fw.touch()
    return exe, fw


@pytest.fixture
def pickit():
    adapter = MagicMock(spec=HostPickitAdapter)
    adapter.tool_serial = "BUR171726474"
    return adapter


def _procs(mock_live, *results):
    mock_live.return_value.execute.side_effect = [MagicMock(returncode=rc, stdout=out, duration_s=1.0) for rc, out in results]


def _make(exe, pickit, retries=0):
    return Pk2cmdProvisioner(pickit_adapter=pickit, pk2cmd_path=str(exe), device="18F57Q43",
                             extra_flags=["-A3.3"], retries=retries)


@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_checks_id_then_programs(mock_live, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (0, ID_OK), (0, FLASH_OK))

    assert _make(exe, pickit).provision(fw) is True

    id_cmd, flash_cmd = (c.args[0] for c in mock_live.call_args_list)
    for cmd in (id_cmd, flash_cmd):
        assert cmd[0] == str(exe.resolve())
        assert f"-B{exe.resolve().parent}" in cmd
        assert "-SBUR171726474" in cmd
        assert "-PPIC18F57Q43" in cmd
        assert "-A3.3" in cmd
    assert "-I" in id_cmd and "-M" not in id_cmd
    assert {f"-F{fw.resolve()}", "-M", "-Y", "-R"} <= set(flash_cmd)


@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_missing_target_never_programs(mock_live, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (0, "Device ID = 0000\nRevision  = 0000\nDevice Name = <no device>\n"))

    with pytest.raises(ProvisioningError, match="not detected"):
        _make(exe, pickit).provision(fw)
    assert mock_live.call_count == 1


@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_wrong_part_never_programs(mock_live, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (0, "Device ID = 7420\nDevice Name = PIC18F26Q43   !WARNING! -P device mismatch\n"))

    with pytest.raises(ProvisioningError, match="does not match"):
        _make(exe, pickit).provision(fw)
    assert mock_live.call_count == 1


@patch("pytest_mes_core.provisioning.pk2cmd.time.sleep")
@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_readback_error_is_verification_error(mock_live, _sleep, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (0, ID_OK), (34, "Program Memory Errors\n"), (0, ID_OK), (34, "Program Memory Errors\n"))

    with pytest.raises(ImageVerificationError):
        _make(exe, pickit, retries=1).provision(fw)
    assert mock_live.call_count == 4


@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_mplab_firmware_fails_without_retry(mock_live, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (11, "PICkit 3 is in MPLAB mode.\n"))

    with pytest.raises(ProvisioningError, match="scripting OS"):
        _make(exe, pickit, retries=1).provision(fw)
    assert mock_live.call_count == 1


@patch("pytest_mes_core.provisioning.pk2cmd.LiveProcess")
def test_pk2cmd_exit_zero_without_confirmation_fails(mock_live, pk2cmd_dir, pickit):
    exe, fw = pk2cmd_dir
    _procs(mock_live, (0, ID_OK), (0, "Program Succeeded.\nOperation Succeeded\n"))

    with pytest.raises(ProvisioningError, match="did not confirm"):
        _make(exe, pickit).provision(fw)


def test_pk2cmd_missing_executable(tmp_path, pickit):
    fw = tmp_path / "fw.hex"
    fw.touch()
    with pytest.raises(ProvisioningError, match="executable not found"):
        _make(tmp_path / "nope", pickit).provision(fw)


@pytest.mark.parametrize("device,expected", [
    ("18F57Q43", "PIC18F57Q43"),
    ("PIC18F57Q43", "PIC18F57Q43"),
    ("33EP512MU810", "dsPIC33EP512MU810"),
    ("dsPIC33EP512MU810", "dsPIC33EP512MU810"),
])
def test_pk2cmd_part_name(device, expected):
    assert pk2cmd_part_name(device) == expected


def test_config_pk2cmd_defaults_to_pickit_power():
    cfg = MicrochipIcpConfig(flasher="pk2cmd", device="18F57Q43", tool_serial="auto", firmware_path="/tmp/fw.hex")
    assert cfg.extra_flags == ["-A3.3"]
    assert MicrochipIcpConfig(device="18F57Q43", tool_serial="auto", firmware_path="/tmp/fw.hex").extra_flags == ["-W3.3"]


@pytest.mark.parametrize("flag", ["-W3.3", "-TPPK3"])
def test_config_pk2cmd_rejects_ipecmd_flags(flag):
    with pytest.raises(ValidationError, match="invalid for pk2cmd"):
        MicrochipIcpConfig(flasher="pk2cmd", device="18F57Q43", tool_serial="auto",
                           firmware_path="/tmp/fw.hex", extra_flags=[flag])


def test_pickit3_pid_maps_to_pk3():
    assert KNOWN_PROBES["900a"] == "PK3"
    assert KNOWN_PROBES["9009"] == "ICD3"
