"""What every add-on has to do. A new one only needs an entry in samples.py."""

import os
import subprocess
import sys

import pytest
import requests

from incidentbot.addons import base, registry
from incidentbot.addons.base import Addon
from incidentbot.core import commands as c
from incidentbot.core.errors import Invalid
from incidentbot.core.service import execute
from tests.addons.samples import SAMPLES
from tests.chat.conftest import load
from tests.core.conftest import ALICE

# Set up by the platform it speaks for, so it has events and secrets of its own.
ADDONS = sorted(SAMPLES)


def test_every_addon_is_covered():
    assert set(SAMPLES) == set(registry.MODULES)


def test_an_addon_that_is_off_loads_nothing():
    script = f"""
import sys
from incidentbot.addons import registry
loaded = registry.start({{name: {{"enabled": False}} for name in {ADDONS!r}}})
assert not loaded.addons and not loaded.problems
own = {{m for m in sys.modules if m.startswith("incidentbot.addons.")}}
print(sorted(own - {{"incidentbot.addons.base", "incidentbot.addons.registry"}}))
print([m for m in ("atlassian", "gitlab", "pagerduty", "nio", "mcp") if m in sys.modules])
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=os.environ | {"CONFIG_FILE_PATH": "/nonexistent"},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["[]", "[]"]


def test_a_misspelled_addon_is_reported():
    loaded = registry.Registry()
    loaded.load({"jirra": {"enabled": True}})
    assert "no add-on called jirra" in loaded.problems["jirra"][0].what


@pytest.fixture(params=ADDONS)
def name(request) -> str:
    return request.param


@pytest.fixture
def addon(name, turn_on) -> Addon:
    section, env = SAMPLES[name]
    return turn_on({name: section}, env).addons[name]


def test_it_says_which_secrets_are_missing(name, monkeypatch):
    section, env = SAMPLES[name]
    for variable in env:
        monkeypatch.delenv(variable, raising=False)
    loaded = registry.Registry()
    loaded.load({name: section | {"enabled": True}})
    assert name not in loaded.addons
    problems = loaded.problems[name]
    assert all(p.stops and p.fix for p in problems)
    said = " ".join(p.what for p in problems)
    assert [v for v in env if v not in said] == []


def test_a_misspelled_setting_is_reported(name, monkeypatch):
    section, env = SAMPLES[name]
    for variable, value in env.items():
        monkeypatch.setenv(variable, value)
    loaded = registry.Registry()
    loaded.load({name: section | {"enabled": True, "colour": "red"}})
    assert "colour" in loaded.problems[name][0].what
    assert name not in loaded.addons


def test_the_check_explains_a_broken_connection(name, addon, requests_mock):
    if name in {"matrix", "webhooks"}:
        pytest.skip("checked by the platform, or has nothing to ask")
    problems = addon.check()
    assert problems
    assert all(p.what and p.fix and not p.stops for p in problems)
    assert "test" not in " ".join(p.what for p in problems).split()  # no secrets


def test_it_handles_every_event_it_asks_for(addon):
    if type(addon).handle is not Addon.handle:
        pytest.skip("handles them all alike")
    for event in addon.events:
        assert hasattr(addon, "on_" + event.replace(".", "_"))
    if addon.writes_postmortems:
        assert hasattr(addon, "on_postmortem_requested")
    if addon.syncs_postmortems:
        assert hasattr(addon, "on_postmortem_sync_requested")


def test_its_forms_can_be_described_without_calling_out(addon):
    for action in addon.actions():
        fields = addon.fields(action)
        assert len({f.name for f in fields}) == len(fields)
        with pytest.raises(Invalid):
            addon.check_params(action, {"no_such_field": "x"})


def test_the_incident_is_saved_when_the_service_is_down(
    addon, open_incident, requests_mock
):
    incident = open_incident()
    assert incident.channel_id
    execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    after = load(incident.id)
    assert (after.severity, after.status) == ("sev1", "resolved")
    assert after.resolved_at


def test_a_missing_package_is_explained(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError("No module named 'atlassian'", name="atlassian")

    monkeypatch.setattr(registry, "import_module", missing)
    loaded = registry.Registry()
    loaded.load({"jira": {"enabled": True}})
    (problem,) = loaded.problems["jira"]
    assert "atlassian" in problem.what and "--all-extras" in problem.fix
    assert problem.stops


def test_a_reset_connection_may_have_worked():
    lost = requests.ConnectionError("aborted")
    lost.__context__ = ConnectionResetError(54, "reset")
    with pytest.raises(TimeoutError), base.calling("Jira", creates=True):
        raise lost
