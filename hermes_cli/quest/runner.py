"""Quest runner: loop a model turn, evaluate external branches, continue or return control."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .controller import QuestController, QuestDecision, initial_prompt
from .models import Quest


@dataclass
class QuestRunResult:
    quest: Quest
    decision: QuestDecision
    turns: int


def _response(result: object) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("final_response", "response", "content", "output"):
            value = result.get(key)
            if isinstance(value, str):
                return value
        return ""
    return str(result or "")


def run_quest(
    quest: Quest,
    run_turn: Callable[[str], object],
    *,
    cwd: str | None = None,
    command_timeout: float = 30.0,
    on_decision: Optional[Callable[[QuestDecision], None]] = None,
    max_turns: Optional[int] = None,
    session_id: str | None = None,
) -> QuestRunResult:
    controller = QuestController(quest, cwd=cwd, command_timeout=command_timeout, session_id=session_id)
    limit = int(max_turns or quest.max_turns)
    prompt = initial_prompt(quest)
    decision: QuestDecision | None = None
    turns = 0
    while turns < limit:
        result = run_turn(prompt)
        turns += 1
        response = _response(result)
        decision = controller.evaluate_after_turn(response)
        if on_decision is not None:
            on_decision(decision)
        if not decision.should_continue:
            break
        prompt = decision.continuation_prompt or prompt
    if decision is None:
        decision = controller.evaluate_after_turn("")
    return QuestRunResult(quest=controller.quest, decision=decision, turns=turns)