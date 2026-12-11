"""OS-level process sandboxing for acceptance checks (macOS sandbox-exec, Linux bwrap)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import List, Literal, Optional, Sequence, Tuple

from .errors import SetupError

SandboxMode = Literal["auto", "required", "none"]
_SANDBOX_PROBED: Optional[str] = None
_SANDBOX_PROBE_DONE = False


def _seatbelt_quote(path: Path) -> str:
    escaped = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_seatbelt_profile(
    *, worktree: Path, check_home: Path, tmp_dir: Optional[Path] = None
) -> str:
    """Build a macOS Seatbelt profile that denies network and host writes."""
    wt = worktree.resolve()
    home = check_home.resolve()
    write_paths = [_seatbelt_quote(wt), _seatbelt_quote(home)]
    if tmp_dir is not None:
        write_paths.append(_seatbelt_quote(tmp_dir.resolve()))

    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        '(deny file-write* (subpath "/"))',
        "(allow file-write* "
        + " ".join(f"(subpath {p})" for p in write_paths)
        + ' (literal "/dev/null") (subpath "/dev"))',
    ]

    real_home = os.environ.get("HOME")
    if real_home:
        home_path = Path(real_home).resolve()
        secret_dirs = [home_path / name for name in (".ssh", ".aws", ".config", ".gnupg")]
        lines.append(
            "(deny file-read* "
            + " ".join(f"(subpath {_seatbelt_quote(p)})" for p in secret_dirs)
            + ")"
        )
    return "\n".join(lines) + "\n"


def detect_sandbox() -> Optional[str]:
    """Return the usable OS sandbox backend ('sandbox-exec' or 'bwrap'), or None."""
    global _SANDBOX_PROBED, _SANDBOX_PROBE_DONE
    if _SANDBOX_PROBE_DONE:
        return _SANDBOX_PROBED

    backend: Optional[str] = None
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        probe = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            backend = "sandbox-exec"
    elif sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if bwrap:
            probe = subprocess.run(
                [bwrap, "--ro-bind", "/", "/", "--", "/bin/true"],
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0:
                backend = "bwrap"

    _SANDBOX_PROBED = backend
    _SANDBOX_PROBE_DONE = True
    return backend


def wrap_check_command(
    command: Sequence[str],
    *,
    worktree: Path,
    check_home: Path,
    tmp_dir: Optional[Path] = None,
    mode: SandboxMode = "auto",
) -> Tuple[List[str], bool]:
    """Wrap `command` in an OS-level sandbox when available or required."""
    if mode not in ("auto", "required", "none"):
        raise SetupError(f"unsupported sandbox mode {mode!r}")
    if mode == "none":
        return list(command), False

    backend = detect_sandbox()
    if backend == "sandbox-exec":
        profile = build_seatbelt_profile(
            worktree=worktree, check_home=check_home, tmp_dir=tmp_dir
        )
        return ["/usr/bin/sandbox-exec", "-p", profile, *command], True

    if backend == "bwrap":
        bwrap = shutil.which("bwrap") or "bwrap"
        wt = str(worktree.resolve())
        home = str(check_home.resolve())
        cmd = [
            bwrap,
            "--unshare-net",
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--bind",
            wt,
            wt,
            "--bind",
            home,
            home,
        ]
        if tmp_dir is not None:
            tmp = str(tmp_dir.resolve())
            cmd.extend(["--bind", tmp, tmp])
        cmd.extend(["--dev", "/dev", "--proc", "/proc", "--", *command])
        return cmd, True

    if mode == "required":
        raise SetupError(
            "OS sandbox required (--sandbox required), but neither macOS "
            "sandbox-exec nor Linux bwrap is usable in this environment"
        )
    return list(command), False
