import codecs
import re
import threading
from typing import Generator

# The ultimate regex to strip ALL ANSI / VT100 terminal escape sequences (colors, cursor moves)
ANSI_ESCAPE_REGEX = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')

_MAX_BUFFER_CHARS = 262_144


class UartStreamParser:
    """
    Centralized UART ingest engine.
    Handles fragmented byte chunks, strips ANSI color codes, normalizes line endings,
    and yields perfectly clean strings for the framework to assert against.

    Thread-safe: the RX daemon thread calls ``ingest()`` concurrently with
    consumer threads calling ``extract_lines()`` / ``clear_buffer()`` / ``buffer``.
    All buffer read-modify-write sequences are guarded by ``_lock``.
    """
    def __init__(self) -> None:
        self._buffer = ""
        self._esc_tail = ""
        self._lock = threading.Lock()
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

    def ingest(self, raw_bytes: bytes) -> None:
        """Decode raw bytes incrementally, strip ANSI escapes, and append to the buffer."""
        if not raw_bytes:
            return

        with self._lock:
            decoded = self._decoder.decode(raw_bytes, final=False)
            if decoded:
                chunk = ANSI_ESCAPE_REGEX.sub('', self._esc_tail + decoded)
                esc_idx = chunk.rfind('\x1b')
                if esc_idx != -1 and len(chunk) - esc_idx <= 32:
                    self._esc_tail = chunk[esc_idx:]
                    chunk = chunk[:esc_idx]
                else:
                    self._esc_tail = ""
                if chunk:
                    self._buffer += chunk
                    if len(self._buffer) > _MAX_BUFFER_CHARS:
                        self._buffer = self._buffer[-_MAX_BUFFER_CHARS:]

    @property
    def buffer(self) -> str:
        """Returns the current unbroken string buffer.

        Returns:
            str: The current string buffer contents.
        """
        with self._lock:
            return self._buffer

    def clear_buffer(self) -> None:
        """Purge the internal buffer and reset the incremental UTF-8 decoder."""
        with self._lock:
            self._buffer = ""
            self._esc_tail = ""
            self._decoder.reset()

    def extract_lines(self) -> Generator[str, None, None]:
        """
        Yields complete lines as they arrive, safely removing them from the buffer.
        Leaves partial lines (like a shell prompt) safely in the buffer.

        The buffer split happens atomically under ``_lock``; the lock is NOT
        held while yielding (yielding from inside a lock across a generator's
        suspension points would risk deadlocking a concurrent ``ingest()``).
        """
        with self._lock:
            # Normalize carriage returns
            self._buffer = self._buffer.replace('\r\n', '\n')
            if '\n' in self._buffer:
                complete, self._buffer = self._buffer.rsplit('\n', 1)
                lines = complete.split('\n')
            else:
                lines = []

        for line in lines:
            clean_line = line.strip()
            if clean_line:
                yield clean_line
