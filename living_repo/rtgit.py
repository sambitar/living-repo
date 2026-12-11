"""RTGit 0.1.0 contract gateway: real CLI adapter and in-memory double."""

from pathlib import Path
import json
import re
import subprocess
from typing import Callable, Dict, List, Optional, Protocol, Sequence
import uuid

from .contracts import ContractRecord, ContractRef
from .errors import ContractAlreadyClaimed, RtgitError

Runner = Callable[[Sequence[str], Optional[str]], subprocess.CompletedProcess]

_CONTRACT_ID = re.compile(r"^ctr_[A-Za-z0-9]+$")
_TERMINAL_STATUSES = frozenset({"rejected", "cancelled", "abandoned", "superseded"})


def _check_contract_id(contract_id: str) -> str:
    if not isinstance(contract_id, str) or not _CONTRACT_ID.match(contract_id):
        raise RtgitError(f"invalid contract id {contract_id!r}")
    return contract_id


def _default_runner(
    cmd: Sequence[str], input_text: Optional[str]
) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        input=input_text,
    )


class RtgitGateway(Protocol):
    """The contract lifecycle operations living-repo actually needs."""

    def list_open(self) -> List[ContractRef]: ...

    def load_contract(
        self, contract_id: str, *, expected_status: Optional[str] = None
    ) -> ContractRecord: ...

    def claim(self, contract_id: str) -> None: ...

    def accept(self, contract_id: str) -> None: ...

    def activate(self, contract_id: str) -> None: ...

    def attach_evidence(
        self,
        contract_id: str,
        *,
        name: str,
        command: str,
        commit: str,
        result: str = "pass",
        summary: str = "",
    ) -> None: ...

    def complete(self, contract_id: str) -> None: ...

    def verify(
        self, contract_id: str, *, commit: str, method: str = "automated"
    ) -> None: ...

    def reject(self, contract_id: str) -> None: ...

    def abandon(self, contract_id: str) -> None: ...

    def release(self, contract_id: str) -> None: ...

    def at_path(self, repo_path: Path) -> "RtgitGateway": ...


class CliRtgitGateway:
    """Subprocess adapter for `rtgit` 0.1.0.

    `--as` and `--no-sign` are subcommand options, so each call carries them.
    The runner is injectable so argv can be tested without the binary.
    """

    def __init__(
        self,
        repo_path: Path,
        *,
        actor: str,
        binary: str = "rtgit",
        no_sign: bool = False,
        runner: Optional[Runner] = None,
    ) -> None:
        if not actor:
            raise ValueError("an RTGit actor id is required")
        self.repo_path = Path(repo_path)
        self.actor = actor
        self.binary = binary
        self.no_sign = no_sign
        self._runner = runner or _default_runner

    def at_path(self, repo_path: Path) -> "CliRtgitGateway":
        """Return a gateway bound to a worktree checkout with the same actor/options."""
        return CliRtgitGateway(
            repo_path,
            actor=self.actor,
            binary=self.binary,
            no_sign=self.no_sign,
            runner=self._runner,
        )

    def _auth(self) -> List[str]:
        args = ["--as", self.actor]
        if self.no_sign:
            args.append("--no-sign")
        return args

    def _run(self, *args: str, input_text: Optional[str] = None) -> str:
        cmd = [self.binary, "--path", str(self.repo_path), *args]
        proc = self._runner(cmd, input_text)
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout or "").strip()
            if "already has assignees" in message:
                raise ContractAlreadyClaimed(message)
            raise RtgitError(f"rtgit {' '.join(args)} failed: {message}")
        return (proc.stdout or "").strip()

    def list_open(self) -> List[ContractRef]:
        output = self._run("contract", "list", "--open", "--json")
        if not output:
            return []
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RtgitError(f"rtgit contract list returned invalid JSON: {exc}") from None
        if not isinstance(data, list):
            raise RtgitError("rtgit contract list --json did not return an array")

        refs = []
        for item in data:
            if not isinstance(item, dict):
                raise RtgitError("rtgit contract list returned a non-object entry")
            contract_id = item.get("contract_id")
            if not isinstance(contract_id, str):
                raise RtgitError("rtgit contract list entry has no contract_id")
            refs.append(
                ContractRef(
                    contract_id=contract_id,
                    status=str(item.get("status", "proposed")),
                    assignees=tuple(str(a) for a in (item.get("assignees") or ())),
                )
            )
        return refs

    def load_contract(
        self, contract_id: str, *, expected_status: Optional[str] = None
    ) -> ContractRecord:
        _check_contract_id(contract_id)
        path = self.repo_path / ".rtgit" / "contracts" / f"{contract_id}.json"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RtgitError(f"cannot read contract {contract_id}: {exc}") from None
        try:
            raw = json.loads(text)
            record = ContractRecord.from_json(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise RtgitError(f"invalid contract {contract_id}: {exc}") from None

        if record.contract_id != contract_id:
            raise RtgitError(
                f"contract file {path} names {record.contract_id!r}, expected {contract_id!r}"
            )
        if expected_status is not None and record.status != expected_status:
            raise RtgitError(
                f"contract {contract_id} is {record.status!r}, expected {expected_status!r}"
            )
        return record

    def claim(self, contract_id: str) -> None:
        _check_contract_id(contract_id)
        self._run("contract", "claim", contract_id, *self._auth())

    def _transition(self, contract_id: str, status: str) -> None:
        _check_contract_id(contract_id)
        self._run("contract", "transition", contract_id, status, *self._auth())

    def accept(self, contract_id: str) -> None:
        self._transition(contract_id, "accepted")

    def activate(self, contract_id: str) -> None:
        self._transition(contract_id, "active")

    def complete(self, contract_id: str) -> None:
        self._transition(contract_id, "completed")

    def reject(self, contract_id: str) -> None:
        self._transition(contract_id, "rejected")

    def abandon(self, contract_id: str) -> None:
        self._transition(contract_id, "abandoned")

    def attach_evidence(
        self,
        contract_id: str,
        *,
        name: str,
        command: str,
        commit: str,
        result: str = "pass",
        summary: str = "",
    ) -> None:
        _check_contract_id(contract_id)
        args = [
            "contract",
            "evidence",
            contract_id,
            "--name",
            name,
            "--command",
            command,
            "--result",
            result,
            "--commit",
            commit,
        ]
        if summary:
            args += ["--summary", summary]
        self._run(*args, *self._auth())

    def verify(
        self, contract_id: str, *, commit: str, method: str = "automated"
    ) -> None:
        _check_contract_id(contract_id)
        self._run(
            "contract",
            "verify",
            contract_id,
            "--commit",
            commit,
            "--method",
            method,
            *self._auth(),
        )

    def release(self, contract_id: str) -> None:
        record = self.load_contract(contract_id)
        payload = record.update_payload(status="proposed", assignees=())
        self._run(
            "contract",
            "update",
            contract_id,
            "--file",
            "-",
            *self._auth(),
            input_text=json.dumps(payload),
        )


class MemoryRtgitGateway:
    """In-memory contract lifecycle for offline tests and demos."""

    def __init__(self, *, actor: str = "prt_test") -> None:
        if not actor:
            raise ValueError("an RTGit actor id is required")
        self.actor = actor
        self._contracts: Dict[str, dict] = {}

    def at_path(self, repo_path: Path) -> "MemoryRtgitGateway":
        """In-memory gateway shares state regardless of checkout path."""
        return self

    def create_contract(
        self,
        *,
        title: str,
        description: str = "",
        objective: str = "",
        claims: Sequence[dict] = (),
        assignees: Sequence[str] = (),
        status: str = "proposed",
        constraints: Optional[dict] = None,
        contract_id: Optional[str] = None,
    ) -> ContractRef:
        """Test/demo helper: living-repo itself never authors contracts."""
        cid = contract_id or f"ctr_{uuid.uuid4().hex[:12]}"
        raw = {
            "protocol": "rtgit/v1",
            "contract_id": cid,
            "status": status,
            "assignees": list(assignees),
            "intent": {
                "title": title,
                "description": description,
                "objective": objective,
            },
            "scope": {"claims": [dict(claim) for claim in claims]},
            "constraints": dict(constraints or {"require_test_evidence": True}),
            "completion": {"evidence": []},
            "verification": None,
            "superseded_by": None,
        }
        self._contracts[cid] = raw
        return ContractRef(cid, status, tuple(assignees))

    def list_open(self) -> List[ContractRef]:
        return [
            ContractRef(raw["contract_id"], raw["status"], tuple(raw["assignees"]))
            for raw in self._contracts.values()
            if raw["status"] == "proposed" and not raw["assignees"]
        ]

    def load_contract(
        self, contract_id: str, *, expected_status: Optional[str] = None
    ) -> ContractRecord:
        _check_contract_id(contract_id)
        try:
            raw = self._contracts[contract_id]
        except KeyError:
            raise RtgitError(f"unknown contract {contract_id}") from None
        record = ContractRecord.from_json(raw)
        if expected_status is not None and record.status != expected_status:
            raise RtgitError(
                f"contract {contract_id} is {record.status!r}, expected {expected_status!r}"
            )
        return record

    def _raw(self, contract_id: str) -> dict:
        _check_contract_id(contract_id)
        try:
            return self._contracts[contract_id]
        except KeyError:
            raise RtgitError(f"unknown contract {contract_id}") from None

    def claim(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] != "proposed":
            raise RtgitError(f"contract {contract_id} is {raw['status']}, not proposed")
        if raw["assignees"]:
            raise ContractAlreadyClaimed(f"contract {contract_id} already has assignees")
        raw["assignees"].append(self.actor)

    def accept(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] != "proposed":
            raise RtgitError(f"contract {contract_id} is {raw['status']}, not proposed")
        if not raw["assignees"]:
            raise RtgitError(f"contract {contract_id} must be claimed before accepting")
        raw["status"] = "accepted"

    def activate(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] != "accepted":
            raise RtgitError(f"contract {contract_id} is {raw['status']}, not accepted")
        raw["status"] = "active"

    def complete(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] != "active":
            raise RtgitError(f"contract {contract_id} is {raw['status']}, not active")
        if not raw["completion"]["evidence"]:
            raise RtgitError(f"contract {contract_id} needs evidence before completion")
        raw["status"] = "completed"

    def attach_evidence(
        self,
        contract_id: str,
        *,
        name: str,
        command: str,
        commit: str,
        result: str = "pass",
        summary: str = "",
    ) -> None:
        raw = self._raw(contract_id)
        if raw["status"] in _TERMINAL_STATUSES or raw["status"] == "verified":
            raise RtgitError(f"contract {contract_id} is closed ({raw['status']})")
        raw["completion"]["evidence"].append(
            {
                "kind": "check",
                "name": name,
                "command": command,
                "result": result,
                "commit": commit,
                "summary": summary,
            }
        )

    def verify(
        self, contract_id: str, *, commit: str, method: str = "automated"
    ) -> None:
        raw = self._raw(contract_id)
        if raw["status"] != "completed":
            raise RtgitError(
                f"contract {contract_id} is {raw['status']}; only completed can be verified"
            )
        raw["status"] = "verified"
        raw["verification"] = {
            "verified_commit": commit,
            "verified_by": self.actor,
            "method": method,
        }

    def reject(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        # Offline double: accept/activate cannot be branch-local, so allow
        # rejection from the Checkout-local states the engine produced.
        if raw["status"] in _TERMINAL_STATUSES or raw["status"] == "verified":
            raise RtgitError(
                f"contract {contract_id} cannot be rejected from {raw['status']}"
            )
        raw["status"] = "rejected"

    def abandon(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] in _TERMINAL_STATUSES or raw["status"] == "verified":
            raise RtgitError(f"contract {contract_id} is closed ({raw['status']})")
        raw["status"] = "abandoned"

    def release(self, contract_id: str) -> None:
        raw = self._raw(contract_id)
        if raw["status"] in _TERMINAL_STATUSES or raw["status"] == "verified":
            raise RtgitError(f"contract {contract_id} is closed ({raw['status']})")
        raw["status"] = "proposed"
        raw["assignees"] = []
