import pytest

from app import db as dbmod
from tests.live_server import LiveServer


@pytest.fixture(autouse=True)
def fresh_db(tmp_path):
    """Every test gets its own empty database file."""
    dbmod.reset_db_for_tests(str(tmp_path / "test.db"))
    yield


@pytest.fixture(scope="session")
def server():
    """ONE real server for the whole run (the MCP session manager may only be started once per process)."""
    with LiveServer() as s:
        yield s
