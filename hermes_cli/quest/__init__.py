"""Quest continuity: keep an authorized mandate running while executable branches remain.

The quest controller is deliberately independent of the auxiliary-model judge.  A model's
"done" is never sufficient: a branch becomes done only when its verification commands pass.
Blocked branches are parked independently; a waiting branch does not stop READY branches.
The controller persists branches, evidence and the next executable action so compression,
resume and session recovery do not lose the mandate.
"""
from __future__ import annotations

from .models import Branch, BranchStatus, Quest, QuestStatus
from .controller import QuestController, QuestDecision

__all__ = ["Branch", "BranchStatus", "Quest", "QuestStatus", "QuestController", "QuestDecision"]