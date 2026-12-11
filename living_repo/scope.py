"""Claims, segment-aware glob matching, and repository path guards."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence, Tuple

from .config import CONFIG_FILENAME
from .errors import ClaimError, ScopeError

WRITE_CAPABLE_MODES = frozenset({"exclusive", "shared"})
FILE_CLAIM_TYPES = frozenset({"file_glob"})

SENSITIVE_PATTERNS = (
    ".env*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".ssh/**",
    ".git/**",
)

_SENSITIVE_DIRS = frozenset({".git", ".ssh"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SSH_KEY_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")


@dataclass(frozen=True)
class Claim:
    """A permission asserted by a Contract."""

    claim_id: str
    mode: str
    resource_type: str
    pattern: str
    purpose: str = ""


@dataclass(frozen=True)
class ContractScope:
    """Write authority and read access derived from file claims."""

    writable_paths: Tuple[str, ...] = ()
    readable_paths: Tuple[str, ...] = ()

    def permits_write(self, rel_path: str) -> bool:
        rel = normalize_rel_path(rel_path)
        return not is_sensitive(rel) and any(
            glob_match(pattern, rel) for pattern in self.writable_paths
        )

    def permits_read(self, rel_path: str) -> bool:
        rel = normalize_rel_path(rel_path)
        return not is_sensitive(rel) and any(
            glob_match(pattern, rel) for pattern in self.readable_paths
        )


def parse_claims(contract: Mapping) -> Tuple[Claim, ...]:
    """Extract claims from a contract JSON object; fail closed on unknown file modes."""
    scope = contract.get("scope")
    if scope is None:
        scope = {}
    if not isinstance(scope, Mapping):
        raise ClaimError("contract scope must be an object")
    raw_claims = scope.get("claims") or []
    if not isinstance(raw_claims, list):
        raise ClaimError("contract scope.claims must be an array")

    claims = []
    for raw in raw_claims:
        if not isinstance(raw, Mapping):
            raise ClaimError("each claim must be an object")

        mode = raw.get("mode")
        if not isinstance(mode, str) or not mode:
            raise ClaimError("claim has no mode")

        resource = raw.get("resource")
        if not isinstance(resource, Mapping):
            raise ClaimError("claim has no resource object")

        resource_type = resource.get("type")
        if resource_type not in FILE_CLAIM_TYPES:
            # Non-file claims (APIs, tickets, ...) never grant repository scope.
            continue

        if mode not in WRITE_CAPABLE_MODES:
            raise ClaimError(
                f"unsupported file-claim mode {mode!r}; refusing to guess write authority"
            )

        pattern = resource.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ClaimError(f"file claim {raw.get('claim_id')!r} has no pattern")

        claims.append(
            Claim(
                claim_id=str(raw.get("claim_id", "")),
                mode=mode,
                resource_type=resource_type,
                pattern=normalize_pattern(pattern),
                purpose=str(raw.get("purpose", "")),
            )
        )
    return tuple(claims)


def build_scope(
    claims: Iterable[Claim],
    *,
    sensitive_paths: Sequence[str] = (),
    protected_paths: Sequence[str] = (),
) -> ContractScope:
    """Derive scope and refuse contracts that target sensitive or protected paths."""
    writable = []
    readable = []
    for claim in claims:
        readable.append(claim.pattern)
        if claim.mode in WRITE_CAPABLE_MODES:
            writable.append(claim.pattern)

    for pattern in readable:
        if claim_targets_sensitive(pattern):
            raise ClaimError(f"claim {pattern!r} targets a sensitive path")

    for protected in (CONFIG_FILENAME, *protected_paths):
        protected_pattern = normalize_pattern(protected)
        for pattern in writable:
            if patterns_overlap(pattern, protected_pattern):
                raise ClaimError(
                    f"claim {pattern!r} overlaps protected path {protected!r}"
                )

    return ContractScope(
        writable_paths=tuple(dict.fromkeys(writable)),
        readable_paths=tuple(dict.fromkeys(readable)),
    )


def normalize_pattern(raw: str) -> str:
    """Normalize a claim/protected pattern; reject escapes."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ClaimError("path pattern must be a non-empty string")
    posix = PurePosixPath(raw.replace("\\", "/"))
    if posix.is_absolute() or any(part == ".." for part in posix.parts):
        raise ClaimError(f"pattern {raw!r} escapes the repository root")
    pattern = posix.as_posix()
    if pattern in ("", "."):
        raise ClaimError(f"invalid pattern {raw!r}")
    return pattern


def normalize_rel_path(raw: str) -> str:
    """Normalize a concrete repository-relative path; reject escapes."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ScopeError("path must be a non-empty string")
    posix = PurePosixPath(raw.replace("\\", "/"))
    if posix.is_absolute() or any(part == ".." for part in posix.parts):
        raise ScopeError(f"path {raw!r} escapes the repository root")
    rel = posix.as_posix()
    if rel in ("", "."):
        raise ScopeError(f"invalid path {raw!r}")
    return rel


def resolve_within(repo_root: Path, rel_path: str) -> Path:
    """Resolve a relative path, refusing symlinks that escape the repository."""
    rel = normalize_rel_path(rel_path)
    root = Path(repo_root).resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise ScopeError(f"path {rel_path!r} escapes the repository root")
    return target


def glob_match(pattern: str, rel_path: str) -> bool:
    """Segment-aware glob: `*` stays inside a segment, `**` crosses segments."""
    return _match_segments(pattern.split("/"), rel_path.split("/"))


def _match_segments(pattern: Sequence[str], parts: Sequence[str]) -> bool:
    if not pattern:
        return not parts
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if _match_segments(rest, parts):
            return True
        return bool(parts) and _match_segments(pattern, parts[1:])
    if not parts:
        return False
    return fnmatch.fnmatchcase(parts[0], head) and _match_segments(rest, parts[1:])


def literal_prefix(pattern: str) -> Tuple[str, ...]:
    """Segments before the first wildcard; used for conservative overlap checks."""
    segments = pattern.split("/")
    for index, segment in enumerate(segments):
        if any(char in segment for char in "*?["):
            return tuple(segments[:index])
    return tuple(segments)


def patterns_overlap(left: str, right: str) -> bool:
    """Conservative: true when two patterns could name a common path."""
    left_prefix = literal_prefix(normalize_pattern(left))
    right_prefix = literal_prefix(normalize_pattern(right))
    shared = min(len(left_prefix), len(right_prefix))
    return left_prefix[:shared] == right_prefix[:shared]


def claim_targets_sensitive(pattern: str) -> bool:
    """True when a claim explicitly names a sensitive directory or file family.

    Bare `*`/`**` segments are deliberately not refused here: they are common in
    legitimate claims and the per-path guard still prevents any sensitive file
    from being read or written.
    """
    segments = normalize_pattern(pattern).split("/")
    if any(segment.casefold() in _SENSITIVE_DIRS for segment in segments):
        return True

    last = segments[-1].casefold()
    if last in ("*", "**"):
        return False
    if last.startswith(".env"):
        return True
    if last == "id_*" or last.startswith(_SSH_KEY_PREFIXES):
        return True
    return any(last.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def is_sensitive(rel_path: str, extra_patterns: Sequence[str] = ()) -> bool:
    """Per-path guard: secrets, keys, and git metadata are never readable or writable."""
    rel = normalize_rel_path(rel_path).casefold()
    segments = rel.split("/")
    if any(segment in _SENSITIVE_DIRS for segment in segments):
        return True

    basename = segments[-1]
    for raw in (*SENSITIVE_PATTERNS, *extra_patterns):
        pattern = raw.replace("\\", "/").casefold()
        if "/" in pattern:
            if glob_match(pattern, rel):
                return True
        elif fnmatch.fnmatchcase(basename, pattern):
            return True
    return False


def is_within(root: Path, target: Path) -> bool:
    """True when `target` resolves to `root` or a descendant of it."""
    resolved_root = Path(root).resolve()
    resolved_target = Path(target).resolve()
    return resolved_target == resolved_root or resolved_root in resolved_target.parents
