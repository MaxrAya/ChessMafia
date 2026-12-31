"""Интеграционные партии полного цикла: несколько партий подряд с разными победами."""
from __future__ import annotations

import asyncio
import random

from bot import db, distribution, roles, rooms
from bot.config import Config
from bot.game import STAGE_ORDER
from bot.runtime import GameRuntime

CHAT_ID = -100777
OWNER_ID = 900
BOT_TOKEN = "123456:TEST"


def make_config() -> Config:
    return Config(
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_ID,
        group_chat_id=CHAT_ID,
    )


def patch_roles(monkeypatch, role_map):
    monkeypatch.setattr(
        distribution,
        "distribute_roles",
        lambda ids, rng=None: dict(role_map),
    )


def prepare_room(conn, role_map):
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in role_map:
        rooms.join_room(conn, room.id, user_id, f"user{user_id}")
    return room


def without_composition(text: str) -> str:
    """Текст без строки состава ролей: «Из них: …» — счётчики, не привязка."""
    return "\n".join(
        line for line in text.splitlines() if not line.startswith("Из них:")
    )


def test_full_games_release_players_and_produce_different_winners(
    conn, messenger, monkeypatch
):
    async def scenario():
        runtime = GameRuntime(
            conn,
            make_config(),
            messenger,
            random.Random(42),
            timers_enabled=False,
        )
        try:
            # --- Партия 1: мирные побеждают днём после спасения Полемиком ---
            roles_1 = {
                1: roles.CHEATER,
                2: roles.POLEMIC,
                3: roles.HONEST,
                4: roles.HONEST,
            }
            patch_roles(monkeypatch, roles_1)
            prepare_room(conn, roles_1)
            started = await runtime.start_game(CHAT_ID)
            assert started.started and started.game_id is not None
            game_1 = started.game_id
            assert db.fetch_game(conn, game_1)["stage"] in STAGE_ORDER
            assert db.fetch_game(conn, game_1)["stage"] == "cheaters"
            assert set(runtime.service._valid_targets(
                runtime.service._hydrate(db.fetch_game(conn, game_1))[0], 1, roles.CHEATER
            )) == {2, 3, 4}

            await runtime.accept_night_action(game_1, 1, 3)
            await runtime.accept_night_action(game_1, 2, 3)
            assert db.fetch_game(conn, game_1)["phase"] == "day"
            night_1 = db.fetch_night_result(conn, game_1, 1)
            assert night_1["saved_ids"] == "[3]"
            assert night_1["killed_ids"] == "[]"
            assert db.fetch_game_player(conn, game_1, 3)["alive"] == 1
            assert db.fetch_game_player(conn, game_1, 1)["alive"] == 1

            for voter_id, target_id in ((1, 2), (2, 1), (3, 1), (4, 1)):
                await runtime.accept_day_vote(game_1, voter_id, target_id)
            game = db.fetch_game(conn, game_1)
            assert game["status"] == "active"
            assert game["day_stage"] == "last_word"
            assert game["day_nominee"] == 1

            # Последнее слово кандидата и финал 👎 закрывают день.
            await runtime.accept_last_word(game_1, 1, "До свидания, доска.")
            for voter_id in (1, 2, 3, 4):
                if db.fetch_game(conn, game_1)["phase"] != "day":
                    break
                await runtime.accept_final_vote(game_1, voter_id, False)
            game = db.fetch_game(conn, game_1)
            assert game["status"] == "finished"
            assert game["winner"] == "civilians"
            assert game["end_reason"] == "win"
            assert db.fetch_active_game_for_user(conn, 1) is None
            assert db.fetch_active_games(conn) == []
            group_1 = messenger.texts(CHAT_ID)
            assert any("Мирная сторона побеждает" in text for text in group_1)
            # Роли не попадают в группу до полного раскрытия после партии.
            win_index = next(
                i
                for i, text in enumerate(group_1)
                if "Мирная сторона побеждает" in text
            )
            for text in group_1[:win_index]:
                visible = without_composition(text)
                assert "Йозеф" not in visible and "Полемик" not in visible
            assert any("Полный расклад партии" in text for text in group_1[win_index:])
            for user_id in roles_1:
                assert "Победитель: мирные" in messenger.to(user_id)[-1].text
            assert "выбыли из партии" in " ".join(messenger.texts(1))

            # --- Партия 2: те же игроки и новый игрок; читеры побеждают утром ---
            messenger.sent.clear()
            messenger.attempted.clear()
            roles_2 = {
                1: roles.JOSEPH,
                2: roles.CHEATER,
                3: roles.HONEST,
                4: roles.HONEST,
                5: roles.HONEST,
            }
            patch_roles(monkeypatch, roles_2)
            prepare_room(conn, roles_2)
            started = await runtime.start_game(CHAT_ID)
            assert started.started and started.game_id is not None
            game_2 = started.game_id
            assert db.fetch_game(conn, game_2)["stage"] == "cheaters"

            await runtime.accept_night_action(game_2, 1, 3)
            await runtime.accept_night_action(game_2, 2, 3)
            game = db.fetch_game(conn, game_2)
            assert game["status"] == "finished"
            assert game["winner"] == "cheaters"
            assert game["phase"] == "finished"
            night_2 = db.fetch_night_result(conn, game_2, 1)
            assert night_2["cheater_target_id"] == 3
            assert night_2["killed_ids"] == "[3]"
            assert db.fetch_game_player(conn, game_2, 3)["alive"] == 0
            assert not db.fetch_active_games(conn)
            group_2 = messenger.texts(CHAT_ID)
            assert any("Читеры берут верх" in text for text in group_2)
            win_index = next(
                i
                for i, text in enumerate(group_2)
                if "Читеры берут верх" in text
            )
            for text in group_2[:win_index]:
                assert "Йозеф" not in without_composition(text)
            assert any("Полный расклад партии" in text for text in group_2[win_index:])
            for user_id in roles_2:
                assert "Победитель: читеры" in messenger.to(user_id)[-1].text

            # --- Партия 3: Вандал побеждает один на один с Читером ---
            messenger.sent.clear()
            messenger.attempted.clear()
            roles_3 = {
                1: roles.VANDAL,
                2: roles.JOSEPH,
                3: roles.HONEST,
                4: roles.HONEST,
            }
            patch_roles(monkeypatch, roles_3)
            prepare_room(conn, roles_3)
            started = await runtime.start_game(CHAT_ID)
            assert started.started and started.game_id is not None
            game_3 = started.game_id
            assert db.fetch_game(conn, game_3)["stage"] == "vandal"

            await runtime.accept_night_action(game_3, 1, 3)
            assert db.fetch_game(conn, game_3)["stage"] == "cheaters"
            # Цель Вандала выбыла первой и недоступна для выбора Читеру.
            prompt_2 = messenger.to(2)[-1]
            assert prompt_2.buttons is not None
            assert all(
                not data.endswith(":3")
                for row in prompt_2.buttons
                for _, data in row
            )
            await runtime.accept_night_action(game_3, 2, 4)
            game = db.fetch_game(conn, game_3)
            assert game["status"] == "finished"
            assert game["winner"] == "vandal"
            night_3 = db.fetch_night_result(conn, game_3, 1)
            assert night_3["vandal_target_id"] == 3
            assert night_3["cheater_target_id"] == 4
            assert night_3["killed_ids"] == "[3, 4]"
            group_3 = messenger.texts(CHAT_ID)
            assert any("Вандал" in text and "побеждает" in text for text in group_3)
            for user_id in roles_3:
                assert "Победитель: Вандал" in messenger.to(user_id)[-1].text

            # Все три партии сохранены в истории; новые комнаты не открыты.
            finished = conn.execute(
                "SELECT winner FROM games ORDER BY id"
            ).fetchall()
            assert [row["winner"] for row in finished] == [
                "civilians",
                "cheaters",
                "vandal",
            ]
            assert rooms.find_open_room(conn, CHAT_ID) is None
            assert "нет" in await runtime.status_text(CHAT_ID)
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())
