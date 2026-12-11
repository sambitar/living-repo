"""Generate contract-first SKL skill packages for living-repo."""

from pathlib import Path
from typing import Optional

from skl import SkillSpec, Tool, create_skill

from .contracts import ProposedEdit, VerificationInput, VerificationVerdict, WorkInput

PACKAGE_ROOT = Path(__file__).resolve().parent


def setup_skills(root: Optional[Path] = None, *, force: bool = False) -> None:
    """Create the test_healer, doc_syncer, and verifier skill packages."""
    target = Path(root) if root else PACKAGE_ROOT
    propose_edit = Tool(
        name="propose_edit",
        description=(
            "Replace the full content of a file, or delete it, inside writable_paths."
        ),
        input=ProposedEdit,
    )

    specs = [
        SkillSpec(
            name="test_healer",
            description="Diagnose a failing check and propose minimal scoped fixes.",
            task=(
                "Inspect the objective, failing check_output, writable paths, and "
                "read-only file contents (including protected test files), then "
                "propose minimal edits using `propose_edit` (op `replace` or "
                "`delete`) so the acceptance check passes."
            ),
            input=WorkInput,
            tools=[propose_edit],
            rules=[
                "Never propose edits outside `writable_paths`.",
                "Use `replace` with the full file content, or `delete` to remove a file.",
                "Keep changes minimal and focused on the failing check.",
            ],
        ),
        SkillSpec(
            name="doc_syncer",
            description="Update documentation to stay accurate with code changes.",
            task=(
                "Inspect the objective, writable paths, and file contents, then "
                "propose documentation edits using `propose_edit`."
            ),
            input=WorkInput,
            tools=[propose_edit],
            rules=[
                "Only propose edits to documentation files in `writable_paths`.",
                "Do not invent undocumented flags or APIs.",
            ],
        ),
        SkillSpec(
            name="verifier",
            description="Reject-only review of a proposed change against the contract.",
            task=(
                "Review the objective, writable paths, changed paths, unified diff, "
                "and check output. Approve only if the diff stays inside "
                "`writable_paths` and the change addresses the objective."
            ),
            input=VerificationInput,
            output=VerificationVerdict,
            rules=[
                "Reject if the diff touches any path outside `writable_paths`.",
                "Reject if the change does not address the objective.",
                "The check has already passed; you can only reject, never approve a failing check.",
            ],
        ),
    ]

    for spec in specs:
        create_skill(spec, root=target, force=force)


if __name__ == "__main__":
    setup_skills(force=True)
    print(f"Created skill packages in {PACKAGE_ROOT / 'skills'}")
