"""Таймеры фаз, восстановление и остановка runtime без сети."""
from __future__ import annotations

import asyncio
import json
import random

from bot import db, distribution, roles, rooms
from bot.config import Config
from bot.game import GameService
from bot.runtime import GameRuntime

CHAT_ID = -100777
OTHER_CHAT_ID = -100888
BOT_TOKEN = "123456:TEST"


def make_config() -> Config:
    return Config(
        bot_token=BOT_TOKEN,
        owner_user_id=900,
        group_chat_id=CHAT_ID,
    )


def make_room(conn, role_map, chat_id=CHAT_ID):
    room = rooms.create_room(conn, chat_id)
    for user_id, username in role_map.items():
        rooms.join_room(conn, room.id, user_id, f"u{username}" if isinstance(username, str) else f"u{user_id}")
    return room


def patch_roles(monkeypatch, role_map):
    monkeypatch.setattr(
        distribution, "distribute_roles", lambda ids, rng=None: dict(role_map)
    )


async def wait_for(condition, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = condition()
        if result:
            return result
        await asyncio.sleep(0.005)
    raise AssertionError("Условие не выполнилось за отведённое время")


def test_runtime_timers_auto_advance_night_and_day(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        runtime = GameRuntime(
            conn,
            make_config(),
            messenger,
            random.Random(42),
            night_duration=0.02,
            day_duration=0.02,
        )
        try:
            make_room(conn, role_map)
            result = await runtime.start_game(CHAT_ID)
            game_id = result.game_id
            assert len(runtime._timers) == 1
            assert runtime._timers[game_id].phase == "night"

            await wait_for(
                lambda: (
                    db.fetch_game(conn, game_id)["phase"] == "night"
                    and db.fetch_game(conn, game_id)["night_number"] == 2
                )
            )
            # Таймер следующей ночи заводится после рассылки утренних сообщений.
            await wait_for(
                lambda: runtime._timers.get(game_id) is not None
                and runtime._timers[game_id].phase == "night"
                and runtime._timers[game_id].serial == 2
            )
            row = db.fetch_game(conn, game_id)
            assert row["status"] == "active"
            night_1 = db.fetch_night_result(conn, game_id, 1)
            day_1 = db.fetch_day_result(conn, game_id, 1)
            assert night_1 is not None
            assert json.loads(night_1["killed_ids"]) == []
            assert day_1 is not None
            assert day_1["no_votes"] == 1
            assert day_1["eliminated_id"] is None

            # На партию заведён ровно один таймер; повторная синхронизация его не дублирует.
            assert len(runtime._timers) == 1
            entry = runtime._timers[game_id]
            assert entry.phase == "night"
            assert not entry.task.done()
            runtime._sync_timer(game_id)
            await asyncio.sleep(0)
            assert runtime._timers[game_id] is entry
        finally:
            entries = list(runtime._timers.values())
            await runtime.shutdown()
            assert runtime._timers == {}
            for entry in entries:
                assert entry.task.done()

    asyncio.run(scenario())


def test_runtime_timeout_applies_collected_actions_and_closes_night(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        runtime = GameRuntime(
            conn,
            make_config(),
            messenger,
            random.Random(42),
            night_duration=0.02,
            day_duration=5.0,
        )
        try:
            make_room(conn, role_map)
            result = await runtime.start_game(CHAT_ID)
            game_id = result.game_id
            await runtime.accept_night_action(game_id, 1, 3)
            assert db.fetch_game(conn, game_id)["stage"] == "polemic"

            await wait_for(
                lambda: db.fetch_game(conn, game_id)["phase"] == "day"
            )
            night_1 = db.fetch_night_result(conn, game_id, 1)
            assert json.loads(night_1["killed_ids"]) == [3]
            assert not db.fetch_game_player(conn, game_id, 3)["alive"]
            assert db.fetch_game(conn, game_id)["day_number"] == 1
            # Таймер дня заводится после рассылки дневных промптов.
            await wait_for(
                lambda: runtime._timers.get(game_id) is not None
                and runtime._timers[game_id].phase == "day"
            )
            assert len(runtime._timers) == 1
            assert runtime._timers[game_id].phase == "day"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_runtime_rejects_duplicate_timers_on_repeated_actions(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.POLEMIC,
        5: roles.HONEST,
        6: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        runtime = GameRuntime(
            conn,
            make_config(),
            messenger,
            random.Random(42),
            night_duration=30.0,
            day_duration=30.0,
        )
        try:
            make_room(conn, role_map)
            result = await runtime.start_game(CHAT_ID)
            game_id = result.game_id
            entry = runtime._timers[game_id]
            assert entry.phase == "night"

            await runtime.accept_night_action(game_id, 1, 5)
            assert runtime._timers[game_id] is entry
            await runtime.accept_night_action(game_id, 2, 4)
            assert runtime._timers[game_id] is entry
            runtime._sync_timer(game_id)
            await asyncio.sleep(0)
            assert len(runtime._timers) == 1
            assert runtime._timers[game_id] is entry
        finally:
            await runtime.shutdown()
            assert runtime._timers == {}

    asyncio.run(scenario())


def test_runtime_end_game_cancels_timer_and_runtime_recovers(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        # Сначала партия создаётся без runtime, затем «перезапуск» поднимает её.
        service = GameService(conn, make_config(), messenger, random.Random(42))
        make_room(conn, role_map)
        result = await service.start_game(CHAT_ID)
        game_id = result.game_id
        service_conn = conn

        from tests.conftest import RecordingMessenger

        restarted_messenger = RecordingMessenger()
        runtime = GameRuntime(
            conn,
            make_config(),
            restarted_messenger,
            random.Random(42),
            night_duration=30.0,
            day_duration=30.0,
        )
        try:
            await runtime.recover()
            assert len(runtime._timers) == 1
            entry = runtime._timers[game_id]
            assert entry.phase == "night"
            # Йозеф ещё не действовал — после восстановления получил кнопки.
            prompts = restarted_messenger.to(1)
            assert any(message.buttons for message in prompts)

            await runtime.end_game(CHAT_ID)
            await asyncio.sleep(0)
            assert runtime._timers == {}
            assert entry.task.done()
            assert db.fetch_game(service_conn, game_id)["status"] == "finished"
            assert db.fetch_game(service_conn, game_id)["end_reason"] == "owner"
            assert await runtime.finalize_current_phase(game_id) is None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())
