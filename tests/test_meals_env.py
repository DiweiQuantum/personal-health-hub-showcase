"""The scheduled jobs that build from the meal journal are told where it is, and say whether they can read it."""
import plistlib
from pathlib import Path

from app.cli import refresh_extras

DEPLOY = Path(__file__).parents[1] / "deploy" / "launchd"


def env(name):
    return plistlib.loads((DEPLOY / f"com.example.personal-health-hub.{name}.plist").read_bytes())["EnvironmentVariables"]


def test_plists_name_the_same_meal_journal():
    paths = {env(n)["PERSONAL_HEALTH_HUB_MEALS"] for n in ("hub-refresh-extras", "hub-weekly-review")}
    assert len(paths) == 1 and paths.pop().endswith("nutrition-journal/data/meals.jsonl")


def test_the_job_reports_whether_the_journal_is_readable(tmp_path, monkeypatch):
    monkeypatch.delenv("PERSONAL_HEALTH_HUB_MEALS", raising=False)
    assert refresh_extras.meals_state() in ("unset", "readable")
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_MEALS", str(tmp_path / "none.jsonl"))
    assert refresh_extras.meals_state().startswith("unreadable") or refresh_extras.meals_state() == "unset"
    (tmp_path / "meals.jsonl").write_text("{}\n")
    monkeypatch.setenv("PERSONAL_HEALTH_HUB_MEALS", str(tmp_path / "meals.jsonl"))
    assert refresh_extras.meals_state() == "readable"
