"""Typed dataclasses for WorkOrders, proposals, verification, and outcomes."""

import copy
from dataclasses import dataclass, field
from typing import Any, List, Literal, Mapping, Optional, Tuple


@dataclass
class WorkOrder:
    """living-repo's projection of a Contract: what to do and what it may touch."""

    contract_id: str
    title: str
    description: str
    objective: str
    writable_paths: List[str]
    readable_paths: List[str]
    skill: str
    check_profile: str
    status: str
    assignees: List[str] = field(default_factory=list)


@dataclass
class WorkInput:
    """Input sent to a worker skill."""

    contract_id: str
    title: str
    objective: str
    writable_paths: List[str]
    file_contents: str
    check_output: str = ""
    skipped: List[str] = field(default_factory=list)


@dataclass
class ProposedEdit:
    """Typed arguments for the host-owned propose_edit tool."""

    path: str
    op: Literal["replace", "delete"]
    reason: str
    content: str = ""


@dataclass
class VerificationInput:
    """Input sent to the reject-only verifier skill."""

    contract_id: str
    title: str
    objective: str
    writable_paths: List[str]
    changed_paths: List[str]
    diff: str
    check_passed: bool
    check_output: str


@dataclass
class VerificationVerdict:
    """Typed output from the verifier skill."""

    approved: bool
    reason: str


@dataclass
class RunOutcome:
    """Result of processing one Contract through the living-repo loop."""

    contract_id: str
    skill: str = ""
    status: str = ""
    applied_paths: List[str] = field(default_factory=list)
    check_passed: bool = False
    verified: bool = False
    dry_run: bool = False
    reason: str = ""
    tokens_used: int = 0
    error: Optional[str] = None
    branch: Optional[str] = None
    commit: Optional[str] = None
    cleanup_error: Optional[str] = None


@dataclass(frozen=True)
class ContractRef:
    """Compact RTGit contract entry returned by `contract list --json`."""

    contract_id: str
    status: str = "proposed"
    assignees: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ContractRecord:
    """The full committed contract JSON, read from `.rtgit/contracts/<id>.json`."""

    contract_id: str
    status: str
    assignees: Tuple[str, ...]
    intent: Mapping[str, Any]
    scope: Mapping[str, Any]
    constraints: Mapping[str, Any]
    completion: Mapping[str, Any]
    verification: Optional[Mapping[str, Any]]
    raw: Mapping[str, Any]

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "ContractRecord":
        if not isinstance(raw, Mapping):
            raise ValueError("contract JSON must be an object")
        contract_id = raw.get("contract_id")
        if not isinstance(contract_id, str) or not contract_id:
            raise ValueError("contract JSON has no contract_id")
        status = raw.get("status")
        if not isinstance(status, str) or not status:
            raise ValueError("contract JSON has no status")
        assignees = raw.get("assignees")
        if assignees is None:
            assignees = []
        if not isinstance(assignees, list):
            raise ValueError("contract assignees must be an array")

        intent = raw.get("intent") or {}
        scope = raw.get("scope") or {}
        constraints = raw.get("constraints") or {}
        completion = raw.get("completion") or {}
        for label, value in (
            ("intent", intent),
            ("scope", scope),
            ("constraints", constraints),
            ("completion", completion),
        ):
            if not isinstance(value, Mapping):
                raise ValueError(f"contract {label} must be an object")

        return cls(
            contract_id=contract_id,
            status=status,
            assignees=tuple(str(a) for a in assignees),
            intent=intent,
            scope=scope,
            constraints=constraints,
            completion=completion,
            verification=raw.get("verification"),
            raw=dict(raw),
        )

    @property
    def title(self) -> str:
        return str(self.intent.get("title", ""))

    @property
    def description(self) -> str:
        return str(self.intent.get("description", ""))

    @property
    def objective(self) -> str:
        return str(self.intent.get("objective", ""))

    @property
    def claims(self) -> List[Any]:
        claims = self.scope.get("claims") or []
        return list(claims) if isinstance(claims, list) else []

    def update_payload(
        self,
        *,
        status: Optional[str] = None,
        assignees: Optional[Tuple[str, ...]] = None,
    ) -> dict:
        """Full contract JSON for `contract update --file -`, preserving fields."""
        payload = copy.deepcopy(dict(self.raw))
        if status is not None:
            payload["status"] = status
        if assignees is not None:
            payload["assignees"] = list(assignees)
        return payload
