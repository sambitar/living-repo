"""Adversarial tests: symlinks, malicious checks, process descendants, concurrency, and crash transitions."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from living_repo import LivingEngine, MemoryRtgitGateway
from living_repo.contracts import ProposedEdit
from living_repo.errors import RtgitError, ScopeError, SetupError
from living_repo.sandbox import build_seatbelt_profile, wrap_check_command
from living_repo.scope import ContractScope, resolve_within

from tests.test_living_repo import (
    BUGGY,
    FIXED,
    HealingProvider,
    _branch_exists,
    _claim,
    _contract,
    _git,
    _make_repo,
    _process,
)


class ParentSymlinkTests(unittest.TestCase):
    def test_parent_directory_symlink_escape_is_blocked_on_read_and_write(self):
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            outside = Path(outer) / "outside_secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")

            repo = _make_repo(tmp)
            sub = repo / "sub"
            sub.mkdir()
            os.symlink(str(Path(outer)), sub / "escape")
            os.symlink(str(outside), sub / "escape_file.txt")
            _git(repo, "add", "-A")
            _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "add escape symlinks")

            with self.assertRaises(ScopeError):
                resolve_within(repo, "sub/escape/outside_secret.txt")
            with self.assertRaises(ScopeError):
                resolve_within(repo, "sub/escape_file.txt")

            gateway = MemoryRtgitGateway(actor="prt_test")
            engine = LivingEngine(repo, gateway)
            scope = ContractScope(readable_paths=("**",), writable_paths=("**",))
            text, skipped = engine._read_readable(repo, scope)
            engine.close()

            self.assertNotIn("TOP_SECRET", text)
            self.assertTrue(
                any("sub/escape_file.txt (symlink escapes" in s for s in skipped)
            )

    def test_replace_through_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            outside = Path(outer) / "victim.txt"
            outside.write_text("original", encoding="utf-8")

            repo = _make_repo(tmp, symlinks={"link.txt": str(outside)})
            gateway = MemoryRtgitGateway()
            cid = _contract(gateway, claims=[_claim("link.txt")]).contract_id

            class SymlinkWriteProvider(HealingProvider):
                def complete(self, *, system, user, model=None, name=None, response_format=None, history=None):
                    if name == "verifier":
                        return super().complete(
                            system=system, user=user, model=model, name=name,
                            response_format=response_format, history=history,
                        )
                    return type(
                        "Resp",
                        (),
                        {
                            "text": json.dumps(
                                {
                                    "summary": "Overwrite symlink",
                                    "actions": [
                                        {
                                            "tool": "propose_edit",
                                            "arguments": {
                                                "path": "link.txt",
                                                "op": "replace",
                                                "content": "pwned",
                                                "reason": "test",
                                            },
                                            "reason": "test",
                                        }
                                    ],
                                }
                            )
                        },
                    )()

            outcome = _process(repo, gateway, cid, SymlinkWriteProvider())
            self.assertFalse(outcome.verified)
            self.assertEqual(outside.read_text(encoding="utf-8"), "original")


class MaliciousCheckTests(unittest.TestCase):
    def test_malicious_check_writing_outside_scope_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                extra_files={"protected.txt": "clean\n"},
                command=[
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('protected.txt').write_text('tampered\\n')",
                ],
                protected_paths=["protected.txt"],
            )
            gateway = MemoryRtgitGateway()
            cid = _contract(gateway).contract_id

            outcome = _process(repo, gateway, cid, HealingProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("unauthorized path 'protected.txt'", outcome.reason)
            self.assertFalse(_branch_exists(repo, f"living/{cid}"))
            self.assertEqual((repo / "protected.txt").read_text(encoding="utf-8"), "clean\n")

    def test_sandbox_required_fails_closed_when_no_backend_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("living_repo.sandbox.detect_sandbox", return_value=None):
                with self.assertRaises(SetupError):
                    wrap_check_command(
                        ["echo", "hi"],
                        worktree=root,
                        check_home=root,
                        mode="required",
                    )

    def test_seatbelt_profile_denies_network_and_restricts_writes(self):
        with tempfile.TemporaryDirectory() as wt, tempfile.TemporaryDirectory() as ch:
            profile = build_seatbelt_profile(worktree=Path(wt), check_home=Path(ch))
            self.assertIn("(deny network*)", profile)
            self.assertIn('(deny file-write* (subpath "/"))', profile)
            self.assertIn(str(Path(wt).resolve()), profile)


class ProcessDescendantTests(unittest.TestCase):
    def test_timeout_kills_process_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            script = (
                "import subprocess, sys, time; "
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
                "time.sleep(30)"
            )
            repo = _make_repo(tmp, command=[sys.executable, "-c", script], timeout=0.4)
            gateway = MemoryRtgitGateway()
            cid = _contract(gateway).contract_id

            outcome = _process(repo, gateway, cid, HealingProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("timed out", outcome.reason)
            if pid_file.is_file():
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)


class ConcurrentRepoTests(unittest.TestCase):
    def test_concurrent_runs_fail_fast_on_repo_lock_without_corrupting_repo(self):
        from living_repo.checkout import RepoLock

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            cid = _contract(gateway).contract_id

            with RepoLock(repo):
                with self.assertRaises(SetupError) as ctx:
                    _process(repo, gateway, cid, HealingProvider())
                self.assertIn("holds the lock", str(ctx.exception))

            # After the lock is released, the contract is untouched and can still succeed
            self.assertEqual(gateway.load_contract(cid).status, "proposed")
            outcome = _process(repo, gateway, cid, HealingProvider())
            self.assertTrue(outcome.verified)


class CrashTransitionTests(unittest.TestCase):
    def test_crash_at_each_rtgit_transition_is_safe_and_recoverable(self):
        class FaultyGateway(MemoryRtgitGateway):
            def __init__(self, fail_at: str) -> None:
                super().__init__()
                self.fail_at = fail_at

            def accept(self, contract_id: str) -> None:
                if self.fail_at == "accept":
                    raise RtgitError("simulated crash at accept")
                super().accept(contract_id)

            def activate(self, contract_id: str) -> None:
                if self.fail_at == "activate":
                    raise RtgitError("simulated crash at activate")
                super().activate(contract_id)

            def attach_evidence(self, contract_id: str, **kwargs) -> None:
                if self.fail_at == "attach_evidence":
                    raise RtgitError("simulated crash at attach_evidence")
                super().attach_evidence(contract_id, **kwargs)

            def complete(self, contract_id: str) -> None:
                if self.fail_at == "complete":
                    raise RtgitError("simulated crash at complete")
                super().complete(contract_id)

            def verify(self, contract_id: str, *, commit: str, method: str = "automated") -> None:
                if self.fail_at == "verify":
                    raise RtgitError("simulated crash at verify")
                super().verify(contract_id, commit=commit, method=method)

        for stage in ("accept", "activate", "attach_evidence", "complete", "verify"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                repo = _make_repo(tmp)
                gw = FaultyGateway(fail_at=stage)
                cid = _contract(gw).contract_id

                outcome = _process(repo, gw, cid, HealingProvider())

                self.assertFalse(outcome.verified)
                self.assertEqual(outcome.status, "released")
                self.assertFalse(_branch_exists(repo, f"living/{cid}"))
                self.assertEqual(gw.load_contract(cid).status, "proposed")
                self.assertEqual(gw.load_contract(cid).assignees, ())

        # Simulate mid-flight crash after attach_evidence where branch has .rtgit state
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gw = FaultyGateway(fail_at="complete")
            cid = _contract(gw).contract_id

            outcome = _process(repo, gw, cid, HealingProvider(), keep_failed=True)
            self.assertFalse(outcome.verified)
            self.assertTrue(_branch_exists(repo, f"living/{cid}"))

            # Write the branch's contract JSON as CliRtgitGateway does before reconciling
            gw.fail_at = ""
            gw.claim(cid)
            gw.accept(cid)
            gw.activate(cid)
            from living_repo.checkout import Checkout
            co = Checkout.open_existing(repo, cid)
            assert co is not None
            rt_dir = co.worktree_path / ".rtgit" / "contracts"
            rt_dir.mkdir(parents=True, exist_ok=True)
            (rt_dir / f"{cid}.json").write_text(
                json.dumps(gw.load_contract(cid).raw), encoding="utf-8"
            )
            co.stage_all()
            co.commit("rtgit: record active state")
            co.worktree_path and subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(co.worktree_path)],
                check=True,
                capture_output=True,
            )

            with LivingEngine(repo, gw, provider=HealingProvider()) as engine:
                rec = engine.reconcile(cid)
            self.assertTrue(rec.verified)
            self.assertEqual(rec.status, "reconciled-verified")


if __name__ == "__main__":
    unittest.main()
