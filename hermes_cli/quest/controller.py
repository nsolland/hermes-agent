"""Deterministic quest control: continue while an authorized executable branch remains."""
from __future__ import annotations

import difflib
import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .errors import classify_failure
from .models import (
    BLOCKED, DONE, EXECUTABLE, FATAL, OPEN, PARKED, RETRY, TERMINAL_BRANCHES, WAITING,
    Branch, Quest,
)
from .store import save_quest
from .verification import evaluate_branch

CONTINUATION_HEADER = "[Quest continuation — executable work remains]"


@dataclass
class QuestDecision:
    should_continue: bool
    status: str
    verdict: str
    reason: str
    message: str
    continuation_prompt: Optional[str] = None
    branch_statuses: dict[str, str] = field(default_factory=dict)


def _clip(text: str, limit: int = 3000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[-limit:]


def _status_counts(quest: Quest) -> dict[str, int]:
    counts: dict[str, int] = {}
    for branch in quest.branches:
        counts[branch.status] = counts.get(branch.status, 0) + 1
    return counts


def _branch_line(branch: Branch) -> str:
    bits = [f"- {branch.id}: {branch.title or branch.id}"]
    if branch.next_action:
        bits.append(f"  next: {branch.next_action}")
    if branch.last_error:
        bits.append(f"  last error: {_clip(branch.last_error, 800)}")
    if branch.status in {BLOCKED, FATAL, PARKED}:
        bits.append("  state: parked — external intervention required")
    elif branch.status == WAITING:
        bits.append("  state: waiting — do not re-poke; continue other branches")
    return "\n".join(bits)


def _continuation_prompt(quest: Quest) -> str:
    executable = [b for b in quest.branches if b.status in EXECUTABLE]
    parked = [b for b in quest.branches if b.status in {BLOCKED, FATAL, PARKED}]
    waiting = [b for b in quest.branches if b.status == WAITING]
    lines = [
        CONTINUATION_HEADER,
        f"Mandate: {quest.mandate}",
        "",
        "Acceptance criteria (external checks; the model's own 'done' is not sufficient):",
    ]
    lines.extend(f"- {c}" for c in (quest.criteria or ["(no separate criteria; use branch verifications)"])
                 if str(c).strip())
    lines.append("")
    if executable:
        lines.append("Executable branches — continue these now:")
        lines.extend(_branch_line(b) for b in executable)
    else:
        lines.append("No executable branch remains.")
    if parked:
        lines.append("")
        lines.append("Parked branches — do not retry blindly; these need external intervention:")
        lines.extend(_branch_line(b) for b in parked)
    if waiting:
        lines.append("")
        lines.append("Waiting branches — do not re-poke; continue independent work:")
        lines.extend(_branch_line(b) for b in waiting)
    recovery_branches = [b for b in executable if b.blocked_strategies or b.recovery_state]
    if recovery_branches:
        lines.extend([
            "",
            "Recovery — blocked/repeated strategies (do not repeat these):",
        ])
        for b in recovery_branches:
            lines.append(
                f"- {b.id}: {b.recovery_state or 'blocked strategy'} "
                f"(last kind: {b.last_strategy_kind or 'unknown'}; "
                f"blocked fingerprint: {b.last_strategy_fingerprint[:12] or 'n/a'}; "
                f"attempts: {b.strategy_attempts})"
            )
            lines.append(f"  alternate: {b.alternate_strategy or 'inspect the actual file state and choose a new action'}")
        lines.append(
            "  Inspect the actual file state (ls/cat/git diff/status) before acting. If the same patch, "
            "command or argument failed twice, the harness has already rejected the third identical "
            "attempt; do not resend it. Choose a new action or record a concrete external blocker."
        )
    lines.extend([
        "",
        "Rules: keep working while any branch is open/retry. If a tool error is retryable, retry or use "
        "the branch's alternate route; never end the quest for a transient error. If a branch is blocked "
        "by an external authorization/channel limit, park it and continue the independent branches. "
        "Do not return to the user while an executable branch remains. If every branch is parked or "
        "waiting, report the remaining external actions and stop.",
    ])
    return "\n".join(lines)


REPETITION_MARKERS = (
    "response stopped — repetition detected",
    "response stopped - repetition detected",
    "repetition detected",
    "_runaway_repetition",
)
MAX_IDENTICAL_STRATEGY_FAILURES = 2
_TOOL_ERROR_HINTS = (
    "command not found", "permission denied", "traceback", "http 5", "http 4",
    "exit 127", "exit 126", "connection reset", "connection refused", "timeout",
)
_PATCH_HINTS = ("diff --git", "@@ ", "apply_patch", "git apply", "patch -p", "+++ b/", "--- a/")


def _response_fingerprint(text: str) -> str:
    """Stable fingerprint of a model strategy, ignoring whitespace/boilerplate."""
    normalized = re.sub(r"\s+", " ", (text or "")).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def _similar_text(left: str, right: str, threshold: float = 0.90) -> bool:
    a = re.sub(r"\s+", " ", (left or "")).strip().lower()
    b = re.sub(r"\s+", " ", (right or "")).strip().lower()
    if not a or not b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= threshold


def _response_kind(text: str, branch_error: str = "") -> str:
    """Classify the model's current strategy so recovery can be per-loop-type.

    model_text: a repeated conclusion/argument or a repetition-stopped generation.
    patch: an identical patch/diff/apply attempt.
    tool: a tool/command failure (missing tool, permission, transport error).
    verifier: the branch's external check still reports the same failure.
    """
    low = (text or "").lower()
    if any(marker in low for marker in REPETITION_MARKERS):
        return "model_text"
    if any(hint in low for hint in _PATCH_HINTS):
        return "patch"
    if any(hint in low for hint in _TOOL_ERROR_HINTS):
        return "tool"
    if branch_error:
        return "verifier"
    return "model_text"


def _alternate_for(kind: str) -> str:
    return {
        "model_text": "state one concrete next action, inspect the actual file state, and continue; do not repeat the same conclusion",
        "patch": "inspect the actual file state (ls/cat/git diff/status), then apply a minimal targeted change or use the branch fallback; never resend the identical patch",
        "tool": "use the branch's alternate route or a different tool/inspect the actual error; if the tool is unavailable, record the concrete blocker and continue other branches",
        "verifier": "inspect the actual state and inputs, adjust the work or use the branch fallback, then re-run the verifier; do not retry the identical failed check",
    }.get(kind, "inspect the actual file state and choose a new action")


def _update_branch_strategy(branch: Branch, last_response: str) -> None:
    """Retire a repeated/blocked strategy without parking the executable branch.

    The branch stays OPEN/RETRY so the runner can continue the quest. The blocked
    fingerprint is recorded so the next turn cannot silently resend the same
    patch/command/conclusion; the continuation prompt asks for an inspection and
    an alternate strategy. Persistence lives on Branch, so compression/resume
    keeps the ledger.
    """
    fp = _response_fingerprint(last_response)
    kind = _response_kind(last_response, branch.last_error)
    is_repetition = any(marker in (last_response or "").lower() for marker in REPETITION_MARKERS)
    previous_fp = branch.last_strategy_fingerprint
    previous_response = branch.last_strategy_response or ""

    if is_repetition:
        branch.strategy_attempts += 1
        branch.last_strategy_fingerprint = fp
        branch.last_strategy_kind = "model_text"
        branch.last_strategy_outcome = "FAILED_REPETITION"
        branch.last_strategy_response = ((previous_response + "\n" + (last_response or ""))[-4000:])
        if fp not in branch.blocked_strategies:
            branch.blocked_strategies.append(fp)
        branch.recovery_state = (
            f"FAILED_REPETITION: generation stopped after {branch.strategy_attempts} repetition(s); "
            f"branch state/evidence/tool results preserved; blocked strategy {fp[:12]}; "
            f"inspect the actual file state and choose a new action"
        )
        branch.alternate_strategy = _alternate_for("model_text")
        return

    if previous_fp and (fp == previous_fp or _similar_text(last_response, previous_response)):
        branch.strategy_attempts += 1
        blocked = fp in branch.blocked_strategies
        branch.last_strategy_fingerprint = fp
        branch.last_strategy_kind = kind
        branch.last_strategy_outcome = "BLOCKED_IDENTICAL" if blocked else "FAILED_IDENTICAL"
        branch.last_strategy_response = ((previous_response + "\n" + (last_response or ""))[-4000:])
        if fp not in branch.blocked_strategies:
            branch.blocked_strategies.append(fp)
        branch.recovery_state = (
            f"{branch.last_strategy_outcome}: {kind} strategy repeated {branch.strategy_attempts}x; "
            f"blocked strategy {fp[:12]}; the harness rejects the identical third attempt and "
            f"replaces it with inspection of the actual file state"
        )
        branch.alternate_strategy = _alternate_for(kind)
        return

    if fp in branch.blocked_strategies:
        # The model tried a strategy the harness already retired: reject it and
        # force the inspection/alternate path rather than accepting a third identical attempt.
        branch.strategy_attempts += 1
        branch.last_strategy_fingerprint = fp
        branch.last_strategy_kind = kind
        branch.last_strategy_outcome = "BLOCKED_IDENTICAL"
        branch.last_strategy_response = ((previous_response + "\n" + (last_response or ""))[-4000:])
        branch.recovery_state = (
            f"BLOCKED_IDENTICAL: {kind} strategy {fp[:12]} is blocked; the third identical "
            f"attempt was rejected by the harness and replaced with inspection of the actual file state"
        )
        branch.alternate_strategy = _alternate_for(kind)
        return

    # New, not-yet-blocked strategy.
    branch.strategy_attempts = 1
    branch.last_strategy_fingerprint = fp
    branch.last_strategy_kind = kind
    branch.last_strategy_outcome = "executed"
    branch.last_strategy_response = (last_response or "")[-4000:]
    branch.recovery_state = ""
    if not branch.alternate_strategy:
        branch.alternate_strategy = _alternate_for(kind)


class QuestController:
    def __init__(self, quest: Quest, *, cwd: str | None = None, command_timeout: float = 30.0,
                 now: Callable[[], float] = time.time, session_id: str | None = None):
        self.quest = quest
        self.cwd = cwd
        self.command_timeout = command_timeout
        self.now = now
        self.session_id = session_id

    def _save(self) -> None:
        self.quest.updated_at = self.now()
        if self.session_id:
            save_quest(self.quest, self.session_id)

    def _mark_waiting(self, branch: Branch, reason: str) -> None:
        branch.status = WAITING
        branch.last_error = reason
        branch.updated_at = self.now()

    def _evaluate_branch(self, branch: Branch) -> tuple[str, str, str]:
        """Return (status, evidence, error) after running external checks."""
        if not branch.verify and not branch.fallback:
            return OPEN, "", "no verification command configured"
        evaluation = evaluate_branch(branch, cwd=self.cwd, timeout=self.command_timeout)
        if evaluation.ok:
            return DONE, evaluation.evidence, ""
        kind = classify_failure(
            evaluation.output,
            exit_code=evaluation.exit_code,
            blocked_hints=branch.blocked_hints,
            retry_hints=branch.retry_hints,
        )
        if evaluation.alternate:
            return DONE, evaluation.evidence, ""
        if kind == "retry":
            return RETRY, evaluation.evidence, evaluation.output
        if kind == "fatal":
            return FATAL, evaluation.evidence, evaluation.output
        if kind == "blocked":
            return BLOCKED, evaluation.evidence, evaluation.output
        # open: ordinary work remains; keep the branch executable for the next turn.
        return OPEN, evaluation.evidence, evaluation.output

    def evaluate_after_turn(self, last_response: str, *, tool_errors: Optional[list[str]] = None) -> QuestDecision:
        quest = self.quest
        if quest.status != "active":
            return QuestDecision(False, quest.status, "inactive", "quest is not active", f"Quest is {quest.status}.")
        if quest.turns_used >= quest.max_turns:
            quest.status = "paused"
            self._save()
            return QuestDecision(
                False, "paused", "budget",
                f"turn budget exhausted ({quest.turns_used}/{quest.max_turns})",
                f"⏸ Quest paused at the turn budget ({quest.turns_used}/{quest.max_turns}). "
                f"Use /quest resume to continue; do not clear the mandate.",
            )

        quest.turns_used += 1
        quest.last_response = last_response or ""
        quest.history.append({
            "turn": quest.turns_used,
            "response_excerpt": _clip(last_response or "", 1000),
            "branches": {b.id: b.status for b in quest.branches},
        })
        quest.history = quest.history[-100:]
        now = self.now()
        for branch in quest.branches:
            if branch.status in {DONE, BLOCKED, FATAL, PARKED}:
                continue
            if branch.status == WAITING:
                # A wait is time-based in this controller; pids/sessions are supported by the
                # runner by converting them to a wait window before the quest starts.
                if branch.wait_seconds > 0 and (branch.updated_at + branch.wait_seconds) > now:
                    continue
                branch.status = OPEN
                # One attempt was consumed by the wait; do not immediately wait again.
                branch.attempts = 1
                branch.last_error = ""
                branch.updated_at = now
            if branch.status in EXECUTABLE and branch.wait_seconds > 0 and branch.attempts == 0:
                self._mark_waiting(branch, "configured wait")
                continue
            if branch.status not in EXECUTABLE:
                continue

            status, evidence, error = self._evaluate_branch(branch)
            branch.last_evidence = evidence
            branch.last_error = error
            branch.updated_at = now
            if status == DONE:
                branch.status = DONE
                branch.last_error = ""
                continue
            if status == RETRY:
                branch.attempts += 1
                if branch.attempts >= branch.max_attempts:
                    branch.status = BLOCKED
                    branch.last_error = f"retry budget exhausted after {branch.attempts} attempts: {_clip(error, 1200)}"
                else:
                    branch.status = RETRY
                    branch.last_error = f"retryable: {_clip(error, 1200)}"
                continue
            if status == FATAL:
                branch.attempts += 1
                branch.status = FATAL
                branch.last_error = f"fatal: {_clip(error, 1200)}"
                continue
            if status == BLOCKED:
                branch.attempts += 1
                branch.status = BLOCKED
                branch.last_error = f"blocked: {_clip(error, 1200)}" if error else "blocked: no executable verification"
                continue
            # OPEN / ordinary work remains: do not consume the retry budget and do not park
            # the branch; the model can still act on it.
            branch.status = OPEN
            branch.last_error = f"work remains: {_clip(error, 1200)}" if error else "work remains: no external verification yet"
            continue

        # Retire repeated/blocked strategies per branch. A repeated strategy is a
        # harness recovery event, not an external blocker and not a quest-ending event.
        for branch in quest.branches:
            if branch.status in EXECUTABLE:
                _update_branch_strategy(branch, last_response or "")

        executable = [b for b in quest.branches if b.status in EXECUTABLE]
        if executable:
            prompt = _continuation_prompt(quest)
            decision = QuestDecision(
                True, "active", "continue",
                f"{len(executable)} executable branch(es) remain: " + ", ".join(b.id for b in executable),
                f"↻ Continuing quest ({quest.turns_used}/{quest.max_turns}): "
                f"{len(executable)} executable branch(es) remain.",
                prompt,
                {b.id: b.status for b in quest.branches},
            )
            quest.last_decision = {
                "should_continue": True, "status": "active", "verdict": "continue",
                "reason": decision.reason, "executable": [b.id for b in executable],
            }
            self._save()
            return decision

        if all(b.status == DONE for b in quest.branches):
            quest.status = DONE
            quest.last_decision = {"should_continue": False, "status": "done", "verdict": "done"}
            self._save()
            return QuestDecision(
                False, "done", "done", "all branches verified",
                f"✓ Quest complete: all {len(quest.branches)} branch(es) verified externally.",
                None, {b.id: b.status for b in quest.branches},
            )

        waiting = [b for b in quest.branches if b.status == WAITING]
        external = [b for b in quest.branches if b.status in {BLOCKED, FATAL, PARKED}]
        status = "blocked" if external else "waiting"
        verdict = "blocked" if external else "waiting"
        reason = "external branches remain: " + ", ".join(
            f"{b.id}={b.status}" for b in (external + waiting)
        )
        message_lines = [
            f"⏸ Quest control returned — no executable branch remains ({quest.turns_used}/{quest.max_turns} turns).",
            "Parked/waiting branches:",
        ]
        message_lines.extend(_branch_line(b) for b in (external + waiting))
        message_lines.append("Remaining work requires external intervention or is waiting on an external result.")
        quest.last_decision = {
            "should_continue": False, "status": status, "verdict": verdict, "reason": reason,
            "external": [b.id for b in external], "waiting": [b.id for b in waiting],
        }
        self._save()
        return QuestDecision(
            False, status, verdict, reason,
            "\n".join(message_lines),
            None, {b.id: b.status for b in quest.branches},
        )

    def status_line(self) -> str:
        quest = self.quest
        counts = _status_counts(quest)
        meta = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no branches"
        return f"◇ Quest ({quest.status}, {quest.turns_used}/{quest.max_turns} turns, {meta}): {quest.mandate[:240]}"


def initial_prompt(quest: Quest) -> str:
    """The first user message for a quest: mandate, criteria, branches and next actions."""
    lines = [
        "Hovedmandat / Quest",
        quest.mandate,
        "",
        "Acceptance criteria (external checks; your own 'done' is not sufficient):",
    ]
    lines.extend(f"- {c}" for c in (quest.criteria or ["(no separate criteria; use branch verifications)"])
                 if str(c).strip())
    lines.append("")
    lines.append("Branches and authorized next actions:")
    for branch in quest.branches:
        lines.append(_branch_line(branch))
    lines.extend([
        "",
        "Work the executable branches. If a tool error is retryable, retry or use the alternate route. "
        "If a branch is blocked by an external authorization/channel limit, park it and continue the "
        "independent branches. Do not stop while any executable branch remains.",
    ])
    return "\n".join(lines)