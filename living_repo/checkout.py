"""Disposable per-contract Checkouts, locking, and commit-set auditing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Iterable, List, Optional, Sequence, Tuple

from .contracts import ContractRecord
from .errors import CheckoutError

_CONTRACT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class Change:
    """One entry in the commit set; renames carry both paths."""

    status: str
    path: str
    old_path: Optional[str] = None

    @property
    def paths(self) -> Tuple[str, ...]:
        if self.old_path is None:
            return (self.path,)
        return (self.old_path, self.path)


def _check_id(contract_id: str) -> str:
    if not isinstance(contract_id, str) or not _CONTRACT_ID.match(contract_id):
        raise CheckoutError(f"invalid contract id {contract_id!r}")
    return contract_id


def git_common_dir(repo_root: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise CheckoutError(f"{repo_root} is not a git repository")
    raw = Path(proc.stdout.strip())
    if not raw.is_absolute():
        raw = Path(repo_root) / raw
    return raw.resolve()


def _git(
    path: Path,
    args: Sequence[str],
    *,
    text: bool = True,
    input_text: Optional[str] = None,
) -> str:
    proc = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=text,
        input=input_text,
    )
    if proc.returncode != 0:
        stderr = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
        raise CheckoutError(f"git {' '.join(args)} failed: {stderr.strip()}")
    return proc.stdout


def _branch_exists(repo_root: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_under(path: Path, parent: Path) -> bool:
    resolved = path.resolve()
    root = parent.resolve()
    return resolved == root or root in resolved.parents


class RepoLock:
    """Exclusive, non-blocking lock for one living-repo run per repository."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = Path(repo_root)
        self.path = git_common_dir(self.repo_root) / "living-repo" / "lock"
        self._fd: Optional[int] = None

    def __enter__(self) -> "RepoLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise CheckoutError(
                f"another living-repo run holds the lock at {self.path}"
            ) from None
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


class Checkout:
    """A disposable git worktree for one contract, plus its metadata."""

    def __init__(
        self,
        *,
        repo_root: Path,
        git_dir: Path,
        contract_id: str,
        branch: str,
        worktree_path: Path,
        base_commit: str,
        meta_path: Path,
    ) -> None:
        self.repo_root = repo_root
        self.git_dir = git_dir
        self.contract_id = contract_id
        self.branch = branch
        self.worktree_path = worktree_path
        self.base_commit = base_commit
        self.meta_path = meta_path

    @classmethod
    def create(
        cls, repo_root: Path, contract_id: str, *, base_ref: str = "HEAD"
    ) -> "Checkout":
        repo = Path(repo_root).resolve()
        cid = _check_id(contract_id)
        git_dir = git_common_dir(repo)
        branch = f"living/{cid}"
        state = git_dir / "living-repo"
        worktree_path = state / "worktrees" / cid
        meta_path = state / "meta" / f"{cid}.json"

        if _branch_exists(repo, branch):
            raise CheckoutError(
                f"branch {branch!r} already exists; delete it before retrying"
            )
        if worktree_path.exists():
            raise CheckoutError(f"worktree path {worktree_path} already exists")

        base_commit = _git(repo, ["rev-parse", base_ref]).strip()
        (state / "meta").mkdir(parents=True, exist_ok=True)
        (state / "worktrees").mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(
                {
                    "contract_id": cid,
                    "branch": branch,
                    "worktree_path": str(worktree_path),
                    "base_commit": base_commit,
                    "pid": os.getpid(),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        try:
            _git(
                repo,
                ["worktree", "add", "-b", branch, str(worktree_path), base_commit],
            )
        except Exception:
            meta_path.unlink(missing_ok=True)
            raise

        return cls(
            repo_root=repo,
            git_dir=git_dir,
            contract_id=cid,
            branch=branch,
            worktree_path=worktree_path,
            base_commit=base_commit,
            meta_path=meta_path,
        )

    def git(self, *args: str, input_text: Optional[str] = None) -> str:
        return _git(self.worktree_path, args, input_text=input_text)

    @classmethod
    def branch_exists(cls, repo_root: Path, contract_id: str) -> bool:
        repo = Path(repo_root).resolve()
        cid = _check_id(contract_id)
        return _branch_exists(repo, f"living/{cid}")

    @classmethod
    def open_existing(
        cls, repo_root: Path, contract_id: str
    ) -> Optional["Checkout"]:
        """Attach to an existing `living/<id>` branch for reconciliation."""
        repo = Path(repo_root).resolve()
        cid = _check_id(contract_id)
        git_dir = git_common_dir(repo)
        branch = f"living/{cid}"
        if not _branch_exists(repo, branch):
            return None

        state = git_dir / "living-repo"
        worktree_path = state / "worktrees" / cid
        meta_path = state / "meta" / f"{cid}.json"
        base_commit = _git(repo, ["rev-parse", branch]).strip()
        (state / "meta").mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(
                {
                    "contract_id": cid,
                    "branch": branch,
                    "worktree_path": str(worktree_path),
                    "base_commit": base_commit,
                    "pid": os.getpid(),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        return cls(
            repo_root=repo,
            git_dir=git_dir,
            contract_id=cid,
            branch=branch,
            worktree_path=worktree_path,
            base_commit=base_commit,
            meta_path=meta_path,
        )

    def ensure_worktree(self) -> None:
        """Materialize a worktree for an existing branch, if one is not present."""
        if self.worktree_path.exists():
            return
        _prune(self.repo_root)
        self.worktree_path.parent.mkdir(parents=True, exist_ok=True)
        _git(
            self.repo_root,
            ["worktree", "add", str(self.worktree_path), self.branch],
        )

    def branch_head(self) -> str:
        return _git(self.repo_root, ["rev-parse", self.branch]).strip()

    def read_branch_contract(self) -> Optional[ContractRecord]:
        """Read the contract JSON as committed on the branch, not the live tree."""
        rel = f".rtgit/contracts/{self.contract_id}.json"
        proc = subprocess.run(
            ["git", "-C", str(self.repo_root), "show", f"{self.branch}:{rel}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return None
        try:
            return ContractRecord.from_json(json.loads(proc.stdout))
        except (json.JSONDecodeError, ValueError):
            return None

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(self.repo_root),
                "merge-base",
                "--is-ancestor",
                ancestor,
                descendant,
            ],
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def assert_head(self, expected: str) -> None:
        actual = self.head()
        if actual != expected:
            raise CheckoutError(
                f"HEAD moved during the run ({expected} -> {actual}); refusing to continue"
            )

    def snapshot_refs(self) -> dict:
        output = self.git("for-each-ref", "--format=%(refname)%00%(objectname)")
        refs = {}
        for line in output.splitlines():
            if "\0" in line:
                name, oid = line.split("\0", 1)
                refs[name] = oid
        return refs

    @staticmethod
    def assert_refs_unchanged(
        before: dict, after: dict, *, allowed: Iterable[str] = ()
    ) -> None:
        allowed_prefixes = tuple(allowed)
        changed = [
            name
            for name in set(before) | set(after)
            if before.get(name) != after.get(name)
            and not any(name.startswith(prefix) for prefix in allowed_prefixes)
        ]
        if changed:
            raise CheckoutError(
                "refs changed outside the contract branch: " + ", ".join(sorted(changed))
            )

    def stage_all(self) -> None:
        self.git("add", "-A")

    def changes_against(self, base_commit: Optional[str] = None) -> List[Change]:
        base = base_commit or self.base_commit
        output = self.git(
            "diff",
            "--cached",
            "--name-status",
            "-z",
            "--diff-filter=ACDMRTUXB",
            "-M",
            base,
        )
        return _parse_name_status(output)

    def diff_against(self, base_commit: Optional[str] = None) -> str:
        base = base_commit or self.base_commit
        return self.git("diff", "--cached", "--no-color", "-M", base)

    def commit(self, message: str) -> str:
        empty_hooks = self.git_dir / "living-repo" / "empty-hooks"
        empty_hooks.mkdir(parents=True, exist_ok=True)
        self.git(
            "-c",
            f"core.hooksPath={empty_hooks}",
            "commit",
            "--no-verify",
            "-m",
            message,
        )
        return self.head()

    def cleanup(self, *, success: bool, keep_failed: bool = False) -> None:
        """Remove the worktree; keep the branch only on success."""
        if keep_failed and not success:
            self.meta_path.unlink(missing_ok=True)
            return

        _remove_worktree(self.repo_root, self.worktree_path)
        if not success:
            _delete_branch(self.repo_root, self.branch)
        self.meta_path.unlink(missing_ok=True)
        _prune(self.repo_root)


def audit_changes(changes: Iterable[Change], permits) -> None:
    """Every path in the commit set, including both sides of renames, must be writable."""
    for change in changes:
        for path in change.paths:
            if not permits(path):
                raise CheckoutError(
                    f"commit set includes unauthorized path {path!r} ({change.status})"
                )


def recover_stale(repo_root: Path) -> List[str]:
    """Remove dead Checkouts but preserve branches for `--reconcile`.

    A crash can leave a branch with committed evidence that is not yet verified;
    deleting it here would destroy recoverable work.
    """
    repo = Path(repo_root).resolve()
    git_dir = git_common_dir(repo)
    state = git_dir / "living-repo"
    meta_dir = state / "meta"
    recovered: List[str] = []
    if meta_dir.is_dir():
        for meta_path in sorted(meta_dir.glob("*.json")):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            pid = data.get("pid")
            if isinstance(pid, int) and _pid_alive(pid):
                continue

            cid = str(data.get("contract_id") or meta_path.stem)
            worktree = Path(data.get("worktree_path") or state / "worktrees" / cid)
            _remove_worktree(repo, worktree)
            meta_path.unlink(missing_ok=True)
            recovered.append(cid)
    _prune(repo)
    return recovered


def living_branches(repo_root: Path) -> List[str]:
    """Contract ids whose `living/<id>` branch still exists."""
    repo = Path(repo_root).resolve()
    output = _git(
        repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads/living/"]
    )
    ids: List[str] = []
    for line in output.splitlines():
        name = line.strip()
        if not name.startswith("living/"):
            continue
        cid = name[len("living/") :]
        if _CONTRACT_ID.match(cid):
            ids.append(cid)
    return ids


def _parse_name_status(output: str) -> List[Change]:
    parts = output.split("\0")
    changes: List[Change] = []
    index = 0
    while index < len(parts) and parts[index]:
        status = parts[index]
        index += 1
        if status[:1] in ("R", "C"):
            old_path = parts[index]
            new_path = parts[index + 1]
            index += 2
            changes.append(Change(status=status, path=new_path, old_path=old_path))
        else:
            path = parts[index]
            index += 1
            changes.append(Change(status=status, path=path))
    return changes


def _remove_worktree(repo_root: Path, worktree_path: Path) -> None:
    state_worktrees = git_common_dir(repo_root) / "living-repo" / "worktrees"
    if not _is_under(worktree_path, state_worktrees):
        raise CheckoutError(f"refusing to remove worktree outside {state_worktrees}")
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(worktree_path)],
        capture_output=True,
        text=True,
    )
    if worktree_path.exists():
        shutil.rmtree(worktree_path, ignore_errors=True)


def _delete_branch(repo_root: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo_root), "branch", "-D", branch],
        capture_output=True,
        text=True,
    )


def _prune(repo_root: Path) -> None:
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "prune"],
        capture_output=True,
        text=True,
    )
