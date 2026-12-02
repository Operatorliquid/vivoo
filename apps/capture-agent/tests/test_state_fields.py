import re
from pathlib import Path

from local.state import AgentState

SOURCES = [Path(__file__).resolve().parents[1] / "src" / name for name in ("runtime/agent.py", "local/server.py")]


def test_every_state_key_the_runtime_writes_is_declared() -> None:
    known = set(AgentState.__dataclass_fields__)
    written: set[str] = set()
    for source in SOURCES:
        for block in re.findall(r"state\.update\((.*?)\)\n", source.read_text(encoding="utf-8"), re.S):
            written |= set(re.findall(r"([a-z_]+)=", block))
    assert written - known == set()
