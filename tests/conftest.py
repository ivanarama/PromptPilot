import os
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile

import pytest

# Configure the test process before importing db/config: fixtures run too late
# to stop config._load_dotenv from reading the operator's permanent settings.
_TEST_HOME = tempfile.TemporaryDirectory(prefix="promptpilot-pytest-home-")
os.environ["HOME"] = _TEST_HOME.name
os.environ["USERPROFILE"] = _TEST_HOME.name
os.environ["PP_DATA_DIR"] = str(Path(_TEST_HOME.name) / ".promptpilot")
os.environ["PP_CODEX_APP_SERVER"] = "0"  # Never attach tests to the operator's live dialogs.

from promptpilot import db


@pytest.fixture(scope="session", autouse=True)
def isolated_user_home():
    yield
    _TEST_HOME.cleanup()


@pytest.fixture(scope="session")
def empty_db_template(tmp_path_factory):
    """Initialize the production schema in a private, closed test database."""
    directory = tmp_path_factory.mktemp("schema")
    path = directory / "promptpilot.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db, "DB_DIR", directory)
        patch.setattr(db, "DB_PATH", path)
        db.init_db()
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    return path


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch, empty_db_template):
    """Give this test its own SQLite file, journal, and writer locks."""
    monkeypatch.setattr(db, "DB_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "promptpilot.db")
    shutil.copyfile(empty_db_template, db.DB_PATH)
    return db
