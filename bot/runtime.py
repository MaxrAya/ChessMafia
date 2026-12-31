"""Фоновые таймеры фаз и восстановление партий после перезапуска."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass

from bot import db
from bot.config import Config
from bot.game import GameService, GameStartResult, day_serial
from bot.messenger import Messenger

logger = logging.getLogger(__name__)


@dataclass
class _TimerEntry:
    task: asyncio.Task
    phase: str
    serial: object
    token: object
    deadline: float


class GameRuntime:
    def __init__(
        self,
        conn,
        config: Config,
        messenger: Messenger,
        rng: random.Random | None = None,
        *,
        timers_enabled: bool = True,
        night_duration: float | None = None,
        day_duration: float | None = None,
    ) -> None:
        self.conn = conn
        self.config = config
        self.rng = rng if rng is not None else random.Random()
        self.service = GameService(conn, config, messenger, self.rng)
        self.timers_enabled = timers_enabled
        self.night_duration = (
            float(night_duration)
            if night_duration is not None
            else float(config.night_duration_seconds)
        )
        self.day_duration = (
            float(day_duration)
            if day_duration is not None
            else float(config.day_duration_seconds)
        )
        self._timers: dict[int, _TimerEntry] = {}
        self._locks: dict[object, asyncio.Lock] = {}
        self._closed = False

    def _lock(self, key: object) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _cancel_timer(self, game_id: int) -> None:
        entry = self._timers.pop(game_id, None)
        if entry is None or entry.task.done():
            return
        if entry.task is not asyncio.current_task():
            entry.task.cancel()

    def _sync_timer(self, game_id: int) -> None:
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active" or not self.timers_enabled:
            self._cancel_timer(game_id)
            return
        phase = row["phase"]
        if phase not in {"night", "day"}:
            self._cancel_timer(game_id)
            return
        serial: object = row["night_number"] if phase == "night" else day_serial(row)
        existing = self._timers.get(game_id)
        if (
            existing is not None
            and not existing.task.done()
            and existing.phase == phase
            and existing.serial == serial
        ):
            return
        self._cancel_timer(game_id)
        if self._closed:
            return
        delay = self.night_duration if phase == "night" else self.day_duration
        token = object()
        task = asyncio.create_task(
            self._timer_after(game_id, phase, serial, delay, token),
            name=f"game-{game_id}-{phase}-{serial}",
        )
        self._timers[game_id] = _TimerEntry(
            task=task,
            phase=phase,
            serial=serial,
            token=token,
            deadline=time.monotonic() + delay,
        )

    async def _timer_after(
        self,
        game_id: int,
        phase: str,
        serial: object,
        delay: float,
        token: object,
    ) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        entry = self._timers.get(game_id)
        if (
            entry is None
            or entry.token is not token
            or entry.task is not asyncio.current_task()
        ):
            return
        try:
            await self._on_timeout(game_id, phase, serial, token)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка обработки таймера партии %s", game_id)

    async def _on_timeout(
        self,
        game_id: int,
        phase: str,
        serial: int,
        token: object,
    ) -> None:
        async with self._lock(game_id):
            entry = self._timers.get(game_id)
            if entry is None or entry.token is not token:
                return
            row = db.fetch_game(self.conn, game_id)
            valid = False
            if row is not None and row["status"] == "active" and row["phase"] == phase:
                current_serial: object = (
                    row["night_number"]
                    if phase == "night"
                    else day_serial(row)
                )
                valid = current_serial == serial
            # Сначала снимаем именно этот таймер, затем атомарно закрываем фазу.
            self._timers.pop(game_id, None)
            try:
                if not valid:
                    return
                if phase == "night":
                    await self.service.finalize_night(game_id)
                else:
                    await self.service.finalize_day(game_id)
            finally:
                self._sync_timer(game_id)

    # --- Публичные операции для handlers -----------------------------------

    async def start_game(self, chat_id: int) -> GameStartResult:
        async with self._lock(("start", chat_id)):
            try:
                return await self.service.start_game(chat_id)
            finally:
                active = db.fetch_active_game_by_chat(self.conn, chat_id)
                if active is not None:
                    self._sync_timer(active["id"])

    async def accept_night_action(
        self,
        game_id: int,
        user_id: int,
        target_id: int,
        *,
        night_number: int | None = None,
    ):
        async with self._lock(game_id):
            try:
                return await self.service.accept_night_action(
                    game_id,
                    user_id,
                    target_id,
                    night_number=night_number,
                )
            finally:
                self._sync_timer(game_id)

    async def accept_day_vote(
        self,
        game_id: int,
        voter_id: int,
        target_id: int,
        *,
        day_number: int | None = None,
    ) -> None:
        async with self._lock(game_id):
            try:
                await self.service.accept_day_vote(
                    game_id,
                    voter_id,
                    target_id,
                    day_number=day_number,
                )
            finally:
                self._sync_timer(game_id)

    async def accept_last_word(self, game_id: int, user_id: int, text: str) -> None:
        async with self._lock(game_id):
            try:
                await self.service.accept_last_word(game_id, user_id, text)
            finally:
                self._sync_timer(game_id)

    async def accept_final_vote(
        self,
        game_id: int,
        voter_id: int,
        keep: bool,
        *,
        day_number: int | None = None,
    ) -> None:
        async with self._lock(game_id):
            try:
                await self.service.accept_final_vote(
                    game_id,
                    voter_id,
                    keep,
                    day_number=day_number,
                )
            finally:
                self._sync_timer(game_id)

    async def finalize_current_phase(self, game_id: int):
        """Закрыть текущую фазу вручную (таймер или тест)."""
        async with self._lock(game_id):
            result = None
            try:
                row = db.fetch_game(self.conn, game_id)
                if row is None or row["status"] != "active":
                    return None
                if row["phase"] == "night":
                    result = await self.service.finalize_night(game_id)
                elif row["phase"] == "day":
                    result = await self.service.finalize_day(game_id)
                return result
            finally:
                self._sync_timer(game_id)

    async def end_game(self, chat_id: int) -> int:
        async with self._lock(("start", chat_id)):
            active = db.fetch_active_game_by_chat(self.conn, chat_id)
            game_id = active["id"] if active is not None else None
            try:
                return await self.service.end_game(chat_id)
            finally:
                if game_id is not None:
                    still_active = db.fetch_active_game_by_chat(self.conn, chat_id)
                    if still_active is None:
                        self._cancel_timer(game_id)

    async def status_text(self, chat_id: int) -> str:
        text = await self.service.status_text(chat_id)
        active = db.fetch_active_game_by_chat(self.conn, chat_id)
        if active is not None:
            entry = self._timers.get(active["id"])
            if entry is not None and not entry.task.done():
                left = max(0, int(entry.deadline - time.monotonic()))
                text = f"{text}\n⏳ Фаза закроется через {left} с."
        return text

    async def recover(self) -> None:
        """Восстановить активные партии после перезапуска и запустить таймеры заново."""
        for row in db.fetch_active_games(self.conn):
            game_id = row["id"]
            try:
                await self.service.resume_game(game_id)
            except Exception:
                logger.exception("Не удалось восстановить партию %s", game_id)
            finally:
                self._sync_timer(game_id)

    async def shutdown(self) -> None:
        self._closed = True
        entries = list(self._timers.values())
        self._timers.clear()
        for entry in entries:
            if not entry.task.done():
                entry.task.cancel()
        if entries:
            await asyncio.gather(
                *(entry.task for entry in entries), return_exceptions=True
            )
