"""
Hardware Transports Plugin

This module manages the physical connections to the Device Under Test (DUT).
It provisions Power Supplies, Serial TTYs, and SSH sockets, wrapping them in
robust failover mechanisms. This ensures tests can communicate with the hardware
regardless of whether it is sitting at a U-Boot prompt or a fully booted Linux OS.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Generator, Optional

import pytest
import structlog

from pytest_mes_core.config import StationEnvironment
from pytest_mes_core.instruments.power_supplies import ScpiPowerSupply
from pytest_mes_core.transports import (
    EphemeralSerialClient,
    EphemeralSSHClient,
    FailoverTransport,
    TransportConnectionError,
    TransportTimeoutError,
)

logger = structlog.get_logger('mes_core.hardware')

@pytest.fixture(scope='session')
def psu_hardware(request: pytest.FixtureRequest, mes_env: StationEnvironment) -> Generator[Optional[Any], None, None]:
    """
    Initializes and manages the Programmable Power Supply (PSU) for the jig.

    This fixture reads the SCPI configuration from the TOML environment. If a PSU
    is defined and enabled, it connects via TCP/RS232, yields the instrument for
    the State Machine to control, and guarantees the connection is closed during teardown.

    Returns:
        Generator[Optional[ScpiPowerSupply], None, None]: The PSU controller, or None if disabled.

    Example:
        def test_sleep_current_draw(psu_hardware, dut_transport):
            if not psu_hardware:
                pytest.skip("Test requires a physical PSU to measure current.")

            dut_transport.safe_run("rtcwake -m mem -s 10")
            current_amps = psu_hardware.measure_current()
            assert current_amps < 0.050, "Sleep current exceeds 50mA limit!"
    """
    if request.config.getoption('--mock-hardware'):
        yield None
        return
    if not mes_env.psu_hardware or not mes_env.psu_hardware.enabled:
        yield None
        return
    if mes_env.psu_hardware.vendor == "fnirsi":
        from pytest_mes_core.instruments.fnirsi_dps150 import DPS150
        psu: Any = DPS150(port=mes_env.psu_hardware.serial_port, baud=mes_env.psu_hardware.baudrate)
    else:
        psu = ScpiPowerSupply(mes_env.psu_hardware)
    psu.connect()
    try:
        if mes_env.psu_hardware.vendor == "fnirsi":
            if getattr(mes_env.psu_hardware, 'ovp_limit', None) is not None:
                psu.set_ovp(mes_env.psu_hardware.ovp_limit)
            if getattr(mes_env.psu_hardware, 'ocp_limit', None) is not None:
                psu.set_ocp(mes_env.psu_hardware.ocp_limit)
            if getattr(mes_env.psu_hardware, 'default_voltage', None) is not None:
                psu.set_voltage(mes_env.psu_hardware.default_voltage)
                psu.default_voltage = mes_env.psu_hardware.default_voltage
            if getattr(mes_env.psu_hardware, 'default_current', None) is not None:
                psu.set_current(mes_env.psu_hardware.default_current)
                psu.default_current = mes_env.psu_hardware.default_current
        else:
            if getattr(mes_env.psu_hardware, 'default_voltage', None) is not None:
                psu.default_voltage = mes_env.psu_hardware.default_voltage
            if getattr(mes_env.psu_hardware, 'default_current', None) is not None:
                psu.default_current = mes_env.psu_hardware.default_current

        if getattr(mes_env.psu_hardware, 'enable_data_logging', False):
            if hasattr(psu, 'start_data_logger'):
                psu.start_data_logger()
        yield psu
    finally:
        if getattr(mes_env.psu_hardware, 'enable_data_logging', False):
            if hasattr(psu, 'download_data_log'):
                spool_dir = getattr(request.config, '_mes_telemetry_spool_dir', None)
                target_dir = getattr(request.config, '_mes_telemetry_target_dir', None)
                if spool_dir:
                    psu.download_data_log(spool_dir / 'instrument_logs')
                elif target_dir:
                    psu.download_data_log(target_dir / 'instrument_logs')
                else:
                    psu.download_data_log(Path('artifacts/evse_telemetry/instrument_logs'))
        hold_on_fail = bool(request.config.getoption('--hold-on-fail', default=False))
        any_failed = bool(getattr(request.config, '_mes_any_failed', False))
        if hold_on_fail and any_failed:
            logger.warning('hold_on_fail_active_skipping_psu_power_off')
            if hasattr(psu, 'detach'):
                try:
                    psu.detach()
                except Exception as e:
                    logger.warning('psu_detach_failed_on_teardown', error=str(e))
        else:
            try:
                psu.disable_output()
            except Exception as e:
                logger.warning('psu_disable_output_failed_on_teardown', error=str(e))
            try:
                psu.close()
            except Exception as e:
                logger.warning('psu_close_failed_on_teardown', error=str(e))

@pytest.fixture(scope='session')
def ssh_client(request: pytest.FixtureRequest, mes_env: StationEnvironment) -> Optional[EphemeralSSHClient]:
    """
    Initializes the high-speed Ethernet/SSH transport client.

    Returns:
        Optional[EphemeralSSHClient]: The SSH client configured with the DUT's IP, or None.
    """
    if request.config.getoption('--mock-hardware'):
        return None
    if 'primary' in mes_env.ssh_targets and mes_env.ssh_targets['primary'].enabled:
        return EphemeralSSHClient(mes_env.ssh_targets['primary'])
    return None

@pytest.fixture(scope='session')
def serial_client(request: pytest.FixtureRequest, mes_env: StationEnvironment) -> Optional[EphemeralSerialClient]:
    """
    Initializes the low-level UART/Serial transport client.

    Returns:
        Optional[EphemeralSerialClient]: The Serial client configured with the debug COM port, or None.
    """
    if request.config.getoption('--mock-hardware'):
        return None
    if 'debug_port' in mes_env.host_serial and mes_env.host_serial['debug_port'].enabled:
        return EphemeralSerialClient(mes_env.host_serial['debug_port'])
    return None

@pytest.fixture(scope='session')
def dut_transport(request: pytest.FixtureRequest, mes_env: StationEnvironment, ssh_client: Optional[EphemeralSSHClient], serial_client: Optional[EphemeralSerialClient]) -> Generator[Any, None, None]:
    """
    The Master Hardware Transport Abstraction.

    This is the primary fixture test engineers should use to interact with the board.
    It wraps both the SSH and Serial clients into a 'FailoverTransport'.

    If the board is in OS_USERLAND, the FailoverTransport routes commands over high-speed SSH.
    If the network stack crashes or the board is sitting in the Bootloader, it seamlessly
    routes the commands over the raw UART byte-stream using the exact same API.

    Returns:
        Generator[FailoverTransport | EphemeralSSHClient | EphemeralSerialClient, None, None]:
        The active transport mechanism.

    Example:
        def test_read_temperature(dut_transport):
            # The engineer doesn't care if this goes over SSH or Serial.
            # safe_run handles the routing and exit-code validation automatically.
            res = dut_transport.safe_run("cat /sys/class/thermal/thermal_zone0/temp", check_exit_code=True)
            temp_c = int(res.stdout.strip()) / 1000.0
            assert temp_c < 85.0
    """
    if request.config.getoption('--mock-hardware'):
        logger.warning('=' * 60)
        logger.warning('[WARNING] --mock-hardware ENABLED. Bypassing physical connections!')
        logger.warning('=' * 60)
        from pytest_mes_core.transports.mock import MockTransport
        transport: Any = MockTransport()
        transport.connect()
        setattr(request.config, '_mes_dut_transport', transport)
        try:
            yield transport
        finally:
            setattr(request.config, '_mes_dut_transport', None)
            transport.disconnect()
        return
    if ssh_client and serial_client:
        transport = FailoverTransport(primary=ssh_client, fallback=serial_client)
    elif ssh_client:
        transport = ssh_client
    elif serial_client:
        transport = serial_client
    else:
        pytest.skip('No enabled transport targets found in the TOML configuration.')
        return
    fsm_active = hasattr(mes_env, 'state_machine') and mes_env.state_machine and mes_env.state_machine.enabled
    if not fsm_active:
        try:
            transport.connect()
            logger.info('[Fixture] DUT Transport Matrix connected successfully (Legacy Mode).')
        except (TransportConnectionError, TransportTimeoutError) as e:
            logger.warning('dut_transport_offline_during_setup_reason_e', e=e)
        except Exception as e:
            logger.error('unexpected_transport_failure_e', e=e)
    else:
        logger.info('[Fixture] FSM is active. Deferring Transport socket binding to State Machine.')
        if isinstance(transport, FailoverTransport):
            transport.is_failed_over = not bool(ssh_client and ssh_client.is_connected)
            transport._start_recovery_thread()
    setattr(request.config, '_mes_dut_transport', transport)
    try:
        yield transport
    finally:
        setattr(request.config, '_mes_dut_transport', None)
        transport.disconnect()

def _is_port_open(ip: str, port: int) -> bool:
    """Check whether *ip*:*port* accepts TCP connections."""
    probe_ip = '127.0.0.1' if ip in ('0.0.0.0', 'localhost') else ip
    try:
        with socket.create_connection((probe_ip, port), timeout=0.1):
            return True
    except OSError:
        return False

def _write_secure_temp_file(path: str, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(content)

def _mosquitto_broker_cmd(cfg: Any) -> tuple[list[str], str]:
    """Build the mosquitto argv + write its conf file. Returns (argv, conf_path)."""
    conf_path = f"/tmp/mes_mosquitto_{os.getpid()}.conf"
    _write_secure_temp_file(conf_path, f"listener {cfg.port} 0.0.0.0\nallow_anonymous true\n")
    return (["mosquitto", "-c", conf_path], conf_path)


def _amqtt_broker_cmd(cfg: Any, amqtt_bin: str) -> tuple[list[str], str]:
    """Build the amqtt argv + write its conf file. Returns (argv, conf_path)."""
    conf_path = f"/tmp/mes_amqtt_{os.getpid()}.yml"
    _write_secure_temp_file(
        conf_path,
        f"listeners:\n  default:\n    type: tcp\n    bind: 0.0.0.0:{cfg.port}\n"
        "sys_interval: 0\n"
        "auth:\n  allow-anonymous: true\n  plugins:\n    - auth.anonymous\n",
    )
    return ([amqtt_bin, "-c", conf_path], conf_path)


@pytest.fixture(scope='session', autouse=True)
def embedded_mqtt_broker(mes_env: StationEnvironment) -> Generator[Optional[subprocess.Popen[bytes]], None, None]:
    """Spins up an embedded broker if configured, local, enabled, and port is free."""
    if not mes_env.host_mqtt or "primary" not in mes_env.host_mqtt:
        yield None
        return

    cfg = mes_env.host_mqtt["primary"]
    if not getattr(cfg, "enabled", True):
        yield None
        return
    if cfg.broker_ip not in ("127.0.0.1", "localhost", "169.254.5.50"):
        yield None
        return

    if _is_port_open(cfg.broker_ip, cfg.port):
        yield None
        return

    conf_path: Optional[str] = None
    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        try:
            # --- Preference: mosquitto ---
            argv, conf_path = _mosquitto_broker_cmd(cfg)
            proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.info("Started embedded mosquitto broker.")
        except FileNotFoundError:
            if conf_path and os.path.exists(conf_path):
                os.unlink(conf_path)
                conf_path = None
            amqtt_bin = os.path.join(sys.prefix, "bin", "amqtt")
            if os.path.exists(amqtt_bin):
                # --- Fallback: amqtt ---
                argv, conf_path = _amqtt_broker_cmd(cfg, amqtt_bin)
                proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                logger.info("Started embedded amqtt broker.")
            else:
                logger.warning("Neither 'mosquitto' nor 'amqtt' found. Skipping embedded broker.")
                yield None
                return
    except Exception as e:
        logger.warning(f"Failed to start embedded broker: {e}")
        if conf_path and os.path.exists(conf_path):
            try:
                os.unlink(conf_path)
            except OSError:
                pass
        yield None
        return

    try:
        for _ in range(20):
            if proc.poll() is not None:
                logger.warning('embedded_mqtt_broker_exited_early', returncode=proc.returncode)
                break
            if _is_port_open(cfg.broker_ip, cfg.port):
                break
            time.sleep(0.1)
        yield proc
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
        if conf_path and os.path.exists(conf_path):
            try:
                os.unlink(conf_path)
            except OSError:
                pass
