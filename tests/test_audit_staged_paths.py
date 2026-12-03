import pytest
from test_audit_machine import _blocker, _turn
from test_machine import TEST_PATH, Checkout, _accept_audit
from test_machine import checkout as checkout
from test_machine_regressions import (
    _change_main,
    _live_run,
    _write_live_config_and_plan,
)

from relay import lifecycle
from relay.amendment import amend_test
from relay.config import RelayConfig
from relay.git_ops import git_checked
from relay.ledger import RoleName
from relay.providers.fake import FakeProvider


def test_audit_retry_reuses_case_renamed_staged_parent(checkout: Checkout) -> None:
    task_dir = checkout.relay_dir / "acceptance/T-1"
    renamed = task_dir / "TESTS"
    if renamed.exists():
        pytest.skip("Requires a case-sensitive checkout")
    checkout.config.retries.fresh_attempts = 2
    checkout.plan.tasks[0].target_files.append("proof.txt")
    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)
    (task_dir / "tests").rename(renamed)
    with (task_dir / TEST_PATH.replace("tests/", "TESTS/", 1)).open("ab") as stream:
        stream.write(b"# Edited by the reviewer\n")
    amend_test(checkout.root, "T-1")

    audit_path = "tests/acceptance/test_proof.py"
    auditor = FakeProvider(
        [
            _turn(
                "write_audit_test",
                {
                    "path": audit_path,
                    "content": "from pathlib import Path\nassert Path('proof.txt').is_file()\n",
                },
            ),
            _turn(
                "submit_verdict",
                {
                    "verdict": "reject",
                    "findings": [_blocker(audit_path, "S-1", "Proof missing")],
                },
            ),
            _accept_audit(),
        ]
    )
    edit, finish = _change_main("after")
    builder = FakeProvider(
        [
            edit,
            finish,
            edit,
            _turn("write_file", {"path": "proof.txt", "content": "proof\n"}),
            finish,
        ]
    )

    def provider(config: RelayConfig, role: RoleName) -> FakeProvider:
        return auditor if role == "auditor" else builder

    stopped = lifecycle.run(checkout.root, provider_factory=provider)

    assert stopped.state == "DONE"
    assert not (task_dir / "tests").exists()
    assert (renamed / "acceptance/test_proof.py").is_file()
    live = _live_run(checkout)
    assert (
        git_checked(live.root, "cat-file", "-t", f"{live.tip}:{audit_path}")
        == b"blob\n"
    )
