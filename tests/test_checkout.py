"""Tests for Checkouts, locking, stale recovery, and commit-set auditing."""

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

from living_repo.checkout import (
    Checkout,
    RepoLock,
    audit_changes,
    git_common_dir,
    living_branches,
    recover_stale,
)
from living_repo.errors import CheckoutError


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


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("old\n", encoding="utf-8")
    (repo / "old.py").write_text("old file\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "init")
    return repo


class LockTests(unittest.TestCase):
    def test_lock_is_exclusive_and_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            with RepoLock(repo):
                with self.assertRaises(CheckoutError):
                    with RepoLock(repo):
                        pass
            with RepoLock(repo):
                pass


class CheckoutTests(unittest.TestCase):
    def test_create_places_worktree_under_git_and_leaves_live_tree_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_test1")

            self.assertTrue(checkout.worktree_path.is_dir())
            self.assertTrue((checkout.worktree_path / "app.py").is_file())
            self.assertTrue(
                str(checkout.worktree_path).startswith(
                    str(git_common_dir(repo) / "living-repo" / "worktrees")
                )
            )
            self.assertEqual(checkout.branch, "living/ctr_test1")
            self.assertEqual(
                checkout.base_commit,
                _git(repo, "rev-parse", "HEAD").stdout.strip(),
            )
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "old\n")

            checkout.cleanup(success=True)

    def test_success_keeps_the_branch_and_removes_the_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_ok")

            checkout.cleanup(success=True)

            self.assertFalse(checkout.worktree_path.exists())
            self.assertFalse(checkout.meta_path.exists())
            self.assertTrue(_branch_exists(repo, "living/ctr_ok"))

    def test_failure_removes_both_worktree_and_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_bad")

            checkout.cleanup(success=False)

            self.assertFalse(checkout.worktree_path.exists())
            self.assertFalse(_branch_exists(repo, "living/ctr_bad"))

    def test_keep_failed_preserves_the_checkout_and_is_not_reaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_keep")

            checkout.cleanup(success=False, keep_failed=True)

            self.assertTrue(checkout.worktree_path.exists())
            self.assertTrue(_branch_exists(repo, "living/ctr_keep"))
            self.assertFalse(checkout.meta_path.exists())
            self.assertEqual(recover_stale(repo), [])

    def test_create_refuses_an_existing_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            _git(repo, "branch", "living/ctr_dup")
            with self.assertRaises(CheckoutError):
                Checkout.create(repo, "ctr_dup")

    def test_create_refuses_an_unsafe_contract_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            with self.assertRaises(CheckoutError):
                Checkout.create(repo, "../escape")

    def test_recover_stale_removes_dead_checkouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_dead")
            data = json.loads(checkout.meta_path.read_text(encoding="utf-8"))
            data["pid"] = 999_999_999
            checkout.meta_path.write_text(json.dumps(data), encoding="utf-8")

            recovered = recover_stale(repo)

            self.assertEqual(recovered, ["ctr_dead"])
            self.assertFalse(checkout.worktree_path.exists())
            self.assertTrue(_branch_exists(repo, "living/ctr_dead"))
            self.assertFalse(checkout.meta_path.exists())

    def test_living_branches_lists_contract_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            Checkout.create(repo, "ctr_list")

            self.assertEqual(living_branches(repo), ["ctr_list"])


class RefSnapshotTests(unittest.TestCase):
    def test_foreign_ref_change_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_refs")
            before = checkout.snapshot_refs()

            _git(repo, "update-ref", "refs/heads/evil", checkout.base_commit)
            after = checkout.snapshot_refs()

            with self.assertRaises(CheckoutError):
                Checkout.assert_refs_unchanged(before, after)
            checkout.cleanup(success=False)

    def test_branch_change_is_allowed_when_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_refs2")
            before = checkout.snapshot_refs()

            checkout.git("commit", "--allow-empty", "-m", "branch move")
            after = checkout.snapshot_refs()

            Checkout.assert_refs_unchanged(
                before, after, allowed=(f"refs/heads/{checkout.branch}",)
            )
            checkout.cleanup(success=True)


class CommitSetTests(unittest.TestCase):
    def test_staged_changes_include_add_modify_delete_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_set")

            (checkout.worktree_path / "app.py").write_text("changed\n", encoding="utf-8")
            (checkout.worktree_path / "new.py").write_text("new\n", encoding="utf-8")
            checkout.git("mv", "old.py", "renamed.py")
            checkout.stage_all()

            changes = checkout.changes_against()
            by_status = {change.status: change for change in changes}

            self.assertIn("M", by_status)
            self.assertEqual(by_status["A"].path, "new.py")
            rename = by_status["R100"]
            self.assertEqual(set(rename.paths), {"old.py", "renamed.py"})
            checkout.cleanup(success=False)

    def test_audit_checks_both_sides_of_a_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_audit")
            checkout.git("mv", "old.py", "renamed.py")
            checkout.stage_all()
            changes = checkout.changes_against()

            with self.assertRaises(CheckoutError):
                audit_changes(changes, lambda path: path != "old.py")
            checkout.cleanup(success=False)

    def test_commit_set_is_relative_to_base_even_if_the_check_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            checkout = Checkout.create(repo, "ctr_base")
            (checkout.worktree_path / "evil.py").write_text("x\n", encoding="utf-8")

            checkout.git("add", "-A")
            checkout.git("commit", "-m", "check-side commit")
            with self.assertRaises(CheckoutError):
                checkout.assert_head(checkout.base_commit)

            checkout.stage_all()
            changes = checkout.changes_against(checkout.base_commit)

            self.assertIn("evil.py", {change.path for change in changes})
            checkout.cleanup(success=False)

    def test_commit_does_not_run_planted_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            hooks = repo / ".git" / "hooks"
            hooks.mkdir(parents=True, exist_ok=True)
            post_commit = hooks / "post-commit"
            post_commit.write_text(
                "#!/bin/sh\ntouch \"$(pwd)/HOOK_RAN\"\n", encoding="utf-8"
            )
            post_commit.chmod(post_commit.stat().st_mode | stat.S_IXUSR)

            checkout = Checkout.create(repo, "ctr_hooks")
            (checkout.worktree_path / "app.py").write_text("changed\n", encoding="utf-8")
            checkout.stage_all()

            oid = checkout.commit("work")

            self.assertEqual(checkout.head(), oid)
            self.assertFalse((checkout.worktree_path / "HOOK_RAN").exists())
            self.assertEqual(
                _git(repo, "rev-parse", "living/ctr_hooks").stdout.strip(), oid
            )
            checkout.cleanup(success=True)


if __name__ == "__main__":
    unittest.main()
