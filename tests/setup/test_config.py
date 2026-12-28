"""Settings, and turning old ones into new ones."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from incidentbot import checks
from incidentbot.addons import registry
from incidentbot.configuration.convert import convert, convert_file, leftovers
from incidentbot.configuration.settings import (
    OldConfig,
    Settings,
    UnknownSetting,
    refuse_unknown,
    refuse_v2,
    settings,
)
from tests.addons.samples import SAMPLES

ROOT = Path(__file__).parents[2]

V2 = """
platform: slack
digest_channel: outages
api:
  enabled: true
jobs:
  scrape_for_aging_incidents: {enabled: true, max_age_days: 5}
  update_slack_cache: {interval_minutes: 5}
options:
  timezone: Europe/Berlin
  include_private_channels: true
integrations:
  zoom: {enabled: true, auto_creating_meeting: true}
  pagerduty: {enabled: true}
  phare: {enabled: true, permissions: {groups: [sre]}}
  gitlab:
    enabled: true
    project_id: 42
    auto_create_incident: true
    priorities: [high]
    status_mapping:
      - investigating: "status::investigating"
      - incident_status: resolved
        gitlab_status: close
        gitlab_labels: ["status::resolved"]
      - incident_status: monitoring
        gitlab_status: monitoring
    severity_mapping:
      - sev1: critical
  atlassian:
    confluence:
      {enabled: true, auto_create_postmortem: true, space: ENG, parent: P,
       template_id: 1}
    jira:
      enabled: true
      auto_create_issue: true
      project: OPS
      status_mapping:
        - resolved: Done
        - {incident_status: identified, jira_status: In Progress}
    statuspage: {enabled: true, url: "https://status.example.com"}
"""


@pytest.fixture
def converted():
    return convert(yaml.safe_load(V2))


def test_everything_only_v2_had_is_found():
    assert leftovers(yaml.safe_load(V2)) == [
        "api",
        "integrations",
        "jobs.update_slack_cache",
        "options.include_private_channels",
    ]
    assert leftovers({"options": {"timezone": "UTC"}}) == []
    assert leftovers(None) == []


def test_the_new_config_is_accepted(converted, tmp_path, monkeypatch):
    new, _ = converted
    assert leftovers(new) == []
    assert new["digest_channel"] == "outages"
    assert new["options"] == {"timezone": "Europe/Berlin"}
    for name in new["addons"]:
        for variable, value in SAMPLES[name][1].items():
            monkeypatch.setenv(variable, value)
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(new))
    monkeypatch.setitem(Settings.model_config, "yaml_file", str(file))
    settings = Settings()
    assert settings.jobs.scrape_for_aging_incidents.max_age_days == 5
    loaded = registry.Registry()
    loaded.load(settings.addons)
    assert loaded.problems == {}
    assert set(loaded.addons) == set(new["addons"])


def test_mappings_are_carried_over(converted):
    addons = converted[0]["addons"]
    assert addons["jira"]["status_mapping"] == [
        {"incident_status": "resolved", "jira_status": "Done"},
        {"incident_status": "identified", "jira_status": "In Progress"},
    ]
    assert addons["gitlab"]["status_mapping"] == [
        {
            "incident_status": "investigating",
            "gitlab_labels": ["status::investigating"],
        },
        {
            "incident_status": "resolved",
            "gitlab_labels": ["status::resolved"],
            "gitlab_status": "close",
        },
        {"incident_status": "monitoring"},
    ]
    assert addons["gitlab"]["severity_mapping"] == [
        {"incident_severity": "sev1", "gitlab_severity": "CRITICAL"}
    ]


def test_notes_say_what_changed(converted):
    notes = "\n".join(converted[1])
    for topic in ("API", "SLACK_USER_TOKEN", "private", "'monitoring'", "priorities"):
        assert topic in notes


def test_matrix_tokens_do_not_stay_in_the_config():
    matrix = {"homeserver": "https://matrix.example.com", "access_token": "hidden"}
    new, notes = convert({"platform": "matrix", "matrix": matrix})
    assert new["addons"]["matrix"] == {
        "homeserver": "https://matrix.example.com",
        "enabled": True,
    }
    assert "hidden" not in "".join(notes)


def test_files(tmp_path):
    old, new = tmp_path / "config.yaml", tmp_path / "config.v3.yaml"
    old.write_text(V2)
    assert "Wrote" in convert_file(old, new)[0]
    assert old.read_text() == V2
    assert "addons" in yaml.safe_load(new.read_text())
    with pytest.raises(FileExistsError):
        convert_file(old, new)
    assert "No file was written" in convert_file(new, tmp_path / "again.yaml")[0]


def test_the_sample_config_works(monkeypatch):
    sample = ROOT / "config.yaml.sample"
    refuse_v2(str(sample))
    monkeypatch.setitem(Settings.model_config, "yaml_file", str(sample))
    assert Settings().platform == "slack"


def test_an_old_config_is_refused(tmp_path):
    old = tmp_path / "config.yaml"
    old.write_text(V2)
    with pytest.raises(OldConfig, match="convert-config"):
        refuse_v2(str(old))


def run(*arguments, **env):
    return subprocess.run(
        [sys.executable, "-m", *arguments],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=os.environ | env,
        timeout=60,
    )


def test_an_old_config_stops_the_migration_before_the_database(tmp_path):
    old = tmp_path / "config.yaml"
    old.write_text(V2)
    done = run(
        "alembic", "upgrade", "head", CONFIG_FILE_PATH=str(old), POSTGRES_PORT="1"
    )
    assert done.returncode != 0
    assert "written for Incident Bot v2" in done.stderr


def test_a_misspelled_setting_is_an_error(tmp_path, monkeypatch):
    file = tmp_path / "config.yaml"
    file.write_text("options: {time_zone: UTC}")
    monkeypatch.setitem(Settings.model_config, "yaml_file", str(file))
    with pytest.raises(ValueError, match="time_zone"):
        Settings()


def test_a_password_may_hold_any_character(monkeypatch):
    from sqlalchemy import make_url

    monkeypatch.setenv("POSTGRES_PASSWORD", "p@ss/w:rd%")
    assert make_url(Settings().DATABASE_URI).password == "p@ss/w:rd%"


# ── The command line ──────────────────────────────────────────────────────────


def test_converting_from_the_command_line(tmp_path):
    old = tmp_path / "config.yaml"
    old.write_text(V2)
    # The old config is also the one in use, which must not get in the way.
    done = run("incidentbot", "convert-config", str(old), CONFIG_FILE_PATH=str(old))
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "config.v3.yaml").exists()
    assert run("incidentbot", "convert-config", str(old)).returncode == 1


def test_the_check_names_missing_settings():
    done = run("incidentbot", "check", SLACK_BOT_TOKEN="", SLACK_APP_TOKEN="wrong")
    assert done.returncode == 1
    assert "SLACK_BOT_TOKEN is not set." in done.stdout
    assert "SLACK_APP_TOKEN does not start with xapp-." in done.stdout
    assert "Fix: " in done.stdout
    assert "Traceback" not in done.stdout + done.stderr


def test_the_check_names_a_database_it_cannot_reach():
    done = run("incidentbot", "check", POSTGRES_HOST="127.0.0.1", POSTGRES_PORT="1")
    assert "✓ Settings" in done.stdout
    assert "Could not connect to the database" in done.stdout
    assert "Traceback" not in done.stdout + done.stderr


def test_the_check_survives_settings_that_do_not_load(tmp_path):
    done = run("incidentbot", "check", POSTGRES_PORT="many")
    assert done.returncode == 1
    assert "POSTGRES_PORT" in done.stdout
    assert "Traceback" not in done.stdout + done.stderr


@pytest.mark.parametrize(
    ("line", "hint"),
    [
        ("digest_chanel: ops", "Did you mean digest_channel"),
        ("adons: {}", "Did you mean addons"),
        ("POSTGRES_HOST: db", "go in the environment"),
    ],
)
def test_an_unknown_section_is_an_error(tmp_path, line, hint):
    file = tmp_path / "config.yaml"
    file.write_text(line)
    with pytest.raises(UnknownSetting, match=hint):
        refuse_unknown(str(file))


def test_a_leftover_matrix_section_stays_off_on_slack():
    new, _ = convert({"matrix": {"homeserver": "https://matrix.example.com"}})
    assert new["addons"]["matrix"]["enabled"] is False


def test_the_example_secret_from_v2_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", "change-me-to-a-stable-secret")
    assert any("SECRET_KEY" in p.what and p.stops for p in checks.needed())
