import threading
import time
from typing import Dict, List, Optional

import structlog

from pytest_mes_core.instruments.power_supplies import ScpiPowerSupply
from pytest_mes_core.transports.base import DutTransport

logger = structlog.get_logger('mes_core.telemetry.profiler')

class HardwareProfiler:
    """
    Continuous telemetry profiler that samples hardware metrics
    (PSU current/voltage, DUT temperatures) in a background thread.
    """
    def __init__(self, dut: Optional[DutTransport] = None, psu: Optional[ScpiPowerSupply] = None, interval_s: float = 1.0):
        self.dut = dut
        self.psu = psu
        self.interval_s = max(0.2, interval_s)
        self.is_running = False
        self.metrics: Dict[str, List[float]] = {
            "timestamps_s": [],
            "temp_c": [],
            "psu_current_a": [],
            "psu_voltage_v": []
        }
        self._metrics_lock = threading.Lock()
        self._t0: float = 0.0
        self._thread = None
        self._stop_event = threading.Event()

    def __enter__(self):
        with self._metrics_lock:
            self.metrics = {
                "timestamps_s": [],
                "temp_c": [],
                "psu_current_a": [],
                "psu_voltage_v": [],
            }
        self.is_running = True
        self._t0 = time.perf_counter()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.is_running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

        with self._metrics_lock:
            samples = len(self.metrics["timestamps_s"])
        logger.info("async_profiling_complete", samples=samples, summary=self.summarize())

    def _poll_loop(self):
        while not self._stop_event.is_set():
            start_poll = time.perf_counter()
            ts = round(start_poll - self._t0, 3)

            v: Optional[float] = None
            c: Optional[float] = None
            if self.psu:
                try:
                    v = self.psu.measure_voltage()
                    c = self.psu.measure_current()
                except Exception as e:
                    logger.debug("psu_poll_error", error=str(e))

            temp_c: Optional[float] = None
            is_failed_over = getattr(self.dut, 'is_failed_over', False) is True
            if self.dut and getattr(self.dut, 'is_connected', True) and not is_failed_over:
                try:
                    res = self.dut.safe_run("cat /sys/class/thermal/thermal_zone0/temp", timeout_s=1.0, check_exit_code=False)
                    raw = res.stdout.strip()
                    if res.ok and raw:
                        try:
                            temp_c = round(int(raw) / 1000.0, 2)
                        except ValueError:
                            pass
                except Exception as e:
                    logger.debug("dut_poll_error", error=str(e))

            with self._metrics_lock:
                self.metrics["timestamps_s"].append(ts)
                if v is not None and c is not None:
                    self.metrics["psu_voltage_v"].append(v)
                    self.metrics["psu_current_a"].append(c)
                if temp_c is not None:
                    self.metrics["temp_c"].append(temp_c)

            elapsed = time.perf_counter() - start_poll
            sleep_time = max(0.01, self.interval_s - elapsed)
            self._stop_event.wait(sleep_time)

    def summarize(self) -> Dict[str, float]:
        """Returns peak/avg metrics suitable for JSONL telemetry injection."""
        summary = {}
        with self._metrics_lock:
            temps = list(self.metrics["temp_c"])
            currents = list(self.metrics["psu_current_a"])
            voltages = list(self.metrics["psu_voltage_v"])
        if temps:
            summary["peak_temp_c"] = max(temps)
            summary["avg_temp_c"] = round(sum(temps) / len(temps), 2)
        if currents:
            summary["peak_current_a"] = max(currents)
            summary["avg_current_a"] = round(sum(currents) / len(currents), 3)
        if voltages:
            summary["avg_voltage_v"] = round(sum(voltages) / len(voltages), 3)
        return summary
