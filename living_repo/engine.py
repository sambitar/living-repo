"""Living Repo execution loop: resolve -> claim -> Checkout -> propose -> check -> audit -> verify -> settle."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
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
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.gateway = gateway
        self.provider = provider or default_provider()
        self.verifier_provider = verifier_provider
        self.skills_root = Path(skills_root) if skills_root else SKILLS_DIR
        self.max_requests = max_requests
        self.store = SqliteStore(str(db_path)) if db_path else None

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
            return RunOutcome(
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
                except Exception:
                    pass
            if not success:
                status = self._dispose(contract_id, failure_kind)

        return RunOutcome(
            contract_id=contract_id,
            skill=order.skill,
            status=status,
            applied_paths=applied,
            check_passed=False,
            verified=False,
            reason=reason,
            tokens_used=tokens,
            error=reason,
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
            env["HOME"] = check_home
            try:
                proc = subprocess.Popen(
                    list(profile.command),
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=env,
                )
            except OSError as exc:
                return _CheckResult(
                    passed=False,
                    output=f"cannot run check: {exc}",
                    infrastructure_error=True,
                )

            try:
                output, _ = proc.communicate(timeout=profile.timeout_s)
                timed_out = False
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                output, _ = proc.communicate()
                timed_out = True

        text = _cap(output.decode("utf-8", "replace"), CHECK_OUTPUT_BYTES)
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
