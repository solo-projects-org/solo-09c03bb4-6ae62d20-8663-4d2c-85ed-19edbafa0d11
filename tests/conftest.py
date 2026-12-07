import os

import pytest


@pytest.fixture
def db_file(tmp_path):
    path = tmp_path / "archive-test.db"
    os.environ["ARCHIVE_DB"] = str(path)
    return path


@pytest.fixture
def client(db_file):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
