"""Living Repo execution loop: resolve -> claim -> Checkout -> propose -> check -> audit -> verify -> settle."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import selectors
import shlex
import signal
import subprocess
import tempfile
import time
from typing import List, Optional, Sequence, Tuple

from skl import Provider, Runtime, SqliteStore, Tool, default_provider

from .checkout import Checkout, RepoLock, audit_changes, recover_stale
from .config import CheckProfile, RepoConfig, load_config
from .contracts import (
    ContractRecord,
    ProposedEdit,
    RunOutcome,
    VerificationInput,
    VerificationVerdict,
    WorkInput,
    WorkOrder,
)
from .errors import (
    CheckoutError,
    ClaimError,
    ConfigError,
    ContractAlreadyClaimed,
    MetadataError,
    RtgitError,
    ScopeError,
    SetupError,
)
from .metadata import parse_metadata
from .rtgit import RtgitGateway
from .sandbox import SandboxMode, wrap_check_command
from .scope import (
    ContractScope,
    build_scope,
    glob_match,
    is_sensitive,
    normalize_rel_path,
    parse_claims,
    resolve_within,
)

SKILLS_DIR = Path(__file__).resolve().parent
READABLE_BYTES = 256 * 1024
DIFF_BYTES = 256 * 1024
CHECK_OUTPUT_BYTES = 64 * 1024
_SAFE_CHECK_ENV_KEYS = (
    "PATH",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "USER",
    "LOGNAME",
    "VIRTUAL_ENV",
)


class JudgmentFailure(Exception):
    """A failure that should reject the contract rather than retry it."""


@dataclass
class _CheckResult:
    passed: bool
    output: str
    infrastructure_error: bool = False


class LivingEngine:
    """Connects RTGit contract coordination with SKL typed skill execution."""

    def __init__(
        self,
        repo_path: Path,
        gateway: RtgitGateway,
        *,
        provider: Optional[Provider] = None,
        verifier_provider: Optional[Provider] = None,
        skills_root: Optional[Path] = None,
        max_requests: int = 12,
        db_path: Optional[Path] = None,
        sandbox: SandboxMode = "auto",
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.gateway = gateway
        self.provider = provider or default_provider()
        self.verifier_provider = verifier_provider
        self.skills_root = Path(skills_root) if skills_root else SKILLS_DIR
        self.max_requests = max_requests
        self.store = SqliteStore(str(db_path)) if db_path else None
        self.sandbox: SandboxMode = sandbox

    def close(self) -> None:
        if self.store is not None:
            self.store.close()

    def __enter__(self) -> "LivingEngine":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def process_contract(
        self,
        contract_id: str,
        *,
        expected_status: Optional[str] = None,
        keep_failed: bool = False,
        dry_run: bool = False,
    ) -> RunOutcome:
        try:
            lock = RepoLock(self.repo_path)
        except CheckoutError as exc:
            raise SetupError(str(exc)) from exc
        try:
            with lock:
                if not dry_run:
                    recover_stale(self.repo_path)
                return self._process_locked(
                    contract_id,
                    expected_status=expected_status,
                    keep_failed=keep_failed,
                    dry_run=dry_run,
                )
        except CheckoutError as exc:
            raise SetupError(str(exc)) from exc

    def _process_locked(
        self,
        contract_id: str,
        *,
        expected_status: Optional[str],
        keep_failed: bool,
        dry_run: bool,
    ) -> RunOutcome:
        try:
            config = load_config(self.repo_path)
        except ConfigError as exc:
            raise SetupError(str(exc)) from exc

        try:
            record = self.gateway.load_contract(
                contract_id, expected_status=expected_status
            )
        except RtgitError as exc:
            raise SetupError(str(exc)) from exc

        try:
            order, scope, profile = self._resolve(record, config)
        except (ClaimError, ScopeError) as exc:
            return RunOutcome(
                contract_id=contract_id,
                status="invalid",
                error=str(exc),
                reason="pre-claim validation failed",
            )

        if dry_run:
            return RunOutcome(
                contract_id=contract_id,
                skill=order.skill,
                status="valid",
                dry_run=True,
                reason=f"profile {profile.name!r} resolves",
            )

        try:
            if Checkout.branch_exists(self.repo_path, contract_id):
                message = (
                    f"branch living/{contract_id} already exists; run with --reconcile"
                )
                return RunOutcome(
                    contract_id=contract_id,
                    skill=order.skill,
                    status="needs-reconcile",
                    reason=message,
                    error=message,
                )
        except CheckoutError as exc:
            raise SetupError(str(exc)) from exc

        try:
            self.gateway.claim(contract_id)
        except ContractAlreadyClaimed as exc:
            return RunOutcome(
                contract_id=contract_id,
                skill=order.skill,
                status="already-claimed",
                error=str(exc),
            )
        except RtgitError as exc:
            raise SetupError(f"claim failed: {exc}") from exc

        checkout: Optional[Checkout] = None
        success = False
        tokens = 0
        applied: List[str] = []
        failure_kind = "transient"
        reason = ""
        status = "released"
        cleanup_error: Optional[str] = None
        verified_outcome: Optional[RunOutcome] = None
        try:
            checkout = Checkout.create(self.repo_path, contract_id)
            wt_gateway = (
                self.gateway.at_path(checkout.worktree_path)
                if hasattr(self.gateway, "at_path")
                else self.gateway
            )
            wt_gateway.accept(contract_id)
            wt_gateway.activate(contract_id)
            pre_work_head = checkout.head()
            refs_before = checkout.snapshot_refs()

            initial_check = self._run_check(profile, checkout.worktree_path)
            try:
                checkout.assert_head(pre_work_head)
                Checkout.assert_refs_unchanged(refs_before, checkout.snapshot_refs())
            except CheckoutError as exc:
                raise JudgmentFailure(
                    f"check tampered with the repository: {exc}"
                ) from exc
            file_contents, skipped = self._read_readable(
                checkout.worktree_path,
                scope,
                protected_paths=profile.protected_paths,
                sensitive_paths=config.sensitive_paths,
            )
            edit_tool = Tool(
                name="propose_edit",
                description=(
                    "Replace the full content of a file, or delete it, "
                    "inside writable_paths."
                ),
                input=ProposedEdit,
            )
            work = WorkInput(
                contract_id=contract_id,
                title=order.title,
                objective=order.objective,
                writable_paths=order.writable_paths,
                file_contents=file_contents,
                check_output=initial_check.output,
                skipped=skipped,
            )
            with self._runtime(self.provider) as runtime:
                work_result = runtime.agent(order.skill).run(work, actions=[edit_tool])
                tokens += _usage(work_result)

            edits = [
                ProposedEdit(**action.arguments)
                for action in work_result.data.actions
                if action.tool == "propose_edit"
            ]
            if not edits:
                raise JudgmentFailure("worker proposed no edits")
            applied = self._apply_edits(checkout, edits, scope)

            head_before = checkout.head()
            check = self._run_check(profile, checkout.worktree_path)
            try:
                checkout.assert_head(head_before)
                Checkout.assert_refs_unchanged(refs_before, checkout.snapshot_refs())
            except CheckoutError as exc:
                raise JudgmentFailure(
                    f"check tampered with the repository: {exc}"
                ) from exc
            if not check.passed:
                if check.infrastructure_error:
                    raise RuntimeError(check.output)
                raise JudgmentFailure(f"check failed:\n{check.output[:2000]}")

            checkout.stage_all()
            changes = checkout.changes_against(pre_work_head)
            if not changes:
                raise JudgmentFailure("run produced no commit set")
            try:
                audit_changes(changes, scope.permits_write)
            except CheckoutError as exc:
                raise JudgmentFailure(str(exc)) from exc

            diff = _cap(checkout.diff_against(pre_work_head), DIFF_BYTES)
            changed_paths: List[str] = []
            for change in changes:
                for path in change.paths:
                    if path not in changed_paths:
                        changed_paths.append(path)

            verification_input = VerificationInput(
                contract_id=contract_id,
                title=order.title,
                objective=order.objective,
                writable_paths=order.writable_paths,
                changed_paths=changed_paths,
                diff=diff,
                check_passed=True,
                check_output=check.output,
            )
            with self._runtime(self.verifier_provider or self.provider) as runtime:
                verdict_result = runtime.agent("verifier").run(
                    verification_input, output=VerificationVerdict
                )
                tokens += _usage(verdict_result)
            verdict: VerificationVerdict = verdict_result.data
            if not verdict.approved:
                raise JudgmentFailure(f"verifier rejected: {verdict.reason}")

            commit = checkout.commit(f"living-repo: {order.title}")
            wt_gateway.attach_evidence(
                contract_id,
                name=profile.name,
                command=shlex.join(profile.command),
                commit=commit,
                result="pass",
                summary=verdict.reason[:1000],
            )
            wt_gateway.complete(contract_id)
            wt_gateway.verify(contract_id, commit=commit, method="automated")
            Checkout.assert_refs_unchanged(
                refs_before,
                checkout.snapshot_refs(),
                allowed=(f"refs/heads/{checkout.branch}",),
            )

            success = True
            verified_outcome = RunOutcome(
                contract_id=contract_id,
                skill=order.skill,
                status="verified",
                applied_paths=applied,
                check_passed=True,
                verified=True,
                reason=verdict.reason,
                tokens_used=tokens,
                branch=checkout.branch,
                commit=commit,
            )
        except JudgmentFailure as exc:
            failure_kind, reason = "judgment", str(exc)
        except (ScopeError, ValueError) as exc:
            failure_kind, reason = "judgment", str(exc)
        except Exception as exc:
            failure_kind, reason = "transient", str(exc)
        finally:
            if checkout is not None:
                try:
                    checkout.cleanup(success=success, keep_failed=keep_failed)
                except Exception as exc:
                    cleanup_error = str(exc)
            if not success:
                status = self._dispose(contract_id, failure_kind)

        if success and verified_outcome is not None:
            if cleanup_error:
                verified_outcome.cleanup_error = cleanup_error
                verified_outcome.error = f"cleanup failed: {cleanup_error}"
            return verified_outcome

        error = reason
        if cleanup_error:
            error = (
                f"{error} (cleanup failed: {cleanup_error})"
                if error
                else f"cleanup failed: {cleanup_error}"
            )
        return RunOutcome(
            contract_id=contract_id,
            skill=order.skill,
            status=status,
            applied_paths=applied,
            check_passed=False,
            verified=False,
            reason=reason,
            tokens_used=tokens,
            error=error,
            cleanup_error=cleanup_error,
        )

    def _resolve(
        self, record: ContractRecord, config: RepoConfig
    ) -> Tuple[WorkOrder, ContractScope, CheckProfile]:
        try:
            metadata = parse_metadata(record.description)
        except MetadataError as exc:
            raise SetupError(str(exc)) from exc

        try:
            profile = config.profile(metadata.check_profile)
        except ConfigError as exc:
            raise SetupError(str(exc)) from exc

        self._require_skill(metadata.skill)

        claims = parse_claims(record.raw)
        scope = build_scope(
            claims,
            sensitive_paths=config.sensitive_paths,
            protected_paths=profile.protected_paths,
        )
        order = WorkOrder(
            contract_id=record.contract_id,
            title=record.title,
            description=record.description,
            objective=record.objective,
            writable_paths=list(scope.writable_paths),
            readable_paths=list(scope.readable_paths),
            skill=metadata.skill,
            check_profile=metadata.check_profile,
            status=record.status,
            assignees=list(record.assignees),
        )
        return order, scope, profile

    def _require_skill(self, name: str) -> None:
        base = self.skills_root / "skills" / name
        if not (base / "skill.json").is_file() and not (base / "SKILL.md").is_file():
            raise SetupError(
                f"unknown skill {name!r} under {self.skills_root / 'skills'}"
            )

    def _runtime(self, provider: Provider) -> Runtime:
        return Runtime(
            self.skills_root,
            provider=provider,
            max_requests=self.max_requests,
            store=self.store,
        )

    def _read_readable(
        self,
        root: Path,
        scope: ContractScope,
        *,
        protected_paths: Sequence[str] = (),
        sensitive_paths: Sequence[str] = (),
    ) -> Tuple[str, List[str]]:
        chunks: List[str] = []
        skipped: List[str] = []
        used = 0

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            prefix = "" if rel_dir == "." else Path(rel_dir).as_posix() + "/"
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not is_sensitive(prefix + name, sensitive_paths)
            )
            for name in sorted(filenames):
                rel = prefix + name
                if is_sensitive(rel, sensitive_paths):
                    continue
                is_protected = any(glob_match(p, rel) for p in protected_paths)
                if not (scope.permits_read(rel) or is_protected):
                    continue
                try:
                    target = resolve_within(root, rel)
                except ScopeError:
                    skipped.append(f"{rel} (symlink escapes the repository)")
                    continue
                try:
                    data = target.read_bytes()
                except OSError:
                    skipped.append(f"{rel} (unreadable)")
                    continue
                if b"\0" in data[:1024]:
                    skipped.append(f"{rel} (binary)")
                    continue
                if used + len(data) > READABLE_BYTES:
                    skipped.append(f"{rel} (size cap)")
                    continue
                used += len(data)
                chunks.append(
                    f"=== {rel} ===\n{data.decode('utf-8', 'replace')}"
                )
        return "\n\n".join(chunks), skipped

    def _apply_edits(
        self,
        checkout: Checkout,
        edits: List[ProposedEdit],
        scope: ContractScope,
    ) -> List[str]:
        applied: List[str] = []
        for edit in edits:
            rel = normalize_rel_path(edit.path)
            if edit.op not in ("replace", "delete"):
                raise ValueError(f"unsupported op {edit.op!r} for {rel}")
            if not scope.permits_write(rel):
                raise ScopeError(f"path {rel!r} is outside writable_paths")
            entry = checkout.worktree_path / rel
            if edit.op == "replace":
                if entry.is_symlink():
                    raise ValueError(f"refusing to write through symlink {rel!r}")
                target = resolve_within(checkout.worktree_path, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(edit.content, encoding="utf-8")
            else:
                if entry.is_symlink():
                    entry.unlink()
                else:
                    target = resolve_within(checkout.worktree_path, rel)
                    if target.is_dir():
                        raise ValueError(f"cannot delete directory {rel!r}")
                    target.unlink(missing_ok=True)
            if rel not in applied:
                applied.append(rel)
        return applied

    def _run_check(self, profile: CheckProfile, cwd: Path) -> _CheckResult:
        env = {key: os.environ[key] for key in _SAFE_CHECK_ENV_KEYS if key in os.environ}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory(prefix="living_check_home_") as check_home:
            home_path = Path(check_home)
            env["HOME"] = check_home
            tmp_env = env.get("TMPDIR") or env.get("TEMP") or env.get("TMP")
            cmd, _ = wrap_check_command(
                profile.command,
                worktree=cwd,
                check_home=home_path,
                tmp_dir=Path(tmp_env) if tmp_env else None,
                mode=self.sandbox,
            )
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=env,
                    preexec_fn=_rlimit_preexec(profile.timeout_s),
                )
            except OSError as exc:
                return _CheckResult(
                    passed=False,
                    output=f"cannot run check: {exc}",
                    infrastructure_error=True,
                )

            try:
                output, timed_out, truncated = _read_bounded(
                    proc, profile.timeout_s, CHECK_OUTPUT_BYTES
                )
            finally:
                if proc.poll() is None:
                    _kill_group(proc)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

        text = output.decode("utf-8", "replace")
        if truncated:
            text += f"\n...[truncated at {CHECK_OUTPUT_BYTES} bytes]"
        if timed_out:
            return _CheckResult(
                passed=False,
                output=f"check timed out after {profile.timeout_s:g}s\n{text}",
            )
        return _CheckResult(passed=proc.returncode == 0, output=text)

    def _dispose(self, contract_id: str, kind: str) -> str:
        try:
            if kind == "transient":
                try:
                    self.gateway.release(contract_id)
                    return "released"
                except RtgitError:
                    self.gateway.abandon(contract_id)
                    return "abandoned"

            try:
                self.gateway.reject(contract_id)
                return "rejected"
            except RtgitError:
                self.gateway.abandon(contract_id)
                return "abandoned"
        except Exception as exc:
            return f"disposition-failed: {exc}"

    def reconcile(self, contract_id: str, *, dry_run: bool = False) -> RunOutcome:
        """Finish or clean a partial `living/<id>` branch left by a crash."""
        try:
            lock = RepoLock(self.repo_path)
        except CheckoutError as exc:
            raise SetupError(str(exc)) from exc
        try:
            with lock:
                return self._reconcile_locked(contract_id, dry_run=dry_run)
        except CheckoutError as exc:
            raise SetupError(str(exc)) from exc

    def _reconcile_locked(self, contract_id: str, *, dry_run: bool) -> RunOutcome:
        try:
            live = self.gateway.load_contract(contract_id)
        except RtgitError as exc:
            raise SetupError(str(exc)) from exc

        try:
            checkout = Checkout.open_existing(self.repo_path, contract_id)
        except CheckoutError as exc:
            return RunOutcome(
                contract_id=contract_id,
                status="reconcile-failed",
                error=str(exc),
                reason=str(exc),
            )
        if checkout is None:
            return RunOutcome(
                contract_id=contract_id,
                status="nothing-to-reconcile",
                reason=f"no living/{contract_id} branch",
            )

        try:
            branch_head = checkout.branch_head()
            branch_record = checkout.read_branch_contract()
        except CheckoutError as exc:
            return RunOutcome(
                contract_id=contract_id,
                status="reconcile-failed",
                error=str(exc),
                reason=str(exc),
            )

        if branch_record is not None and branch_record.status == "verified":
            cleanup_error = None
            if not dry_run:
                cleanup_error = self._cleanup_reconcile(checkout, keep_branch=True)
            return RunOutcome(
                contract_id=contract_id,
                status=(
                    "would-reconcile-verified" if dry_run else "reconciled-verified"
                ),
                verified=not dry_run,
                branch=checkout.branch,
                commit=branch_head,
                reason="branch is already verified; orphan worktree removed",
                cleanup_error=cleanup_error,
                error=(f"cleanup failed: {cleanup_error}" if cleanup_error else None),
            )

        if branch_record is not None and branch_record.status in {
            "accepted",
            "active",
            "completed",
        }:
            evidence_commit = self._passing_evidence_commit(
                branch_record, checkout, branch_head
            )
            if evidence_commit is not None:
                if dry_run:
                    return RunOutcome(
                        contract_id=contract_id,
                        status="would-reconcile-verified",
                        verified=True,
                        branch=checkout.branch,
                        commit=evidence_commit,
                        reason=(
                            "evidence is attached; complete/verify would be "
                            "finished"
                        ),
                    )
                try:
                    checkout.ensure_worktree()
                    gateway = (
                        self.gateway.at_path(checkout.worktree_path)
                        if hasattr(self.gateway, "at_path")
                        else self.gateway
                    )
                    if branch_record.status != "completed":
                        gateway.complete(contract_id)
                    gateway.verify(
                        contract_id, commit=evidence_commit, method="automated"
                    )
                except (CheckoutError, RtgitError) as exc:
                    cleanup_error = self._cleanup_reconcile(
                        checkout, keep_branch=False
                    )
                    disposition = self._dispose_if_open(live)
                    return RunOutcome(
                        contract_id=contract_id,
                        status="reconciled-cleaned",
                        reason=(
                            f"verify failed ({exc}); branch removed; "
                            f"contract {disposition}"
                        ),
                        error=str(exc),
                        cleanup_error=cleanup_error,
                    )
                cleanup_error = self._cleanup_reconcile(checkout, keep_branch=True)
                return RunOutcome(
                    contract_id=contract_id,
                    status="reconciled-verified",
                    verified=True,
                    branch=checkout.branch,
                    commit=evidence_commit,
                    reason="completed evidence verified",
                    cleanup_error=cleanup_error,
                    error=(
                        f"cleanup failed: {cleanup_error}"
                        if cleanup_error
                        else None
                    ),
                )

        if dry_run:
            return RunOutcome(
                contract_id=contract_id,
                status="would-reconcile-clean",
                reason=(
                    "branch is incomplete; it would be removed and the contract "
                    "released"
                ),
            )

        cleanup_error = self._cleanup_reconcile(checkout, keep_branch=False)
        disposition = self._dispose_if_open(live)
        return RunOutcome(
            contract_id=contract_id,
            status="reconciled-cleaned",
            reason=f"incomplete branch removed; contract {disposition}",
            cleanup_error=cleanup_error,
            error=(f"cleanup failed: {cleanup_error}" if cleanup_error else None),
        )

    @staticmethod
    def _passing_evidence_commit(
        record: ContractRecord, checkout: Checkout, branch_head: str
    ) -> Optional[str]:
        evidence = record.completion.get("evidence") or []
        if not isinstance(evidence, list):
            return None
        for entry in reversed(evidence):
            if not isinstance(entry, dict) or entry.get("result") != "pass":
                continue
            commit = entry.get("commit")
            if (
                isinstance(commit, str)
                and commit
                and checkout.is_ancestor(commit, branch_head)
            ):
                return commit
        return None

    def _cleanup_reconcile(
        self, checkout: Checkout, *, keep_branch: bool
    ) -> Optional[str]:
        try:
            checkout.cleanup(success=keep_branch)
            return None
        except Exception as exc:
            return str(exc)

    def _dispose_if_open(self, record: ContractRecord) -> str:
        if record.status in {
            "verified",
            "rejected",
            "cancelled",
            "abandoned",
            "superseded",
        }:
            return f"left-{record.status}"
        return self._dispose(record.contract_id, "transient")


def _usage(result) -> int:
    usage = getattr(result, "usage", None)
    if usage is None or not usage.total_tokens:
        return 0
    return int(usage.total_tokens)


def _cap(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return (
        encoded[:limit].decode("utf-8", "replace")
        + f"\n...[truncated at {limit} bytes]"
    )


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _rlimit_preexec(timeout_s: float):
    """Child preexec that bounds CPU time and open file descriptors on POSIX."""
    if os.name != "posix":
        return None
    try:
        import resource
    except ImportError:
        return None

    def apply() -> None:
        try:
            cpu = max(1, int(timeout_s) + 5)
            soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
            limit = cpu if hard == resource.RLIM_INFINITY else min(cpu, hard)
            if soft == resource.RLIM_INFINITY or soft > limit:
                resource.setrlimit(resource.RLIMIT_CPU, (limit, hard))
        except (OSError, ValueError):
            pass
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            cap = 1024 if hard == resource.RLIM_INFINITY else min(1024, hard)
            if soft == resource.RLIM_INFINITY or soft > cap:
                resource.setrlimit(resource.RLIMIT_NOFILE, (cap, hard))
        except (OSError, ValueError):
            pass

    return apply


def _read_bounded(
    proc: subprocess.Popen, timeout_s: float, limit: int
) -> Tuple[bytes, bool, bool]:
    """Read stdout incrementally, keeping at most `limit` bytes in memory.

    Output beyond the cap is discarded but the pipe keeps draining, so a check
    that writes gigabytes costs O(1) memory. The deadline is enforced with
    non-blocking reads and a selector, and a timed-out process group is killed.
    """
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)  # skl-lint: allow (selectors, not SKL)
    buf = bytearray()
    truncated = False
    timed_out = False
    deadline = time.monotonic() + timeout_s

    def consume(chunk: bytes) -> None:
        nonlocal truncated
        room = limit - len(buf)
        if room > 0:
            buf.extend(chunk[:room])
        if len(chunk) > room:
            truncated = True

    try:
        while True:
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                break
            if selector.select(timeout=min(deadline - now, 0.1)):
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                consume(chunk)
            elif proc.poll() is not None:
                break
    finally:
        selector.close()

    if not timed_out and proc.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
        else:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True

    if timed_out:
        _kill_group(proc)

    drain_deadline = time.monotonic() + 2.0
    while time.monotonic() < drain_deadline:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            if proc.poll() is not None:
                break
            time.sleep(0.01)
            continue
        except OSError:
            break
        if not chunk:
            break
        consume(chunk)

    return bytes(buf), timed_out, truncated
