import threading
import time

import pytest

from pytest_mes_core.utils import operator_prompt as op


def test_gui_prompt_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(op.PROMPT_DIR_ENV, str(tmp_path))
    answers: list[bool] = []
    worker = threading.Thread(target=lambda: answers.append(op.ask_yes_no("Are BOTH LEDs ON?", timeout_s=5.0)))
    worker.start()
    deadline = time.monotonic() + 5.0
    parsed = None
    while parsed is None and time.monotonic() < deadline:
        parsed = op.parse_prompt_line(capsys.readouterr().out)
        time.sleep(0.05)
    assert parsed is not None and parsed[1] == "Are BOTH LEDs ON? [y/N]"
    op.write_answer(str(tmp_path), parsed[0], "y")
    worker.join(timeout=5.0)
    assert answers == [True]
    assert not list(tmp_path.iterdir())


def test_gui_prompt_times_out_without_answer(tmp_path, monkeypatch):
    monkeypatch.setenv(op.PROMPT_DIR_ENV, str(tmp_path))
    with pytest.raises(op.OperatorPromptUnavailable, match="No operator answer"):
        op.ask_operator("Anyone?", timeout_s=0.3)


def test_no_tty_and_no_gui_is_unavailable(monkeypatch):
    monkeypatch.delenv(op.PROMPT_DIR_ENV, raising=False)
    real_open = open

    def no_tty(file, *a, **kw):
        if str(file) == "/dev/tty":
            raise OSError("No such device or address")
        return real_open(file, *a, **kw)

    monkeypatch.setattr("builtins.open", no_tty)
    with pytest.raises(op.OperatorPromptUnavailable, match="No terminal or GUI"):
        op.ask_yes_no("LED on?")


@pytest.mark.parametrize("line", ["plain log line", "[MES-PROMPT] notanid question", "[MES-PROMPT] " + "a" * 32])
def test_parse_prompt_line_rejects_non_prompts(line):
    assert op.parse_prompt_line(line) is None
