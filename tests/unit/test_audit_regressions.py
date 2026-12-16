"""Regression tests that reproduce audit defects before patching src/."""

from __future__ import annotations

import json
import queue
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch

import pytest

from pytest_mes_core.config.base import StateMachineConfig
from pytest_mes_core.config.instruments import KeysightPsuConfig, MicrochipIcpConfig, RigolPsuConfig
from pytest_mes_core.config.protocols import HostMqttConfig, HostSerialConfig, MmioConfig, SshTargetConfig
from pytest_mes_core.events import PromptDetected
from pytest_mes_core.host_adapters.base import HostAdapterError
from pytest_mes_core.host_adapters.microchip import HostPickitAdapter
from pytest_mes_core.mcp.server import board_run, kernel_dmesg, manager
from pytest_mes_core.mcp.station_manager import StationManager
from pytest_mes_core.protocols.rpc.mcu import CobsFramer
from pytest_mes_core.provisioning.block_device import BmapBlockDeviceProvisioner
from pytest_mes_core.provisioning.secure_fetch import SecureAssetFetcher
from pytest_mes_core.state_machine import BootStrategy, DutState, EmbeddedLinuxStateMachine
from pytest_mes_core.telemetry.base import StationContext, TestRecord, _coerce_json_safe
from pytest_mes_core.telemetry.markdown_exporter import DeveloperMarkdownExporter
from pytest_mes_core.telemetry.receipt_exporter import OperatorReceiptExporter
from pytest_mes_core.transports.base import CommandResult, TransportConnectionError, TransportTimeoutError
from pytest_mes_core.transports.mqtt_client import MqttClient
from pytest_mes_core.transports.serial_client import EphemeralSerialClient
from pytest_mes_core.transports.ssh import EphemeralSSHClient


def _make_fsm() -> EmbeddedLinuxStateMachine:
    cfg = StateMachineConfig(
        autoboot_enabled=True,
        os_shell_prompt="~#",
        os_login_prompt="login:",
        bootloader_prompt="=>",
        boot_straps_gpio_map={"sd": {"pin": 1, "val": 1}, "emmc": {"pin": 1, "val": 0}},
    )
    psu = MagicMock()
    psu.measure_current.return_value = 0.0
    serial = MagicMock()
    serial.is_connected = True
    ssh = MagicMock()
    ssh.is_connected = False
    gpio = MagicMock()
    fsm = EmbeddedLinuxStateMachine(psu=psu, serial=serial, ssh=ssh, cfg=cfg, gpio=gpio)
    return fsm


def test_fsm_boot_to_os_applies_medium_strap_change_when_already_in_os() -> None:
    fsm = _make_fsm()
    fsm.context.active_boot_medium = "emmc"
    fsm.machine.set_state(DutState.OS_USERLAND)
    fsm.ssh.is_connected = True
    fsm.ssh.safe_run.return_value = CommandResult(command="echo", stdout="MES_HEARTBEAT", stderr="", exited=0, ok=True, duration_s=0.01)

    called: list[str] = []

    class RecordingStrategy(BootStrategy):
        def cold_boot_to_bootloader(self, f: EmbeddedLinuxStateMachine) -> None:
            called.append("cold_bootloader")

        def cold_boot_to_os(self, f: EmbeddedLinuxStateMachine) -> None:
            called.append("cold_os")

        def resume_bootloader_to_os(self, f: EmbeddedLinuxStateMachine) -> None:
            called.append("resume_os")

    fsm.boot_strategy = RecordingStrategy()
    fsm.boot_to_os(medium="sd")

    assert called == ["cold_os"]
    assert fsm.context.active_boot_medium == "sd"


def test_fsm_event_wait_for_os_shell_preserves_inrush_metric_and_verifies_context() -> None:
    fsm = _make_fsm()
    fsm.boot_metrics["inrush_current_a"] = 1.42
    fsm.event_stream = MagicMock()
    fsm.event_stream.open.side_effect = lambda *_args, **_kwargs: (
        ev for ev in [PromptDetected(elapsed_s=2.5, prompt_type="shell")]
    )
    fsm.event_wait_for_os_shell(flush=False)
    assert fsm.boot_metrics.get("inrush_current_a") == 1.42

    fsm2 = _make_fsm()
    fsm2.machine.set_state(DutState.OS_USERLAND)
    fsm2.ssh.is_connected = True
    fsm2.ssh.safe_run.return_value = CommandResult(command="echo", stdout="MES_HEARTBEAT", stderr="", exited=0, ok=True, duration_s=0.01)
    context_calls: list[bool] = []
    fsm2.register_context_validator(lambda f: context_calls.append(True))
    fsm2.boot_to_os()
    assert context_calls == [True]


def test_serial_preserves_dmesg_output_and_rejects_closed_write_line() -> None:
    cfg = HostSerialConfig(port="/dev/null", baudrate=115200, os_shell_prompt="~#")
    client = EphemeralSerialClient(cfg)
    mock_ser = MagicMock()
    mock_ser.is_open = True
    client.ser = mock_ser

    token = "deadbeef"
    with patch("pytest_mes_core.transports.serial_client.uuid.uuid4", return_value=SimpleNamespace(hex=token)):
        response = (
            f"\n__MES_START_{token}__\n"
            "[    1.234567] Linux version 6.6.0\n"
            "[    2.000000] eth0: link up\n"
            f"__MES_EXIT_{token}__:0\n~# "
        ).encode("utf-8")

        orig_flush = client.flush_buffers
        flush_calls = 0

        def inject_after_ctrl_c() -> None:
            nonlocal flush_calls
            orig_flush()
            flush_calls += 1
            if flush_calls == 2:
                import threading
                import time

                def _push_later() -> None:
                    time.sleep(0.05)
                    for q in list(client._subscribers):
                        q.put_nowait(response)

                threading.Thread(target=_push_later, daemon=True).start()

        client.flush_buffers = inject_after_ctrl_c  # type: ignore[method-assign]
        res = client.safe_run("dmesg | tail -n 5", timeout_s=2.0)

    assert "Linux version 6.6.0" in res.stdout
    assert "eth0: link up" in res.stdout

    client.disconnect()
    with pytest.raises(TransportConnectionError):
        client.write_line("echo hi")


def test_ssh_does_not_disconnect_on_closed_stderr_when_exit_positive_and_pops_prompt() -> None:
    cfg = SshTargetConfig(ip_address="192.0.2.50", user="root")
    with patch("pytest_mes_core.transports.ssh.Connection") as mock_conn_cls:
        mock_conn = MagicMock()
        mock_conn.is_connected = True
        mock_conn_cls.return_value = mock_conn
        client = EphemeralSSHClient(cfg)

    mock_conn.run.return_value = SimpleNamespace(
        stdout="",
        stderr="relay is closed",
        exited=1,
        ok=False,
    )
    res = client.safe_run("check_relay", expected_prompt="=>")
    assert res.exited == 1
    assert "expected_prompt" not in mock_conn.run.call_args.kwargs
    mock_conn.close.assert_not_called()


def test_sensitive_command_not_leaked_in_serial_or_mqtt_exceptions() -> None:
    secret = "SUPER_SECRET_KEY_123"
    s_cfg = HostSerialConfig(port="/dev/null", baudrate=115200, os_shell_prompt="~#")
    serial_client = EphemeralSerialClient(s_cfg)
    mock_ser = MagicMock()
    mock_ser.is_open = True
    serial_client.ser = mock_ser

    with pytest.raises(RuntimeError) as exc_info:
        serial_client.safe_run(f"echo {secret}", timeout_s=0.05, check_exit_code=True, sensitive=True)
    assert secret not in str(exc_info.value)

    m_cfg = HostMqttConfig(broker_ip="127.0.0.1")
    with patch("pytest_mes_core.transports.mqtt_client.mqtt.Client") as mock_mqtt_cls:
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        publish_info = MagicMock(rc=0)
        publish_info.is_published.return_value = True
        mock_mqtt.publish.return_value = publish_info
        mock_mqtt_cls.return_value = mock_mqtt
        mqtt_client = MqttClient(m_cfg)
        mqtt_client._connected_event.set()

    with pytest.raises(TransportTimeoutError) as mqtt_exc:
        mqtt_client.safe_run(secret, timeout_s=0.05, sensitive=True)
    assert secret not in str(mqtt_exc.value)


def test_cobs_roundtrip_and_mqtt_wait_for_event_non_dict_json() -> None:
    payload = b"abc\x00def"
    encoded = CobsFramer.encode(payload)
    assert CobsFramer.decode(encoded) == payload

    m_cfg = HostMqttConfig(broker_ip="127.0.0.1")
    with patch("pytest_mes_core.transports.mqtt_client.mqtt.Client") as mock_mqtt_cls:
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt_cls.return_value = mock_mqtt
        client = MqttClient(m_cfg)

    q: queue.Queue[bytes] = queue.Queue()
    q.put(b"[1, 2, 3]")
    q.put(b'{"eventCode": "READY"}')
    with patch.object(client, "subscribe", return_value=q), patch.object(client, "unsubscribe"):
        ev = client.wait_for_event("READY", timeout_s=0.5)
    assert ev["eventCode"] == "READY"


def test_config_models_and_pickit_auto_without_probe() -> None:
    rigol = RigolPsuConfig(vendor="rigol", ip_address="192.0.2.1", default_voltage=12.0, default_current=3.0)
    keysight = KeysightPsuConfig(vendor="keysight", visa_resource="TCPIP0::192.0.2.2::INSTR", default_voltage=24.0, default_current=2.0)
    assert rigol.default_voltage == 12.0
    assert rigol.default_current == 3.0
    assert keysight.default_voltage == 24.0
    assert keysight.default_current == 2.0

    sm_cfg = StateMachineConfig(target_voltage=12.0)
    assert sm_cfg.target_voltage == 12.0

    mmio_64 = MmioConfig(address_hex="0x30350400", data_width=64)
    assert int(mmio_64.bit_mask_hex, 16) == 0xFFFFFFFFFFFFFFFF

    icp = MicrochipIcpConfig(device="PIC18F26Q10", tool_serial="auto", firmware_path="/tmp/fw.hex")
    assert icp.extra_flags == ["-W3.3"]

    with patch("pytest_mes_core.host_adapters.microchip.detect_microchip_probes", return_value=[]):
        with pytest.raises(HostAdapterError):
            HostPickitAdapter(tool_serial="auto", auto_detect=True)


def test_mcp_board_run_nonzero_kernel_dmesg_regex_and_disconnect_sd_mux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))  # SD-Mux hardware lock files stay out of /tmp/mes_locks
    manager._stations.clear()
    try:
        mock_t = MagicMock()
        mock_t.is_connected = True
        mock_t.safe_run.side_effect = lambda cmd, **kw: (
            (_ for _ in ()).throw(RuntimeError("Command failed"))
            if kw.get("check_exit_code")
            else CommandResult(command=cmd, stdout="", stderr="not found", exited=1, ok=False, duration_s=0.05)
        )
        manager._stations["st_mcp"] = {"config": MagicMock(), "transport": mock_t}
        res = board_run("st_mcp", "grep missing /etc/hosts", check_exit_code=True)
        assert res["ok"] is False
        assert res["exit_code"] == 1

        mock_t.safe_run.reset_mock()
        mock_t.safe_run.side_effect = None
        mock_t.safe_run.return_value = CommandResult(command="dmesg", stdout="panic", stderr="", exited=0, ok=True, duration_s=0.05)
        kernel_dmesg("st_mcp", filter_pattern="panic|oops", lines=10)
        sent_cmd = mock_t.safe_run.call_args.args[0]
        assert "grep -iE" in sent_cmd

        mgr = StationManager()
        mock_mux = MagicMock()
        mgr._stations["st_mux"] = {"sd_mux": mock_mux}
        mgr.disconnect("st_mux")
        mock_mux._set_mux_state.assert_called_with("dut")
    finally:
        manager._stations.clear()


def test_telemetry_coercion_sanitizes_keys_nan_filenames_and_outcome(tmp_path: Path) -> None:
    coerced = _coerce_json_safe({(1, 2): float("nan"), "inf": float("inf")})
    dumped = json.dumps(coerced, allow_nan=False)
    assert "nan" in dumped.lower()

    rec = TestRecord(test_name="test_x", passed=True)
    assert rec.outcome == "passed"

    ctx = StationContext(jig_id="JIG1", operator_id="OP/1", dut_serial="REV1/0042")
    md_exp = DeveloperMarkdownExporter(base_log_dir=tmp_path)
    md_exp.start_session(ctx)
    md_exp.emit_record(rec)
    md_exp.end_session(ctx)

    txt_exp = OperatorReceiptExporter(base_log_dir=tmp_path)
    txt_exp.start_session(ctx)
    txt_exp.emit_record(rec)
    txt_exp.end_session(ctx)


def test_bmap_no_sdaa_prefix_collision_and_secure_fetch_query_url(tmp_path: Path) -> None:
    prov = BmapBlockDeviceProvisioner("/dev/sda")
    fake_mounts = "/dev/sdaa1 / ext4 rw 0 0\n"
    with (
        patch("os.path.exists", return_value=True),
        patch("os.stat", return_value=SimpleNamespace(st_mode=stat.S_IFBLK | 0o600)),
        patch("os.path.realpath", return_value="/dev/sda"),
        patch("builtins.open", mock_open(read_data=fake_mounts)),
        patch("pathlib.Path.exists", return_value=False),
    ):
        prov._pre_flight_safety_check()

    url = "https://example.com/artifacts/firmware.bin?X-Amz-Signature=" + ("a" * 300)
    with patch.object(SecureAssetFetcher, "fetch_and_verify", side_effect=lambda url, expected_sha256, dest: dest) as mock_fv:
        dest = SecureAssetFetcher.resolve_payload(url, expected_sha256="0" * 64)
        assert mock_fv.called
        assert dest.name == "firmware.bin"
