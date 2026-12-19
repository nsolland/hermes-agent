"""Atomic quest persistence, one active quest per session."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from .models import Quest


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()


def quests_dir() -> Path:
    return _home() / "state" / "quests"


def quest_path(session_id: str, quest_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in f"{session_id}__{quest_id}")
    return quests_dir() / f"{safe}.json"


def save_quest(quest: Quest, session_id: str) -> Path:
    quests_dir().mkdir(parents=True, exist_ok=True)
    path = quest_path(session_id, quest.id)
    payload = json.dumps(quest.to_json(), ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=".quest-", dir=quests_dir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def load_quest(session_id: str, quest_id: str) -> Optional[Quest]:
    path = quest_path(session_id, quest_id)
    if not path.exists():
        return None
    try:
        return Quest.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def load_active_quest(session_id: str) -> Optional[Quest]:
    """Load the newest non-cleared quest for a session.

    The controller writes one active quest per session; older files are ignored unless the
    caller names an id explicitly.  This keeps resume/compression simple and avoids hidden
    competing quest loops.
    """
    directory = quests_dir()
    if not directory.exists():
        return None
    candidates = []
    for path in directory.glob(f"{session_id}__*.json"):
        try:
            quest = Quest.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue
        if quest.status in {"active", "paused", "waiting", "blocked"}:
            candidates.append((quest.updated_at, quest))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def clear_quest(session_id: str, quest_id: str) -> bool:
    path = quest_path(session_id, quest_id)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False