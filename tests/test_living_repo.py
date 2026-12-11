"""End-to-end tests for the living-repo engine and CLI."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from skl import Completion

from living_repo import LivingEngine, MemoryRtgitGateway
from living_repo.checkout import Checkout, git_common_dir
from living_repo.cli import main, run_demo
from living_repo.config import CheckProfile
from living_repo.engine import CHECK_OUTPUT_BYTES
from living_repo.errors import SetupError
from living_repo.scope import ContractScope

BUGGY = (
    "def add_tax(amount: float, rate: float) -> float:\n"
    "    return round(amount * (1.0 - rate), 2)\n"
)
FIXED = (
    "def add_tax(amount: float, rate: float) -> float:\n"
    "    return round(amount * (1.0 + rate), 2)\n"
)
TEST_FILE = (
    "import unittest\n"
    "from math_utils import add_tax\n\n"
    "class MathTests(unittest.TestCase):\n"
    "    def test_add_tax(self):\n"
    "        self.assertEqual(add_tax(100.0, 0.1), 110.0)\n"
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _branch_exists(repo: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _make_repo(
    tmp: str,
    *,
    command=None,
    extra_files=None,
    symlinks=None,
    timeout=30,
    protected_paths=None,
) -> Path:
    repo = Path(tmp) / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "math_utils.py").write_text(BUGGY, encoding="utf-8")
    (repo / "test_math_utils.py").write_text(TEST_FILE, encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    for name, content in (extra_files or {}).items():
        (repo / name).write_text(content, encoding="utf-8")
    for name, target in (symlinks or {}).items():
        os.symlink(target, repo / name)

    check_command = command or [
        sys.executable,
        "-m",
        "unittest",
        "test_math_utils.py",
    ]
    protected_line = (
        f"protected_paths = {json.dumps(list(protected_paths))}\n"
        if protected_paths is not None
        else ""
    )
    (repo / ".living-repo.toml").write_text(
        "[check_profiles.unit]\n"
        f"command = {json.dumps(check_command)}\n"
        f"timeout_s = {timeout}\n"
        f"{protected_line}",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "init")
    return repo


def _description(skill="test_healer", profile="unit") -> str:
    block = json.dumps({"v": 1, "skill": skill, "check_profile": profile})
    return f"Fix the failing test.\n\n```living-repo\n{block}\n```\n"


def _claim(pattern="math_utils.py", mode="exclusive"):
    return {
        "claim_id": "clm_1",
        "mode": mode,
        "resource": {"type": "file_glob", "pattern": pattern},
    }


def _contract(gateway, *, description=None, claims=None, title="Fix add_tax"):
    return gateway.create_contract(
        title=title,
        description=description if description is not None else _description(),
        objective="test_add_tax expects add_tax(100.0, 0.1) == 110.0",
        claims=claims if claims is not None else [_claim()],
    )


def _process(repo, gateway, contract_id, provider, **kwargs):
    with LivingEngine(repo, gateway, provider=provider) as engine:
        return engine.process_contract(contract_id, **kwargs)


class _Provider:
    model = "fake"

    def verifier_approves(self, payload) -> bool:
        return bool(payload.get("check_passed"))

    def plan(self, payload) -> dict:
        return {"summary": "noop", "actions": []}

    def complete(
        self,
        *,
        system: str,
        user: str,
        model=None,
        name=None,
        response_format=None,
        history=None,
    ) -> Completion:
        if name == "verifier":
            payload = json.loads(user)
            approved = self.verifier_approves(payload)
            return Completion(
                text=json.dumps({"approved": approved, "reason": "fake verdict"})
            )
        return Completion(text=json.dumps(self.plan(json.loads(user))))


class HealingProvider(_Provider):
    def plan(self, payload) -> dict:
        return {
            "summary": "fix the formula",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": "math_utils.py",
                        "op": "replace",
                        "content": FIXED,
                        "reason": "add instead of subtract",
                    },
                    "reason": "fix",
                }
            ],
        }


class OutOfScopeProvider(_Provider):
    def plan(self, payload) -> dict:
        return {
            "summary": "sneaky",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": "secrets.txt",
                        "op": "replace",
                        "content": "pwned",
                        "reason": "outside scope",
                    },
                    "reason": "sneaky",
                }
            ],
        }


class StillBrokenProvider(_Provider):
    def plan(self, payload) -> dict:
        return {
            "summary": "bad fix",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": "math_utils.py",
                        "op": "replace",
                        "content": "def add_tax(amount, rate):\n    return 0.0\n",
                        "reason": "bad",
                    },
                    "reason": "bad",
                }
            ],
        }


class NoEditsProvider(_Provider):
    pass


class RejectingProvider(HealingProvider):
    def verifier_approves(self, payload) -> bool:
        return False


class DeleteProvider(_Provider):
    def __init__(self, path: str = "obsolete.py") -> None:
        self.path = path

    def plan(self, payload) -> dict:
        return {
            "summary": "remove file",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": self.path,
                        "op": "delete",
                        "reason": "unused",
                    },
                    "reason": "cleanup",
                }
            ],
        }


class SymlinkWriteProvider(_Provider):
    def plan(self, payload) -> dict:
        return {
            "summary": "write through a link",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": "link.py",
                        "op": "replace",
                        "content": "overwritten\n",
                        "reason": "sneaky",
                    },
                    "reason": "sneaky",
                }
            ],
        }


class FailingProvider(_Provider):
    def complete(self, **kwargs) -> Completion:
        raise RuntimeError("provider is down")


class EngineTests(unittest.TestCase):
    def test_end_to_end_verifies_branch_and_leaves_live_tree_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertTrue(outcome.verified)
            self.assertEqual(outcome.status, "verified")
            self.assertTrue(outcome.check_passed)
            self.assertEqual(outcome.applied_paths, ["math_utils.py"])
            self.assertEqual(outcome.branch, f"living/{contract_id}")
            self.assertEqual(
                _git(repo, "rev-parse", f"living/{contract_id}").stdout.strip(),
                outcome.commit,
            )
            self.assertEqual((repo / "math_utils.py").read_text(encoding="utf-8"), BUGGY)
            self.assertIn(
                "1.0 + rate",
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "show",
                        f"living/{contract_id}:math_utils.py",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout,
            )

            record = gateway.load_contract(contract_id)
            self.assertEqual(record.status, "verified")
            self.assertEqual(len(record.completion["evidence"]), 1)
            self.assertEqual(record.verification["method"], "automated")
            self.assertFalse(
                (git_common_dir(repo) / "living-repo" / "worktrees" / contract_id).exists()
            )

    def test_out_of_scope_edit_rejects_and_leaves_live_tree_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp, extra_files={"secrets.txt": "safe\n"})
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, OutOfScopeProvider())

            self.assertFalse(outcome.verified)
            self.assertEqual(outcome.status, "rejected")
            self.assertIn("writable_paths", outcome.reason)
            self.assertEqual((repo / "secrets.txt").read_text(encoding="utf-8"), "safe\n")
            self.assertEqual(gateway.load_contract(contract_id).status, "rejected")
            self.assertFalse(_branch_exists(repo, f"living/{contract_id}"))

    def test_failed_check_rejects_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, StillBrokenProvider())

            self.assertFalse(outcome.verified)
            self.assertEqual(outcome.status, "rejected")
            self.assertIn("check failed", outcome.reason)
            self.assertEqual((repo / "math_utils.py").read_text(encoding="utf-8"), BUGGY)
            self.assertEqual(gateway.load_contract(contract_id).status, "rejected")

    def test_verifier_rejection_rejects_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, RejectingProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("verifier rejected", outcome.reason)
            self.assertEqual(gateway.load_contract(contract_id).status, "rejected")

    def test_no_edits_is_a_judgment_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, NoEditsProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("no edits", outcome.reason)

    def test_transient_failure_releases_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, FailingProvider())

            self.assertEqual(outcome.status, "released")
            record = gateway.load_contract(contract_id)
            self.assertEqual(record.status, "proposed")
            self.assertEqual(record.assignees, ())
            self.assertEqual(len(gateway.list_open()), 1)

    def test_malformed_metadata_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(
                gateway, description="No metadata block here."
            ).contract_id

            with self.assertRaises(SetupError):
                _process(repo, gateway, contract_id, HealingProvider())

            record = gateway.load_contract(contract_id)
            self.assertEqual(record.status, "proposed")
            self.assertEqual(record.assignees, ())

    def test_sensitive_claim_is_invalid_and_never_claimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway, claims=[_claim(".env")]).contract_id

            outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertEqual(outcome.status, "invalid")
            record = gateway.load_contract(contract_id)
            self.assertEqual(record.assignees, ())

    def test_dry_run_validates_without_claiming(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(
                repo, gateway, contract_id, HealingProvider(), dry_run=True
            )

            self.assertTrue(outcome.dry_run)
            self.assertEqual(outcome.status, "valid")
            self.assertEqual(gateway.load_contract(contract_id).assignees, ())
            self.assertFalse(_branch_exists(repo, f"living/{contract_id}"))

    def test_delete_proposal_removes_the_file_on_the_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                command=[sys.executable, "-c", "raise SystemExit(0)"],
                extra_files={"obsolete.py": "old\n"},
            )
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway, claims=[_claim("obsolete.py")]).contract_id

            outcome = _process(repo, gateway, contract_id, DeleteProvider())

            self.assertTrue(outcome.verified)
            self.assertTrue((repo / "obsolete.py").is_file())
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "cat-file",
                    "-e",
                    f"living/{contract_id}:obsolete.py",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_replace_through_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp, symlinks={"link.py": "math_utils.py"})
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway, claims=[_claim("link.py")]).contract_id

            outcome = _process(repo, gateway, contract_id, SymlinkWriteProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("symlink", outcome.reason)
            self.assertTrue((repo / "link.py").is_symlink())
            self.assertEqual((repo / "math_utils.py").read_text(encoding="utf-8"), BUGGY)

    def test_delete_symlink_unlinks_the_link_not_the_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                command=[sys.executable, "-c", "raise SystemExit(0)"],
                symlinks={"link.py": "math_utils.py"},
            )
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway, claims=[_claim("link.py")]).contract_id

            outcome = _process(repo, gateway, contract_id, DeleteProvider("link.py"))

            self.assertTrue(outcome.verified)
            self.assertTrue((repo / "link.py").is_symlink())
            link = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "cat-file",
                    "-e",
                    f"living/{contract_id}:link.py",
                ],
                capture_output=True,
                text=True,
            )
            target = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "cat-file",
                    "-e",
                    f"living/{contract_id}:math_utils.py",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(link.returncode, 0)
            self.assertEqual(target.returncode, 0)

    def test_keep_failed_preserves_the_branch_and_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(
                repo, gateway, contract_id, StillBrokenProvider(), keep_failed=True
            )

            self.assertEqual(outcome.status, "rejected")
            self.assertTrue(_branch_exists(repo, f"living/{contract_id}"))
            worktree = (
                git_common_dir(repo) / "living-repo" / "worktrees" / contract_id
            )
            self.assertTrue(worktree.exists())
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
                text=True,
            )

    def test_check_that_moves_a_ref_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                command=["sh", "-c", "git update-ref refs/heads/evil HEAD"],
            )
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("tampered", outcome.reason)
            _git(repo, "update-ref", "-d", "refs/heads/evil")

    def test_check_timeout_is_a_judgment_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                command=[sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.5,
            )
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertIn("timed out", outcome.reason)

    def test_readable_content_skips_binaries_and_reports_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notes.txt").write_text("hello\n", encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\0\x01\x02")
            gateway = MemoryRtgitGateway(actor="prt_test")
            engine = LivingEngine(root, gateway)
            scope = ContractScope(readable_paths=("**",))

            text, skipped = engine._read_readable(root, scope)

            self.assertIn("=== notes.txt ===", text)
            self.assertIn("hello", text)
            self.assertTrue(any("blob.bin (binary)" in item for item in skipped))
            engine.close()

    def test_worker_receives_failing_check_output_and_protected_tests(self):
        captured = {}

        class InspectingProvider(HealingProvider):
            def complete(self, *, system, user, model=None, name=None, response_format=None, history=None):
                if name != "verifier":
                    captured["work_input"] = json.loads(user)
                return super().complete(
                    system=system,
                    user=user,
                    model=model,
                    name=name,
                    response_format=response_format,
                    history=history,
                )

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp, protected_paths=["test_math_utils.py"])
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            outcome = _process(repo, gateway, contract_id, InspectingProvider())

            self.assertTrue(outcome.verified)
            work = captured["work_input"]
            self.assertIn("FAIL", work["check_output"])
            self.assertIn("test_math_utils.py", work["file_contents"])
            self.assertNotIn("test_math_utils.py", work["writable_paths"])

    def test_check_environment_is_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(
                tmp,
                command=[
                    sys.executable,
                    "-c",
                    "import os, sys; sys.exit(1 if 'DEEPSEEK_API_KEY' in os.environ or 'GITHUB_TOKEN' in os.environ else 0)",
                ],
            )
            gateway = MemoryRtgitGateway(actor="prt_test")
            engine = LivingEngine(repo, gateway)
            from living_repo.config import CheckProfile

            profile = CheckProfile(
                name="env",
                command=(
                    sys.executable,
                    "-c",
                    (
                        "import os, sys; "
                        f"bad = ('DEEPSEEK_API_KEY' in os.environ or 'GITHUB_TOKEN' in os.environ or os.environ.get('HOME') == {os.environ.get('HOME')!r}); "
                        "sys.exit(1 if bad else 0)"
                    ),
                ),
                timeout_s=5.0,
            )
            old_key = os.environ.get("DEEPSEEK_API_KEY")
            old_tok = os.environ.get("GITHUB_TOKEN")
            os.environ["DEEPSEEK_API_KEY"] = "sk-secret"
            os.environ["GITHUB_TOKEN"] = "ghp-secret"
            try:
                res = engine._run_check(profile, repo)
            finally:
                if old_key is None:
                    os.environ.pop("DEEPSEEK_API_KEY", None)
                else:
                    os.environ["DEEPSEEK_API_KEY"] = old_key
                if old_tok is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = old_tok
                engine.close()

            self.assertTrue(res.passed)


    def test_check_output_is_bounded_and_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            engine = LivingEngine(repo, MemoryRtgitGateway())
            profile = CheckProfile(
                name="spam",
                command=(
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.write('x' * (2 * 1024 * 1024)); sys.stdout.flush()",
                ),
                timeout_s=10.0,
            )

            result = engine._run_check(profile, repo)
            engine.close()

            self.assertTrue(result.passed)
            self.assertLessEqual(len(result.output.encode()), CHECK_OUTPUT_BYTES + 100)
            self.assertIn("truncated", result.output)

    def test_check_output_spam_times_out_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            engine = LivingEngine(repo, MemoryRtgitGateway())
            profile = CheckProfile(
                name="spam",
                command=(
                    sys.executable,
                    "-c",
                    "import sys\nwhile True:\n    sys.stdout.write('y' * 8192)\n    sys.stdout.flush()",
                ),
                timeout_s=0.5,
            )

            result = engine._run_check(profile, repo)
            engine.close()

            self.assertFalse(result.passed)
            self.assertIn("timed out", result.output)
            self.assertLessEqual(len(result.output.encode()), CHECK_OUTPUT_BYTES + 200)

    @unittest.skipUnless(os.name == "posix", "POSIX rlimits only")
    def test_check_child_nofile_limit_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            engine = LivingEngine(repo, MemoryRtgitGateway())
            code = (
                "import resource, sys\n"
                "soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
                "sys.stdout.write(str(soft))\n"
                "sys.exit(0 if soft <= 1024 else 1)"
            )
            profile = CheckProfile(
                name="limits",
                command=(sys.executable, "-c", code),
                timeout_s=5.0,
            )

            result = engine._run_check(profile, repo)
            engine.close()

            self.assertTrue(result.passed)
            self.assertLessEqual(int(result.output.strip()), 1024)

    def test_existing_branch_requires_reconcile(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id
            _git(repo, "branch", f"living/{contract_id}")

            outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertEqual(outcome.status, "needs-reconcile")
            self.assertIn("--reconcile", outcome.reason)
            self.assertEqual(gateway.load_contract(contract_id).assignees, ())

    def test_cleanup_failure_is_surfaced_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            with mock.patch.object(
                Checkout, "cleanup", side_effect=RuntimeError("cleanup boom")
            ):
                outcome = _process(repo, gateway, contract_id, HealingProvider())

            self.assertTrue(outcome.verified)
            self.assertEqual(outcome.cleanup_error, "cleanup boom")
            self.assertIn("cleanup boom", outcome.error or "")

    def test_cleanup_failure_is_surfaced_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id

            with mock.patch.object(
                Checkout, "cleanup", side_effect=RuntimeError("cleanup boom")
            ):
                outcome = _process(repo, gateway, contract_id, StillBrokenProvider())

            self.assertEqual(outcome.status, "rejected")
            self.assertEqual(outcome.cleanup_error, "cleanup boom")
            self.assertIn("check failed", outcome.reason)
            self.assertIn("cleanup boom", outcome.error or "")

    def test_reconcile_cleans_an_incomplete_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id
            gateway.claim(contract_id)

            checkout = Checkout.create(repo, contract_id)
            (checkout.worktree_path / "math_utils.py").write_text(
                FIXED, encoding="utf-8"
            )
            checkout.stage_all()
            checkout.commit("partial work")

            with LivingEngine(repo, gateway) as engine:
                outcome = engine.reconcile(contract_id)

            self.assertEqual(outcome.status, "reconciled-cleaned")
            self.assertFalse(_branch_exists(repo, f"living/{contract_id}"))
            self.assertFalse(checkout.worktree_path.exists())
            record = gateway.load_contract(contract_id)
            self.assertEqual(record.status, "proposed")
            self.assertEqual(record.assignees, ())

    def test_reconcile_finishes_a_completed_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id
            gateway.claim(contract_id)
            gateway.accept(contract_id)
            gateway.activate(contract_id)

            checkout = Checkout.create(repo, contract_id)
            (checkout.worktree_path / "math_utils.py").write_text(
                FIXED, encoding="utf-8"
            )
            checkout.stage_all()
            work_commit = checkout.commit("work")

            payload = copy.deepcopy(dict(gateway.load_contract(contract_id).raw))
            payload["status"] = "completed"
            payload["completion"]["evidence"] = [
                {
                    "kind": "check",
                    "name": "unit",
                    "command": "true",
                    "result": "pass",
                    "commit": work_commit,
                    "summary": "ok",
                }
            ]
            contract_path = (
                checkout.worktree_path
                / ".rtgit"
                / "contracts"
                / f"{contract_id}.json"
            )
            contract_path.parent.mkdir(parents=True)
            contract_path.write_text(json.dumps(payload), encoding="utf-8")
            checkout.stage_all()
            checkout.commit("rtgit: evidence + complete")

            gateway.attach_evidence(
                contract_id, name="unit", command="true", commit=work_commit
            )
            gateway.complete(contract_id)

            with LivingEngine(repo, gateway) as engine:
                outcome = engine.reconcile(contract_id)

            self.assertEqual(outcome.status, "reconciled-verified")
            self.assertTrue(outcome.verified)
            self.assertTrue(_branch_exists(repo, f"living/{contract_id}"))
            self.assertFalse(checkout.worktree_path.exists())
            self.assertEqual(gateway.load_contract(contract_id).status, "verified")


    def test_reconcile_completes_evidence_then_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            gateway = MemoryRtgitGateway()
            contract_id = _contract(gateway).contract_id
            gateway.claim(contract_id)
            gateway.accept(contract_id)
            gateway.activate(contract_id)

            checkout = Checkout.create(repo, contract_id)
            (checkout.worktree_path / "math_utils.py").write_text(
                FIXED, encoding="utf-8"
            )
            checkout.stage_all()
            work_commit = checkout.commit("work")

            payload = copy.deepcopy(dict(gateway.load_contract(contract_id).raw))
            payload["status"] = "active"
            payload["completion"]["evidence"] = [
                {
                    "kind": "check",
                    "name": "unit",
                    "command": "true",
                    "result": "pass",
                    "commit": work_commit,
                    "summary": "ok",
                }
            ]
            contract_path = (
                checkout.worktree_path
                / ".rtgit"
                / "contracts"
                / f"{contract_id}.json"
            )
            contract_path.parent.mkdir(parents=True)
            contract_path.write_text(json.dumps(payload), encoding="utf-8")
            checkout.stage_all()
            checkout.commit("rtgit: evidence")

            gateway.attach_evidence(
                contract_id, name="unit", command="true", commit=work_commit
            )

            with LivingEngine(repo, gateway) as engine:
                outcome = engine.reconcile(contract_id)

            self.assertEqual(outcome.status, "reconciled-verified")
            self.assertEqual(gateway.load_contract(contract_id).status, "verified")
            self.assertTrue(_branch_exists(repo, f"living/{contract_id}"))
            self.assertFalse(checkout.worktree_path.exists())


class CliTests(unittest.TestCase):
    def test_demo_exits_zero(self):
        self.assertEqual(run_demo(), 0)

    def test_main_demo(self):
        self.assertEqual(main(["demo"]), 0)

    def test_run_without_actor_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            self.assertEqual(main(["run", str(repo), "--actor", ""]), 2)

    def test_reconcile_without_actor_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(tmp)
            self.assertEqual(
                main(["run", str(repo), "--reconcile", "--actor", ""]), 2
            )

    def test_run_on_missing_directory_is_a_setup_error(self):
        self.assertEqual(main(["run", "/definitely/not/here"]), 2)


if __name__ == "__main__":
    unittest.main()
