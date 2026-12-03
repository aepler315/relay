import os
import subprocess
import sys
from pathlib import Path

import pytest

from relay.state.lock import RepoLockedError, repo_lock

TRY_LOCK = """
import sys
from pathlib import Path
from relay.state.lock import RepoLockedError, repo_lock

try:
    with repo_lock(Path(sys.argv[1])):
        print('acquired')
except RepoLockedError as exc:
    print(exc, file=sys.stderr)
    sys.exit(2)
"""


def test_repo_lock_contends_across_processes_and_survives_release(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / ".relay" / "relay.lock"
    command = [sys.executable, "-c", TRY_LOCK, str(tmp_path)]
    with repo_lock(tmp_path) as lock:
        assert not os.get_inheritable(lock.fileno())
        assert lock.tell() == 0
        blocked = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert blocked.returncode == 2
        assert str(lock_path) in blocked.stderr
        lock.seek(12)

    assert lock_path.is_file()
    obtained = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert obtained.returncode == 0, obtained.stderr
    assert obtained.stdout.strip() == "acquired"


def test_repo_lock_releases_on_exception(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="operation failed"):
        with repo_lock(tmp_path):
            raise RuntimeError("operation failed")

    with repo_lock(tmp_path):
        with pytest.raises(RepoLockedError):
            with repo_lock(tmp_path):
                pytest.fail("second writer acquired the lock")


def test_repo_lock_refuses_linked_metadata_directory(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        (checkout / ".relay").symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")

    with pytest.raises(ValueError, match="lock directory"):
        with repo_lock(checkout):
            pytest.fail("acquired a lock outside the checkout")

    assert not (elsewhere / "relay.lock").exists()
