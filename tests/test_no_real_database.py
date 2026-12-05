"""Guard: the test suite must never open a real hub database (2026-11-22)."""
from pathlib import Path


def test_default_database_path_is_a_throwaway_during_tests():
    from app.main import default_db_path
    path = default_db_path().resolve()
    real_root = (Path.home() / "Library" / "Application Support" / "PersonalHealthHub").resolve()
    assert real_root not in path.parents, path


def test_module_level_app_uses_the_throwaway_database():
    import app.main as main
    opened = Path(main.app.state.database.path).resolve()
    real_root = (Path.home() / "Library" / "Application Support" / "PersonalHealthHub").resolve()
    assert real_root not in opened.parents, opened
