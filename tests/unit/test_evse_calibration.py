import base64
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from pytest_mes_core.config import I2cEepromConfig
from pytest_mes_core.transports.base import CommandResult

EVSE_PROJECT_DIR = Path(__file__).resolve().parents[2] / "projects" / "evse-board-pytest"


def _load_test_08():
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")
    spec = importlib.util.spec_from_file_location("evse_test_08_cal", EVSE_PROJECT_DIR / "test_08_calibration.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _valid_cal_dict(**overrides) -> dict:
    base = {
        "CP_ZerroU": 1.614,
        "CP_MultiplierU": 9.262,
        "EVCT_Uref": 2.497,
        "EVCT_Rb": 10.6,
        "EVCT1_Ra": 2007.0,
        "EVCT1_Rm": 119.5,
        "EVCT1_Ku": 16.09,
        "EVCT2_Ra": 2004.0,
        "EVCT2_Rm": 119.6,
        "EVCT2_Ku": 16.17,
        "HVMEAS_KUhv": 8.094,
        "HVMEAS_KUr": 5946.0,
        "HVMEAS_Vos": -1.9,
    }
    base.update(overrides)
    return base


def test_calibration_schema_enforces_daemon_invariants():
    mod = _load_test_08()
    valid = mod.CalibrationSchema(**_valid_cal_dict())
    assert valid.HVMEAS_Vos == -1.9

    bad_cases = [
        {"CP_ZerroU": 0.0},
        {"CP_ZerroU": -1.0},
        {"CP_MultiplierU": 0.0},
        {"HVMEAS_KUhv": 0.0},
        {"HVMEAS_KUr": -2.0},
        {"EVCT_Uref": 0.0},
        {"EVCT_Rb": 0.0},
        {"CP_ZerroU": "nan"},
        {"HVMEAS_Vos": "inf"},
    ]
    for override in bad_cases:
        with pytest.raises(ValidationError):
            mod.CalibrationSchema(**_valid_cal_dict(**override))


def test_find_calibration_file_anchored_and_zero_padded(tmp_path):
    mod = _load_test_08()
    rel_dir = tmp_path / "DCCC" / "R1.1"
    rel_dir.mkdir(parents=True)

    (rel_dir / "SN_006_CalibrationValues.txt").write_text(
        "# This is for S/N - 006\n# This is for S/N - 006\n[CalibrationValues]\nCP_ZerroU = 1.607\n",
        encoding="utf-8",
    )
    (rel_dir / "SN_0060_CalibrationValues.txt").write_text(
        "# This is for S/N - 0060\n[CalibrationValues]\nCP_ZerroU = 1.620\n",
        encoding="utf-8",
    )
    (rel_dir / "SN_007_CalibrationValues.txt").write_text(
        "# This is for S/N - 007\n[CalibrationValues]\nCP_ZerroU = 1.614\n",
        encoding="utf-8",
    )

    path_006, content_006 = mod.find_calibration_file_in_dir(str(tmp_path), "006")
    assert Path(path_006).name == "SN_006_CalibrationValues.txt"
    assert "1.607" in content_006

    path_7, content_7 = mod.find_calibration_file_in_dir(str(tmp_path), "7")
    assert Path(path_7).name == "SN_007_CalibrationValues.txt"
    assert "1.614" in content_7


def test_parse_nvmem_cal_dump():
    mod = _load_test_08()
    banner = (
        "========================================================================\n"
        "  evse-nvmem-tool      1.0.0\n"
        "========================================================================\n"
        "Serial : TORADEX-2501-0000-BADC0DE00001\n"
        "Slot   : 0\n"
        "Calibrations:\n"
        "  CP_ZerroU       (ID  1): 1.614000\n"
        "  CP_MultiplierU  (ID  2): 9.262000\n"
        "  EVCT_Uref       (ID  3): 2.497000\n"
        "  EVCT_Rb         (ID  4): 10.600000\n"
        "  EVCT1_Ku        (ID  5): 16.090000\n"
        "  EVCT1_Ra        (ID  6): 2007.000000\n"
        "  EVCT1_Rm        (ID  7): 119.500000\n"
        "  EVCT2_Ku        (ID  8): 16.170000\n"
        "  EVCT2_Ra        (ID  9): 2004.000000\n"
        "  EVCT2_Rm        (ID 10): 119.600000\n"
        "  HVMEAS_KUhv     (ID 11): 8.094000\n"
        "  HVMEAS_KUr      (ID 12): 5946.000000\n"
        "  HVMEAS_Vos      (ID 13): -1.900000\n"
    )
    parsed = mod.parse_nvmem_cal_dump(banner)
    assert len(parsed) == 13
    assert parsed["CP_ZerroU"] == pytest.approx(1.614)
    assert parsed["HVMEAS_Vos"] == pytest.approx(-1.9)


def test_apply_calibration_values_updates_inis_and_nvmem_and_restarts_services(monkeypatch):
    mod = _load_test_08()

    cal_txt = "\n".join(
        [
            "# This is for S/N - 007",
            "[CalibrationValues]",
            "CP_ZerroU = 1.614",
            "CP_MultiplierU = 9.262",
            "EVCT_Uref = 2.497",
            "EVCT_Rb = 10.6",
            "EVCT1_Ku = 16.09",
            "EVCT1_Ra = 2007",
            "EVCT1_Rm = 119.5",
            "EVCT2_Ku = 16.17",
            "EVCT2_Ra = 2004",
            "EVCT2_Rm = 119.6",
            "HVMEAS_KUhv = 8.094",
            "HVMEAS_KUr = 5946",
            "HVMEAS_Vos = -1.9 # Unit: Millivolts (mV)",
            "",
        ]
    )

    git_invocations = []

    def _fake_git_run(cmd, check=False, env=None, capture_output=True, text=True):
        git_invocations.append((cmd, env))
        target_dir = Path(cmd[-1])
        cal_dir = target_dir / "DCCC" / "R1.1"
        cal_dir.mkdir(parents=True, exist_ok=True)
        (cal_dir / "SN_007_CalibrationValues.txt").write_text(cal_txt, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _fake_git_run)

    class _FakeCalTransport:
        def __init__(self, mismatch_dump: bool = False) -> None:
            self.mismatch_dump = mismatch_dump
            self.command_history: list[str] = []
            self.b64_buffers: dict[str, str] = {}
            self.files: dict[str, str] = {
                "/data/var/SECC_DC_Server/SECC_DC_Server.ini": (
                    "[STATION]\n"
                    "NvmemPath = /dev/evse-eeprom\n"
                    "[CalibrationValues]\n"
                    "CP_ZerroU = 1.607\n"
                    "HVMEAS_Vos = 1.9 # Unit: Millivolts (mV) - Can be negative\n"
                ),
                "/usr/share/SECC_PCB_Test/SECC_PCB_Test.ini": (
                    "[STATION]\n"
                    "NvmemPath = /dev/evse-eeprom\n"
                    "[CalibrationValues]\n"
                    "CP_ZerroU = 1.607\n"
                ),
                "/data/var/EVSE_Service/EVSE_Service.ini": "[General]\nHW_SN_CARRIER = 000\n",
            }
            self.nvmem_cals: dict[str, float] = {}

        def safe_run(self, cmd: str, timeout_s: float = 30.0, check_exit_code: bool = False, **kwargs):
            self.command_history.append(cmd)
            if cmd.startswith("cat "):
                path = cmd.split()[1]
                if path in self.files:
                    return CommandResult(cmd, self.files[path], "", 0, True, 0.01)
                return CommandResult(cmd, "", "No such file", 1, False, 0.01)
            if cmd.startswith("mkdir -p "):
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("rm -f "):
                for token in cmd.split()[2:]:
                    self.b64_buffers.pop(token, None)
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("printf '%s' '"):
                chunk = cmd.split("printf '%s' '", 1)[1].split("' >> ", 1)[0]
                b64_path = cmd.rsplit(" >> ", 1)[1].strip()
                self.b64_buffers[b64_path] = self.b64_buffers.get(b64_path, "") + chunk
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("base64 -d "):
                b64_path = cmd.split()[2]
                mv_part = cmd.split("mv ", 1)[1].split(" && ", 1)[0]
                _, target_path = mv_part.split()
                decoded = base64.b64decode(self.b64_buffers[b64_path]).decode("utf-8")
                self.files[target_path] = decoded
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if " cal load " in cmd:
                ini_path = cmd.split(" cal load ", 1)[1].split()[0]
                parser = mod._new_ini_parser()
                parser.read_string(self.files[ini_path])
                for k, v in parser["CalibrationValues"].items():
                    if k != "HW_SN":
                        self.nvmem_cals[k] = float(v)
                return CommandResult(
                    cmd,
                    "========================================================================\n"
                    f"Successfully loaded {len(self.nvmem_cals)} calibrations from {ini_path}\n",
                    "",
                    0,
                    True,
                    0.01,
                )
            if " validate" in cmd:
                return CommandResult(cmd, "Valid      : yes\nActive slot: 0\n", "", 0, True, 0.01)
            if " cal dump" in cmd:
                lines = [
                    "========================================================================",
                    "  evse-nvmem-tool 1.0.0",
                    "========================================================================",
                    "Calibrations:",
                ]
                for idx, (k, v) in enumerate(self.nvmem_cals.items(), start=1):
                    out_v = 9.999 if (self.mismatch_dump and k == "CP_ZerroU") else v
                    lines.append(f"  {k:<15} (ID {idx:2d}): {out_v:.6f}")
                return CommandResult(cmd, "\n".join(lines) + "\n", "", 0, True, 0.01)
            if cmd.startswith("systemctl try-restart "):
                return CommandResult(cmd, "", "", 0, True, 0.01)
            return CommandResult(cmd, "", "unexpected", 1, False, 0.01)

    mes_env = SimpleNamespace(
        i2c_eeprom={
            "carrier": I2cEepromConfig(
                enabled=True,
                bus=1,
                address="0x50",
                dut_device="/sys/bus/i2c/devices/1-0050/eeprom",
            )
        }
    )

    options = {
        "--hw-sn": "7",
        "--calibration-git-user": None,
        "--calibration-git-ignore-ssl": False,
        "--calibration-git-token": None,
        "--calibration-client-cert": None,
        "--calibration-client-key": None,
        "verbose": 0,
    }
    request = SimpleNamespace(
        config=SimpleNamespace(
            getoption=lambda name, default=None: options.get(name, default),
            _mes_bom=SimpleNamespace(git_auth=None),
            _metadata={},
            _mes_telemetry_sink=SimpleNamespace(context=SimpleNamespace(dut_manifest={})),
        )
    )
    mes_record = SimpleNamespace(metrics={})
    capfd = SimpleNamespace(disabled=lambda: SimpleNamespace(__enter__=lambda s: None, __exit__=lambda *a: False))

    transport = _FakeCalTransport()
    mod.test_apply_calibration_values(
        mes_env=mes_env,
        dut_transport=transport,
        mes_record=mes_record,
        request=request,
        capfd=capfd,
    )

    assert git_invocations
    clone_cmd, clone_env = git_invocations[0]
    assert clone_cmd[-2] == "git@jirasrv.int.daisytechbg.com:stations/dc/calibrationvalues.git"
    assert clone_env["GIT_TERMINAL_PROMPT"] == "0"

    pcb_ini = transport.files["/data/var/SECC_PCB_Test/SECC_PCB_Test.ini"]
    assert "[STATION]" in pcb_ini
    assert "NvmemPath = /dev/evse-eeprom" in pcb_ini
    assert "CP_ZerroU= 1.614" in pcb_ini

    secc_ini = transport.files["/data/var/SECC_DC_Server/SECC_DC_Server.ini"]
    assert "HVMEAS_Vos= -1.9" in secc_ini

    assert any(
        "evse-nvmem-tool --path /sys/bus/i2c/devices/1-0050/eeprom cal load /data/var/SECC_DC_Server/SECC_DC_Server.ini"
        in c
        for c in transport.command_history
    )
    dump_idx = next(i for i, c in enumerate(transport.command_history) if " cal dump" in c)
    restart_idx = next(
        i for i, c in enumerate(transport.command_history) if "systemctl try-restart secc-dc-server.service" in c
    )
    assert restart_idx > dump_idx
    assert mes_record.metrics["calib_HVMEAS_Vos"] == pytest.approx(-1.9)

    bad_transport = _FakeCalTransport(mismatch_dump=True)
    with pytest.raises(AssertionError, match="NVMEM mismatch"):
        mod.test_apply_calibration_values(
            mes_env=mes_env,
            dut_transport=bad_transport,
            mes_record=SimpleNamespace(metrics={}),
            request=request,
            capfd=capfd,
        )
