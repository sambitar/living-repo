"""Tests for the trusted check-profile configuration."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from living_repo.config import ConfigError, load_config, parse_config

VALID = """\
sensitive_paths = ["data/*.csv"]

[check_profiles.unit]
command = ["python3", "-m", "unittest", "discover", "-s", "tests"]
timeout_s = 300
protected_paths = ["tests/**"]

[check_profiles.lint]
command = ["ruff", "check", "."]
timeout_s = 60
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _make_repo(root: Path, config: str | None) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    if config is None:
        (root / "README.md").write_text("hi\n", encoding="utf-8")
        _git(root, "add", "README.md")
    else:
        (root / ".living-repo.toml").write_text(config, encoding="utf-8")
        _git(root, "add", ".living-repo.toml")
    _git(root, "-c", "commit.gpgsign=false", "commit", "-qm", "init")
    return root


class LoadConfigTests(unittest.TestCase):
    def test_loads_profiles_from_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), VALID)
            config = load_config(repo)

            self.assertEqual(set(config.profiles), {"unit", "lint"})
            unit = config.profile("unit")
            self.assertEqual(
                unit.command,
                ("python3", "-m", "unittest", "discover", "-s", "tests"),
            )
            self.assertEqual(unit.timeout_s, 300.0)
            self.assertEqual(unit.protected_paths, ("tests/**",))
            self.assertEqual(config.sensitive_paths, ("data/*.csv",))
            self.assertEqual(config.source, "HEAD")

    def test_head_wins_over_a_tampered_worktree_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), VALID)
            (repo / ".living-repo.toml").write_text("not = [valid\n", encoding="utf-8")

            config = load_config(repo)

            self.assertIn("unit", config.profiles)

    def test_missing_config_at_head_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), None)
            with self.assertRaises(ConfigError):
                load_config(repo)

    def test_non_git_directory_uses_worktree_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".living-repo.toml").write_text(VALID, encoding="utf-8")

            config = load_config(root)

            self.assertEqual(config.source, "worktree")
            self.assertIn("unit", config.profiles)

    def test_non_git_missing_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_config(Path(tmp))


class ParseConfigTests(unittest.TestCase):
    def test_shell_string_command_is_rejected(self):
        text = '[check_profiles.unit]\ncommand = "npm test"\ntimeout_s = 60\n'
        with self.assertRaises(ConfigError) as ctx:
            parse_config(text)
        self.assertIn("argv", str(ctx.exception))

    def test_timeout_is_required(self):
        text = '[check_profiles.unit]\ncommand = ["true"]\n'
        with self.assertRaises(ConfigError):
            parse_config(text)

    def test_timeout_must_be_positive(self):
        text = '[check_profiles.unit]\ncommand = ["true"]\ntimeout_s = 0\n'
        with self.assertRaises(ConfigError):
            parse_config(text)

    def test_unknown_top_level_key_is_rejected(self):
        with self.assertRaises(ConfigError):
            parse_config("nope = 1\n")

    def test_unknown_profile_key_is_rejected(self):
        text = (
            '[check_profiles.unit]\ncommand = ["true"]\n'
            "timeout_s = 1\nshell = true\n"
        )
        with self.assertRaises(ConfigError):
            parse_config(text)

    def test_empty_command_is_rejected(self):
        text = '[check_profiles.unit]\ncommand = []\ntimeout_s = 1\n'
        with self.assertRaises(ConfigError):
            parse_config(text)

    def test_unknown_profile_lookup_is_a_config_error(self):
        config = parse_config(
            '[check_profiles.unit]\ncommand = ["true"]\ntimeout_s = 1\n'
        )
        with self.assertRaises(ConfigError):
            config.profile("missing")


if __name__ == "__main__":
    unittest.main()
