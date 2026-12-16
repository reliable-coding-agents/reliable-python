#!/usr/bin/env python3
"""Run the changed-line quality audit once before an agent stops.

Claude Code and Codex share the Stop hook decision shape used here. The hook
fails open on infrastructure errors and allows a second stop to prevent an
infinite continuation loop.

Each finding blocks at most once per session. The gate remembers, under the
plugin data directory, a hash of every finding it has presented, so an
unchanged uncommitted diff does not re-block every later turn. A new or
changed finding still blocks. Without a session id or a writable data
directory the gate blocks on every stop, as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
from itertools import islice
from typing import Any, Sequence


PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
AUDITOR = PLUGIN_ROOT / "skills" / "review-code-quality" / "scripts" / "audit_python.py"
MAX_REPORTED_FINDINGS = 12
VALID_GATE_LEVELS = frozenset({"all", "errors", "off"})
VALID_DOCSTRING_STYLES = frozenset({"numpy", "google", "rest", "any"})
DEFAULT_DOCSTRING_STYLE = "numpy"
DOCSTYLE_ENV_VAR = "RELIABLE_PYTHON_DOCSTYLE"
NON_GIT_ERROR = "quality audit: --git-diff requires a Git working tree"
ADVISORY_CODE_PREFIXES = ("SOLID",)
DATA_DIR_ENV_VARS = ("CLAUDE_PLUGIN_DATA", "PLUGIN_DATA")
STATE_DIR_NAME = "stop-gate"
STATE_VERSION = 1
MAX_REMEMBERED_FINDINGS = 20_000
MAX_FINGERPRINTED_FINDINGS = 10_000
MAX_SOURCE_BYTES = 4_000_000
MAX_STATE_FILES_SCANNED = 500
STATE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


# quality: ignore[POT05] - module checks JSON, enum, process, timeout, and payload boundaries
def _read_input() -> dict[str, Any]:
    # Hosts send UTF-8. sys.stdin would decode with the locale code page on
    # Windows and garble a non-ASCII cwd, so decode the raw bytes explicitly.
    raw_stdin = sys.stdin.buffer
    try:
        value = json.loads(raw_stdin.read().decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}
    return value if isinstance(value, dict) else {}


def _emit(value: dict[str, Any]) -> int:
    json.dump(value, sys.stdout)
    sys.stdout.write("\n")
    return 0


def _style_arguments() -> list[str]:
    """Pin the style only to override an invalid environment variable.

    Passing nothing lets the auditor resolve the convention itself, so a
    project's ``pyproject.toml`` setting is honored instead of being masked by
    an explicit flag.
    """
    requested = os.environ.get(DOCSTYLE_ENV_VAR)
    if requested is not None and requested.lower() not in VALID_DOCSTRING_STYLES:
        return ["--docstring-style", DEFAULT_DOCSTRING_STYLE]
    return []


def _style_notice() -> str:
    requested = os.environ.get(DOCSTYLE_ENV_VAR)
    if requested is None or requested.lower() in VALID_DOCSTRING_STYLES:
        return ""
    return (
        f"Ignoring invalid {DOCSTYLE_ENV_VAR}={requested!r}; "
        f"auditing as {DEFAULT_DOCSTRING_STYLE}."
    )


def _with_notice(payload: dict[str, Any], notice: str) -> dict[str, Any]:
    if not notice:
        return payload
    existing = payload.get("systemMessage", "")
    return {**payload, "systemMessage": f"{notice}\n{existing}" if existing else notice}


def _run_audit(
    cwd: pathlib.Path, style_arguments: Sequence[str]
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(AUDITOR),
                "--git-diff",
                "--format",
                "json",
                "--fail-on",
                "none",
                *style_arguments,
            ],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"auditor exited {result.returncode}"
        return None, detail
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, "auditor returned invalid JSON"
    return (payload, None) if isinstance(payload, dict) else (None, "auditor returned a non-object")


def _state_path(hook_input: dict[str, Any]) -> pathlib.Path | None:
    session = hook_input.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    roots = [os.environ.get(name, "") for name in DATA_DIR_ENV_VARS]
    root = next((value for value in roots if value), "")
    if not root:
        return None
    # Hash the id so the state file name reveals nothing about the session.
    digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:32]
    return pathlib.Path(root) / STATE_DIR_NAME / f"{digest}.json"


def _load_seen(state: pathlib.Path | None) -> set[str]:
    if state is None:
        return set()
    try:
        stored = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(stored, dict) or stored.get("version") != STATE_VERSION:
        return set()
    seen = stored.get("seen", [])
    if not isinstance(seen, list):
        return set()
    return {item for item in seen[:MAX_REMEMBERED_FINDINGS] if isinstance(item, str)}


def _prune_stale_states(directory: pathlib.Path) -> None:
    cutoff = time.time() - STATE_MAX_AGE_SECONDS
    try:
        candidates = list(islice(directory.glob("*.json"), MAX_STATE_FILES_SCANNED))
    except OSError:
        return
    # quality: ignore[POT02] - candidates is capped at MAX_STATE_FILES_SCANNED above
    for candidate in candidates:
        try:
            if candidate.stat().st_mtime < cutoff:
                candidate.unlink()
        except OSError:
            continue


def _save_seen(state: pathlib.Path | None, seen: set[str]) -> None:
    if state is None:
        return
    kept = sorted(seen)[:MAX_REMEMBERED_FINDINGS]
    body = json.dumps({"version": STATE_VERSION, "seen": kept})
    temporary = state.with_suffix(f".{os.getpid()}.tmp")
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(body, encoding="utf-8")
        os.replace(temporary, state)
    except OSError:
        return
    _prune_stale_states(state.parent)


def _source_line(path: str, line: object, cache: dict[str, list[str]]) -> str:
    if path not in cache:
        try:
            source = pathlib.Path(path)
            too_large = source.stat().st_size > MAX_SOURCE_BYTES
            text = "" if too_large else source.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        cache[path] = text.splitlines()
    lines = cache[path]
    index = line - 1 if isinstance(line, int) else -1
    return lines[index].strip() if 0 <= index < len(lines) else ""


def _fingerprints(findings: list[dict[str, Any]]) -> list[str]:
    """Identify findings by content rather than line number.

    The identity is the path, rule, message, and the text of the anchoring
    line, plus an ordinal among identical identities, so moving unchanged code
    keeps its identity while editing the line or duplicating it creates a new
    one. Only hashes are stored, never source text or paths.
    """
    cache: dict[str, list[str]] = {}
    occurrences: dict[str, int] = {}
    result = []
    # quality: ignore[POT02] - findings are capped at MAX_FINGERPRINTED_FINDINGS
    for finding in findings[:MAX_FINGERPRINTED_FINDINGS]:
        path = str(finding.get("path", ""))
        text = _source_line(path, finding.get("line"), cache)
        parts = (path, str(finding.get("code", "")), str(finding.get("message", "")), text)
        identity = "\0".join(parts)
        ordinal = occurrences.get(identity, 0)
        occurrences[identity] = ordinal + 1
        result.append(hashlib.sha256(f"{identity}\0{ordinal}".encode("utf-8")).hexdigest())
    return result


def _selected_findings(payload: dict[str, Any], gate_level: str) -> list[dict[str, Any]]:
    raw = payload.get("findings", [])
    findings = [item for item in raw if isinstance(item, dict)]
    blocking = [
        item
        for item in findings
        if not str(item.get("code", "")).startswith(ADVISORY_CODE_PREFIXES)
    ]
    if gate_level == "errors":
        return [item for item in blocking if item.get("severity") == "error"]
    return blocking


def _reason(findings: list[dict[str, Any]], already_reported: int = 0) -> str:
    lines = [
        "The Reliable Python gate found changed Python that needs another pass.",
        "Fix confirmed findings, or add a narrow "
        "'# quality: ignore[ID] - rationale' only for a proven false positive, "
        "then rerun the audit.",
    ]
    # quality: ignore[POT02] - the cap is paired with an explicit remainder count below
    for finding in findings[:MAX_REPORTED_FINDINGS]:
        path = finding.get("path", "<unknown>")
        line = finding.get("line", 1)
        severity = finding.get("severity", "warning")
        code = finding.get("code", "QUALITY")
        message = finding.get("message", "quality finding")
        lines.append(f"- {path}:{line}: {severity} {code}: {message}")
    remainder = len(findings) - MAX_REPORTED_FINDINGS
    if remainder > 0:
        lines.append(f"- ... and {remainder} more finding(s)")
    if already_reported > 0:
        lines.append(
            f"({already_reported} finding(s) already reported earlier in this "
            "session are not repeated.)"
        )
    lines.append(f'Run: "{sys.executable}" "{AUDITOR}" --git-diff')
    return "\n".join(lines)


def main() -> int:
    """Audit the changed Python scope and decide whether the turn may stop.

    Reads the host's Stop payload on stdin and writes the decision on stdout.
    `RELIABLE_PYTHON_GATE` selects which severities block, and
    `RELIABLE_PYTHON_DOCSTYLE` selects the expected docstring convention.

    Returns
    -------
    int
        Always ``0``. Non-Git directories are ignored, infrastructure failures
        fail open with an explanatory message, and a second consecutive stop is
        always allowed so the hook cannot loop.
    """
    hook_input = _read_input()
    gate_level = os.environ.get("RELIABLE_PYTHON_GATE", "all").lower()
    if gate_level not in VALID_GATE_LEVELS:
        return _emit(
            {
                "systemMessage": (
                    "Ignoring invalid "
                    f"RELIABLE_PYTHON_GATE={gate_level!r}."
                )
            }
        )
    if gate_level == "off":
        return _emit({})
    notice = _style_notice()
    cwd = pathlib.Path(str(hook_input.get("cwd", pathlib.Path.cwd())))
    payload, error = _run_audit(cwd, _style_arguments())
    if error == NON_GIT_ERROR:
        return _emit({})
    if error or payload is None:
        skipped = {"systemMessage": f"Reliable-code gate skipped: {error}"}
        return _emit(_with_notice(skipped, notice))
    findings = _selected_findings(payload, gate_level)
    if not findings:
        return _emit(_with_notice({}, notice))
    return _emit(_with_notice(_decide(hook_input, findings), notice))


def _decide(hook_input: dict[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any]:
    if hook_input.get("stop_hook_active"):
        # A systemMessage reaches the user, not the model, so nothing shown
        # here counts as reported: a finding new on this stop blocks later.
        return {
            "systemMessage": (
                "Reliable-code findings remain after one continuation; "
                "allowing the turn to stop to avoid a hook loop.\n" + _reason(findings)
            )
        }
    state = _state_path(hook_input)
    seen = _load_seen(state)
    fingerprints = _fingerprints(findings)
    unseen = [(item, mark) for item, mark in zip(findings, fingerprints) if mark not in seen]
    fresh = [item for item, _ in unseen] + findings[len(fingerprints):]
    if not fresh:
        return {}
    # Only the findings listed in the block reason count as reported; the
    # ones summarized as "... more" block again on a later turn.
    listed = {mark for _, mark in unseen[:MAX_REPORTED_FINDINGS]}
    _save_seen(state, seen | listed)
    return {"decision": "block", "reason": _reason(fresh, len(findings) - len(fresh))}


if __name__ == "__main__":
    raise SystemExit(main())
