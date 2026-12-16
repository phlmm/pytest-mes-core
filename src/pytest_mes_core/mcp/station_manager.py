"""Station session manager for MCP server."""

from __future__ import annotations

import glob
import subprocess
import threading
import time
import tomllib
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

import structlog

logger = structlog.get_logger("mes_core.mcp.station_manager")


class StationManager:
    """Manages test station sessions for the MCP server.

    Loads station_env.toml configurations and instantiates the full
    FSM, failover transports, instruments, and kernel watchdog.
    """

    def __init__(self) -> None:
        self._stations: Dict[str, Dict[str, Any]] = {}
        self._call_locks: Dict[str, threading.RLock] = {}
        self._busy: Dict[str, tuple[str, float]] = {}
        self._guard = threading.Lock()

    @contextmanager
    def station_call(self, station_id: str, tool: str, wait_s: float) -> Iterator[None]:
        """Run one tool at a time per station: the SDK runs each call on its own worker thread.

        Re-entrant, so a tool may call another tool on the same station.
        """
        with self._guard:
            lock = self._call_locks.setdefault(station_id, threading.RLock())
        if not lock.acquire(timeout=wait_s):
            running, since = self._busy.get(station_id, ("another tool", time.monotonic()))
            raise RuntimeError(
                f"Station '{station_id}' is busy running {running} for {time.monotonic() - since:.0f}s. "
                "Retry when it has finished."
            )
        outer = station_id not in self._busy
        if outer:
            self._busy[station_id] = (tool, time.monotonic())
        try:
            yield
        finally:
            if outer:
                self._busy.pop(station_id, None)
            lock.release()

    def connect(
        self,
        station_id: str,
        config_path: Path,
        mock_transport: Optional[Any] = None,
        image_mode: Optional[str] = None,
        os_password: Optional[str] = None,
    ) -> dict[str, Any]:
        """Load configuration and initialize a test station session.

        Args:
            station_id: Unique identifier for the station session.
            config_path: Path to the station_env.toml file.
            mock_transport: Optional mock transport for simulation/testing.
            image_mode: Optional [image_profiles.<mode>] profile name to apply.
            os_password: Optional root password override for release profiles.

        Returns:
            dict containing connection status and initialized hardware details.
        """
        if station_id in self._stations:
            return {"error": f"Station '{station_id}' is already connected"}

        config_path = Path(config_path)
        if not config_path.exists():
            return {"error": f"Config file not found: {config_path}"}

        locks = ExitStack()
        try:
            from pytest_mes_core.config import StationEnvironment

            with open(config_path, "rb") as f:
                data = tomllib.load(f)
            config = StationEnvironment.model_validate(data)
            if image_mode:
                from pytest_mes_core.plugins.core_config import apply_image_profile

                apply_image_profile(
                    config,
                    image_mode=image_mode,
                    cli_os_password=os_password or None,
                )

            serial = None
            ssh = None
            transport = None

            if mock_transport is None:
                self._lock_bench(config, locks)
            if mock_transport is not None:
                transport = mock_transport
            else:
                # Initialize Transports
                from pytest_mes_core.transports.failover import FailoverTransport
                from pytest_mes_core.transports.serial_client import EphemeralSerialClient
                from pytest_mes_core.transports.ssh import EphemeralSSHClient

                if "debug_port" in config.host_serial and config.host_serial["debug_port"].enabled:
                    serial = EphemeralSerialClient(config.host_serial["debug_port"])
                    try:
                        serial.connect()
                    except Exception as e:
                        logger.warning("Serial debug port connection deferred or failed", error=str(e))
                elif config.host_serial:
                    first_serial = next((s for s in config.host_serial.values() if s.enabled), None)
                    if first_serial:
                        serial = EphemeralSerialClient(first_serial)
                        try:
                            serial.connect()
                        except Exception as e:
                            logger.warning("Serial connection deferred or failed", error=str(e))

                ssh_connected = False
                ssh_cfg = config.ssh_targets.get("primary")
                if ssh_cfg is None or not ssh_cfg.enabled:
                    ssh_cfg = next((c for c in config.ssh_targets.values() if c.enabled), None)
                if ssh_cfg and ssh_cfg.enabled:
                    ssh = EphemeralSSHClient(ssh_cfg)
                    if config.state_machine and config.state_machine.enabled:
                        logger.info("Deferring SSH connect while state_machine owns boot transition")
                    else:
                        try:
                            ssh.connect()
                            ssh_connected = True
                        except Exception:
                            logger.warning("SSH target offline, will rely on serial fallback")

                if ssh and serial:
                    transport = FailoverTransport(primary=ssh, fallback=serial)
                    # Start in failover mode when SSH is offline at connect time.
                    if not ssh_connected:
                        transport.is_failed_over = True
                    transport._start_recovery_thread()
                elif ssh:
                    transport = ssh
                elif serial:
                    transport = serial

            swd = self._init_swd(config)
            if transport is None and swd is None:
                locks.close()
                return {"error": "No enabled serial, SSH, or SWD transport configured in station environment"}

            # Initialize PSU if configured
            psu = self._init_psu(config)

            # Initialize FSM
            fsm = None
            if config.state_machine and config.state_machine.enabled:
                if serial is None:
                    self._cleanup_partial(psu=psu, transport=transport, ssh=ssh, serial=serial, swd=swd)
                    locks.close()
                    return {"error": "State machine requires an enabled host_serial transport"}
                from pytest_mes_core.state_machine import EmbeddedLinuxStateMachine

                boot_profiler_cfg = next(
                    (bp for bp in config.boot_profilers.values() if bp.enabled), None
                )
                fsm = EmbeddedLinuxStateMachine(
                    psu=psu,
                    serial=serial,
                    ssh=ssh,
                    cfg=config.state_machine,
                    boot_profiler_cfg=boot_profiler_cfg,
                )

            # Initialize SD-Muxes & wire SdMuxRecoveryStrategy if recovery_gpio is configured
            sd_muxes: Dict[str, Any] = {}
            for mux_key, mux_cfg in config.usb_sd_mux.items():
                if mux_cfg.enabled:
                    try:
                        from pytest_mes_core.host_adapters.sd_mux import HostUsbSdMuxAdapter

                        sd_muxes[mux_key] = HostUsbSdMuxAdapter(mux_cfg)
                    except Exception as e:
                        logger.warning("Failed to initialize SD-Mux adapter", key=mux_key, error=str(e))
            sd_mux = sd_muxes.get("factory_media") or next(iter(sd_muxes.values()), None)
            if fsm is not None and sd_mux is not None and sd_mux.cfg.recovery_gpio is not None:
                try:
                    from pytest_mes_core.host_adapters.sd_mux import SdMuxRecoveryStrategy

                    fsm.recovery_strategy = SdMuxRecoveryStrategy(sd_mux, latch_time_s=5.0)
                    logger.info("SdMuxRecoveryStrategy injected into FSM", gpio=sd_mux.cfg.recovery_gpio)
                except Exception as e:
                    logger.warning("Failed to wire SdMuxRecoveryStrategy", error=str(e))

            # Reuse the serial client watchdog so we do not spawn a duplicate thread.
            watchdog = getattr(serial, "watchdog", None) if serial is not None else None
            if watchdog is not None:
                try:
                    watchdog.start()
                except Exception as e:
                    logger.warning("Failed to start UART watchdog thread", error=str(e))

            self._stations[station_id] = {
                "config": config,
                "config_path": config_path,
                "image_mode": image_mode or None,
                "fsm": fsm,
                "transport": transport,
                "serial": serial,
                "ssh": ssh,
                "psu": psu,
                "swd": swd,
                "sd_mux": sd_mux,
                "sd_muxes": sd_muxes,
                "watchdog": watchdog,
                "locks": locks,
            }

            state_name = "UNKNOWN"
            if fsm is not None:
                state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)

            transport_type = type(transport).__name__ if transport is not None else type(swd).__name__
            logger.info("Station connected", station_id=station_id, state=state_name)
            return {
                "station_id": station_id,
                "state": state_name,
                "image_mode": image_mode or None,
                "transport_type": transport_type,
                "has_fsm": fsm is not None,
                "has_psu": psu is not None,
                "has_swd": swd is not None,
                "has_watchdog": watchdog is not None,
            }

        except Exception as e:
            self._cleanup_partial(
                psu=locals().get("psu"),
                transport=locals().get("transport"),
                ssh=locals().get("ssh"),
                serial=locals().get("serial"),
                swd=locals().get("swd"),
            )
            locks.close()
            logger.exception("Failed to connect station", station_id=station_id, error=str(e))
            return {"error": str(e)}

    @staticmethod
    def _lock_bench(config: Any, locks: ExitStack) -> None:
        """Hold the bench's serial ports and SSH hosts until disconnect.

        Another MCP server, or a second station_id on the same bench, would otherwise power-cycle
        and drive the board underneath this session. Fails at once instead of queueing.
        """
        from pytest_mes_core.host_adapters.mutex import HostMutexTimeoutError, hardware_mutex

        resources = sorted(
            {f"bench_serial_{c.port}" for c in config.host_serial.values() if c.enabled}
            | {f"bench_ssh_{c.ip_address}" for c in config.ssh_targets.values() if c.enabled}
        )
        for name in resources:
            try:
                locks.enter_context(hardware_mutex(name, timeout_s=0))
            except HostMutexTimeoutError as e:
                locks.close()
                holder = str(e).rsplit("held by ", 1)[-1].rstrip(".")
                raise RuntimeError(
                    f"Bench busy: {name.split('_', 2)[2]} is held by {holder}. "
                    "Disconnect that session or stop that process first."
                ) from e

    def _init_swd(self, config: Any) -> Any:
        """Initialize MCU SWD/JTAG transport from enabled target config."""
        try:
            for cfg in config.probe_rs_targets.values():
                if cfg.enabled:
                    from pytest_mes_core.transports.probe_rs_client import ProbeRsTransport

                    return ProbeRsTransport(cfg)
            for cfg in config.pyocd_targets.values():
                if cfg.enabled:
                    from pytest_mes_core.transports.pyocd_client import PyOcdTransport

                    return PyOcdTransport(cfg)
            for cfg in config.jtag_targets.values():
                if cfg.enabled:
                    from pytest_mes_core.provisioning.jtag import OpenOcdRpcProvisioner

                    return OpenOcdRpcProvisioner(rpc_port=cfg.rpc_port)
        except Exception as e:
            logger.warning("SWD initialization failed", error=str(e))
        return None

    @staticmethod
    def _cleanup_partial(
        psu: Any = None,
        transport: Any = None,
        ssh: Any = None,
        serial: Any = None,
        swd: Any = None,
    ) -> None:
        if psu is not None:
            for fn_name in ("disable_output", "close"):
                fn = getattr(psu, fn_name, None)
                if fn is not None:
                    try:
                        fn()
                    except Exception:
                        pass
        for client in (transport, ssh, serial, swd):
            if client is not None and hasattr(client, "disconnect"):
                try:
                    client.disconnect()
                except Exception:
                    pass

    def _init_psu(self, config: Any) -> Any:
        """Initialize power supply from config.psu_hardware.

        Raises if a required PSU fails, so connect() reports it instead of a station without power control.
        """
        if not config.psu_hardware or not config.psu_hardware.enabled:
            return None
        psu: Any = None
        try:
            if config.psu_hardware.vendor == "fnirsi":
                from pytest_mes_core.instruments.fnirsi_dps150 import DPS150

                psu = DPS150(
                    port=config.psu_hardware.serial_port,
                    baud=config.psu_hardware.baudrate,
                )
                psu.connect()
                if getattr(config.psu_hardware, "ovp_limit", None) is not None:
                    psu.set_ovp(config.psu_hardware.ovp_limit)
                if getattr(config.psu_hardware, "ocp_limit", None) is not None:
                    psu.set_ocp(config.psu_hardware.ocp_limit)
                if getattr(config.psu_hardware, "default_voltage", None) is not None:
                    psu.set_voltage(config.psu_hardware.default_voltage)
                    psu.default_voltage = config.psu_hardware.default_voltage
                if getattr(config.psu_hardware, "default_current", None) is not None:
                    psu.set_current(config.psu_hardware.default_current)
                    psu.default_current = config.psu_hardware.default_current
                return psu
            else:
                from pytest_mes_core.instruments.power_supplies import ScpiPowerSupply

                psu = ScpiPowerSupply(config.psu_hardware)
                psu.connect()
                if getattr(config.psu_hardware, "default_voltage", None) is not None:
                    psu.default_voltage = config.psu_hardware.default_voltage
                if getattr(config.psu_hardware, "default_current", None) is not None:
                    psu.default_current = config.psu_hardware.default_current
                return psu
        except Exception as e:
            if psu is not None and hasattr(psu, "close"):
                try:
                    psu.close()
                except Exception:
                    pass
            if getattr(config.psu_hardware, "required", True):
                raise
            logger.warning("PSU initialization failed", error=str(e))
            return None

    def disconnect(self, station_id: str) -> dict[str, Any]:
        """Disconnect and tear down station resources safely."""
        station = self._stations.pop(station_id, None)
        if not station:
            return {"error": f"Station '{station_id}' not found"}

        try:
            if station.get("watchdog"):
                try:
                    station["watchdog"].stop()
                except Exception:
                    pass

            if station.get("psu"):
                try:
                    station["psu"].disable_output()
                except Exception:
                    pass
                if hasattr(station["psu"], "close"):
                    try:
                        station["psu"].close()
                    except Exception:
                        pass

            mux_seen: set[int] = set()
            mux_list = list((station.get("sd_muxes") or {}).values())
            if station.get("sd_mux") is not None:
                mux_list.append(station["sd_mux"])
            for mux in mux_list:
                if mux is not None and id(mux) not in mux_seen:
                    mux_seen.add(id(mux))
                    try:
                        from pytest_mes_core.host_adapters.mutex import hardware_mutex

                        # Same lock as HostUsbSdMuxAdapter.__enter__: wait out any pytest image write first.
                        with hardware_mutex(f"sdmux_{mux.cfg.serial_id}", timeout_s=mux.mutex_timeout_s):
                            mux._set_mux_state("dut")
                    except Exception as e:
                        logger.warning("sd_mux_restore_to_dut_failed", error=str(e))

            swd = station.get("swd")
            if swd is not None and hasattr(swd, "disconnect"):
                try:
                    swd.disconnect()
                except Exception:
                    pass

            transport = station.get("transport")
            if transport and transport not in (station.get("ssh"), station.get("serial")):
                try:
                    transport.disconnect()
                except Exception:
                    pass

            for key in ["ssh", "serial"]:
                client = station.get(key)
                if client:
                    try:
                        client.disconnect()
                    except Exception:
                        pass

            return {"success": True, "station_id": station_id}
        except Exception as e:
            return {"error": str(e)}
        finally:
            locks = station.get("locks")
            if locks is not None:
                locks.close()

    def disconnect_all(self) -> None:
        """Safely power off and disconnect all active stations on server shutdown."""
        for station_id in list(self._stations.keys()):
            try:
                self.disconnect(station_id)
            except Exception:
                pass

    def get_station(self, station_id: str) -> Dict[str, Any]:
        """Get station dictionary or raise ValueError if not connected."""
        station = self._stations.get(station_id)
        if not station:
            raise ValueError(
                f"Station '{station_id}' is not connected. "
                "Call station_connect(station_id, config_path) first."
            )
        return station

    def list_stations(self) -> list[dict[str, Any]]:
        """List active station identifiers and current states."""
        res = []
        for sid, s in self._stations.items():
            fsm = s.get("fsm")
            state_name = "NO_FSM"
            if fsm is not None:
                state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)

            res.append(
                {
                    "station_id": sid,
                    "state": state_name,
                    "image_mode": s.get("image_mode"),
                    "transport": type(s["transport"]).__name__ if s.get("transport") else "NONE",
                    "has_psu": s.get("psu") is not None,
                }
            )
        return res

    def get_status(self, station_id: str) -> dict[str, Any]:
        """Query comprehensive status for a station."""
        s = self.get_station(station_id)
        fsm = s.get("fsm")
        state_name = "NO_FSM"
        if fsm is not None:
            state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)

        status = {
            "station_id": station_id,
            "state": state_name,
            "image_mode": s.get("image_mode"),
            "transport_type": type(s["transport"]).__name__ if s.get("transport") else "NONE",
            "serial_connected": s["serial"].is_connected if s.get("serial") else False,
            "ssh_connected": s["ssh"].is_connected if s.get("ssh") else False,
            "has_psu": s.get("psu") is not None,
            "has_swd": s.get("swd") is not None,
        }

        psu = s.get("psu")
        if psu and hasattr(psu, "measure_voltage"):
            try:
                status["psu_voltage_v"] = psu.measure_voltage()
                status["psu_current_a"] = psu.measure_current()
            except Exception:
                pass

        wd = s.get("watchdog")
        if wd:
            status["watchdog_panicked"] = wd.is_panicked()

        return status

    def discover(self) -> dict[str, Any]:
        """Scan system for serial ports and recovery mode USB devices."""
        serial_ports = sorted(
            glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*") + glob.glob("/dev/serial/by-id/*")
        )
        usb_devices = []
        try:
            result = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5)
            for line in result.stdout.splitlines():
                if any(vid in line for vid in ["0451:6165", "1fc9:", "15a2:", "1b67:"]):
                    usb_devices.append({"line": line.strip(), "type": "recovery_mode"})
        except Exception:
            pass

        return {
            "serial_ports": serial_ports,
            "recovery_devices": usb_devices,
        }
