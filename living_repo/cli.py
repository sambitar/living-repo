"""CLI for the living-repo demo and RTGit contract processing."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import List, Optional

from skl import Completion, default_provider

from .contracts import ContractRef, RunOutcome
from .checkout import living_branches
from .engine import LivingEngine
from .errors import CheckoutError, RtgitError, SetupError
from .rtgit import CliRtgitGateway, MemoryRtgitGateway


class DemoProvider:
    """Deterministic offline provider that heals the demo bug and verifies it."""

    model = "demo-healer"

    def complete(
        self,
        *,
        system: str,
        user: str,
        model: Optional[str] = None,
        name: Optional[str] = None,
        response_format: Optional[dict] = None,
        history=None,
    ) -> Completion:
        if name == "verifier":
            payload = json.loads(user)
            approved = bool(payload.get("check_passed", False))
            reason = (
                "All checks passed within writable scope."
                if approved
                else "Checks failed; rejecting proposed patch."
            )
            return Completion(text=json.dumps({"approved": approved, "reason": reason}))

        plan = {
            "summary": "Fix off-by-one bug in math_utils.add_tax",
            "actions": [
                {
                    "tool": "propose_edit",
                    "arguments": {
                        "path": "math_utils.py",
                        "op": "replace",
                        "content": (
                            "def add_tax(amount: float, rate: float) -> float:\n"
                            "    return round(amount * (1.0 + rate), 2)\n"
                        ),
                        "reason": "Multiply by (1.0 + rate) instead of (1.0 - rate).",
                    },
                    "reason": "Fix tax calculation",
                }
            ],
        }
        return Completion(text=json.dumps(plan))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def run_demo() -> int:
    """Run an end-to-end offline self-healing demo in a temporary git repository."""
    with tempfile.TemporaryDirectory(prefix="living_repo_demo_") as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "demo@example.com")
        _git(repo, "config", "user.name", "Demo")
        (repo / "math_utils.py").write_text(
            "def add_tax(amount: float, rate: float) -> float:\n"
            "    return round(amount * (1.0 - rate), 2)\n",
            encoding="utf-8",
        )
        (repo / "test_math_utils.py").write_text(
            "import unittest\n"
            "from math_utils import add_tax\n\n"
            "class MathTests(unittest.TestCase):\n"
            "    def test_add_tax(self):\n"
            "        self.assertEqual(add_tax(100.0, 0.1), 110.0)\n",
            encoding="utf-8",
        )
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (repo / ".living-repo.toml").write_text(
            "[check_profiles.unit]\n"
            f"command = {json.dumps([sys.executable, '-m', 'unittest', 'test_math_utils.py'])}\n"
            "timeout_s = 120\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "init")

        gateway = MemoryRtgitGateway()
        description = (
            "The tax helper subtracts instead of adding.\n\n"
            "```living-repo\n"
            '{"v": 1, "skill": "test_healer", "check_profile": "unit"}\n'
            "```\n"
        )
        ref = gateway.create_contract(
            title="Fix failing test_add_tax",
            description=description,
            objective="test_add_tax expects add_tax(100.0, 0.1) == 110.0",
            claims=[
                {
                    "claim_id": "clm_1",
                    "mode": "exclusive",
                    "resource": {"type": "file_glob", "pattern": "math_utils.py"},
                }
            ],
        )

        with LivingEngine(repo, gateway, provider=DemoProvider()) as engine:
            outcome = engine.process_contract(ref.contract_id)

        print(f"Contract: {outcome.contract_id}")
        print(f"Skill:    {outcome.skill}")
        print(f"Status:   {outcome.status}")
        print(f"Applied:  {outcome.applied_paths}")
        print(f"Branch:   {outcome.branch}")
        print(f"Commit:   {outcome.commit}")
        print(f"Verified: {outcome.verified} ({outcome.reason})")
        return 0 if outcome.verified else 1


def run_repo(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"not a directory: {repo}", file=sys.stderr)
        return 2
    if not args.actor:
        print(
            "an RTGit actor is required: pass --actor or set LIVING_REPO_ACTOR",
            file=sys.stderr,
        )
        return 2

    try:
        gateway = CliRtgitGateway(repo, actor=args.actor, no_sign=args.no_sign)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        refs: List[ContractRef] = (
            [ContractRef(args.contract, status="proposed")]
            if args.contract
            else gateway.list_open()
        )
    except RtgitError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not refs:
        if args.json:
            print("[]")
        else:
            print("nothing to do: no open contracts")
        return 0

    outcomes: List[RunOutcome] = []
    code = 0
    with LivingEngine(
        repo,
        gateway,
        provider=default_provider(),
        sandbox=getattr(args, "sandbox", "auto"),
    ) as engine:
        for ref in refs:
            try:
                outcome = engine.process_contract(
                    ref.contract_id,
                    expected_status=None if args.contract else ref.status,
                    keep_failed=args.keep_failed,
                    dry_run=args.dry_run,
                )
            except SetupError as exc:
                print(f"setup error: {exc}", file=sys.stderr)
                return 2
            outcomes.append(outcome)
            if outcome.cleanup_error:
                print(
                    f"warning: {outcome.contract_id}: cleanup failed: "
                    f"{outcome.cleanup_error}",
                    file=sys.stderr,
                )
            if outcome.dry_run:
                if outcome.status != "valid":
                    code = 1
            elif not outcome.verified:
                code = 1

    if args.json:
        print(json.dumps([asdict(outcome) for outcome in outcomes], indent=2))
    else:
        for outcome in outcomes:
            detail = f" — {outcome.reason}" if outcome.reason else ""
            location = (
                f" ({outcome.branch} {outcome.commit})" if outcome.commit else ""
            )
            print(f"{outcome.contract_id}: {outcome.status}{location}{detail}")
    return code


def run_reconcile(args: argparse.Namespace) -> int:
    """Finish or clean partial `living/<id>` branches left by a crash."""
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"not a directory: {repo}", file=sys.stderr)
        return 2
    if not args.actor:
        print(
            "an RTGit actor is required: pass --actor or set LIVING_REPO_ACTOR",
            file=sys.stderr,
        )
        return 2

    try:
        gateway = CliRtgitGateway(repo, actor=args.actor, no_sign=args.no_sign)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.contract:
        targets = [args.contract]
    else:
        try:
            targets = living_branches(repo)
        except CheckoutError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if not targets:
        if args.json:
            print("[]")
        else:
            print("nothing to reconcile: no living/<id> branches")
        return 0

    outcomes: List[RunOutcome] = []
    code = 0
    with LivingEngine(
        repo,
        gateway,
        provider=default_provider(),
        sandbox=getattr(args, "sandbox", "auto"),
    ) as engine:
        for contract_id in targets:
            try:
                outcome = engine.reconcile(contract_id, dry_run=args.dry_run)
            except SetupError as exc:
                print(f"setup error: {exc}", file=sys.stderr)
                return 2
            outcomes.append(outcome)
            if outcome.cleanup_error:
                print(
                    f"warning: {contract_id}: cleanup failed: "
                    f"{outcome.cleanup_error}",
                    file=sys.stderr,
                )
            if outcome.status == "reconcile-failed" or (
                not args.dry_run
                and outcome.status
                not in {
                    "reconciled-verified",
                    "reconciled-cleaned",
                    "nothing-to-reconcile",
                }
            ):
                code = 1

    if args.json:
        print(json.dumps([asdict(outcome) for outcome in outcomes], indent=2))
    else:
        for outcome in outcomes:
            detail = f" — {outcome.reason}" if outcome.reason else ""
            location = (
                f" ({outcome.branch} {outcome.commit})" if outcome.commit else ""
            )
            print(f"{outcome.contract_id}: {outcome.status}{location}{detail}")
    return code


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="living-repo")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="Run an offline self-healing repository demo")

    run_p = sub.add_parser("run", help="Process open RTGit contracts in a repo")
    run_p.add_argument("repo", nargs="?", default=".", help="Path to a Git/RTGit repo")
    run_p.add_argument("--contract", help="Process one contract id")
    run_p.add_argument(
        "--reconcile",
        action="store_true",
        help="Finish or clean partial living/<id> branches left by a crash",
    )
    run_p.add_argument(
        "--dry-run", action="store_true", help="Validate without claiming or editing"
    )
    run_p.add_argument(
        "--keep-failed",
        action="store_true",
        help="Keep a failed branch and Checkout for inspection",
    )
    run_p.add_argument("--json", action="store_true", help="Print outcomes as JSON")
    run_p.add_argument(
        "--actor",
        default=os.environ.get("LIVING_REPO_ACTOR"),
        help="RTGit participant id (or set LIVING_REPO_ACTOR)",
    )
    run_p.add_argument(
        "--no-sign", action="store_true", help="Development only: commit unsigned"
    )
    run_p.add_argument(
        "--sandbox",
        choices=("auto", "required", "none"),
        default="auto",
        help="OS sandbox mode for acceptance checks (default: auto)",
    )

    args = parser.parse_args(argv)
    if args.cmd == "demo":
        return run_demo()
    if args.reconcile:
        return run_reconcile(args)
    return run_repo(args)


if __name__ == "__main__":
    raise SystemExit(main())
