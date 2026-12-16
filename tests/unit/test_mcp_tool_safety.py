"""MCP tool wrapper (per-station lock, result shape, output cap) and the hardened tools."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from pytest_mes_core.mcp import server
from pytest_mes_core.transports.base import CommandResult


@pytest.fixture(autouse=True)
def clean_manager():
    server.manager._stations.clear()
    yield
    server.manager._stations.clear()


class FakeDut:
    """Answers by command substring; unknown commands fail like a missing binary."""

    is_connected = True

    def __init__(self, replies: dict[str, str], delay_s: float = 0.0):
        self.replies, self.delay_s, self.commands = replies, delay_s, []

    def safe_run(self, cmd: str, timeout_s: float = 30.0, check_exit_code: bool = False, **kw: object) -> CommandResult:
        self.commands.append(cmd)
        time.sleep(self.delay_s)
        for key, out in self.replies.items():
            if key in cmd:
                return CommandResult(cmd, out, "", 0, True, 0.0)
        return CommandResult(cmd, "", "not found", 127, False, 0.0)


def _station(sid: str, dut: FakeDut, **extra: object) -> None:
    server.manager._stations[sid] = {"config": MagicMock(), "transport": dut, "ssh": None, "serial": None, **extra}


def test_second_call_on_a_busy_station_is_refused_but_other_stations_run():
    _station("slow", FakeDut({"sleep": "done"}, delay_s=3.0))
    _station("other", FakeDut({"uname": "Linux"}))
    worker = threading.Thread(target=server.board_run, args=("slow", "sleep 3"))
    worker.start()
    time.sleep(0.2)
    busy = server.board_run("slow", "uname")
    assert busy["ok"] is False and "busy running board_run" in busy["error"]
    assert server.board_run("other", "uname")["ok"] is True
    worker.join()
    assert server.board_run("slow", "sleep 0")["ok"] is True


def test_results_get_ok_and_error_and_exceptions_become_results():
    missing = server.board_run("nope", "uname")
    assert missing["ok"] is False and "not connected" in missing["error"]
    _station("s", FakeDut({}))
    no_ssh = server.board_run_ssh("s", "uname")
    assert no_ssh == {"error": "SSH transport is not configured", "ok": False}


def test_long_output_is_capped_keeping_the_end():
    _station("s", FakeDut({"dmesg": "x" * 100_000 + "TAIL"}))
    res = server.board_run("s", "dmesg")
    assert res["truncated"] == ["stdout"] and len(res["stdout"]) == server.MAX_TEXT_CHARS
    assert res["stdout"].endswith("TAIL")


CAN_TEXT = """3: can0: <NOARP,UP,LOWER_UP,ECHO> mtu 16 qdisc pfifo_fast state UP
    can state {state} (berr-counter tx 0 rx 0) restart-ms 0
\t  bitrate 500000 sample-point 0.875
\t  re-started bus-errors arbit-lost error-warn error-pass bus-off
\t  0          0          0          0          {passive}          0
"""


@pytest.mark.parametrize("state, passive, passed", [("ERROR-ACTIVE", 0, True), ("ERROR-PASSIVE", 3, False)])
def test_validate_can_bus_is_read_only_by_default(state, passive, passed):
    dut = FakeDut({"ip -details": CAN_TEXT.format(state=state, passive=passive)})
    _station("s", dut)
    res = server.validate_can_bus("s", "can0")
    assert res["passed"] is passed and res["bitrate"] == 500000
    assert not any("ip link set" in c for c in dut.commands)
    if not passed:
        assert "ERROR-PASSIVE" in res["error"] and "error-pass=3" in res["error"]


def test_validate_emmc_health_finds_the_emmc_not_the_sd_card():
    dut = FakeDut({"/sys/block/mmcblk?": "/dev/mmcblk2\n", "mmc extcsd read /dev/mmcblk2": "Pre EOL information [PRE_EOL_INFO]: 0x01\n"})
    _station("s", dut)
    assert server.validate_emmc_health("s")["passed"] is True
    assert any("mmc extcsd read /dev/mmcblk2" in c for c in dut.commands)


def test_missing_target_tools_are_reported_plainly():
    _station("s", FakeDut({}))
    assert server.validate_ram("s")["error"] == "memtester is not installed on the target image"


@pytest.mark.parametrize("binary", [False, True])
def test_board_read_file_limits_transfer_and_reads_binary(binary):
    dut = FakeDut({"wc -c": "100000\n", "dd if=": "head", "xxd -p -l 16": "00ff10\n2a\n"})
    _station("s", dut)
    res = server.board_read_file("s", "/var/log/big", max_bytes=16, binary=binary)
    assert res["truncated"] is True and res["size_bytes"] == 100000
    if binary:
        assert res["content"] == "00ff102a" and res["encoding"] == "hex"
    else:
        assert res["content"] == "head" and any("bs=1 count=16" in c for c in dut.commands)


def test_bench_lock_names_the_holding_process(tmp_path: Path):
    from pytest_mes_core.host_adapters.mutex import HostMutexTimeoutError, hardware_mutex

    name = f"test_holder_{tmp_path.name}"
    with hardware_mutex(name, timeout_s=0):
        with pytest.raises(HostMutexTimeoutError, match=r"held by pid \d+"):
            with hardware_mutex(name, timeout_s=0):
                pass


def test_tool_schemas_keep_parameters_and_hide_context():
    import anyio

    tools = {t.name: t for t in anyio.run(server.mcp.list_tools)}
    assert len(tools) == 51
    assert set(tools["board_run"].input_schema["properties"]) >= {"station_id", "command", "retry_on_failover"}
    assert "ctx" not in tools["flash_tezi"].input_schema["properties"]
    assert "force" in tools["psu_set_voltage"].input_schema["properties"]


def _pytest_project(tmp_path: Path, body: str) -> Path:
    (tmp_path / "test_board.py").write_text(body)
    toml = tmp_path / "station.toml"
    toml.write_text('[station_meta]\nfacility = "f"\njig_id = "j"\n[telemetry]\nenabled = false\n')
    return toml


@pytest.mark.parametrize("body, passed", [
    ("def test_ok():\n    assert True\n", True),
    ("def test_ok():\n    assert True\ndef test_bad():\n    assert 1 == 2, 'rail too low'\n", False),
    ("import pytest\ndef test_ok():\n    assert True\ndef test_later():\n    pytest.skip('no rig')\n", False),
])
def test_pytest_run_returns_the_suite_verdict(tmp_path: Path, body: str, passed: bool):
    from pytest_mes_core.config import StationEnvironment

    toml = _pytest_project(tmp_path, body)
    config = StationEnvironment.model_validate({"station_meta": {"facility": "f", "jig_id": "j"}, "telemetry": {"enabled": False}})
    server.manager._stations["st"] = {"config": config, "config_path": toml, "image_mode": None}
    with patch("pytest_mes_core.utils.process.sys.stdout"):
        res = server.pytest_run("st", timeout_s=120)
    assert res["passed"] is passed, res.get("output", "")[-2000:]
    assert res["station_disconnected"] is True and "st" not in server.manager._stations
    if "skip" in body:
        assert res["exit_code"] == 0 and res["incomplete"] is True and res["skipped"] == 1
    elif not passed:
        assert res["failures"] == 1 and "test_bad" in res["failed_tests"][0] and "rail too low" in res["failed_tests"][0]


def test_pytest_run_rejects_options():
    server.manager._stations["st"] = {"config": SimpleNamespace(), "config_path": Path("/tmp/x.toml")}
    res = server.pytest_run("st", tests=["--basetemp=/"])
    assert res["ok"] is False and "only test paths" in res["error"] and "st" in server.manager._stations
