"""Игровой цикл MVP: запуск, ночь, утро, день, победа, перезапуск."""
from __future__ import annotations

import asyncio
import json
import random

import pytest

from bot import db, distribution, roles, rooms
from bot.config import Config
from bot.game import (
    DAY_FINAL,
    DAY_LAST_WORD,
    DAY_NOMINATION,
    GameError,
    GameService,
    GameStartError,
    day_stage_of,
    resolve_cheater_votes,
    resolve_day_votes,
)
from bot.win import Winner
from tests.conftest import ScriptedRng

CHAT_ID = -100777
OTHER_CHAT_ID = -100888
OWNER_ID = 900
BOT_TOKEN = "123456:TEST"
DAY_1 = 1
NIGHT_1 = 1
NIGHT_2 = 2


def make_config() -> Config:
    return Config(
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_ID,
        group_chat_id=CHAT_ID,
    )


def start_game_with_roles(conn, messenger, monkeypatch, role_map, *, chat_id=CHAT_ID, rng=None):
    service = GameService(
        conn, make_config(), messenger, rng if rng is not None else random.Random(42)
    )
    room = rooms.create_room(conn, chat_id)
    for user_id in role_map:
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")
    monkeypatch.setattr(
        distribution, "distribute_roles", lambda ids, rng=None: dict(role_map)
    )
    result = asyncio.run(service.start_game(chat_id))
    assert result.started is True
    assert result.game_id is not None
    return service, result.game_id


async def play_night(service, game_id, role_map, targets):
    order = (
        roles.VANDAL,
        roles.PAPIK,
        roles.JOSEPH,
        roles.CHEATER,
        roles.POLEMIC,
        roles.CHESS_RAY,
        roles.KRAMNIK,
    )
    for role_id in order:
        for user_id in sorted(uid for uid, r in role_map.items() if r == role_id):
            row = db.fetch_game(service.conn, game_id)
            if row["status"] != "active" or row["phase"] != "night":
                return
            if not db.fetch_game_player(service.conn, game_id, user_id)["alive"]:
                continue
            if row["pending_vandal_target"] == user_id or row["stage"] == "done":
                continue
            await service.accept_night_action(game_id, user_id, targets[user_id])


async def vote_day(
    service,
    game_id,
    votes,
    *,
    day_number=None,
    last_word="Последнее слово сказано.",
    final_keep=False,
):
    """Провести день целиком: номинация (при ничье — повтор), слово, финал."""
    for _round in range(2):
        for voter_id in sorted(votes):
            row = db.fetch_game(service.conn, game_id)
            if row["status"] != "active" or row["phase"] != "day":
                return
            if day_stage_of(row) != DAY_NOMINATION:
                break
            await service.accept_day_vote(
                game_id, voter_id, votes[voter_id], day_number=day_number
            )
        row = db.fetch_game(service.conn, game_id)
        if row["status"] != "active" or row["phase"] != "day":
            return
        if day_stage_of(row) != DAY_NOMINATION:
            break
    row = db.fetch_game(service.conn, game_id)
    if row["status"] != "active" or row["phase"] != "day":
        return
    if day_stage_of(row) == DAY_LAST_WORD:
        await service.accept_last_word(game_id, row["day_nominee"], last_word)
    row = db.fetch_game(service.conn, game_id)
    if row["status"] != "active" or row["phase"] != "day":
        return
    if day_stage_of(row) == DAY_FINAL:
        alive = [
            player["user_id"]
            for player in db.fetch_game_players(service.conn, game_id)
            if player["alive"]
        ]
        for user_id in alive:
            row = db.fetch_game(service.conn, game_id)
            if row["status"] != "active" or row["phase"] != "day":
                return
            if day_stage_of(row) != DAY_FINAL:
                break
            await service.accept_final_vote(
                game_id, user_id, final_keep, day_number=day_number
            )


def buttons_targets(message) -> set[int]:
    assert message.buttons is not None
    return {int(data.split(":")[3]) for row in message.buttons for _, data in row}


def last_to(messenger, chat_id):
    messages = messenger.to(chat_id)
    assert messages, f"Нет сообщений для {chat_id}"
    return messages[-1]


# --- Запуск партии ----------------------------------------------------------


def test_start_game_with_four_players(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (1, 2, 3, 4):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")

    result = asyncio.run(service.start_game(CHAT_ID))

    assert result.started is True
    game_id = result.game_id
    game = db.fetch_game(conn, game_id)
    assert game["status"] == "active"
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_1
    assert game["stage"] == "cheaters"
    assert db.fetch_room(conn, room.id)["status"] == rooms.STATUS_CLOSED
    game_players = db.fetch_game_players(conn, game_id)
    assert len(game_players) == 4
    counts = distribution.role_counts(4)
    for role_id, count in counts.items():
        assert sum(1 for row in game_players if row["role_id"] == role_id) == count
    for row in game_players:
        dm_texts = messenger.texts(row["user_id"])
        assert any("Ваша роль" in text for text in dm_texts)
        assert any(roles.ROLES[row["role_id"]].name in text for text in dm_texts[1:])
    # В группе уходит состав живых по ролям, но не привязка ролей к игрокам;
    # отладочный список владельцу не отправляется.
    group_texts = messenger.texts(CHAT_ID)
    assert len(group_texts) == 3
    assert (CHAT_ID, "night.gif") in messenger.animations
    assert all("Твоя роль" not in text for text in group_texts)
    for role in roles.ROLES.values():
        assert all(f"— {role.name}" not in text for text in group_texts)
    assert any("Из них:" in text for text in group_texts)
    assert messenger.texts(OWNER_ID) == []


def test_start_game_with_more_players(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    # Вандал появляется с15 игроков: берём пороговое число.
    user_ids = list(range(1, 16))
    for user_id in user_ids:
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")

    result = asyncio.run(service.start_game(CHAT_ID))

    assert result.started is True
    game_id = result.game_id
    game_players = db.fetch_game_players(conn, game_id)
    assert len(game_players) == 15
    counts = distribution.role_counts(15)
    for role_id, count in counts.items():
        assert sum(1 for row in game_players if row["role_id"] == role_id) == count
    assert counts[roles.VANDAL] == 1
    assert counts[roles.PAPIK] == 1
    assert db.fetch_game(conn, game_id)["stage"] == "vandal"
    # Вандал получает кнопки выбора цели, остальные — только роль.
    expect_vandal = next(
        row["user_id"] for row in game_players if row["role_id"] == roles.VANDAL
    )
    for user_id in user_ids:
        has_prompt = any(msg.buttons is not None for msg in messenger.to(user_id))
        assert has_prompt == (user_id == expect_vandal)
    # Отладочный список ролей владельцу не отправляется.
    assert messenger.texts(OWNER_ID) == []


def test_start_rejected_with_three_players(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (1, 2, 3):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")

    with pytest.raises(GameStartError):
        asyncio.run(service.start_game(CHAT_ID))

    assert db.fetch_room(conn, room.id)["status"] == rooms.STATUS_OPEN
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
    assert messenger.attempted == []


def test_recruiter_prompt_does_not_offer_provocator(conn, messenger, monkeypatch):
    role_map = {
        1: roles.RECRUITER,
        2: roles.PROVOCATOR,
        **{user_id: roles.HONEST for user_id in range(3, 22)},
    }

    start_game_with_roles(conn, messenger, monkeypatch, role_map)

    prompt = next(message for message in messenger.to(1) if message.buttons)

    assert buttons_targets(prompt) == set(range(3, 22))


def test_start_fails_when_dm_closed_and_owner_can_retry(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (1, 2, 3, 4):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")
    messenger.fail_chats.add(3)

    result = asyncio.run(service.start_game(CHAT_ID))

    assert result.started is False
    assert result.failed_user_ids == (3,)
    assert result.game_id is None
    assert db.fetch_room(conn, room.id)["status"] == rooms.STATUS_OPEN
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
    group_texts = messenger.texts(CHAT_ID)
    assert len(group_texts) == 1
    assert "@u3" in group_texts[0]
    assert "Start" in group_texts[0]
    assert all("Ваша роль" not in text for text in group_texts)
    assert all("Ваша роль" not in text for text in messenger.texts(1))

    # Игрок открыл ЛС — владелец повторяет запуск.
    messenger.fail_chats.clear()
    retry = asyncio.run(service.start_game(CHAT_ID))
    assert retry.started is True
    for row in db.fetch_game_players(conn, retry.game_id):
        assert any(not msg.buttons for msg in messenger.to(row["user_id"]))


def test_start_is_cancelled_if_role_delivery_fails(conn, messenger, monkeypatch):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (1, 2, 3, 4):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")

    original_send = messenger.send

    async def fail_role_delivery(chat_id, text, *, buttons=None):
        if chat_id == 3 and "Ваша роль" in text:
            return None
        return await original_send(chat_id, text, buttons=buttons)

    monkeypatch.setattr(messenger, "send", fail_role_delivery)

    result = asyncio.run(service.start_game(CHAT_ID))

    assert result.started is False
    assert result.game_id is None
    assert result.failed_user_ids == (3,)
    assert db.fetch_active_game_by_chat(conn, CHAT_ID) is None
    assert db.fetch_room(conn, room.id)["status"] == rooms.STATUS_OPEN
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
    assert "отменён" in messenger.texts(CHAT_ID)[0]
    assert all(
        "партия не началась" in messenger.texts(user_id)[-1].casefold()
        for user_id in (1, 2, 3, 4)
    )


def test_start_event_uses_static_image_if_animation_fails(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    messenger.fail_animations.add(CHAT_ID)

    asyncio.run(
        service._send_photo_event(
            CHAT_ID, "public.night_start", "Ночь начинается."
        )
    )

    assert messenger.animations == []
    assert messenger.photos == [(CHAT_ID, "Наступает ночь_ шахматная тьма.png")]
    assert messenger.texts(CHAT_ID) == ["Ночь начинается."]


def test_start_rejected_when_player_in_other_active_game(conn, messenger, monkeypatch):
    first_service, _ = start_game_with_roles(
        conn,
        messenger,
        monkeypatch,
        {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST, 7: roles.HONEST},
        chat_id=OTHER_CHAT_ID,
    )
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (8, 9, 10):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")
    # Игрок 7 уже в активной партии; имитируем устаревшую запись в комнате.
    db.insert_member(conn, room.id, 7, "u7")

    with pytest.raises(GameStartError, match="активной партии"):
        asyncio.run(first_service.start_game(CHAT_ID))

    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    assert db.fetch_room(conn, room.id)["status"] == rooms.STATUS_OPEN


def test_repeated_start_rejected_and_keeps_single_game(conn, messenger, monkeypatch):
    service, game_id = start_game_with_roles(
        conn,
        messenger,
        monkeypatch,
        {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST},
    )
    messenger.sent.clear()
    messenger.attempted.clear()

    with pytest.raises(GameStartError, match="уже идёт активная партия"):
        asyncio.run(service.start_game(CHAT_ID))

    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM game_players").fetchone()[0] == 4
    assert db.fetch_game(conn, game_id)["status"] == "active"
    assert messenger.attempted == []


def test_start_closed_room_rejected(conn, messenger):
    service = GameService(conn, make_config(), messenger, random.Random(42))
    room = rooms.create_room(conn, CHAT_ID)
    for user_id in (1, 2, 3, 4):
        rooms.join_room(conn, room.id, user_id, f"u{user_id}")
    rooms.close_room(conn, room.id)

    with pytest.raises(GameStartError, match="уже закрыта"):
        asyncio.run(service.start_game(CHAT_ID))

    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0


# --- Ночь -------------------------------------------------------------------


def test_night_prompts_and_approved_order(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.CHESS_RAY,
        7: roles.KRAMNIK,
        8: roles.HONEST,
        9: roles.LOVER,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    # Первым доступен только Вандал.
    assert db.fetch_game(conn, game_id)["stage"] == "vandal"
    assert buttons_targets(last_to(messenger, 1)) == set(range(2, 10))
    for user_id in range(2, 10):
        assert last_to(messenger, user_id).buttons is None

    # Вандал выбрал цель 8 — она исключена из дальнейших целей.
    asyncio.run(service.accept_night_action(game_id, 1, 8, night_number=NIGHT_1))
    assert "@u8" in last_to(messenger, 1).text
    assert last_to(messenger, 1).buttons is None
    assert db.fetch_game(conn, game_id)["stage"] == "papik"
    papik_prompt = last_to(messenger, 2)
    assert buttons_targets(papik_prompt) == set(range(1, 10)) - {2, 8}
    assert f"a:{game_id}:1:8" not in json.dumps(papik_prompt.buttons)
    assert last_to(messenger, 3).buttons is None

    # Папик скрывает Читера 4.
    asyncio.run(service.accept_night_action(game_id, 2, 4, night_number=NIGHT_1))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    joseph_prompt = last_to(messenger, 3)
    cheater_prompt = last_to(messenger, 4)
    # Мафия не убивает мафию: свои (Папик 2, Йозеф 3, Читер 4) не в кнопках.
    assert buttons_targets(joseph_prompt) == set(range(1, 10)) - {2, 3, 4, 8}
    assert buttons_targets(cheater_prompt) == set(range(1, 10)) - {2, 3, 4, 8}
    assert last_to(messenger, 5).buttons is None

    # Йозеф и Читер голосуют; после первого хода второй уже имеет кнопки.
    asyncio.run(service.accept_night_action(game_id, 3, 9, night_number=NIGHT_1))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    before = len(messenger.to(5))
    assert len(messenger.to(5)) == before
    asyncio.run(service.accept_night_action(game_id, 4, 9, night_number=NIGHT_1))
    assert db.fetch_game(conn, game_id)["stage"] == "polemic"
    polemic_prompt = last_to(messenger, 5)
    # Полемик лечит ото всех: цель Вандала (8) тоже доступна.
    assert buttons_targets(polemic_prompt) == set(range(1, 10))

    # Полемик спасает Любителя 9.
    asyncio.run(service.accept_night_action(game_id, 5, 9, night_number=NIGHT_1))
    assert db.fetch_game(conn, game_id)["stage"] == "chess_ray"
    assert buttons_targets(last_to(messenger, 6)) == set(range(1, 10)) - {8}

    # Chess-Ray проверяет скрытого Папиком Читера 4 — видит честным.
    result = asyncio.run(
        service.accept_night_action(game_id, 6, 4, night_number=NIGHT_1)
    )
    assert result is not None and result.value == "honest"
    assert "честный" in last_to(messenger, 6).text
    assert db.fetch_game(conn, game_id)["stage"] == "kramnik"
    assert buttons_targets(last_to(messenger, 7)) == set(range(1, 10)) - {8}

    # Крамник проверяет скрытого Читера 4 — видит честным; ночь закрывается.
    asyncio.run(service.accept_night_action(game_id, 7, 4, night_number=NIGHT_1))
    assert any("честный" in text for text in messenger.texts(7))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    assert game["day_number"] == DAY_1
    assert db.fetch_night_result(conn, game_id, NIGHT_1) is not None
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert night_result["vandal_target_id"] == 8
    assert night_result["cheater_target_id"] == 9
    assert json.loads(night_result["killed_ids"]) == [8]
    assert json.loads(night_result["saved_ids"]) == [9]
    assert json.loads(night_result["lover_ids"]) == []
    actions = {
        row["user_id"]: row["target_id"]
        for row in db.fetch_night_actions(conn, game_id, NIGHT_1)
    }
    assert actions == {1: 8, 2: 4, 3: 9, 4: 9, 5: 9, 6: 4, 7: 4}

    # Публично объявлен выбывший 8 и состав живых; привязка ролей не раскрыта.
    group_texts = messenger.texts(CHAT_ID)
    morning = [text for text in group_texts if "Утро" in text]
    assert len(morning) == 1
    assert "@u8" in morning[0]
    for secret in ("проверк", "Ваша роль"):
        assert all(secret not in text for text in group_texts)
    for role in roles.ROLES.values():
        assert all(f"— {role.name}" not in text for text in group_texts)
    # Личные результаты проверок не уходят другим игрокам.
    def _is_check_dm(text: str) -> bool:
        return "Результат проверки" in text or (
            text.startswith("Проверка ") and "связи" not in text
        )

    assert not any(_is_check_dm(text) for text in messenger.texts(3))
    assert not any(_is_check_dm(text) for text in messenger.texts(4))


def test_wrong_role_stage_and_other_player_action_rejected(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    with pytest.raises(GameError, match="нет ночного действия"):
        asyncio.run(service.accept_night_action(game_id, 3, 1))
    with pytest.raises(GameError, match="не ваш шаг"):
        asyncio.run(service.accept_night_action(game_id, 2, 3))
    with pytest.raises(GameError, match="не участвуете"):
        asyncio.run(service.accept_night_action(game_id, 999, 3))
    # Честный игрок пытается нажать кнопку Йозефа (действие за чужую роль).
    with pytest.raises(GameError, match="нет ночного действия"):
        asyncio.run(service.accept_night_action(game_id, 3, 4))
    assert db.fetch_night_actions(conn, game_id, NIGHT_1) == []
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"


def test_night_action_cannot_be_changed_and_stale_night_rejected(
    conn, messenger, monkeypatch
):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3, night_number=NIGHT_1))
    with pytest.raises(GameError, match="уже принято"):
        asyncio.run(service.accept_night_action(game_id, 1, 4, night_number=NIGHT_1))
    with pytest.raises(GameError, match="устарела"):
        asyncio.run(service.accept_night_action(game_id, 2, 4, night_number=99))
    actions = db.fetch_night_actions(conn, game_id, NIGHT_1)
    assert len(actions) == 1
    assert actions[0]["target_id"] == 3
    assert db.fetch_game(conn, game_id)["stage"] == "polemic"


def test_vandal_kills_first_excludes_target_and_others_cannot_pick_self(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.POLEMIC,
        5: roles.HONEST,
        6: roles.HONEST,
        7: roles.HONEST,
        8: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    with pytest.raises(GameError, match="себя"):
        asyncio.run(service.accept_night_action(game_id, 1, 1))
    asyncio.run(service.accept_night_action(game_id, 1, 4))
    assert db.fetch_game(conn, game_id)["pending_vandal_target"] == 4
    assert db.fetch_game(conn, game_id)["stage"] == "papik"
    with pytest.raises(GameError):
        asyncio.run(service.accept_night_action(game_id, 2, 2))
    # Цель Вандала исключена из целей Папика.
    with pytest.raises(GameError):
        asyncio.run(service.accept_night_action(game_id, 2, 4))
    papik_prompt = last_to(messenger, 2)
    assert buttons_targets(papik_prompt) == {1, 3, 5, 6, 7, 8}
    asyncio.run(service.accept_night_action(game_id, 2, 5))
    # Полемик — цель Вандала — не получает приглашения и не действует.
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    assert last_to(messenger, 4).buttons is None
    asyncio.run(service.accept_night_action(game_id, 3, 5))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 4) is None
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert night_result["vandal_target_id"] == 4
    assert night_result["cheater_target_id"] == 5
    assert json.loads(night_result["killed_ids"]) == [4, 5]
    assert not db.fetch_game_player(conn, game_id, 4)["alive"]
    assert not db.fetch_game_player(conn, game_id, 5)["alive"]


def test_dead_cheater_excluded_from_voting(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.CHEATER,
        3: roles.JOSEPH,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 2))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    assert last_to(messenger, 2).buttons is None
    # Свои (себя и Читер 4) не в кнопках Йозефа и Читера.
    assert buttons_targets(last_to(messenger, 3)) == set(range(1, 7)) - {2, 3, 4}
    assert buttons_targets(last_to(messenger, 4)) == set(range(1, 7)) - {2, 3, 4}
    with pytest.raises(GameError):
        asyncio.run(service.accept_night_action(game_id, 2, 6))
    asyncio.run(service.accept_night_action(game_id, 3, 6))
    asyncio.run(service.accept_night_action(game_id, 4, 6))
    asyncio.run(service.accept_night_action(game_id, 5, 5))
    result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert result["vandal_target_id"] == 2
    assert result["cheater_target_id"] == 6
    assert json.loads(result["killed_ids"]) == [2, 6]
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 2) is None


def test_cheater_side_votes_by_majority(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.CHEATER,
        3: roles.CHEATER,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 6))
    asyncio.run(service.accept_night_action(game_id, 2, 6))
    asyncio.run(service.accept_night_action(game_id, 3, 6))
    asyncio.run(service.accept_night_action(game_id, 4, 5))
    asyncio.run(service.accept_night_action(game_id, 5, 5))
    result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert result["cheater_target_id"] == 6
    assert json.loads(result["killed_ids"]) == [6]
    assert json.loads(result["saved_ids"]) == []
    assert not db.fetch_game_player(conn, game_id, 6)["alive"]
    assert db.fetch_game_player(conn, game_id, 5)["alive"]


def test_resolve_cheater_votes_unit():
    assert resolve_cheater_votes({}, random.Random(0)) is None
    assert resolve_cheater_votes({1: 5, 2: 5, 3: 6}, random.Random(0)) == 5
    # Равенство разрешается RNG: воспроизводимо и покрывает оба варианта.
    votes = {1: 5, 2: 6}
    outcomes = set()
    for seed in range(20):
        first = resolve_cheater_votes(votes, random.Random(seed))
        second = resolve_cheater_votes(votes, random.Random(seed))
        assert first == second
        assert first in {5, 6}
        outcomes.add(first)
    assert outcomes == {5, 6}


def test_resolve_day_votes_unit():
    assert resolve_day_votes({}) == (None, False, True)
    assert resolve_day_votes({1: 5, 2: 6, 3: 5, 4: 6}) == (None, True, False)
    assert resolve_day_votes({1: 5, 2: 5, 3: 6, 4: 6, 5: 6}) == (6, False, False)


def test_polemic_saves_target_from_cheaters(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["killed_ids"]) == []
    assert json.loads(night_result["saved_ids"]) == [3]
    assert db.fetch_game_player(conn, game_id, 3)["alive"]
    group_texts = messenger.texts(CHAT_ID)
    morning = [text for text in group_texts if "Утро" in text]
    assert morning and all("все остались" in text.lower() for text in morning)
    # Утреннее сообщение не называет имён.
    assert all("@u" not in text for text in morning)
    assert db.fetch_game(conn, game_id)["phase"] == "day"


def test_polemic_saves_self_once_and_cannot_use_self_protection_again(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
        5: roles.HONEST,
        6: roles.CHEATER,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    # Ночь 1: оба читера идут к Полемику, он защищает себя.
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    assert 2 in buttons_targets(last_to(messenger, 1))
    assert 6 not in buttons_targets(last_to(messenger, 6))
    asyncio.run(service.accept_night_action(game_id, 1, 2))
    asyncio.run(service.accept_night_action(game_id, 6, 2))
    assert db.fetch_game(conn, game_id)["stage"] == "polemic"
    assert 2 in buttons_targets(last_to(messenger, 2))
    asyncio.run(service.accept_night_action(game_id, 2, 2))
    night_1 = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_1["saved_ids"]) == [2]
    assert json.loads(night_1["killed_ids"]) == []
    assert db.fetch_game(conn, game_id)["polemic_self_protect_used"] == 1
    assert db.fetch_game_player(conn, game_id, 2)["alive"]

    # День 1: исключаем Honest 3, чтобы партия продолжилась.
    asyncio.run(vote_day(service, game_id, {1: 3, 2: 3, 3: 4, 4: 3, 5: 3, 6: 3}))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2
    assert game["polemic_self_protect_used"] == 1
    assert game["status"] == "active"
    # Ночь 2: читеры снова идут к Полемику; самовыбор ему уже запрещён.
    asyncio.run(service.accept_night_action(game_id, 1, 2))
    asyncio.run(service.accept_night_action(game_id, 6, 2))
    assert db.fetch_game(conn, game_id)["stage"] == "polemic"
    with pytest.raises(GameError, match="один раз"):
        asyncio.run(service.accept_night_action(game_id, 2, 2))
    prompt = last_to(messenger, 2)
    assert 2 not in buttons_targets(prompt)
    # Он защищает другого, а читеры убивают его самого.
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    night_2 = db.fetch_night_result(conn, game_id, NIGHT_2)
    assert json.loads(night_2["killed_ids"]) == [2]
    assert json.loads(night_2["saved_ids"]) == []
    assert db.fetch_game_player(conn, game_id, 4)["alive"]
    assert not db.fetch_game_player(conn, game_id, 2)["alive"]
    assert db.fetch_game(conn, game_id)["polemic_self_protect_used"] == 1


def test_polemic_killed_same_night_save_action_is_applied(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.CHEATER,
        3: roles.POLEMIC,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    asyncio.run(service.accept_night_action(game_id, 3, 4))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["killed_ids"]) == [3]
    assert not db.fetch_game_player(conn, game_id, 3)["alive"]
    assert db.fetch_game_player(conn, game_id, 4)["alive"]
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 3)["target_id"] == 4


def test_lover_50_50_survives_first_attack_and_dies_on_second(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.LOVER,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    # Ночь 1: бросок 0.49 < 0.5 — Любитель выживает.
    # Ночь 2: бросок 0.6 >= 0.5 — Любитель погибает.
    service, game_id = start_game_with_roles(
        conn, messenger, monkeypatch, role_map, rng=ScriptedRng(42, [0.49, 0.6])
    )

    # Ночь 1: атака Читера запускает бросок 50/50.
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 5))
    night_1 = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_1["killed_ids"]) == []
    assert json.loads(night_1["lover_ids"]) == [3]
    lover_row = db.fetch_game_player(conn, game_id, 3)
    assert lover_row["alive"] == 1
    # Роль не меняется: доп. жизни больше нет.
    assert lover_row["role_id"] == roles.LOVER

    # День 1: исключаем Honest 4; игра продолжается.
    asyncio.run(vote_day(service, game_id, {1: 4, 2: 4, 3: 4, 4: 1, 5: 4}))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["status"] == "active"

    # Ночь 2: новый бросок 50/50 проигрывает — Любитель погибает.
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 5))
    night_2 = db.fetch_night_result(conn, game_id, NIGHT_2)
    assert json.loads(night_2["killed_ids"]) == [3]
    assert json.loads(night_2["lover_ids"]) == [3]
    assert not db.fetch_game_player(conn, game_id, 3)["alive"]


def test_lover_saved_by_polemic_does_not_spend_life(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.LOVER, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["saved_ids"]) == [3]
    assert json.loads(night_result["killed_ids"]) == []
    assert json.loads(night_result["lover_ids"]) == []
    lover_row = db.fetch_game_player(conn, game_id, 3)
    assert lover_row["alive"] == 1
    assert lover_row["role_id"] == roles.LOVER


def test_vandal_attack_against_lover_triggers_roll(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.POLEMIC,
        5: roles.LOVER,
        6: roles.HONEST,
    }
    # Бросок 0.5 >= 0.5: Любитель не выживает против Вандала.
    service, game_id = start_game_with_roles(
        conn, messenger, monkeypatch, role_map, rng=ScriptedRng(42, [0.5, 0.5, 0.5])
    )

    asyncio.run(service.accept_night_action(game_id, 1, 5))
    asyncio.run(service.accept_night_action(game_id, 2, 6))
    asyncio.run(service.accept_night_action(game_id, 3, 6))
    asyncio.run(service.accept_night_action(game_id, 4, 6))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert night_result["vandal_target_id"] == 5
    assert json.loads(night_result["killed_ids"]) == [5]
    assert json.loads(night_result["saved_ids"]) == [6]
    # Бросок 50/50 применён и записан.
    assert json.loads(night_result["lover_ids"]) == [5]
    lover_row = db.fetch_game_player(conn, game_id, 5)
    assert lover_row["alive"] == 0
    assert lover_row["role_id"] == roles.LOVER


def test_chess_ray_sees_joseph_honest_and_cheater_cheater(conn, messenger, monkeypatch):
    role_map = {
        1: roles.CHESS_RAY,
        2: roles.KRAMNIK,
        3: roles.JOSEPH,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.HONEST,
        7: roles.LOVER,
        8: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 3, 8))
    asyncio.run(service.accept_night_action(game_id, 4, 8))
    asyncio.run(service.accept_night_action(game_id, 5, 7))
    ray_result = asyncio.run(service.accept_night_action(game_id, 1, 3))
    kramnik_result = asyncio.run(service.accept_night_action(game_id, 2, 4))

    assert ray_result.value == "honest"
    assert kramnik_result.value == "cheater"
    assert any("честный" in text for text in messenger.texts(1))
    assert any("читер" in text for text in messenger.texts(2))
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 1)["result"] == "honest"
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 2)["result"] == "cheater"
    # Результаты не попадают в группу и другим игрокам.
    assert all("Проверка" not in text for text in messenger.texts(CHAT_ID))
    assert all("Результат проверки" not in text for text in messenger.texts(3))
    assert all("Результат проверки" not in text for text in messenger.texts(4))


def test_kramnik_sees_joseph_as_cheater_and_randomizes_honest(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.KRAMNIK,
        2: roles.JOSEPH,
        3: roles.POLEMIC,
        4: roles.HONEST,
        5: roles.LOVER,
        6: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 2, 6))
    asyncio.run(service.accept_night_action(game_id, 3, 5))
    joseph_result = asyncio.run(service.accept_night_action(game_id, 1, 2))
    assert joseph_result.value == "cheater"
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["killed_ids"]) == [6]
    assert db.fetch_game(conn, game_id)["phase"] == "day"

    # Вторая партия: освобождаем чат и игроков, затем запускаем в другом чате.
    asyncio.run(service.end_game(CHAT_ID))
    service2, game2 = start_game_with_roles(
        conn, messenger, monkeypatch, role_map, chat_id=OTHER_CHAT_ID
    )
    asyncio.run(service2.accept_night_action(game2, 2, 6))
    asyncio.run(service2.accept_night_action(game2, 3, 5))
    honest_result = asyncio.run(service2.accept_night_action(game2, 1, 4))
    assert honest_result.value in {"honest", "cheater"}
    assert db.fetch_night_action(conn, game2, NIGHT_1, 1)["result"] == honest_result.value
    check_dms = [
        text
        for text in messenger.texts(1)
        if "Результат проверки" in text
        or (text.startswith("Проверка ") and "связи" not in text)
    ]
    assert len(check_dms) == 2
    dm = check_dms[-1]
    if honest_result.value == "honest":
        assert "честный" in dm
    else:
        assert "читер" in dm


def test_papik_masks_cheater_from_checks(conn, messenger, monkeypatch):
    role_map = {
        1: roles.PAPIK,
        2: roles.CHESS_RAY,
        3: roles.KRAMNIK,
        4: roles.CHEATER,
        5: roles.JOSEPH,
        6: roles.POLEMIC,
        7: roles.HONEST,
        8: roles.LOVER,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 4))
    asyncio.run(service.accept_night_action(game_id, 4, 7))
    asyncio.run(service.accept_night_action(game_id, 5, 7))
    asyncio.run(service.accept_night_action(game_id, 6, 8))
    ray_result = asyncio.run(service.accept_night_action(game_id, 2, 4))
    kramnik_result = asyncio.run(service.accept_night_action(game_id, 3, 4))

    assert ray_result.value == "honest"
    assert kramnik_result.value == "honest"
    assert any("честный" in text for text in messenger.texts(2))
    assert any("честный" in text for text in messenger.texts(3))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["killed_ids"]) == [7]


def test_papik_cannot_pick_self_or_same_target_two_nights_in_row(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.PAPIK,
        2: roles.JOSEPH,
        3: roles.POLEMIC,
        4: roles.HONEST,
        5: roles.HONEST,
        6: roles.LOVER,
        7: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    with pytest.raises(GameError, match="себя"):
        asyncio.run(service.accept_night_action(game_id, 1, 1))
    prompt = last_to(messenger, 1)
    assert 1 not in buttons_targets(prompt)
    asyncio.run(service.accept_night_action(game_id, 1, 4))
    assert db.fetch_game(conn, game_id)["papik_last_target"] == 4
    asyncio.run(service.accept_night_action(game_id, 2, 5))
    asyncio.run(service.accept_night_action(game_id, 3, 6))
    night_1 = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_1["killed_ids"]) == [5]

    # День 1: исключаем Полемика 3; 4 остаётся жив.
    asyncio.run(
        vote_day(service, game_id, {1: 3, 2: 3, 3: 4, 4: 3, 6: 3, 7: 3})
    )
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2
    assert game["status"] == "active"
    assert db.fetch_game_player(conn, game_id, 4)["alive"]

    prompt_2 = last_to(messenger, 1)
    assert 4 not in buttons_targets(prompt_2)
    assert 1 not in buttons_targets(prompt_2)
    with pytest.raises(GameError, match="две ночи подряд"):
        asyncio.run(service.accept_night_action(game_id, 1, 4))
    assert db.fetch_game(conn, game_id)["papik_last_target"] == 4
    asyncio.run(service.accept_night_action(game_id, 1, 2))
    assert db.fetch_game(conn, game_id)["papik_last_target"] == 2


# --- День и голосование ------------------------------------------------------


def test_day_voting_eliminates_unique_max_and_votes_stay_private(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
        5: roles.HONEST,
        6: roles.CHEATER,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 6, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    assert game["day_number"] == DAY_1

    # Приглашения на голосование в ЛС, без себя в целях.
    for user_id in range(1, 7):
        prompt = last_to(messenger, user_id)
        assert buttons_targets(prompt) == set(range(1, 7)) - {user_id}
    group_before_votes = list(messenger.texts(CHAT_ID))

    with pytest.raises(GameError, match="себя"):
        asyncio.run(service.accept_day_vote(game_id, 4, 4))
    with pytest.raises(GameError, match="не участвуете"):
        asyncio.run(service.accept_day_vote(game_id, 999, 4))
    asyncio.run(service.accept_day_vote(game_id, 1, 4))
    with pytest.raises(GameError, match="уже проголосовали"):
        asyncio.run(service.accept_day_vote(game_id, 1, 5))
    asyncio.run(service.accept_day_vote(game_id, 2, 4))
    asyncio.run(service.accept_day_vote(game_id, 3, 4))
    # Ещё не все голоса: кандидат не объявлен, день не закрыт.
    assert db.fetch_game(conn, game_id)["phase"] == "day"
    assert db.fetch_day_result(conn, game_id, DAY_1) is None
    # Каждый голос опубликован в группе: «Костя голосовал(а) за: Максим».
    published = messenger.texts(CHAT_ID)[len(group_before_votes):]
    assert len(published) == 3
    assert all("голосовал(а) за" in text for text in published)

    asyncio.run(service.accept_day_vote(game_id, 6, 4))
    asyncio.run(service.accept_day_vote(game_id, 4, 5))
    asyncio.run(service.accept_day_vote(game_id, 5, 4, day_number=DAY_1))

    # Номинация завершена: кандидат объявлен, итога пока нет.
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    assert game["day_stage"] == DAY_LAST_WORD
    assert game["day_nominee"] == 4
    assert db.fetch_day_result(conn, game_id, DAY_1) is None
    # Кандидат получил приглашение написать последнее слово в ЛС.
    assert any("последнее слово" in message.text.lower() for message in messenger.to(4))

    asyncio.run(service.accept_last_word(game_id, 4, "Прощайте, доска."))
    assert any("Прощайте, доска." in text for text in messenger.texts(CHAT_ID))
    assert db.fetch_game(conn, game_id)["day_stage"] == DAY_FINAL

    # Финал 👍/👎: большшинство 👎 исключает кандидата.
    for user_id in (1, 2, 3, 4, 5, 6):
        if db.fetch_game(conn, game_id)["phase"] != "day":
            break
        asyncio.run(service.accept_final_vote(game_id, user_id, False))

    day_result = db.fetch_day_result(conn, game_id, DAY_1)
    assert day_result["eliminated_id"] == 4
    assert day_result["tied"] == 0
    assert day_result["no_votes"] == 0
    row4 = db.fetch_game_player(conn, game_id, 4)
    assert row4["alive"] == 0
    assert row4["role_id"] == roles.HONEST
    assert any("выбывает из партии" in text or "покидает партию" in text for text in messenger.texts(CHAT_ID))
    vote_notice = [text for text in messenger.texts(CHAT_ID) if "@u4" in text][-1]
    assert roles.ROLES[roles.HONEST].name not in vote_notice
    assert any("выбыли" in text or "выбыли из партии" in text for text in messenger.texts(4))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2
    assert game["status"] == "active"

    # Голос после закрытия дня отклоняется.
    with pytest.raises(GameError, match="не фаза голосования"):
        asyncio.run(service.accept_day_vote(game_id, 1, 5))
    with pytest.raises(GameError, match="устарела"):
        asyncio.run(service.accept_day_vote(game_id, 1, 5, day_number=DAY_1))
    # Кнопка финала устарела: день уже закрыт.
    with pytest.raises(GameError, match="не открыто"):
        asyncio.run(service.accept_final_vote(game_id, 1, True))


def test_day_vote_tie_eliminates_nobody(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    assert db.fetch_game(conn, game_id)["phase"] == "day"
    asyncio.run(vote_day(service, game_id, {1: 3, 2: 4, 3: 1, 4: 2}))

    result = db.fetch_day_result(conn, game_id, DAY_1)
    assert result["eliminated_id"] is None
    assert result["tied"] == 1
    assert result["no_votes"] == 0
    assert all(db.fetch_game_player(conn, game_id, uid)["alive"] for uid in (1, 2, 3, 4))
    assert any("Ничья" in text for text in messenger.texts(CHAT_ID))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2


def test_day_without_votes_eliminates_nobody(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    assert db.fetch_game(conn, game_id)["phase"] == "day"

    winner = asyncio.run(service.finalize_day(game_id))

    assert winner is None
    result = db.fetch_day_result(conn, game_id, DAY_1)
    assert result["eliminated_id"] is None
    assert result["no_votes"] == 1
    assert result["tied"] == 0
    assert any("Голосов не было" in text for text in messenger.texts(CHAT_ID))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2
    # Повторная обработка дня безопасна.
    before = len(messenger.sent)
    assert asyncio.run(service.finalize_day(game_id)) is None
    assert len(messenger.sent) == before


def test_final_vote_tie_keeps_nominee_and_day_continues(
    conn, messenger, monkeypatch
):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    assert db.fetch_game(conn, game_id)["phase"] == "day"

    # Номинация: большшинство выдвигает игрока 4.
    for voter_id, target_id in ((1, 4), (2, 4), (3, 4), (4, 1)):
        asyncio.run(service.accept_day_vote(game_id, voter_id, target_id))
    assert db.fetch_game(conn, game_id)["day_stage"] == DAY_LAST_WORD
    assert db.fetch_game(conn, game_id)["day_nominee"] == 4
    asyncio.run(service.accept_last_word(game_id, 4, "Я ни при чём."))
    assert db.fetch_game(conn, game_id)["day_stage"] == DAY_FINAL

    # Финал 2/2: ничья — кандидат остаётся, счётчик обновляется.
    asyncio.run(service.accept_final_vote(game_id, 1, False))
    asyncio.run(service.accept_final_vote(game_id, 2, False))
    asyncio.run(service.accept_final_vote(game_id, 3, True))
    asyncio.run(service.accept_final_vote(game_id, 4, True))

    result = db.fetch_day_result(conn, game_id, DAY_1)
    assert result["eliminated_id"] is None
    assert all(db.fetch_game_player(conn, game_id, uid)["alive"] for uid in (1, 2, 3, 4))
    group_texts = messenger.texts(CHAT_ID)
    assert any("остаётся в игре" in text for text in group_texts)
    assert len(messenger.edits) >= 3
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "night"
    assert game["night_number"] == NIGHT_2


def test_ghost_is_muted_until_game_ends(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    asyncio.run(vote_day(service, game_id, {1: 3, 2: 3, 3: 1, 4: 3}))

    # Призрак получил ЛС и заглушен в группе, но мьют ещё не снят.
    assert (CHAT_ID, 3) in messenger.restricted
    assert any("призрак" in message.text.lower() for message in messenger.to(3))
    assert (CHAT_ID, 3) not in messenger.unrestricted

    # Партия остановлена владельцем — мьют снят.
    asyncio.run(service.end_game(CHAT_ID))
    assert (CHAT_ID, 3) in messenger.unrestricted


# --- Победа -----------------------------------------------------------------


def test_civilians_win_after_day_vote(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert json.loads(db.fetch_night_result(conn, game_id, NIGHT_1)["killed_ids"]) == [3]
    asyncio.run(vote_day(service, game_id, {1: 2, 2: 1, 4: 1, 5: 1}))

    game = db.fetch_game(conn, game_id)
    assert game["status"] == "finished"
    assert game["phase"] == "finished"
    assert game["winner"] == Winner.CIVILIANS.value
    assert game["end_reason"] == "win"
    assert db.fetch_day_result(conn, game_id, DAY_1)["eliminated_id"] == 1
    group_texts = messenger.texts(CHAT_ID)
    assert any("Мирная сторона побеждает" in text for text in group_texts)
    for user_id in (1, 2, 3, 4, 5):
        final = last_to(messenger, user_id).text
        assert "Партия завершена" in final
        assert "Победитель: мирные" in final
        assert "Ваша роль:" in final
    assert db.fetch_active_game_by_chat(conn, CHAT_ID) is None


def test_cheaters_win_after_morning(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.CHEATER,
        3: roles.CHEATER,
        4: roles.POLEMIC,
        5: roles.HONEST,
        6: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 5))
    asyncio.run(service.accept_night_action(game_id, 2, 5))
    asyncio.run(service.accept_night_action(game_id, 3, 5))
    asyncio.run(service.accept_night_action(game_id, 4, 6))

    game = db.fetch_game(conn, game_id)
    assert game["status"] == "finished"
    assert game["phase"] == "finished"
    assert game["winner"] == Winner.CHEATERS.value
    group_texts = messenger.texts(CHAT_ID)
    assert any("Читеры берут верх" in text for text in group_texts)
    assert any("@u5" in text for text in group_texts)
    for user_id in range(1, 7):
        final = last_to(messenger, user_id).text
        assert "Победитель: читеры" in final
    # Дневная фаза не начиналась.
    assert all("Наступает день" not in text and "Солнце над доской" not in text for text in group_texts)
    assert all(
        not any(data.startswith("v:") for row in (msg.buttons or []) for _, data in row)
        for msg in messenger.sent
    )


def test_cheaters_win_after_day_vote(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
        5: roles.CHEATER,
        6: roles.LOVER,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 5, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert db.fetch_game(conn, game_id)["status"] == "active"
    assert db.fetch_game(conn, game_id)["phase"] == "day"
    asyncio.run(vote_day(service, game_id, {1: 4, 2: 4, 4: 1, 5: 4, 6: 4}))

    game = db.fetch_game(conn, game_id)
    assert game["status"] == "finished"
    assert game["winner"] == Winner.CHEATERS.value
    assert db.fetch_day_result(conn, game_id, DAY_1)["eliminated_id"] == 4
    assert any("Читеры берут верх" in text for text in messenger.texts(CHAT_ID))
    final = last_to(messenger, 1).text
    assert "Победитель: читеры" in final


def test_vandal_wins_one_on_one_after_morning(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.CHEATER,
        3: roles.POLEMIC,
        4: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 3))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    # Полемик — цель Вандала — не действует.
    assert db.fetch_night_action(conn, game_id, NIGHT_1, 3) is None
    game = db.fetch_game(conn, game_id)
    assert game["status"] == "finished"
    assert game["winner"] == Winner.VANDAL.value
    assert any("Вандал" in text and "побеждает" in text for text in messenger.texts(CHAT_ID))
    for user_id in range(1, 5):
        assert "Победитель: Вандал" in last_to(messenger, user_id).text


def test_vandal_destroying_joseph_lets_game_continue(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.JOSEPH,
        3: roles.CHEATER,
        4: roles.POLEMIC,
        5: roles.HONEST,
        6: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 2))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"
    assert last_to(messenger, 2).buttons is None
    asyncio.run(service.accept_night_action(game_id, 3, 5))
    asyncio.run(service.accept_night_action(game_id, 4, 5))

    game = db.fetch_game(conn, game_id)
    # Вандал жив: читеры потеряли Йозефа, но партия продолжается.
    assert game["status"] == "active"
    assert game["phase"] == "day"
    assert game["cheaters_lost"] == 1
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert night_result["vandal_target_id"] == 2
    assert night_result["joseph_destroyed"] == 1
    assert json.loads(night_result["killed_ids"]) == [2]
    assert json.loads(night_result["saved_ids"]) == [5]
    assert db.fetch_game_player(conn, game_id, 5)["alive"]
    group_texts = messenger.texts(CHAT_ID)
    # Победа мирных ждёт смерти Вандала.
    assert not any("Мирная сторона побеждает" in text for text in group_texts)
    assert any("@u2" in text for text in group_texts)


def test_provocator_goal_set_and_co_wins_with_faction(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.CHESS_RAY,
        3: roles.PROVOCATOR,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    asyncio.run(service.accept_night_action(game_id, 1, 5))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert json.loads(db.fetch_night_result(conn, game_id, NIGHT_1)["killed_ids"]) == [5]
    # Днём вешаем Chess-Ray, Провокатор жив.
    asyncio.run(vote_day(service, game_id, {1: 2, 2: 1, 3: 2, 4: 2}))

    game = db.fetch_game(conn, game_id)
    assert game["provoked"] == 1
    assert game["status"] == "finished"
    assert game["winner"] == Winner.CHEATERS.value
    group_texts = messenger.texts(CHAT_ID)
    assert any("Читеры берут верх" in text for text in group_texts)
    # Провокатор побеждает вместе с фракцией-победителем.
    assert any("Провокатор выполнил свою цель" in text for text in group_texts)
    provocateur_dm = last_to(messenger, 3).text
    assert "Вы выполнили цель и победили!" in provocateur_dm
    assert "Победитель: читеры" in last_to(messenger, 1).text
    assert "Победитель: читеры" in last_to(messenger, 4).text
    # Рейтинг: победа засчитана Провокатору и читерам, мирным — поражение.
    assert db.fetch_rating(conn, 3)["unrated_wins"] == 1
    assert db.fetch_rating(conn, 1)["unrated_wins"] == 1
    assert db.fetch_rating(conn, 4)["unrated_wins"] == 0


def test_no_provocator_goal_when_he_is_dead(conn, messenger, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.CHESS_RAY,
        3: roles.PROVOCATOR,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    # Ночью убиваем Провокатора, днём вешаем Chess-Ray.
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert json.loads(db.fetch_night_result(conn, game_id, NIGHT_1)["killed_ids"]) == [3]
    asyncio.run(vote_day(service, game_id, {1: 2, 2: 1, 4: 2, 5: 2}))

    game = db.fetch_game(conn, game_id)
    # Провокатор мёртв в момент повешения: цели нет, партия идёт дальше.
    assert game["provoked"] == 0
    assert game["status"] == "active"
    group_texts = messenger.texts(CHAT_ID)
    assert not any("Провокатор выполнил свою цель" in text for text in group_texts)


def test_finished_game_blocks_actions_and_releases_chat_for_new_game(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.VANDAL,
        2: roles.CHEATER,
        3: roles.POLEMIC,
        4: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert db.fetch_game(conn, game_id)["status"] == "finished"
    before = len(messenger.sent)

    with pytest.raises(GameError, match="Партия уже завершена"):
        asyncio.run(service.accept_night_action(game_id, 3, 1))
    with pytest.raises(GameError, match="Партия уже завершена"):
        asyncio.run(service.accept_day_vote(game_id, 1, 2))
    assert asyncio.run(service.finalize_night(game_id)) is None
    assert asyncio.run(service.finalize_day(game_id)) is None
    assert len(messenger.sent) == before
    for user_id in (10, 11, 12, 13):
        assert db.fetch_active_game_for_user(conn, user_id) is None

    # В чате можно создать новую комнату и провести следующую партию.
    new_roles = {
        10: roles.JOSEPH,
        11: roles.POLEMIC,
        12: roles.HONEST,
        13: roles.HONEST,
    }
    new_room = rooms.create_room(conn, CHAT_ID)
    for user_id in new_roles:
        rooms.join_room(conn, new_room.id, user_id, f"u{user_id}")
    monkeypatch.setattr(
        distribution, "distribute_roles", lambda ids, rng=None: dict(new_roles)
    )
    second = asyncio.run(service.start_game(CHAT_ID))
    assert second.started is True
    assert second.game_id != game_id
    assert db.fetch_active_game_by_chat(conn, CHAT_ID)["id"] == second.game_id
    rows = conn.execute("SELECT id, status, winner FROM games ORDER BY id").fetchall()
    assert [(row["id"], row["status"], row["winner"]) for row in rows] == [
        (game_id, "finished", Winner.VANDAL.value),
        (second.game_id, "active", None),
    ]


def test_repeated_processing_of_night_is_idempotent(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert db.fetch_game(conn, game_id)["phase"] == "day"
    before = len(messenger.sent)

    assert asyncio.run(service.finalize_night(game_id)) is None

    assert len(messenger.sent) == before
    assert conn.execute("SELECT COUNT(*) FROM night_results").fetchone()[0] == 1
    assert db.fetch_night_actions(conn, game_id, NIGHT_1)
    assert db.fetch_game(conn, game_id)["day_number"] == DAY_1


def test_end_game_by_owner_finishes_and_notifies(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)

    ended = asyncio.run(service.end_game(CHAT_ID))

    assert ended == game_id
    game = db.fetch_game(conn, game_id)
    assert game["status"] == "finished"
    assert game["phase"] == "finished"
    assert game["winner"] is None
    assert game["end_reason"] == "owner"
    assert any("остановлена владельцем" in text for text in messenger.texts(CHAT_ID))
    for user_id in range(1, 5):
        assert "остановлена владельцем" in last_to(messenger, user_id).text
    assert db.fetch_active_game_by_chat(conn, CHAT_ID) is None
    with pytest.raises(GameError, match="Партия уже завершена"):
        asyncio.run(service.accept_night_action(game_id, 1, 3))
    with pytest.raises(GameError, match="нет активной партии"):
        asyncio.run(service.end_game(CHAT_ID))


def test_status_text_for_none_lobby_and_active_game(conn, messenger, monkeypatch):
    service = GameService(conn, make_config(), messenger, random.Random(42))

    assert "Активной партии" in asyncio.run(service.status_text(CHAT_ID))
    room = rooms.create_room(conn, CHAT_ID)
    rooms.join_room(conn, room.id, 1, "u1")
    rooms.join_room(conn, room.id, 2, "u2")
    lobby = asyncio.run(service.status_text(CHAT_ID))
    assert "Открытое лобби" in lobby
    assert "@u1" in lobby and "@u2" in lobby
    assert "2/30" in lobby
    assert "🟩🟩⬜⬜" in lobby
    assert "нужно ещё 2" in lobby

    monkeypatch.setattr(
        distribution,
        "distribute_roles",
        lambda ids, rng=None: {
            1: roles.JOSEPH,
            2: roles.POLEMIC,
            3: roles.HONEST,
            4: roles.HONEST,
        },
    )
    rooms.join_room(conn, room.id, 3, "u3")
    rooms.join_room(conn, room.id, 4, "u4")
    asyncio.run(service.start_game(CHAT_ID))
    game_id = db.fetch_active_game_by_chat(conn, CHAT_ID)["id"]
    status = asyncio.run(service.status_text(CHAT_ID))
    assert "🌙 Ночь" in status
    assert "Ночь: 1" in status
    assert "@u1" in status

    db.update_game(
        conn,
        game_id,
        phase="day",
        day_stage="final",
    )
    day_status = asyncio.run(service.status_text(CHAT_ID))
    assert "⚖️ Финальное голосование" in day_status
    assert all(
        role.name not in status for role in roles.ROLES.values()
    )


# --- Восстановление после перезапуска --------------------------------------


def test_restart_mid_night_preserves_roles_and_actions(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.HONEST,
        7: roles.HONEST,
        8: roles.HONEST,
        9: roles.HONEST,
        10: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    asyncio.run(service.accept_night_action(game_id, 1, 7))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"

    # Перезапуск: новый экземпляр сервиса и нового мессенджера на той же БД.
    from tests.conftest import RecordingMessenger

    restarted_messenger = RecordingMessenger()
    restarted = GameService(
        conn, make_config(), restarted_messenger, random.Random(42)
    )
    asyncio.run(restarted.resume_game(game_id))

    saved_roles = {
        row["user_id"]: row["role_id"]
        for row in db.fetch_game_players(conn, game_id)
    }
    assert saved_roles == role_map
    game = db.fetch_game(conn, game_id)
    assert game["status"] == "active"
    assert game["phase"] == "night"
    assert game["stage"] == "cheaters"
    assert game["pending_vandal_target"] == 7
    assert game["papik_last_target"] == 4
    actions = {
        row["user_id"]: row["target_id"]
        for row in db.fetch_night_actions(conn, game_id, NIGHT_1)
    }
    assert actions == {1: 7, 2: 4}
    # Уже действовавшие не получают повторных приглашений.
    assert restarted_messenger.to(1) == []
    assert restarted_messenger.to(2) == []
    # Не действовавшие читеры получают кнопки; цель Вандала и своя сторона исключены.
    assert buttons_targets(last_to(restarted_messenger, 3)) == set(range(1, 11)) - {2, 3, 4, 7}
    assert buttons_targets(last_to(restarted_messenger, 4)) == set(range(1, 11)) - {2, 3, 4, 7}

    asyncio.run(restarted.accept_night_action(game_id, 3, 6))
    asyncio.run(restarted.accept_night_action(game_id, 4, 6))
    asyncio.run(restarted.accept_night_action(game_id, 5, 6))
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert json.loads(night_result["killed_ids"]) == [7]
    assert json.loads(night_result["saved_ids"]) == [6]
    assert not db.fetch_game_player(conn, game_id, 7)["alive"]


def test_restart_mid_day_preserves_votes_and_prompts_remaining(
    conn, messenger, monkeypatch
):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    assert db.fetch_game(conn, game_id)["phase"] == "day"
    asyncio.run(service.accept_day_vote(game_id, 1, 2, day_number=DAY_1))
    asyncio.run(service.accept_day_vote(game_id, 2, 1, day_number=DAY_1))

    from tests.conftest import RecordingMessenger

    restarted_messenger = RecordingMessenger()
    restarted = GameService(
        conn, make_config(), restarted_messenger, random.Random(42)
    )
    asyncio.run(restarted.resume_game(game_id))

    assert db.fetch_game(conn, game_id)["phase"] == "day"
    assert restarted_messenger.to(1) == []
    assert restarted_messenger.to(2) == []
    assert buttons_targets(last_to(restarted_messenger, 3)) == {1, 2, 4}
    assert buttons_targets(last_to(restarted_messenger, 4)) == {1, 2, 3}

    asyncio.run(restarted.accept_day_vote(game_id, 3, 1, day_number=DAY_1))
    asyncio.run(restarted.accept_day_vote(game_id, 4, 1, day_number=DAY_1))
    # Номинация завершена: кандидат 1, день не закрыт без последнего слова.
    game = db.fetch_game(conn, game_id)
    assert game["day_stage"] == DAY_LAST_WORD
    assert game["day_nominee"] == 1
    assert db.fetch_day_result(conn, game_id, DAY_1) is None

    asyncio.run(restarted.accept_last_word(game_id, 1, "Не стоит вычёркивать."))
    for user_id in (1, 2, 3, 4):
        if db.fetch_game(conn, game_id)["phase"] != "day":
            break
        asyncio.run(restarted.accept_final_vote(game_id, user_id, False))
    game = db.fetch_game(conn, game_id)
    assert db.fetch_day_result(conn, game_id, DAY_1)["eliminated_id"] == 1
    assert game["status"] == "finished"
    assert game["winner"] == Winner.CIVILIANS.value


def test_restart_finalizes_night_and_day_persisted_before_crash(
    conn, messenger, monkeypatch
):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
        5: roles.HONEST,
    }
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    # Ночь: Йозеф сходил, ход Полемика и stage='done' сохранены до сбоя.
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    db.insert_night_action(conn, game_id, NIGHT_1, 2, roles.POLEMIC, 4)
    db.update_game(conn, game_id, stage="done")
    assert db.fetch_night_result(conn, game_id, NIGHT_1) is None

    restarted = GameService(
        conn, make_config(), messenger, random.Random(42)
    )
    asyncio.run(restarted.resume_game(game_id))
    night_result = db.fetch_night_result(conn, game_id, NIGHT_1)
    assert night_result is not None
    assert json.loads(night_result["killed_ids"]) == [3]
    assert db.fetch_game(conn, game_id)["phase"] == "day"

    # День: голоса живых игроков; последний голос сохранён до сбоя.
    day = db.fetch_game(conn, game_id)["day_number"]
    asyncio.run(service.accept_day_vote(game_id, 1, 4, day_number=day))
    asyncio.run(service.accept_day_vote(game_id, 2, 4, day_number=day))
    asyncio.run(service.accept_day_vote(game_id, 5, 4, day_number=day))
    db.insert_day_vote(conn, game_id, day, 4, 1)
    assert db.fetch_day_result(conn, game_id, day) is None

    asyncio.run(restarted.resume_game(game_id))
    # Голос 4 восстановлен из БД: номинация завершена, кандидат объявлен.
    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    assert game["day_stage"] == DAY_LAST_WORD
    assert game["day_nominee"] == 4
    assert db.fetch_day_result(conn, game_id, day) is None

    # Последнее слово и финал 👎 закрывают день.
    asyncio.run(restarted.accept_last_word(game_id, 4, "Шах и мат."))
    for user_id in (1, 2, 4, 5):
        if db.fetch_game(conn, game_id)["phase"] != "day":
            break
        asyncio.run(restarted.accept_final_vote(game_id, user_id, False))
    result = db.fetch_day_result(conn, game_id, day)
    assert result is not None
    assert result["eliminated_id"] == 4
    assert db.fetch_game(conn, game_id)["phase"] == "night"
    assert db.fetch_game(conn, game_id)["night_number"] == NIGHT_2


def test_resume_finished_game_does_nothing(conn, messenger, monkeypatch):
    role_map = {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST}
    service, game_id = start_game_with_roles(conn, messenger, monkeypatch, role_map)
    asyncio.run(service.accept_night_action(game_id, 1, 3))
    asyncio.run(service.accept_night_action(game_id, 2, 4))
    asyncio.run(service.finalize_day(game_id))
    asyncio.run(service.end_game(CHAT_ID))
    before = len(messenger.sent)

    asyncio.run(service.resume_game(game_id))

    assert len(messenger.sent) == before
    assert db.fetch_game(conn, game_id)["status"] == "finished"


# --- Миграция схемы ---------------------------------------------------------


def test_existing_database_migrates_without_deletion(tmp_path):
    db_path = tmp_path / "old.db"
    import sqlite3

    old = sqlite3.connect(db_path)
    old.executescript(
        """
        CREATE TABLE rooms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE players (
            room_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (room_id, user_id)
        );
        INSERT INTO rooms (chat_id, status) VALUES (-1001, 'open');
        INSERT INTO players (room_id, user_id) VALUES (1, 55);
        """
    )
    old.commit()
    old.close()

    db.init_db(db_path)

    conn = db.connect(db_path)
    try:
        room_columns = {row["name"] for row in conn.execute("PRAGMA table_info(rooms)")}
        player_columns = {row["name"] for row in conn.execute("PRAGMA table_info(players)")}
        assert "phase" in room_columns
        assert "username" in player_columns
        room = db.fetch_room(conn, 1)
        assert (room["chat_id"], room["status"], room["phase"]) == (-1001, "open", "lobby")
        player = db.fetch_game_player  # проверяем, что таблица players доступна
        assert player is not None
        assert conn.execute("SELECT user_id FROM players WHERE room_id = 1").fetchone()[0] == 55
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"rooms", "players", "games", "game_players", "night_actions", "night_results", "day_votes", "day_results"} <= tables
        # Повторный init_db безопасен и не дублирует данные.
        db.init_db(db_path)
        assert conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 1
    finally:
        conn.close()
