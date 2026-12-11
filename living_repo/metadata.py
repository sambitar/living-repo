"""Parse the versioned living-repo metadata block from a contract description."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re

from .errors import MetadataError

_OPEN = re.compile(r"^```living-repo[ \t]*$")
_CLOSE = re.compile(r"^```[ \t]*$")
_SKILL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ALLOWED_KEYS = {"v", "skill", "check_profile"}


@dataclass(frozen=True)
class ContractMetadata:
    """Machine-readable instructions carried inside a committed Contract."""

    skill: str
    check_profile: str
    v: int = 1


def parse_metadata(description: str) -> ContractMetadata:
    """Require exactly one valid `living-repo` fenced JSON block."""
    blocks = _extract_blocks(description or "")
    if not blocks:
        raise MetadataError("contract description has no ```living-repo block")
    if len(blocks) > 1:
        raise MetadataError(
            f"contract description has {len(blocks)} ```living-repo blocks; exactly one is required"
        )

    try:
        data = json.loads(blocks[0].strip())
    except json.JSONDecodeError as exc:
        raise MetadataError(
            f"```living-repo block is not valid JSON: {exc.msg} (line {exc.lineno})"
        ) from None

    if not isinstance(data, dict):
        raise MetadataError("```living-repo block must contain a JSON object")

    unknown = set(data) - _ALLOWED_KEYS
    if unknown:
        raise MetadataError(
            f"unknown key(s) in ```living-repo block: {', '.join(sorted(unknown))}"
        )

    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise MetadataError(f"unsupported ```living-repo version {version!r}; expected 1")

    skill = data.get("skill")
    if not isinstance(skill, str) or not _SKILL.match(skill):
        raise MetadataError(f"invalid skill name {skill!r} in ```living-repo block")

    profile = data.get("check_profile")
    if not isinstance(profile, str) or not _PROFILE.match(profile):
        raise MetadataError(
            f"invalid check_profile {profile!r} in ```living-repo block"
        )

    return ContractMetadata(skill=skill, check_profile=profile, v=version)


def _extract_blocks(description: str) -> list:
    blocks = []
    lines = description.splitlines()
    index = 0
    while index < len(lines):
        if _OPEN.match(lines[index]):
            body = []
            index += 1
            while index < len(lines) and not _CLOSE.match(lines[index]):
                body.append(lines[index])
                index += 1
            if index >= len(lines):
                raise MetadataError("unterminated ```living-repo block")
            blocks.append("\n".join(body))
        index += 1
    return blocks
