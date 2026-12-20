"""Tests for the Stop gate's per-session memory of presented findings.

Without it, an uncommitted change with unchanged warning-only findings
re-blocked the agent at the end of every new turn (issue #1). A finding now
blocks once per session; a new or changed finding still blocks.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
GATE = ROOT / "hooks" / "stop_quality_gate.py"
HOOK_TIMEOUT_SECONDS = 60
UNSAFE_LINE = "value = eval('1')\n"


# quality: ignore[POT05] - test fixtures assert outcomes instead of guarding inputs
def _git(root: pathlib.Path, *arguments: str) -> None:
    """Run a quiet git command in ``root``.

    Parameters
    ----------
    root : pathlib.Path
        Repository working tree.
    *arguments : str
        Git arguments after ``git``.
    """
    subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)


class StopGateMemoryTests(unittest.TestCase):
    """Drive the gate across simulated turns of one or more sessions."""

    def setUp(self) -> None:
        """Create a committed repository and an isolated plugin data dir."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = pathlib.Path(directory.name)
        self.repository = base / "repository"
        self.repository.mkdir()
        self.data = base / "plugin-data"
        _git(self.repository, "init", "-q")
        _git(self.repository, "config", "user.email", "test@example.com")
        _git(self.repository, "config", "user.name", "Test")
        self.module = self.repository / "sample.py"
        self.module.write_text('"""Module."""\n\nVALUE = 1\n', encoding="utf-8")
        _git(self.repository, "add", "sample.py")
        _git(self.repository, "commit", "-qm", "baseline")

    def _stop(
        self,
        session: str | None = "session-a",
        active: bool = False,
        environment: dict[str, str] | None = None,
    ) -> dict:
        payload = {"cwd": str(self.repository), "stop_hook_active": active}
        if session is not None:
            payload["session_id"] = session
        variables = {key: value for key, value in os.environ.items()
                     if not key.startswith("RELIABLE_PYTHON_")}
        variables["CLAUDE_PLUGIN_DATA"] = str(self.data)
        variables.update(environment or {})
        result = subprocess.run(
            [sys.executable, str(GATE)],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            env=variables,
            timeout=HOOK_TIMEOUT_SECONDS,
            check=True,
        )
        return json.loads(result.stdout.decode("utf-8"))

    def _write(self, body: str) -> None:
        self.module.write_text('"""Module."""\n\nVALUE = 1\n' + body, encoding="utf-8")

    def test_unchanged_findings_do_not_reblock_a_later_turn(self) -> None:
        self._write(UNSAFE_LINE)
        self.assertEqual(self._stop()["decision"], "block")
        self.assertNotIn("decision", self._stop(active=True))
        self.assertEqual(self._stop(), {})
        self.assertEqual(self._stop(), {})

    def test_a_new_finding_blocks_and_names_only_the_new_one(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        self._write(UNSAFE_LINE + "\ndef helper(items=[]):\n    return items\n")
        decision = self._stop()
        self.assertEqual(decision["decision"], "block")
        self.assertIn("POT06", decision["reason"])
        self.assertNotIn("POT08", decision["reason"])
        self.assertIn("already reported", decision["reason"])

    def test_a_finding_first_seen_on_the_continuation_still_blocks_later(self) -> None:
        # The continuation stop only shows the user a systemMessage, so a
        # finding introduced during that pass has not reached the model yet.
        self._write(UNSAFE_LINE)
        self._stop()
        self._write(UNSAFE_LINE + "\ndef helper(items=[]):\n    return items\n")
        self.assertNotIn("decision", self._stop(active=True))
        decision = self._stop()
        self.assertEqual(decision["decision"], "block")
        self.assertIn("POT06", decision["reason"])

    def test_findings_beyond_the_listed_cap_block_on_a_later_turn(self) -> None:
        body = "".join(f"value_{index} = eval('{index}')\n" for index in range(15))
        self._write(body)
        first = self._stop()["reason"]
        self.assertIn("more finding(s)", first)
        self._stop(active=True)
        second = self._stop()
        self.assertEqual(second.get("decision"), "block")
        self.assertNotIn("value_0 = ", second["reason"])

    def test_a_changed_line_counts_as_a_new_finding(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        self._write("value = eval('2')\n")
        self.assertEqual(self._stop()["decision"], "block")

    def test_moving_unchanged_code_does_not_reblock(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        self._write("\n\nOTHER = 2\n" + UNSAFE_LINE)
        self.assertEqual(self._stop(), {})

    def test_two_identical_lines_are_distinct_findings(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        self._write(UNSAFE_LINE + UNSAFE_LINE)
        decision = self._stop()
        self.assertEqual(decision["decision"], "block")
        self.assertEqual(decision["reason"].count("POT08"), 1)

    def test_each_session_is_blocked_once(self) -> None:
        self._write(UNSAFE_LINE)
        self.assertEqual(self._stop("session-a")["decision"], "block")
        self.assertEqual(self._stop("session-b")["decision"], "block")
        self.assertEqual(self._stop("session-a"), {})

    def test_without_a_session_id_every_stop_blocks(self) -> None:
        self._write(UNSAFE_LINE)
        self.assertEqual(self._stop(session=None)["decision"], "block")
        self.assertEqual(self._stop(session=None)["decision"], "block")

    def test_an_unwritable_data_directory_falls_back_to_blocking(self) -> None:
        self._write(UNSAFE_LINE)
        blocker = self.repository.parent / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        environment = {"CLAUDE_PLUGIN_DATA": str(blocker)}
        self.assertEqual(self._stop(environment=environment)["decision"], "block")
        self.assertEqual(self._stop(environment=environment)["decision"], "block")

    def test_corrupt_state_is_treated_as_empty(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        state_files = list((self.data / "stop-gate").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        state_files[0].write_text("{not json", encoding="utf-8")
        self.assertEqual(self._stop()["decision"], "block")
        self.assertEqual(self._stop(), {})

    def test_state_does_not_store_the_session_id_or_source(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop("secret-session")
        state_file = next((self.data / "stop-gate").glob("*.json"))
        self.assertNotIn("secret-session", state_file.name)
        stored = state_file.read_text(encoding="utf-8")
        self.assertNotIn("eval", stored)
        self.assertNotIn("sample.py", stored)

    def test_rerun_hint_names_the_interpreter_that_ran_the_gate(self) -> None:
        # "python3" is the Store placeholder on Windows, so a literal hint
        # would send the agent to a command that cannot run.
        self._write(UNSAFE_LINE)
        hint = self._stop()["reason"].splitlines()[-1]
        self.assertEqual(
            hint,
            f'Run: "{sys.executable}" "{ROOT / "skills" / "review-code-quality" / "scripts" / "audit_python.py"}" --git-diff',
        )

    def test_fixing_then_clean_turn_stays_silent(self) -> None:
        self._write(UNSAFE_LINE)
        self._stop()
        self._write("value = int('1')\n")
        self.assertEqual(self._stop(), {})

    def test_gate_off_still_short_circuits(self) -> None:
        self._write(UNSAFE_LINE)
        self.assertEqual(self._stop(environment={"RELIABLE_PYTHON_GATE": "off"}), {})
        self.assertEqual(self._stop()["decision"], "block")


if __name__ == "__main__":
    unittest.main()
