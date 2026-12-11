"""Load trusted, repository-committed check-profile configuration."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tomllib
from types import MappingProxyType
from typing import Mapping, Tuple

from .errors import ConfigError

CONFIG_FILENAME = ".living-repo.toml"

_TOP_LEVEL_KEYS = {"check_profiles", "sensitive_paths"}
_PROFILE_KEYS = {"command", "timeout_s", "protected_paths"}
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class CheckProfile:
    """A named, repository-committed acceptance check."""

    name: str
    command: Tuple[str, ...]
    timeout_s: float
    protected_paths: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoConfig:
    """Trusted configuration read from the repository, not from a contract."""

    profiles: Mapping[str, CheckProfile]
    sensitive_paths: Tuple[str, ...] = ()
    source: str = "HEAD"

    def profile(self, name: str) -> CheckProfile:
        try:
            return self.profiles[name]
        except KeyError:
            raise ConfigError(
                f"unknown check profile {name!r}; known: {sorted(self.profiles)}"
            ) from None


def load_config(repo_root: Path, *, ref: str = "HEAD") -> RepoConfig:
    """Read and parse the config from `ref`, or from the worktree when not a git repo."""
    root = Path(repo_root)
    text, source = _read_config_text(root, ref)
    return parse_config(text, source=source)


def _read_config_text(root: Path, ref: str) -> Tuple[str, str]:
    if _is_git_repo(root):
        proc = subprocess.run(
            ["git", "-C", str(root), "show", f"{ref}:{CONFIG_FILENAME}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise ConfigError(
                f"{CONFIG_FILENAME} is not available at {ref}: "
                f"{proc.stderr.strip() or 'file missing from the committed tree'}"
            )
        return proc.stdout, ref

    path = root / CONFIG_FILENAME
    try:
        return path.read_text(encoding="utf-8"), "worktree"
    except FileNotFoundError:
        raise ConfigError(f"{CONFIG_FILENAME} not found in {root}") from None
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from None


def _is_git_repo(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def parse_config(text: str, *, source: str = "HEAD") -> RepoConfig:
    """Parse config text strictly; unknown keys and shell strings are rejected."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid {CONFIG_FILENAME}: {exc}") from None

    unknown = set(data) - _TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError(
            f"unknown key(s) in {CONFIG_FILENAME}: {', '.join(sorted(unknown))}"
        )

    raw_profiles = data.get("check_profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ConfigError("check_profiles must be a table of named profiles")

    profiles = {}
    for name, raw in raw_profiles.items():
        if not isinstance(name, str) or not _PROFILE_NAME.match(name):
            raise ConfigError(f"invalid check profile name {name!r}")
        profiles[name] = _parse_profile(name, raw)

    sensitive = _string_list(
        data.get("sensitive_paths", []),
        "sensitive_paths",
    )
    return RepoConfig(
        profiles=MappingProxyType(profiles),
        sensitive_paths=tuple(sensitive),
        source=source,
    )


def _parse_profile(name: str, raw: object) -> CheckProfile:
    if not isinstance(raw, dict):
        raise ConfigError(f"check profile {name!r} must be a table")

    unknown = set(raw) - _PROFILE_KEYS
    if unknown:
        raise ConfigError(
            f"unknown key(s) in check profile {name!r}: {', '.join(sorted(unknown))}"
        )

    command = raw.get("command")
    if isinstance(command, str):
        raise ConfigError(
            f"check profile {name!r} command must be an argv array, not a shell string"
        )
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and arg for arg in command)
    ):
        raise ConfigError(
            f"check profile {name!r} command must be a non-empty array of non-empty strings"
        )

    if "timeout_s" not in raw:
        raise ConfigError(f"check profile {name!r} must set timeout_s")
    timeout = raw["timeout_s"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ConfigError(f"check profile {name!r} timeout_s must be a positive number")

    protected = _string_list(
        raw.get("protected_paths", []),
        f"check profile {name!r} protected_paths",
    )
    return CheckProfile(
        name=name,
        command=tuple(command),
        timeout_s=float(timeout),
        protected_paths=tuple(protected),
    )


def _string_list(value: object, label: str) -> list:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ConfigError(f"{label} must be an array of non-empty strings")
    return list(value)
