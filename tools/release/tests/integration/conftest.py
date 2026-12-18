from pathlib import Path

import pytest
from git_repo import Repo


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    """A repository on main whose first commit ships core/app.py."""
    return Repo(tmp_path)
