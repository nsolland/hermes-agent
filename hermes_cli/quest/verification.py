"""External verification and tool-error classification for quests."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True)
class CommandResult:
    command: str
    ok: bool
    exit_code: int
    output: str
    timed_out: bool = False

    def tail(self, limit: int = 2000) -> str:
        text = (self.output or "").strip()
        return text[-limit:] if len(text) > limit else text


@dataclass(frozen=True)
class BranchEvaluation:
    branch_id: str
    ok: bool
    alternate: bool
    output: str
    exit_code: int
    commands: tuple[str, ...]

    @property
    def evidence(self) -> str:
        return self.output.strip()[-2000:]


def run_command(command: str, *, cwd: str | None = None, timeout: float = 30.0) -> CommandResult:
    """Run one trusted verification command.

    Quest commands are owner-authored acceptance checks, so a shell is intentional; the
    controller never interpolates untrusted model text into a command.
    """
    import os

    if not command or not command.strip():
        return CommandResult(command, False, 2, "(empty verification command)")
    try:
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        # The test/CI environment may export BASH_ENV/ENV to a sandbox hook that changes
        # directory; verification must run in the declared quest cwd, not that hook.
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        proc = subprocess.run(
            ["/bin/bash", "-c", command],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=max(1.0, float(timeout)),
            env=env,
        )
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return CommandResult(command, proc.returncode == 0, proc.returncode, output)
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout or exc.stderr or ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        return CommandResult(command, False, 124, str(raw).strip() + "\n[timeout]", timed_out=True)
    except Exception as exc:  # pragma: no cover - defensive
        return CommandResult(command, False, 127, f"{type(exc).__name__}: {exc}")


def evaluate_branch(branch, *, cwd: str | None = None, timeout: float = 30.0) -> BranchEvaluation:
    """Evaluate a branch's primary checks, then its alternate route if configured.

    A branch is done only when a check passes.  The alternate route is an external
    authorization fallback, not a model claim: it must actually exit 0.
    """
    primary = [run_command(c, cwd=cwd, timeout=timeout) for c in branch.verify]
    if primary and all(r.ok for r in primary):
        return BranchEvaluation(branch.id, True, False, _combined(primary), 0, tuple(branch.verify))

    if branch.fallback:
        fallback = [run_command(c, cwd=cwd, timeout=timeout) for c in branch.fallback]
        if fallback and all(r.ok for r in fallback):
            return BranchEvaluation(branch.id, True, True, _combined(fallback), 0, tuple(branch.fallback))

    outputs = list(primary)
    if branch.fallback:
        outputs.extend(fallback)
    output = _combined(outputs)
    exit_code = next((r.exit_code for r in outputs if not r.ok), 1)
    return BranchEvaluation(branch.id, False, False, output, exit_code, tuple(branch.verify))


def _combined(results: Sequence[CommandResult]) -> str:
    parts = []
    for result in results:
        parts.append(f"$ {result.command}\n{exit_text(result)}")
    return "\n".join(parts).strip()


def exit_text(result: CommandResult) -> str:
    status = "ok" if result.ok else f"exit {result.exit_code}"
    return f"[{status}]\n{result.output or '(no output)'}"


RETRY_PATTERNS = (
    r"\btimeout\b", r"\btimed out\b", r"\b429\b", r"\b502\b", r"\b503\b", r"\b504\b",
    r"\bconnection (reset|refused|abort|broken)\b", r"\brate limit\b", r"\bbackoff\b",
    r"\btransient\b", r"\btemporarily\b", r"\btemporarily unavailable\b",
)
BLOCKED_PATTERNS = (
    r"\b401\b", r"\b403\b", r"\b404\b", r"\bauthenticat", r"\bunauthorized\b",
    r"\bforbidden\b", r"\bpermission denied\b", r"\binvalid (api |oauth |token|credential)",
)
FATAL_PATTERNS = (
    r"\binvalid (config|configuration|schema)\b", r"\bunknown (command|tool|model|provider)\b",
    r"\bauthentication required\b", r"\bcertificate (verify|verification) failed\b",
)


def classify_failure(
    output: str,
    *,
    exit_code: int = 0,
    blocked_hints: Iterable[str] = (),
    retry_hints: Iterable[str] = (),
) -> str:
    """Classify a failed check as retry, blocked, fatal, alternate or open.

    ``blocked`` means an external authorization/channel/dependency limit; ``retry`` means a
    transient error that must not end the quest; ``fatal`` means a configuration/tool fault that
    cannot be worked around by another branch; ``open`` means ordinary work remains (for example
    an unverified implementation) and must not be mistaken for an external blocker.  Hints are
    explicit per-branch overrides and are matched case-insensitively.
    """
    text = (output or "").lower()
    for hint in blocked_hints:
        if hint and hint.lower() in text:
            return "blocked"
    for hint in retry_hints:
        if hint and hint.lower() in text:
            return "retry"
    if any(re.search(p, text) for p in RETRY_PATTERNS):
        return "retry"
    if any(re.search(p, text) for p in BLOCKED_PATTERNS):
        return "blocked"
    if any(re.search(p, text) for p in FATAL_PATTERNS):
        return "fatal"
    if exit_code in {401, 403, 404}:
        return "blocked"
    if exit_code in {429, 502, 503, 504, 124}:
        return "retry"
    return "open"


def is_retryable(kind: str) -> bool:
    return kind == "retry"