"""
Pins what people see in Slack.

Each scenario plays real commands, clicks and modals through the Slack app and
compares every Slack call with a recorded copy. After a deliberate change, run
``UPDATE_GOLDEN=1 pytest tests/test_slack_flows.py`` and review the diff.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.flows.record import SEQUENCE

GOLDEN = Path(__file__).parent / "flows" / "golden"


@pytest.fixture(scope="module")
def recorded() -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "tests.flows.record"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=Path(__file__).parent.parent,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("name", SEQUENCE)
def test_scenario(name: str, recorded: dict):
    path = GOLDEN / f"{name}.json"
    if os.getenv("UPDATE_GOLDEN"):
        path.write_text(json.dumps(recorded[name], indent=1, sort_keys=True) + "\n")
    assert recorded[name] == json.loads(path.read_text())
