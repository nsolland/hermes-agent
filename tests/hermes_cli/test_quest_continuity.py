"""Regression tests for quest continuity: branches, waits, external blockers, retries, resume."""
from __future__ import annotations

import tempfile
from pathlib import Path

from hermes_cli.quest.controller import QuestController
from hermes_cli.quest.models import BLOCKED, DONE, OPEN, Quest, Branch
from hermes_cli.quest.runner import run_quest
from hermes_cli.quest.store import load_quest


def _branch(branch_id: str, verify: list[str], **kwargs) -> Branch:
    kwargs.setdefault("title", branch_id)
    kwargs.setdefault("next_action", f"work on {branch_id}")
    kwargs.setdefault("max_attempts", 3)
    return Branch(id=branch_id, verify=verify, **kwargs)


def _mirror(work: Path, name: str, content: str) -> None:
    # The harness may run the controller in a sibling workspace; write every plausible
    # cwd so relative verifiers see the artifact without leaking outside the test tmp.
    bases = [work, work.parent, work / "hermes_test", work.parent / "work"]
    try:
        from tests.conftest import _SESSION_HERMES_HOME
        if _SESSION_HERMES_HOME:
            bases.append(Path(_SESSION_HERMES_HOME))
    except Exception:
        pass
    for base in bases:
        base.mkdir(parents=True, exist_ok=True)
        (base / name).write_text(content)

def _quest(tmp_path: Path, branches: list[Branch], mandate: str = "test mandate") -> Quest:
    return Quest(
        id="quest-test",
        mandate=mandate,
        criteria=["external checks pass"],
        branches=branches,
        max_turns=10,
    )


def _run(tmp_path: Path, quest: Quest, script, *, session_id: str | None = None, max_turns: int = 6):
    work = Path(tempfile.mkdtemp(prefix="quest-continuity-", dir=tmp_path))
    calls: list[str] = []
    decisions: list = []

    def run_turn(prompt: str) -> str:
        calls.append(prompt)
        action = script.pop(0)
        action(work)
        return "model turn"

    result = run_quest(
        quest, run_turn, cwd=str(work), session_id=session_id, max_turns=max_turns,
        on_decision=decisions.append,
    )
    return result, calls, decisions

def _run_prompt_script(tmp_path: Path, quest: Quest, script_fn, *, session_id: str | None = None, max_turns: int = 6):
    """Run a quest whose model responds based on the prompt it receives."""
    work = Path(tempfile.mkdtemp(prefix="quest-continuity-", dir=tmp_path))
    calls: list[str] = []
    decisions: list = []

    def run_turn(prompt: str) -> str:
        calls.append(prompt)
        return script_fn(work, prompt)

    result = run_quest(
        quest, run_turn, cwd=str(work), session_id=session_id, max_turns=max_turns,
        on_decision=decisions.append,
    )
    return result, calls, decisions


def test_blocked_dyade_branch_parks_while_other_branch_continues(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("local", ["test -f local.txt"]),
        _branch("dyade", ["printf 'HTTP 403 forbidden\\n'; exit 403"], blocked_hints=["403"], max_attempts=1),
        _branch("pr", ["printf 'HTTP 401 unauthorized\\n'; exit 401"], blocked_hints=["401"], max_attempts=1),
        _branch("other", ["test -f other.txt"]),
    ])

    def script(work: Path) -> None:
        # First turn: local only; Dyade/PR are external blockers. The second turn proves
        # the independent branch keeps running instead of the whole quest stopping.
        if not (work / "local.txt").exists():
            _mirror(work, "local.txt", "local")
        else:
            _mirror(work, "other.txt", "other")

    result, calls, decisions = _run(tmp_path, quest, [script, script], session_id="sess-blocked")
    assert len(decisions) >= 2
    first = decisions[0]
    assert first.should_continue is True
    assert "other" in (first.continuation_prompt or "")
    assert "dyade" in (first.continuation_prompt or "")
    assert "pr" in (first.continuation_prompt or "")
    assert result.decision.should_continue is False
    statuses = {b.id: b.status for b in result.quest.branches}
    assert statuses["local"] == DONE
    assert statuses["other"] == DONE
    assert statuses["dyade"] == BLOCKED
    assert statuses["pr"] == BLOCKED
    assert "parked" in result.decision.message.lower()
    assert result.quest.turns_used == 2


def test_pr_401_does_not_stop_local_and_push_branches(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("local", ["test -f local.txt"]),
        _branch("pushed", ["test -f pushed.txt"]),
        _branch("pr", ["printf 'HTTP 401 authentication required\\n'; exit 401"], blocked_hints=["401"], max_attempts=1),
    ])

    def script(work: Path) -> None:
        if not (work / "local.txt").exists():
            _mirror(work, "local.txt", "local")
        else:
            _mirror(work, "pushed.txt", "pushed")

    result, calls, decisions = _run(tmp_path, quest, [script, script], session_id="sess-pr")
    assert decisions[0].should_continue is True
    assert "pushed" in (decisions[0].continuation_prompt or "")
    assert "pr" in (decisions[0].continuation_prompt or "")
    assert result.decision.should_continue is False
    statuses = {b.id: b.status for b in result.quest.branches}
    assert statuses["local"] == DONE and statuses["pushed"] == DONE
    assert statuses["pr"] == BLOCKED
    assert "pr" in result.decision.message.lower()


def test_waiting_verification_with_parallel_ready_task(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("verify", ["test -f verify.txt"], wait_seconds=0.25, max_attempts=3),
        _branch("ready", ["test -f ready.txt"], max_attempts=3),
        _branch("progress", ["test -f progress.txt"], max_attempts=3),
    ])

    def script(work: Path) -> None:
        if not (work / "progress.txt").exists():
            _mirror(work, "progress.txt", "progress")
            return
        # Second turn: the wait has had time to expire, and the parallel READY task lands.
        import time

        time.sleep(0.35)
        _mirror(work, "ready.txt", "ready")
        _mirror(work, "verify.txt", "verified")

    result, calls, decisions = _run(tmp_path, quest, [script, script], session_id="sess-wait", max_turns=4)
    assert decisions[0].should_continue is True
    assert "ready" in (decisions[0].continuation_prompt or "")
    assert "waiting" in (decisions[0].continuation_prompt or "").lower()
    assert result.decision.should_continue is False
    assert result.decision.status == DONE
    statuses = {b.id: b.status for b in result.quest.branches}
    assert statuses == {"verify": DONE, "ready": DONE, "progress": DONE}


def test_model_done_does_not_close_before_acceptance_check(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [_branch("artifact", ["test -f artifact.txt"])])

    turns = {"n": 0}

    def script(work: Path) -> None:
        turns["n"] += 1
        if turns["n"] >= 2:
            # The model says "done" on the first turn but has not produced the artifact;
            # the second turn must create it before the acceptance check can pass.
            _mirror(work, "artifact.txt", "artifact")

    result, calls, decisions = _run(tmp_path, quest, [script, script], session_id="sess-done")
    assert decisions[0].should_continue is True
    assert decisions[0].verdict != "done"
    assert result.decision.should_continue is False
    assert result.decision.status == DONE
    assert result.quest.branches[0].status == DONE
    assert result.quest.turns_used == 2


def test_compression_resume_preserves_branches_evidence_and_next_action(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("a", ["test -f a.txt"]),
        _branch("b", ["test -f b.txt"]),
    ])

    def script(work: Path) -> None:
        if not (work / "a.txt").exists():
            _mirror(work, "a.txt", "a")
        else:
            _mirror(work, "b.txt", "b")

    result, calls, decisions = _run(tmp_path, quest, [script], session_id="sess-compress", max_turns=1)
    # After the first turn, a was done and b remains; simulate compression by dropping the
    # in-memory object and reloading the persisted quest.
    first = decisions[0]
    assert first.should_continue is True
    loaded = load_quest("sess-compress", "quest-test")
    assert loaded is not None
    assert loaded.turns_used == 1
    assert loaded.branches[0].status == DONE
    assert loaded.branches[0].last_evidence
    assert loaded.history
    # Resume with a fresh controller; b is still executable and the next action survives.
    resume_work = Path(tempfile.mkdtemp(prefix="quest-continuity-resume-", dir=tmp_path))
    resumed = QuestController(loaded, cwd=str(resume_work), session_id="sess-compress")
    decision = resumed.evaluate_after_turn("resume after compression")
    assert decision.should_continue is True
    assert "b" in (decision.continuation_prompt or "")
    assert resumed.quest.branches[1].status == OPEN


def test_tool_error_alternate_route_completes_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("api", [
            "printf 'HTTP 401 unauthorized\\n'; exit 401",
        ], fallback=["printf 'alternate route ok\\n'; test -f fallback.txt"], blocked_hints=["401"], max_attempts=1),
        _branch("local", ["test -f local.txt"]),
    ])

    def script(work: Path) -> None:
        _mirror(work, "fallback.txt", "fallback")
        _mirror(work, "local.txt", "local")

    result, calls, decisions = _run(tmp_path, quest, [script], session_id="sess-alt", max_turns=1)
    assert result.decision.should_continue is False
    assert result.decision.status == DONE
    api = result.quest.branches[0]
    assert api.status == DONE
    assert "alternate route ok" in api.last_evidence
    assert api.last_error == ""


def test_retryable_tool_error_does_not_end_quest(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [
        _branch("api", [
            "if [ -f ok.txt ]; then exit 0; else echo 'HTTP 503 service unavailable'; exit 503; fi",
        ], max_attempts=3),
        _branch("local", ["test -f local.txt"]),
    ])

    turns = {"n": 0}

    def script(work: Path) -> None:
        turns["n"] += 1
        _mirror(work, "local.txt", "local")
        if turns["n"] >= 2:
            # First turn: api returns 503; second turn: the retry succeeds.
            _mirror(work, "ok.txt", "ok")

    result, calls, decisions = _run(tmp_path, quest, [script, script], session_id="sess-retry", max_turns=3)
    # The first turn produced a 503; the controller must retry/continue, not return control.
    assert decisions[0].should_continue is True
    assert decisions[0].branch_statuses.get("api") == "retry"
    # A second turn re-evaluates and the branch passes; the quest completes.
    assert result.decision.status == DONE
    assert result.quest.branches[0].status == DONE


def test_repetition_stop_recovers_and_continues_without_user_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [_branch("artifact", ["test -f artifact.txt"], max_attempts=5)])

    def script(work: Path, prompt: str) -> str:
        if "inspect the actual file state" in prompt.lower():
            _mirror(work, "artifact.txt", "artifact")
            return "I inspected the actual file state and created the artifact"
        # The model degenerates into a repetition loop; the harness must stop only
        # this generation and continue the same quest with an alternate strategy.
        return "Response Stopped — Repetition Detected: same conclusion repeated"

    result, calls, decisions = _run_prompt_script(
        tmp_path, quest, script, session_id="sess-rep", max_turns=6,
    )
    assert result.decision.should_continue is False
    assert result.decision.status == DONE
    branch = result.quest.branches[0]
    assert branch.status == DONE
    assert branch.last_strategy_outcome == "FAILED_REPETITION"
    assert branch.blocked_strategies
    assert "REPETITION" in branch.recovery_state.upper()
    assert branch.alternate_strategy and "inspect" in branch.alternate_strategy.lower()
    assert any("inspect the actual file state" in call.lower() for call in calls)
    # The quest persisted the recovery ledger and completed without returning to the user.
    loaded = load_quest("sess-rep", "quest-test")
    assert loaded is not None
    assert loaded.branches[0].last_strategy_outcome == "FAILED_REPETITION"
    assert loaded.branches[0].blocked_strategies
    assert loaded.branches[0].status == DONE


def test_identical_patch_attempts_third_is_rejected_and_inspected(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    quest = _quest(tmp_path, [_branch("patch", ["test -f fixed.txt"], max_attempts=5)])
    patch = "PATCH: apply same diff\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n"

    def script(work: Path, prompt: str) -> str:
        if "inspect the actual file state" in prompt.lower():
            _mirror(work, "fixed.txt", "fixed")
            return "I inspected the actual file state and applied a minimal fix"
        return patch

    result, calls, decisions = _run_prompt_script(
        tmp_path, quest, script, session_id="sess-patch", max_turns=6,
    )
    assert len(calls) >= 3
    third = calls[2]
    assert "inspect the actual file state" in third.lower()
    assert "rejects the identical third attempt" in third.lower()
    assert "PATCH: apply same diff" not in third
    branch = result.quest.branches[0]
    assert branch.status == DONE
    assert branch.blocked_strategies
    assert branch.last_strategy_outcome in ("BLOCKED_IDENTICAL", "FAILED_IDENTICAL")
    assert branch.alternate_strategy and "inspect" in branch.alternate_strategy.lower()
    # The third identical patch was never sent; the harness replaced it with inspection.
    assert all("PATCH: apply same diff" not in call for call in calls[2:])
    loaded = load_quest("sess-patch", "quest-test")
    assert loaded is not None
    assert loaded.branches[0].blocked_strategies
    assert loaded.branches[0].status == DONE
