"""Tests for the RTGit 0.1.0 contract gateway."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from living_repo.errors import ContractAlreadyClaimed, RtgitError
from living_repo.rtgit import CliRtgitGateway, MemoryRtgitGateway

REPO = Path("/repo")
ACTOR = "prt_test"
COMMIT = "a" * 40


def _completed(cmd, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(cmd), code, stdout=stdout, stderr=stderr)


class RecordingRunner:
    def __init__(self, results=()):
        self.calls = []
        self.results = list(results)

    def __call__(self, cmd, input_text):
        self.calls.append((list(cmd), input_text))
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, subprocess.CompletedProcess):
                return result
            return _completed(cmd, stdout=result)
        return _completed(cmd)


def _gateway(runner, *, no_sign=True):
    return CliRtgitGateway(REPO, actor=ACTOR, no_sign=no_sign, runner=runner)


def _contract_json(cid="ctr_ABC", **overrides):
    raw = {
        "protocol": "rtgit/v1",
        "contract_id": cid,
        "status": "proposed",
        "assignees": [],
        "intent": {
            "title": "Fix the tax bug",
            "description": "Repair add_tax.",
            "objective": "tests pass",
        },
        "scope": {
            "claims": [
                {
                    "claim_id": "clm_1",
                    "mode": "exclusive",
                    "resource": {"type": "file_glob", "pattern": "src/**"},
                    "purpose": "fix",
                }
            ]
        },
        "constraints": {"require_test_evidence": True},
        "completion": {"evidence": []},
        "verification": None,
        "superseded_by": None,
    }
    raw.update(overrides)
    return raw


def _write_contract(root: Path, cid="ctr_ABC", **overrides) -> Path:
    path = root / ".rtgit" / "contracts" / f"{cid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_contract_json(cid, **overrides)), encoding="utf-8")
    return path


class CliArgvTests(unittest.TestCase):
    def test_claim_argv(self):
        runner = RecordingRunner()
        _gateway(runner).claim("ctr_ABC")

        self.assertEqual(
            runner.calls[0],
            (
                [
                    "rtgit",
                    "--path",
                    str(REPO),
                    "contract",
                    "claim",
                    "ctr_ABC",
                    "--as",
                    ACTOR,
                    "--no-sign",
                ],
                None,
            ),
        )

    def test_transitions_argv(self):
        runner = RecordingRunner()
        gateway = _gateway(runner)

        gateway.accept("ctr_ABC")
        gateway.activate("ctr_ABC")
        gateway.complete("ctr_ABC")

        for call, status in zip(runner.calls, ("accepted", "active", "completed")):
            self.assertEqual(
                call[0][3:],
                [
                    "contract",
                    "transition",
                    "ctr_ABC",
                    status,
                    "--as",
                    ACTOR,
                    "--no-sign",
                ],
            )

    def test_evidence_argv(self):
        runner = RecordingRunner()
        _gateway(runner).attach_evidence(
            "ctr_ABC",
            name="unit",
            command="python3 -m unittest",
            commit=COMMIT,
            summary="ok",
        )

        self.assertEqual(
            runner.calls[0][0][3:],
            [
                "contract",
                "evidence",
                "ctr_ABC",
                "--name",
                "unit",
                "--command",
                "python3 -m unittest",
                "--result",
                "pass",
                "--commit",
                COMMIT,
                "--summary",
                "ok",
                "--as",
                ACTOR,
                "--no-sign",
            ],
        )

    def test_verify_argv(self):
        runner = RecordingRunner()
        _gateway(runner).verify("ctr_ABC", commit=COMMIT)

        self.assertEqual(
            runner.calls[0][0][3:],
            [
                "contract",
                "verify",
                "ctr_ABC",
                "--commit",
                COMMIT,
                "--method",
                "automated",
                "--as",
                ACTOR,
                "--no-sign",
            ],
        )

    def test_signing_is_used_when_not_disabled(self):
        runner = RecordingRunner()
        _gateway(runner, no_sign=False).claim("ctr_ABC")
        self.assertNotIn("--no-sign", runner.calls[0][0])

    def test_invalid_contract_id_never_reaches_the_binary(self):
        runner = RecordingRunner()
        with self.assertRaises(RtgitError):
            _gateway(runner).claim("../../etc/passwd")
        self.assertEqual(runner.calls, [])

    def test_already_claimed_is_mapped(self):
        runner = RecordingRunner(
            [_completed([], 1, stderr="error: contract ctr_ABC already has assignees")]
        )
        with self.assertRaises(ContractAlreadyClaimed):
            _gateway(runner).claim("ctr_ABC")

    def test_command_failure_raises(self):
        runner = RecordingRunner([_completed([], 1, stderr="boom")])
        with self.assertRaises(RtgitError):
            _gateway(runner).claim("ctr_ABC")


class CliListAndLoadTests(unittest.TestCase):
    def test_list_open_parses_compact_json(self):
        payload = json.dumps(
            [
                {
                    "contract_id": "ctr_ABC",
                    "status": "proposed",
                    "assignees": [],
                    "claims": ["glob:src/**"],
                }
            ]
        )
        runner = RecordingRunner([payload])
        refs = _gateway(runner).list_open()

        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].contract_id, "ctr_ABC")
        self.assertEqual(refs[0].assignees, ())
        self.assertEqual(runner.calls[0][0][3:], ["contract", "list", "--open", "--json"])

    def test_list_open_handles_empty_output(self):
        self.assertEqual(_gateway(RecordingRunner()).list_open(), [])

    def test_list_open_rejects_invalid_json(self):
        with self.assertRaises(RtgitError):
            _gateway(RecordingRunner(["not json"])).list_open()

    def test_load_contract_reads_the_committed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_contract(root)
            gateway = CliRtgitGateway(
                root, actor=ACTOR, no_sign=True, runner=RecordingRunner()
            )

            record = gateway.load_contract("ctr_ABC", expected_status="proposed")

            self.assertEqual(record.title, "Fix the tax bug")
            self.assertEqual(record.status, "proposed")
            self.assertEqual(record.assignees, ())
            self.assertEqual(record.claims[0]["resource"]["pattern"], "src/**")

    def test_load_contract_cross_checks_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_contract(root)
            gateway = CliRtgitGateway(
                root, actor=ACTOR, no_sign=True, runner=RecordingRunner()
            )
            with self.assertRaises(RtgitError):
                gateway.load_contract("ctr_ABC", expected_status="active")

    def test_load_contract_rejects_mismatched_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_contract(root, cid="ctr_OTHER")
            gateway = CliRtgitGateway(
                root, actor=ACTOR, no_sign=True, runner=RecordingRunner()
            )
            with self.assertRaises(RtgitError):
                gateway.load_contract("ctr_ABC")

    def test_release_preserves_fields_and_clears_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_contract(Path(tmp), assignees=[ACTOR])
            runner = RecordingRunner()
            gateway = CliRtgitGateway(
                Path(tmp), actor=ACTOR, no_sign=True, runner=runner
            )

            gateway.release("ctr_ABC")

            argv, input_text = runner.calls[0]
            payload = json.loads(input_text)
            self.assertEqual(payload["status"], "proposed")
            self.assertEqual(payload["assignees"], [])
            self.assertEqual(payload["intent"]["title"], "Fix the tax bug")
            self.assertEqual(payload["scope"]["claims"][0]["claim_id"], "clm_1")
            self.assertEqual(
                argv[3:],
                ["contract", "update", "ctr_ABC", "--file", "-", "--as", ACTOR, "--no-sign"],
            )


class MemoryGatewayTests(unittest.TestCase):
    def _gateway(self):
        gateway = MemoryRtgitGateway(actor=ACTOR)
        ref = gateway.create_contract(
            title="Fix the tax bug",
            description="Repair add_tax.",
            objective="tests pass",
            claims=[
                {
                    "claim_id": "clm_1",
                    "mode": "exclusive",
                    "resource": {"type": "file_glob", "pattern": "src/**"},
                }
            ],
        )
        return gateway, ref.contract_id

    def test_full_lifecycle(self):
        gateway, cid = self._gateway()
        self.assertEqual(len(gateway.list_open()), 1)

        gateway.claim(cid)
        self.assertEqual(gateway.list_open(), [])

        gateway.accept(cid)
        gateway.activate(cid)
        gateway.attach_evidence(
            cid, name="unit", command="python3 -m unittest", commit=COMMIT
        )
        gateway.complete(cid)
        gateway.verify(cid, commit=COMMIT)

        record = gateway.load_contract(cid)
        self.assertEqual(record.status, "verified")
        self.assertEqual(record.verification["method"], "automated")
        self.assertEqual(len(record.completion["evidence"]), 1)

    def test_double_claim_is_refused(self):
        gateway, cid = self._gateway()
        gateway.claim(cid)
        with self.assertRaises(ContractAlreadyClaimed):
            gateway.claim(cid)

    def test_completion_requires_evidence(self):
        gateway, cid = self._gateway()
        gateway.claim(cid)
        gateway.accept(cid)
        gateway.activate(cid)
        with self.assertRaises(RtgitError):
            gateway.complete(cid)

    def test_release_returns_contract_to_the_open_list(self):
        gateway, cid = self._gateway()
        gateway.claim(cid)
        self.assertEqual(gateway.list_open(), [])

        gateway.release(cid)

        record = gateway.load_contract(cid)
        self.assertEqual(record.status, "proposed")
        self.assertEqual(record.assignees, ())
        self.assertEqual(len(gateway.list_open()), 1)


@unittest.skipUnless(shutil.which("rtgit"), "rtgit is not installed")
class RealBinaryTests(unittest.TestCase):
    def test_list_open_on_an_initialized_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            proc = subprocess.run(
                ["rtgit", "--path", str(repo), "init"],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                self.skipTest(f"rtgit init failed: {proc.stderr.strip()}")

            gateway = CliRtgitGateway(repo, actor=ACTOR, no_sign=True)
            self.assertEqual(gateway.list_open(), [])


if __name__ == "__main__":
    unittest.main()
