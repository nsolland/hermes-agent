"""Persistent quest models and JSON (de)serialization."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any

BranchStatus = str
QuestStatus = str

OPEN = "open"
RETRY = "retry"
WAITING = "waiting"
BLOCKED = "blocked"
DONE = "done"
FATAL = "fatal"
PARKED = "parked"

EXECUTABLE = frozenset({OPEN, RETRY})
TERMINAL_BRANCHES = frozenset({DONE, BLOCKED, FATAL, PARKED})


@dataclass
class Branch:
    """One authorized piece of work with its own external verification."""

    id: str
    title: str = ""
    verify: list[str] = field(default_factory=list)
    fallback: list[str] = field(default_factory=list)
    blocked_hints: list[str] = field(default_factory=list)
    retry_hints: list[str] = field(default_factory=list)
    next_action: str = ""
    wait_seconds: float = 0.0
    wait_pid: int | None = None
    wait_session: str | None = None
    max_attempts: int = 3
    attempts: int = 0
    status: BranchStatus = OPEN
    last_error: str = ""
    last_evidence: str = ""
    updated_at: float = 0.0
    # Strategy/recovery ledger. A branch remains executable when a *strategy* is
    # repeated or blocked; only the strategy is retired so the model can inspect
    # the real state and choose a new action. The ledger survives compression.
    last_strategy_fingerprint: str = ""
    last_strategy_kind: str = ""
    last_strategy_outcome: str = ""
    last_strategy_response: str = ""
    strategy_attempts: int = 0
    blocked_strategies: list[str] = field(default_factory=list)
    recovery_state: str = ""
    alternate_strategy: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Branch":
        data = dict(raw)
        return cls(
            id=str(data.get("id") or ""),
            title=str(data.get("title") or ""),
            verify=[str(x) for x in (data.get("verify") or []) if str(x).strip()],
            fallback=[str(x) for x in (data.get("fallback") or []) if str(x).strip()],
            blocked_hints=[str(x) for x in (data.get("blocked_hints") or []) if str(x).strip()],
            retry_hints=[str(x) for x in (data.get("retry_hints") or []) if str(x).strip()],
            next_action=str(data.get("next_action") or ""),
            wait_seconds=float(data.get("wait_seconds") or 0.0),
            wait_pid=int(data["wait_pid"]) if data.get("wait_pid") else None,
            wait_session=str(data["wait_session"]) if data.get("wait_session") else None,
            max_attempts=int(data.get("max_attempts") or 3),
            attempts=int(data.get("attempts") or 0),
            status=str(data.get("status") or OPEN),
            last_error=str(data.get("last_error") or ""),
            last_evidence=str(data.get("last_evidence") or ""),
            updated_at=float(data.get("updated_at") or 0.0),
            last_strategy_fingerprint=str(data.get("last_strategy_fingerprint") or ""),
            last_strategy_kind=str(data.get("last_strategy_kind") or ""),
            last_strategy_outcome=str(data.get("last_strategy_outcome") or ""),
            last_strategy_response=str(data.get("last_strategy_response") or ""),
            strategy_attempts=int(data.get("strategy_attempts") or 0),
            blocked_strategies=[str(x) for x in (data.get("blocked_strategies") or []) if str(x).strip()],
            recovery_state=str(data.get("recovery_state") or ""),
            alternate_strategy=str(data.get("alternate_strategy") or ""),
        )


@dataclass
class Quest:
    """A mandate with branches and acceptance criteria."""

    id: str
    mandate: str
    criteria: list[str] = field(default_factory=list)
    branches: list[Branch] = field(default_factory=list)
    status: QuestStatus = "active"
    max_turns: int = 20
    turns_used: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_response: str = ""
    last_decision: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mandate": self.mandate,
            "criteria": list(self.criteria),
            "branches": [b.to_json() for b in self.branches],
            "status": self.status,
            "max_turns": self.max_turns,
            "turns_used": self.turns_used,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_response": self.last_response,
            "last_decision": self.last_decision,
            "history": self.history[-200:],
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Quest":
        return cls(
            id=str(raw.get("id") or ""),
            mandate=str(raw.get("mandate") or ""),
            criteria=[str(x) for x in (raw.get("criteria") or []) if str(x).strip()],
            branches=[Branch.from_json(b) for b in (raw.get("branches") or []) if isinstance(b, dict)],
            status=str(raw.get("status") or "active"),
            max_turns=int(raw.get("max_turns") or 20),
            turns_used=int(raw.get("turns_used") or 0),
            created_at=float(raw.get("created_at") or time.time()),
            updated_at=float(raw.get("updated_at") or time.time()),
            last_response=str(raw.get("last_response") or ""),
            last_decision=dict(raw.get("last_decision") or {}),
            history=list(raw.get("history") or []),
        )

    def branch(self, branch_id: str) -> Branch | None:
        for branch in self.branches:
            if branch.id == branch_id:
                return branch
        return None

    def executable(self) -> list[Branch]:
        return [b for b in self.branches if b.status in EXECUTABLE]

    def done(self) -> bool:
        return bool(self.branches) and all(b.status == DONE for b in self.branches)

    def all_external(self) -> bool:
        return bool(self.branches) and all(b.status in TERMINAL_BRANCHES for b in self.branches)

    def waiting(self) -> list[Branch]:
        return [b for b in self.branches if b.status == WAITING]

    def blocked(self) -> list[Branch]:
        return [b for b in self.branches if b.status in {BLOCKED, FATAL, PARKED}]