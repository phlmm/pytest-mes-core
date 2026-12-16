"""Questions to the station operator, answered on /dev/tty or in the desktop GUI.

GUI protocol: the GUI starts pytest with MES_PROMPT_DIR set. The test prints
`[MES-PROMPT] <id> <question>` to the real stdout, and the GUI writes the answer to
`<MES_PROMPT_DIR>/<id>.answer` (atomically, via rename).
"""

import contextlib
import os
import time
import uuid
from pathlib import Path
from typing import Any, Generator, Optional

PROMPT_DIR_ENV = "MES_PROMPT_DIR"
PROMPT_MARKER = "[MES-PROMPT]"


class OperatorPromptUnavailable(RuntimeError):
    """No terminal and no GUI to ask, or the operator did not answer in time."""


@contextlib.contextmanager
def _uncaptured(config: Optional[Any]) -> Generator[None, None, None]:
    capman = config.pluginmanager.getplugin("capturemanager") if config is not None else None
    if capman is None:
        yield
        return
    with capman.global_and_fixture_disabled():
        yield


def ask_operator(question: str, config: Optional[Any] = None, timeout_s: float = 600.0) -> str:
    """Return the operator's answer to `question`; raise OperatorPromptUnavailable if nobody can answer."""
    single_line = " ".join(question.split())
    prompt_dir = os.environ.get(PROMPT_DIR_ENV)
    if prompt_dir:
        prompt_id = uuid.uuid4().hex
        answer_file = Path(prompt_dir) / f"{prompt_id}.answer"
        with _uncaptured(config):
            print(f"{PROMPT_MARKER} {prompt_id} {single_line}", flush=True)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if answer_file.exists():
                answer = answer_file.read_text(encoding="utf-8").strip()
                answer_file.unlink(missing_ok=True)
                return answer
            time.sleep(0.2)
        raise OperatorPromptUnavailable(f"No operator answer within {timeout_s:.0f}s to: {single_line}")
    try:
        with _uncaptured(config), open("/dev/tty", "r+", encoding="utf-8") as tty:
            tty.write("\n" + "=" * 60 + f"\n>>> {single_line}\n" + "=" * 60 + "\n")
            tty.flush()
            return tty.readline().strip()
    except OSError as e:
        raise OperatorPromptUnavailable(f"No terminal or GUI to ask the operator: {single_line}") from e


def ask_yes_no(question: str, config: Optional[Any] = None, timeout_s: float = 600.0) -> bool:
    return ask_operator(f"{question} [y/N]", config, timeout_s).lower() in ("y", "yes")


def parse_prompt_line(line: str) -> Optional[tuple[str, str]]:
    """Return (prompt_id, question) for a GUI prompt marker line, else None."""
    idx = line.find(PROMPT_MARKER)
    if idx < 0:
        return None
    parts = line[idx + len(PROMPT_MARKER):].strip().split(" ", 1)
    if len(parts) != 2 or len(parts[0]) != 32 or not all(c in "0123456789abcdef" for c in parts[0]):
        return None
    return parts[0], parts[1]


def write_answer(prompt_dir: str, prompt_id: str, answer: str) -> None:
    tmp = Path(prompt_dir) / f"{prompt_id}.tmp"
    tmp.write_text(answer, encoding="utf-8")
    os.replace(tmp, Path(prompt_dir) / f"{prompt_id}.answer")
