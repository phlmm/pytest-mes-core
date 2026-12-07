# src/pytest_mes_core/telemetry/__init__.py

"""
MES Core Telemetry Layer
------------------------
Data routing, serialization, and external database integration.
Guarantees test suites never crash due to network database outages.
"""

# Note: Future exporters (InfluxDB, REST APIs) will be imported here.
# from .influx_exporter import InfluxDbExporter
# from .mes_rest_api import MesRestApiExporter


# ==========================================
# STRICT PUBLIC API BOUNDARY
# ==========================================
# Backward-compat re-export: this module used to define its own dataclass-ABC
# `HardwareManifest`/`ComponentIdentity` pair, shadowing the canonical
# pydantic `HardwareManifest` in `pytest_mes_core.manifest` (the one actually
# used by `plugins/manifest.py` and `state_machine.py`). Nothing in this
# codebase imported the legacy classes, so `telemetry/manifest.py` was
# removed; this re-export keeps `from pytest_mes_core.telemetry import
# HardwareManifest` working for anyone who had it.
from pytest_mes_core.manifest import HardwareManifest

from .base import (
    StationContext,
    TelemetryDeliveryError,
    TelemetryError,
    TelemetryExporter,
    TelemetrySerializationError,
    TestRecord,
)
from .composite import CompositeTelemetryExporter
from .jsonl_exporter import JsonlTelemetryExporter
from .markdown_exporter import DeveloperMarkdownExporter
from .receipt_exporter import OperatorReceiptExporter

__all__ = [
    # Contracts & Data
    "StationContext",
    "TestRecord",
    # Domain Exceptions
    "TelemetryError",
    "TelemetryDeliveryError",
    "TelemetrySerializationError",
    # Active Sinks
    "TelemetryExporter",
    "JsonlTelemetryExporter",
    "OperatorReceiptExporter",
    "DeveloperMarkdownExporter",
    "CompositeTelemetryExporter",
    # Backward-compat
    "HardwareManifest",
]
