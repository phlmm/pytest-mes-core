# src/pytest_mes_core/host_adapters/__init__.py

"""
MES Core Host Adapters Layer
----------------------------
Manages physical hardware attached to the Host PC / Test Jig.
Enforces Zero-Leakage teardown and jig-level fault isolation.
"""

from .base import BaseHostAdapter, HostAdapterError, HostHardwareDisconnectError, HostResourceBusyError
from .diagnostics import ResourceDiagnostics
from .hid_scanner import HeadlessBarcodeScanner, HidScannerTimeoutError
from .host_can_bus import HostCanAdapter
from .microchip import HostPickitAdapter
from .mutex import HostMutexTimeoutError, hardware_mutex
from .openocd import HostOpenOcdError, OpenOcdDaemonAdapter
from .peripheral_serial import HostPeripheralSerialAdapter, HostSerialError
from .peripheral_serial import HostPeripheralSerialAdapter as HostSerialAdapter
from .safety import EStopWatchdog

__all__ = [
    # Contracts & Exceptions
    "BaseHostAdapter",
    "HostAdapterError",
    "HostResourceBusyError",
    "HostHardwareDisconnectError",
    "HostMutexTimeoutError",
    "HidScannerTimeoutError",
    "HostSerialError",

    # IPC
    "hardware_mutex",

    # Physical Adapters
    "HostCanAdapter",
    "HeadlessBarcodeScanner",
    "HostSerialAdapter",
    "HostPeripheralSerialAdapter",
    "EStopWatchdog",

    # JTAG
    "OpenOcdDaemonAdapter", "HostOpenOcdError",
    "HostPickitAdapter",

    # Diagnostics
    "ResourceDiagnostics"
]
