import asyncio
from unittest.mock import MagicMock

import pytest

from pytest_mes_core.gui.controller import MesTestController
from pytest_mes_core.mcp.server import manager, sysfs_read, sysfs_write
from pytest_mes_core.protocols.boot_env import UBootShell


@pytest.mark.parametrize("kwargs", [
    {"project_path": "--basetemp=/home/x", "operator_id": "OP"},
    {"project_path": "tests/", "operator_id": "-p evil"},
    {"project_path": "tests/", "operator_id": "OP", "env_config": "--rootdir=/"},
])
def test_gui_controller_rejects_option_injection(kwargs):
    with pytest.raises(RuntimeError, match="Invalid"):
        asyncio.run(MesTestController().start_test(**kwargs))


@pytest.mark.parametrize("call", [
    lambda u: u.ping("1.2.3.4; reset"),
    lambda u: u.tftp_boot("fw.bin; reset"),
    lambda u: u.tftp_boot("fw.bin", load_addr="0x80000000 && reset"),
])
def test_uboot_rejects_command_chaining(call):
    dut = MagicMock()
    with pytest.raises(ValueError):
        call(UBootShell(dut))
    dut.safe_run.assert_not_called()


@pytest.mark.parametrize("path", ["/etc/shadow", "/sys/../etc/shadow", "sys/class/x"])
def test_mcp_sysfs_rejects_paths_outside_sys(path):
    transport = MagicMock()
    manager._stations["st_sysfs"] = {"config": MagicMock(), "transport": transport}
    try:
        assert sysfs_write("st_sysfs", path, "1")["success"] is False
        assert "error" in sysfs_read("st_sysfs", path)
        transport.safe_run.assert_not_called()
    finally:
        manager._stations.pop("st_sysfs", None)
