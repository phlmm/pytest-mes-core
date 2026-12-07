"""Re-export MockTransport for backward compatibility with test imports."""

from pytest_mes_core.transports.mock import MockTransport

__all__ = ["MockTransport"]
