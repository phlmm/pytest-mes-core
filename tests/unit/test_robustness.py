import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from pytest_mes_core.gui.controller import MesTestController
from pytest_mes_core.mcp.station_manager import StationManager


def test_gui_reader_survives_huge_carriage_return_progress_line():
    async def run() -> list[str]:
        controller = MesTestController()
        reader = asyncio.StreamReader()
        reader.feed_data(b"x" * 200_000 + b"\rprogress 100%\r\ndone\n")
        reader.feed_eof()
        controller.process = SimpleNamespace(stdout=reader)
        queue = controller.subscribe_telemetry()
        await controller._read_stdout()
        return [queue.get_nowait() for _ in range(queue.qsize())]

    out = asyncio.run(run())
    assert out[-2:] == ["progress 100%", "done"]
    assert sum(len(line) for line in out[:-2]) == 200_000


def _psu_config(required: bool) -> SimpleNamespace:
    return SimpleNamespace(psu_hardware=SimpleNamespace(
        enabled=True, required=required, vendor="fnirsi", serial_port="/dev/null", baudrate=115200, ovp_limit=30.0))


@pytest.mark.parametrize("required", [True, False])
def test_mcp_psu_init_failure_closes_port(required):
    psu = MagicMock()
    psu.set_ovp.side_effect = OSError("no reply")
    with patch("pytest_mes_core.instruments.fnirsi_dps150.DPS150", return_value=psu):
        if required:
            with pytest.raises(OSError):
                StationManager()._init_psu(_psu_config(required=True))
        else:
            assert StationManager()._init_psu(_psu_config(required=False)) is None
    psu.close.assert_called_once()
