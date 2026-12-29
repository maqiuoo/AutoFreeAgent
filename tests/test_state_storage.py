import os
import stat

import pytest

from autofreeagent.state_storage import prepare_database_file


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes are not portable")
def test_state_database_file_is_created_and_tightened_to_owner_only(tmp_path):
    database = tmp_path / "nested" / "state.sqlite3"

    prepare_database_file(str(database))
    assert stat.S_IMODE(database.stat().st_mode) == 0o600

    database.chmod(0o644)
    prepare_database_file(str(database))
    assert stat.S_IMODE(database.stat().st_mode) == 0o600


def test_memory_database_needs_no_filesystem_setup():
    prepare_database_file(":memory:")
