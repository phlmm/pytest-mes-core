import collections
import queue
import re
import socket
import struct
import threading
from typing import Deque, Optional

import structlog

from pytest_mes_core.config.protocols import UdpDiagnosticConfig
from pytest_mes_core.transports.base import TransportTimeoutError

logger = structlog.get_logger('mes_core.transports.udp_logger')

_MAX_LOGS = 50_000

class AsyncUdpLogReceiver:
    def __init__(self, config: UdpDiagnosticConfig):
        self.config = config
        self._logs: Deque[str] = collections.deque(maxlen=_MAX_LOGS)
        self._subscribers = []
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None

    def _bind_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            bind_ip = self.config.bind_address if self.config.bind_address else "0.0.0.0"
            sock.bind((bind_ip, self.config.bind_port))
            if self.config.multicast_group:
                mreq = struct.pack(
                    "4s4s",
                    socket.inet_aton(self.config.multicast_group),
                    socket.inet_aton(bind_ip),
                )
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(0.5)
            return sock
        except Exception:
            sock.close()
            raise

    def _listen_loop(self):
        buf_size = max(1, int(getattr(self.config, "buffer_size", 4096)))
        try:
            if self._sock is None:
                self._sock = self._bind_socket()
            logger.info("UDP Log Receiver bound", port=self.config.bind_port)

            while not self._stop_event.is_set():
                try:
                    packet, _addr = self._sock.recvfrom(buf_size)
                    decoded = packet.decode('utf-8', errors='ignore').strip()
                    if decoded:
                        with self._lock:
                            self._logs.append(decoded)
                            subs = list(self._subscribers)
                        for send_stream in subs:
                            try:
                                send_stream.send_nowait(decoded)
                            except Exception:
                                with self._lock:
                                    if send_stream in self._subscribers:
                                        self._subscribers.remove(send_stream)
                except socket.timeout:
                    pass
                except Exception as e:
                    if not self._stop_event.is_set():
                        logger.warning("Error decoding UDP packet", error=e)
        except Exception as e:
            if not self._stop_event.is_set():
                logger.error("UDP socket error", error=e)
        finally:
            if self._sock:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._stop_event.clear()
        self._sock = self._bind_socket()
        self._thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for send_stream in subs:
            send_stream.close()

    def wait_for_regex(self, pattern: str, timeout_s: float=5.0) -> str:
        import time
        regex = re.compile(pattern)
        q = queue.Queue()

        class _QueueStream:
            def send_nowait(self, item):
                q.put_nowait(item)
            def close(self):
                pass

        stream = _QueueStream()
        with self._lock:
            self._subscribers.append(stream)
        try:
            with self._lock:
                for log in self._logs:
                    if regex.search(log):
                        return log
            t_end = time.perf_counter() + timeout_s
            while True:
                time_left = t_end - time.perf_counter()
                if time_left <= 0:
                    raise TransportTimeoutError(f'Timed out after {timeout_s}s waiting for UDP log matching: {pattern}')
                try:
                    log = q.get(timeout=time_left)
                    if regex.search(log):
                        return log
                except queue.Empty:
                    raise TransportTimeoutError(f'Timed out after {timeout_s}s waiting for UDP log matching: {pattern}')
        finally:
            with self._lock:
                if stream in self._subscribers:
                    self._subscribers.remove(stream)
