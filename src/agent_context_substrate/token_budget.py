"""Opt-in input ceilings. SQLite reservations survive process crashes and serialize workers.

ACS_TOKEN_BUDGET_CONFIG names a JSON file with daily_input_tokens and/or
stage_input_tokens (per physical attempt). state_path defaults beside that file.
Unknown usage is charged at the UTF-8 byte estimate; measured usage replaces it.
These are admission ceilings, not provider-side hard token limits: hidden context
or multi-turn provider work can exceed an estimate and is charged after completion.
"""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sqlite3
import uuid

BUDGET_ENV = "ACS_TOKEN_BUDGET_CONFIG"


class BudgetExceeded(RuntimeError):
    """LLM admission denied; retain evidence and resume without provider fallback."""


def estimate_input_tokens(prompt: object, schema: object = None) -> int:
    def serialized(value: object) -> str:
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)

    # Byte count deliberately overestimates ordinary prose; never claim exact tokenization.
    return max(
        1,
        len(serialized(prompt).encode("utf-8"))
        + (len(serialized(schema).encode("utf-8")) if schema is not None else 0),
    )


def _ceiling(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise BudgetExceeded("invalid token budget configuration")
    return value


@dataclass
class Reservation:
    path: Path
    identifier: str
    estimated: int
    active: bool = True

    def settle(self, measured: int | None) -> None:
        if not self.active:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
                db.execute(
                    "UPDATE reservations SET tokens=?, settled=1 WHERE id=?",
                    (measured if type(measured) is int and measured >= 0 else self.estimated, self.identifier),
                )
            self.active = False
        except (OSError, sqlite3.Error) as exc:
            raise BudgetExceeded("token budget state unavailable; reservation retained") from exc

    def cancel(self) -> None:
        if not self.active:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
                db.execute("DELETE FROM reservations WHERE id=?", (self.identifier,))
            self.active = False
        except (OSError, sqlite3.Error) as exc:
            raise BudgetExceeded("token budget state unavailable") from exc


def reserve_input(*, stage: str, prompt: object, schema: object = None) -> Reservation | None:
    location = os.environ.get(BUDGET_ENV, "").strip()
    if not location:
        return None
    try:
        config_path = Path(location).expanduser().absolute()
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise BudgetExceeded("invalid token budget configuration")
        daily = _ceiling(config.get("daily_input_tokens"))
        stages = config.get("stage_input_tokens", {})
        daily_stages = config.get("daily_stage_input_tokens", {})
        if not isinstance(stages, dict) or not isinstance(daily_stages, dict):
            raise BudgetExceeded("invalid token budget configuration")
        for value in (*stages.values(), *daily_stages.values()):
            _ceiling(value)
        stage_limit = _ceiling(stages.get(stage))
        daily_stage_limit = _ceiling(daily_stages.get(stage))
        estimate = estimate_input_tokens(prompt, schema)
        if stage_limit is not None and estimate > stage_limit:
            raise BudgetExceeded(f"stage input budget exhausted: {stage}")
        configured_state = config.get("state_path")
        if configured_state is not None and not isinstance(configured_state, str):
            raise BudgetExceeded("invalid token budget configuration")
        path = Path(configured_state).expanduser() if configured_state else config_path.with_suffix(".budget.sqlite3")
        if not path.is_absolute():
            path = config_path.absolute().parent / path
        path.parent.mkdir(parents=True, exist_ok=True)
        identifier = uuid.uuid4().hex
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS reservations "
                "(id TEXT PRIMARY KEY, day TEXT NOT NULL, stage TEXT NOT NULL, tokens INTEGER NOT NULL, settled INTEGER NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS reservations_day_stage ON reservations(day, stage)")
            db.execute("BEGIN IMMEDIATE")
            spent = db.execute("SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE day=?", (day,)).fetchone()[0]
            if daily is not None and spent + estimate > daily:
                raise BudgetExceeded("daily input budget exhausted")
            stage_spent = db.execute(
                "SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE day=? AND stage=?", (day, stage)
            ).fetchone()[0]
            if daily_stage_limit is not None and stage_spent + estimate > daily_stage_limit:
                raise BudgetExceeded(f"daily stage input budget exhausted: {stage}")
            db.execute("INSERT INTO reservations VALUES (?,?,?,?,0)", (identifier, day, stage, estimate))
        return Reservation(path, identifier, estimate)
    except BudgetExceeded:
        raise
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        raise BudgetExceeded("token budget configuration or state unavailable") from exc
