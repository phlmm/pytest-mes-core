import subprocess
from unittest.mock import MagicMock

import pytest

_real_popen = subprocess.Popen


@pytest.fixture(autouse=True)
def _fake_host_iperf3_server(monkeypatch):
    """EthernetValidator spawns a real `iperf3 -s` on a fixed port; parallel xdist workers collide on the bind."""
    def popen(cmd, *args, **kwargs):
        if cmd and cmd[0] == "iperf3":
            proc = MagicMock()
            proc.poll.return_value = None
            proc.stdout = proc.stderr = None
            return proc
        return _real_popen(cmd, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", popen)
