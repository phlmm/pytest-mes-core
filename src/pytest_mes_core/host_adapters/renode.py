import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import structlog

logger = structlog.get_logger('mes_core.host_adapters.renode')

class RenodeRunnerError(Exception):
    pass

class RenodeRunner:
    """
    Manages the lifecycle of a headless Renode simulation process.

    This acts as a digital twin for the physical hardware, allowing the
    pytest-mes-core FSM to execute its boot sequences and integration tests
    without a physical board attached.
    """

    def __init__(self, script_path: Path, monitor_port: int=3333, uart_port: int=1234):
        self.script_path = script_path
        self.monitor_port = monitor_port
        self.uart_port = uart_port
        self._process: Optional[subprocess.Popen] = None
        self._log_path: Optional[Path] = None
        self._log_file: Optional[Any] = None

    def start(self) -> None:
        """Spawns the headless Renode process and waits for the monitor port.

        Raises:
            FileNotFoundError: If the Renode script does not exist.
            RenodeRunnerError: If the simulator fails to bind the TCP monitor port.
        """
        if not self.script_path.exists():
            raise FileNotFoundError(f'Renode script not found: {self.script_path}')
        logger.info('starting_headless_simulation_using_name', name=self.script_path.name)
        target_path = str(self.script_path.resolve())
        script_arg = f's @"{target_path}"' if ' ' in target_path else f's @{target_path}'
        cmd = ['renode', '--disable-x11', '--port', str(self.monitor_port), '-e', script_arg]
        self._log_path = Path(tempfile.gettempdir()) / f'mes_renode_{self.monitor_port}.log'
        try:
            self._log_file = open(self._log_path, 'w')
            self._process = subprocess.Popen(cmd, stdout=self._log_file, stderr=subprocess.STDOUT, text=True)
            if not self._wait_for_port(self.monitor_port, timeout=10.0):
                raise RenodeRunnerError(
                    f'Renode failed to bind monitor port {self.monitor_port}. '
                    f'See simulation log at {self._log_path}'
                )
        except BaseException:
            self.stop()
            raise
        logger.info('simulation_running_monitor_monitor_port_uart_uart_port', monitor_port=self.monitor_port, uart_port=self.uart_port)

    def stop(self) -> None:
        """Gracefully terminates the Renode process."""
        if self._process:
            logger.info('[Renode] Terminating simulation process...')
            self._process.terminate()
            try:
                self._process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process = None
        if self._log_file:
            try:
                self._log_file.close()
            except Exception as e:
                logger.debug('failed_to_close_renode_log_file_e', e=e)
            self._log_file = None

    def _wait_for_port(self, port: int, timeout: float) -> bool:
        """Polls a TCP port until it accepts connections."""
        start_time = time.monotonic()
        while time.monotonic() - start_time < timeout:
            if self._process and self._process.poll() is not None:
                return False
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex(('127.0.0.1', port)) == 0:
                    return True
            time.sleep(0.5)
        return False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
