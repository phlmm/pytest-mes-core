import threading
from typing import Any, Callable, List, Optional

import structlog

from pytest_mes_core.events import PanicDetected, bus
from pytest_mes_core.transports.constants import ANSI_ESCAPE_B, PANIC_PATTERN_B

logger = structlog.get_logger('mes_core.transports.watchdog')

class UartKernelWatchdog:
    """
    Background thread that monitors the serial stream for kernel panics.
    Runs concurrently with the state machine via the pub/sub subscriber queue --
    both consumers receive every byte independently, with zero data loss.
    Uses Pluggy for decoupled event dispatch.
    """
    # Shared with UartEventStream via constants.py -- single source of truth.
    PANIC_PATTERN = PANIC_PATTERN_B

    def __init__(self, serial_client: Any):
        self.serial_client = serial_client
        self._panic_event_set = False
        self._panic_msg = ''
        self._rolling_window = b''
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[threading.Event] = None
        self._panic_callbacks: List[Callable[[], None]] = []
        self._muted = False  # suppresses panic detection during known-noisy windows
        self._t0: float = 0.0  # monitor loop start time (monotonic), for elapsed_s

    def start(self) -> None:
        """Spawns the background watchdog task to monitor the serial stream."""
        if self._thread and self._thread.is_alive():
            return

        import threading
        self._stop_event = threading.Event()
        self._panic_event_set = False
        self._panic_msg = ''

        self._thread = threading.Thread(target=self._run_async_in_thread, daemon=True)
        self._thread.start()
        logger.debug('[Watchdog] Kernel panic background watchdog started.')

    def _run_async_in_thread(self) -> None:
        self._monitor_loop()

    def stop(self) -> None:
        """Safely stops the watchdog task."""
        if self._stop_event:
            self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        logger.debug('[Watchdog] Kernel panic background watchdog stopped.')

    def register_panic_callback(self, callback: Callable[[], None]) -> None:
        """Register a zero-arg callable that will be invoked synchronously when a kernel panic
        is detected.  Used by :class:`FailoverTransport` to sever the primary connection.
        """
        self._panic_callbacks.append(callback)



    def mute(self) -> None:
        """Suppress panic detection. Use around known-noisy windows (e.g. USB recovery boot)."""
        with self._lock:
            self._muted = True
            self._rolling_window = b''  # discard stale bytes accumulated before mute
        logger.debug('[Watchdog] Panic detection muted.')

    def unmute(self) -> None:
        """Re-enable panic detection and clear the rolling window."""
        with self._lock:
            self._rolling_window = b''  # discard any noise accumulated during muted window
            self._muted = False
        logger.debug('[Watchdog] Panic detection unmuted.')

    def is_panicked(self) -> bool:
        return self._panic_event_set

    def get_panic_message(self) -> str:
        return self._panic_msg

    def _monitor_loop(self) -> None:
        import queue
        import time
        stop_ev = self._stop_event
        if stop_ev is None:
            return
        self._t0 = time.monotonic()
        while not stop_ev.is_set():
            if not self.serial_client.is_connected:
                time.sleep(0.5)
                continue

            q = self.serial_client.subscribe(maxsize=0)
            try:
                while not stop_ev.is_set() and self.serial_client.is_connected:
                    try:
                        chunk = q.get(True, 0.1)
                        # Use the shared ANSI_ESCAPE_B constant -- do NOT reach into
                        # self.serial_client for the pattern (breaks FailoverTransport).
                        clean_chunk = ANSI_ESCAPE_B.sub(b'', chunk)
                        matched_snippet = ''
                        with self._lock:
                            if self._muted:
                                self._rolling_window = b''
                                continue
                            self._rolling_window += clean_chunk
                            if len(self._rolling_window) > 1024:
                                self._rolling_window = self._rolling_window[-1024:]
                            if self.PANIC_PATTERN.search(self._rolling_window):
                                matched_snippet = self._rolling_window.decode('utf-8', errors='replace').strip()
                                self._rolling_window = b''
                        if matched_snippet:
                            logger.critical('=' * 60)
                            logger.critical('[Watchdog] FATAL: ASYNC KERNEL PANIC DETECTED ON UART!')
                            logger.critical('=' * 60)
                            self._panic_msg = matched_snippet or 'Async Kernel Panic detected during idle/background monitoring.'
                            self._panic_event_set = True

                            # Invoke synchronous panic callbacks (e.g. FailoverTransport._on_panic)
                            for cb in self._panic_callbacks:
                                try:
                                    cb()
                                except Exception as cb_exc:
                                    logger.error('[Watchdog] Panic callback raised: %s', cb_exc)

                            elapsed_s = round(time.monotonic() - self._t0, 3)
                            bus.emit_uart_event(PanicDetected(elapsed_s=elapsed_s, raw_output=self._panic_msg))
                            break
                    except queue.Empty:
                        time.sleep(0.05)
                    except Exception as e:
                        logger.error(f"Unexpected error in watchdog monitor loop: {e}")
                        time.sleep(0.5)
            finally:
                self.serial_client.unsubscribe(q)

            time.sleep(0.5)
