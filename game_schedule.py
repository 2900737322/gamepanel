"""Daily game windows and durable ownership of games started by the scheduler."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo


_ZONE = ZoneInfo("Asia/Shanghai")
_GAMES = {"kihan", "coc"}
_MAX_RULES = 32
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_RETRY_SECONDS = 60


class ScheduleError(ValueError):
    """A configuration supplied by the user is invalid."""


def _minutes(value: object) -> int:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise ScheduleError("时间必须为 HH:MM（00:00–23:59）。")
    return int(value[:2]) * 60 + int(value[3:])


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class _Rule:
    game: str
    start: int
    end: int

    def as_dict(self) -> dict[str, str]:
        return {"game": self.game, "start": _hhmm(self.start), "end": _hhmm(self.end)}


@dataclass(frozen=True)
class _Occurrence:
    rule: _Rule
    key: str


def _validate(payload: object) -> tuple[bool, list[_Rule]]:
    if not isinstance(payload, dict) or type(payload.get("enabled")) is not bool:
        raise ScheduleError("enabled 必须为布尔值。")
    entries = payload.get("rules")
    if not isinstance(entries, list) or len(entries) > _MAX_RULES:
        raise ScheduleError(f"rules 必须为列表，最多可设置 {_MAX_RULES} 个时段。")

    rules = []
    spans = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ScheduleError("每个时段都必须包含游戏、开始时间和结束时间。")
        game = entry.get("game")
        if not isinstance(game, str) or game not in _GAMES:
            raise ScheduleError("只能为火影忍者和部落冲突设置时段。")
        start, end = _minutes(entry.get("start")), _minutes(entry.get("end"))
        if start == end:
            raise ScheduleError("开始时间和结束时间不能相同。")
        rules.append(_Rule(game, start, end))
        if start < end:
            spans.append((start, end))
        else:
            spans.append((start, 24 * 60))
            if end:
                spans.append((0, end))

    previous_end = 0
    for start, end in sorted(spans):
        if start < previous_end:
            raise ScheduleError("定时时段不能重叠（跨午夜时段也计入）。")
        previous_end = end
    return payload["enabled"], rules


def _occurrence(rules: list[_Rule], now: datetime) -> _Occurrence | None:
    minute = now.hour * 60 + now.minute
    for rule in rules:
        day = now.date()
        if rule.start < rule.end:
            if not rule.start <= minute < rule.end:
                continue
        elif minute < rule.end:
            day -= timedelta(days=1)
        elif minute < rule.start:
            continue
        # The after-midnight portion belongs to the day on which the window began.
        return _Occurrence(rule, f"{day.isoformat()}:{rule.game}:{rule.start}:{rule.end}")
    return None


def _read_config(db: sqlite3.Connection) -> tuple[sqlite3.Row, list[_Rule]]:
    state = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    return state, [_Rule(*entry) for entry in json.loads(state["rules"])]


def _outcome(db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM occurrences WHERE key = ?", (key,)).fetchone()


def _record(db: sqlite3.Connection, key: str, status: str,
            retry_at: float | None = None, message: str | None = None) -> None:
    db.execute("""
        INSERT INTO occurrences (key, status, retry_at, message) VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            status = excluded.status, retry_at = excluded.retry_at, message = excluded.message
    """, (key, status, retry_at, message))


def _lease(db: sqlite3.Connection, key: str | None, game: str | None) -> None:
    db.execute("UPDATE settings SET lease_key = ?, lease_game = ? WHERE id = 1", (key, game))


@dataclass(frozen=True)
class _Backoff:
    retry_at: float
    message: str


def _cooling_down(retry_at: float, now: float) -> bool:
    # Don't let a backward correction to the wall clock stall retries indefinitely.
    return now < retry_at <= now + _RETRY_SECONDS


class GameSchedule:
    """Reconcile at most one Shanghai-time occurrence using the supplied callbacks.

    Device checks and actions run under the caller's shared RLock. Because the
    device reports game IDs rather than task identities, manual controls must
    also use that lock and notify manual_stop after confirming a game is stopped,
    including before replacing a prior task with a manual start of the same ID.
    """

    def __init__(self, path: str | Path, lock, active_games: Callable[[], set[str]],
                 start: Callable[[str], None], stop: Callable[[str], None], *,
                 clock: Callable[[], datetime] | None = None):
        self._path = Path(path)
        if not self._path.is_absolute():
            raise ValueError("schedule store path must be absolute")
        self._lock = lock
        self._active_games = active_games
        self._start = start
        self._stop = stop
        self._clock = clock if clock is not None else lambda: datetime.now(_ZONE)
        self._probe_error: _Backoff | None = None
        self._stop_error: tuple[str, _Backoff] | None = None
        self._manual_block: str | None = None

        with self._lock, self._connect() as db:
            db.executescript("""
                BEGIN;
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
                    rules TEXT NOT NULL DEFAULT '[]',
                    lease_key TEXT,
                    lease_game TEXT,
                    CHECK ((lease_key IS NULL) = (lease_game IS NULL))
                );
                INSERT OR IGNORE INTO settings (id) VALUES (1);
                CREATE TABLE IF NOT EXISTS occurrences (
                    key TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'retry', 'launched', 'skipped')),
                    retry_at REAL,
                    message TEXT
                ) WITHOUT ROWID;
                COMMIT;
            """)

    def _connect(self):
        db = sqlite3.connect(self._path)
        db.row_factory = sqlite3.Row
        return closing(db)

    def _now(self, now: datetime | None = None) -> datetime:
        value = self._clock() if now is None else now
        # Interpret a naive test clock as Shanghai local time, never host local time.
        if value.utcoffset() is None:
            return value.replace(tzinfo=_ZONE)
        return value.astimezone(_ZONE)

    def snapshot(self) -> dict:
        with self._lock, self._connect() as db:
            return self._snapshot(db, self._now())

    def configure(self, payload: object) -> dict:
        enabled, rules = _validate(payload)
        encoded = json.dumps([(rule.game, rule.start, rule.end) for rule in rules])
        with self._lock, self._connect() as db:
            with db:
                db.execute("UPDATE settings SET enabled = ?, rules = ? WHERE id = 1",
                           (enabled, encoded))
            return self._snapshot(db, self._now())

    def _snapshot(self, db: sqlite3.Connection, now: datetime) -> dict:
        state, rules = _read_config(db)
        enabled = bool(state["enabled"])
        current = _occurrence(rules, now) if enabled else None
        return {
            "enabled": enabled,
            "rules": [rule.as_dict() for rule in rules],
            "timezone": _ZONE.key,
            "current": current.rule.as_dict() if current else None,
            "message": self._message(db, enabled, rules, current, state["lease_key"]),
        }

    def _message(self, db, enabled, rules, current, lease_key) -> str:
        if lease_key is not None and (current is None or current.key != lease_key):
            if self._stop_error is not None and self._stop_error[0] == lease_key:
                return self._stop_error[1].message
            if self._probe_error is not None:
                return self._probe_error.message
            return "定时启动的游戏将在下一次检查时停止。"
        if not enabled:
            return "定时未启用。"
        if current is None:
            return "当前不在定时时段。" if rules else "尚未配置时段。"
        if lease_key is not None:
            return self._probe_error.message if self._probe_error else "本时段已按定时启动。"

        outcome = _outcome(db, current.key)
        if outcome is not None:
            if outcome["status"] == "skipped":
                return "本时段已手动停止，不会再次自动启动。"
            if outcome["status"] == "launched":
                return "本时段已启动过，不会重复启动。"
            if outcome["status"] == "pending":
                return "上次启动结果未确认，本时段不会重复尝试。"
        if self._probe_error is not None:
            return self._probe_error.message
        if self._manual_block == current.key:
            return "已有游戏在运行，定时不会中断它。"
        if outcome is not None:
            return outcome["message"]
        return "当前处于定时时段，等待检查。"

    def manual_stop(self, game: str) -> None:
        """Call only once a manual action has confirmed this game is stopped."""
        with self._lock, self._connect() as db:
            state, rules = _read_config(db)
            # Also honor manual stops while disabled if this window is re-enabled.
            current = _occurrence(rules, self._now())
            with db:
                if state["lease_game"] == game:
                    _lease(db, None, None)
                    self._stop_error = None
                if current is not None and current.rule.game == game:
                    _record(db, current.key, "skipped")

    def _probe(self, stamp: float) -> set[str] | None:
        if self._probe_error and _cooling_down(self._probe_error.retry_at, stamp):
            return None
        try:
            active = self._active_games()
        except RuntimeError as exc:
            self._probe_error = _Backoff(stamp + _RETRY_SECONDS, f"无法确认游戏状态，稍后重试：{exc}")
            return None
        self._probe_error = None
        return active

    def tick(self, now: datetime | None = None) -> None:
        """Reconcile once; the caller is responsible for running the worker."""
        with self._lock, self._connect() as db:
            moment = self._now(now)
            state, rules = _read_config(db)
            current = _occurrence(rules, moment) if state["enabled"] else None
            lease_key, lease_game = state["lease_key"], state["lease_game"]
            if current is None and lease_key is None:
                return  # Includes the default disabled state; no device calls.

            stamp = moment.timestamp()
            self._manual_block = None
            active = None
            if lease_key is not None:
                ending = current is None or current.key != lease_key
                if ending and self._stop_error and self._stop_error[0] == lease_key:
                    if _cooling_down(self._stop_error[1].retry_at, stamp):
                        return

                active = self._probe(stamp)
                if active is None:
                    return
                if lease_game in active:
                    if not ending:
                        return
                    try:
                        self._stop(lease_game)
                    except RuntimeError as exc:
                        delay = _Backoff(stamp + _RETRY_SECONDS, f"停止定时游戏失败，稍后重试：{exc}")
                        self._stop_error = (lease_key, delay)
                        return
                    active = None  # Recheck after stopping before any adjacent start.
                with db:
                    _lease(db, None, None)
                self._stop_error = None

            if current is None:
                return
            progress = _outcome(db, current.key)
            if progress is not None:
                if progress["status"] != "retry" or _cooling_down(progress["retry_at"], stamp):
                    return

            if active is None:
                active = self._probe(stamp)
            if active is None:
                return
            if active:
                self._manual_block = current.key
                return

            game = current.rule.game
            # Record intent first. If the process dies during start, the result
            # is unknown, so don't claim the game or retry this occurrence.
            with db:
                _record(db, current.key, "pending")
            try:
                self._start(game)
            except RuntimeError as exc:
                with db:
                    _record(db, current.key, "retry", stamp + _RETRY_SECONDS,
                            f"定时启动失败，稍后重试：{exc}")
            else:
                with db:
                    _record(db, current.key, "launched")
                    _lease(db, current.key, game)
