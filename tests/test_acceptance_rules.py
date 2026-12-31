"""Приёмочный тест утверждённых правил: 15 сценариев ТЗ.

Сценарии 1–14 — чистая логика (abilities/checks/win/day votes).
Сценарий 15 — полный игровой цикл с перезапуском сервиса посреди ночи.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from bot import abilities, db, roles
from bot.abilities import (
    GameState,
    InvalidTargetError,
    collect_cheater_side_attacks,
    papik_choose,
    polemic_protect,
    resolve_morning,
    vandal_attack,
)
from bot.checks import CheckResult, chess_ray_check, kramnik_check
from bot.game import GameService, resolve_day_votes
from bot.win import Winner, check_winner
from tests.conftest import RecordingMessenger, ScriptedRng
from tests.test_game import make_config, start_game_with_roles


def resolve(state, visits=None, *, polemic_save=None, rng=None):
    attacks = collect_cheater_side_attacks(
        state,
        {} if visits is None else visits,
        polemic_save=polemic_save,
    )
    return resolve_morning(state, attacks, rng=rng)


def alive_roles(state):
    return [p.role_id for p in state.players.values() if p.alive]


# --- Сценарий 1: базовая победа мирных --------------------------------------


def test_scenario_01_civilians_win_when_cheaters_eliminated():
    state = GameState.from_roles(
        {
            1: roles.HONEST,
            2: roles.LOVER,
            3: roles.POLEMIC,
            4: roles.CHESS_RAY,
            5: roles.CHEATER,
            6: roles.JOSEPH,
        }
    )

    # День 1: мирные исключают обычного Читера.
    eliminated, tie, empty = resolve_day_votes({1: 5, 2: 5, 3: 5, 4: 5, 5: 1, 6: 2})
    assert (eliminated, tie, empty) == (5, False, False)
    state.players[5].alive = False

    # День 2: мирные исключают Йозефа Тахера.
    eliminated, tie, empty = resolve_day_votes({1: 6, 2: 6, 3: 6, 4: 6, 6: 1})
    assert (eliminated, tie, empty) == (6, False, False)
    state.players[6].alive = False

    assert check_winner(alive_roles(state)) is Winner.CIVILIANS


# --- Сценарий 2: победа мафии -----------------------------------------------


def test_scenario_02_cheaters_win_at_parity_with_papik_counted():
    # Живая мафия = мирные.
    state = GameState.from_roles({1: roles.JOSEPH, 2: roles.HONEST, 3: roles.HONEST})
    resolve(state, {1: 3})
    state.players[3].alive = False
    assert check_winner(alive_roles(state)) is Winner.CHEATERS

    # Папик учитывается на стороне мафии: 1 Папик = 1 мирный.
    state = GameState.from_roles({1: roles.PAPIK, 2: roles.HONEST})
    assert check_winner(alive_roles(state)) is Winner.CHEATERS


# --- Сценарий 3: победа Вандала ---------------------------------------------


def test_scenario_03_vandal_wins_one_on_one():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.HONEST})
    vandal_attack(state, 1, 2)
    resolve(state)

    assert not state.players[2].alive
    assert check_winner(alive_roles(state)) is Winner.VANDAL


# --- Сценарий 4: Вандал против Папика ---------------------------------------


def test_scenario_04_vandal_dies_against_papik():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.PAPIK, 3: roles.HONEST})
    vandal_attack(state, 1, 2)

    outcome = resolve(state)

    # Вандал погибает, Папик жив.
    assert outcome.vandal is not None
    assert outcome.vandal.eliminated_id == 1
    assert outcome.vandal.papik_survived_id == 2
    assert not state.players[1].alive
    assert state.players[2].alive
    # Папик — читер: при живых Папике и мирном равенство сторон.
    assert check_winner(alive_roles(state)) is Winner.CHEATERS


# --- Сценарий 5: Вандал против Любителя -------------------------------------


def test_scenario_05_vandal_attack_triggers_lover_roll():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.LOVER})
    vandal_attack(state, 1, 2)
    # Бросок 0.49 < 0.5 — Любитель выживает, бросок один за ночь.
    rng = ScriptedRng(42, [0.49])

    outcome = resolve(state, rng=rng)

    assert state.players[2].alive
    assert outcome.vandal is None
    assert outcome.lover_rolls == frozenset({2})
    assert rng.random_calls == 1


# --- Сценарий 6: Любитель без Полемика — оба исхода 50/50 -------------------


def test_scenario_06_lover_50_50_both_outcomes_without_polemic():
    # Бросок 0.49 < 0.5 — выживает.
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.LOVER})
    survived = resolve(state, {1: 2}, rng=ScriptedRng(42, [0.49]))
    assert survived.killed == frozenset()
    assert state.players[2].alive

    # Бросок 0.5 >= 0.5 — погибает.
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.LOVER})
    died = resolve(state, {1: 2}, rng=ScriptedRng(42, [0.5]))
    assert died.killed == frozenset({2})
    assert not state.players[2].alive

    # Оба исхода возможны: ровно один бросок за событие.
    assert survived.lover_rolls == frozenset({2})
    assert died.lover_rolls == frozenset({2})


# --- Сценарий 7: Любитель с Полемиком ---------------------------------------


def test_scenario_07_polemic_save_blocks_roll():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.POLEMIC, 3: roles.LOVER}
    )
    save = polemic_protect(state, 2, 3)
    rng = ScriptedRng(42, [])

    outcome = resolve(state, {1: 3}, polemic_save=save, rng=rng)

    # Нападение предотвращено, бросок не запускается.
    assert outcome.saved == frozenset({3})
    assert outcome.killed == frozenset()
    assert state.players[3].alive
    assert rng.random_calls == 0


# --- Сценарий 8: Полемик погибает, но спасает -------------------------------


def test_scenario_08_polemic_dies_but_saves_other():
    state = GameState.from_roles(
        {
            1: roles.CHEATER,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.HONEST,
        }
    )
    # Один Читер атакует Полемика, второй — мирного; Полемик защищает мирного.
    save = polemic_protect(state, 3, 4)

    outcome = resolve(state, {1: 3, 2: 4}, polemic_save=save)

    # Полемик погибает (атака направлена на него), спасение мирного срабатывает.
    assert outcome.killed == frozenset({3})
    assert outcome.saved == frozenset({4})
    assert not state.players[3].alive
    assert state.players[4].alive


# --- Сценарии 9–10: Chess-Ray -----------------------------------------------


def test_scenario_09_chess_ray_sees_joseph_as_honest():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.JOSEPH})

    assert chess_ray_check(state, 1, 2) is CheckResult.HONEST


def test_scenario_10_chess_ray_sees_regular_cheater_as_cheater():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.CHEATER})

    assert chess_ray_check(state, 1, 2) is CheckResult.CHEATER


# --- Сценарии 11–12: Крамник ------------------------------------------------


def test_scenario_11_kramnik_cheater_side_always_cheater():
    for target_role in (roles.JOSEPH, roles.CHEATER, roles.PAPIK):
        state = GameState.from_roles({1: roles.KRAMNIK, 2: target_role})
        rng = ScriptedRng(42, [])

        # 100% читер, RNG не тратится.
        assert kramnik_check(state, 1, 2, rng) is CheckResult.CHEATER
        assert rng.random_calls == 0


def test_scenario_12_kramnik_honest_both_outcomes_50_50():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.HONEST})

    honest = kramnik_check(state, 1, 2, ScriptedRng(42, [0.49]))
    cheater = kramnik_check(state, 1, 2, ScriptedRng(42, [0.5]))

    # Оба результата возможны с равной вероятностью.
    assert honest is CheckResult.HONEST
    assert cheater is CheckResult.CHEATER


# --- Сценарий 13: Папик скрывает Читера -------------------------------------


def test_scenario_13_papik_hides_cheater_from_both_checks():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.CHESS_RAY, 3: roles.KRAMNIK, 4: roles.CHEATER}
    )

    outcome = papik_choose(state, 1, 4)
    assert outcome.hidden_target_id == 4

    # Без маскировки оба видят Читера.
    assert chess_ray_check(state, 2, 4) is CheckResult.CHEATER
    assert kramnik_check(state, 3, 4, ScriptedRng(42, [])) is CheckResult.CHEATER

    # С маскировкой Папика оба показывают Честного.
    assert (
        chess_ray_check(state, 2, 4, hidden_target=outcome.hidden_target_id)
        is CheckResult.HONEST
    )
    assert (
        kramnik_check(
            state, 3, 4, ScriptedRng(42, []), hidden_target=outcome.hidden_target_id
        )
        is CheckResult.HONEST
    )


# --- Сценарий 14: Папик не повторяет цель и не выбирает себя ----------------


def test_scenario_14_papik_no_repeat_and_no_self():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.CHEATER, 3: roles.HONEST, 4: roles.HONEST}
    )

    # Нельзя себя.
    with pytest.raises(InvalidTargetError, match="себя"):
        papik_choose(state, 1, 1)

    papik_choose(state, 1, 2)

    # Нельзя дважды за одного игрока (вторая ночь подряд).
    with pytest.raises(InvalidTargetError, match="две ночи подряд"):
        papik_choose(state, 1, 2)

    # Другая цель разрешена.
    outcome = papik_choose(state, 1, 3)
    assert outcome.target_id == 3


# --- Сценарий 15: перезапуск посреди ночи -----------------------------------


def test_scenario_15_restart_mid_night_preserves_actions_and_rng(conn, messenger, monkeypatch):
    role_map = {
        1: roles.VANDAL,
        2: roles.PAPIK,
        3: roles.JOSEPH,
        4: roles.CHEATER,
        5: roles.POLEMIC,
        6: roles.LOVER,
        7: roles.HONEST,
        8: roles.HONEST,
        9: roles.HONEST,
        10: roles.HONEST,
    }
    rng = ScriptedRng(42, [])
    service, game_id = start_game_with_roles(
        conn, messenger, monkeypatch, role_map, rng=rng
    )
    # До утра бросков не было.
    assert rng.random_calls == 0

    # Ночь начата: Вандал и Папик уже действовали (Вандал атакует мирного 7).
    asyncio.run(service.accept_night_action(game_id, 1, 7))
    asyncio.run(service.accept_night_action(game_id, 2, 3))
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"

    # Перезапуск посреди ночи: действия сохранены.
    restarted_rng = ScriptedRng(42, [0.49])
    restarted = GameService(conn, make_config(), RecordingMessenger(), restarted_rng)
    asyncio.run(restarted.resume_game(game_id))
    actions = {
        row["user_id"]: row["target_id"]
        for row in db.fetch_night_actions(conn, game_id, 1)
    }
    assert actions == {1: 7, 2: 3}
    assert db.fetch_game(conn, game_id)["stage"] == "cheaters"

    # Оставшиеся действия после перезапуска.
    asyncio.run(restarted.accept_night_action(game_id, 3, 6))
    asyncio.run(restarted.accept_night_action(game_id, 4, 6))
    asyncio.run(restarted.accept_night_action(game_id, 5, 9))

    game = db.fetch_game(conn, game_id)
    assert game["phase"] == "day"
    night_result = db.fetch_night_result(conn, game_id, 1)
    # Вандал убил мирного, Читеры атаковали Любителя.
    assert json.loads(night_result["killed_ids"]) == [7]
    assert json.loads(night_result["lover_ids"]) == [6]
    assert not db.fetch_game_player(conn, game_id, 7)["alive"]
    assert db.fetch_game_player(conn, game_id, 6)["alive"]
    # Бросок 50/50 применён ровно один раз.
    assert restarted_rng.random_calls == 1

    # Повторный перезапуск после утра: итог не применяется заново.
    after = GameService(conn, make_config(), RecordingMessenger(), ScriptedRng(42, []))
    asyncio.run(after.resume_game(game_id))
    again = db.fetch_night_result(conn, game_id, 1)
    assert json.loads(again["killed_ids"]) == [7]
    assert json.loads(again["lover_ids"]) == [6]
    assert not db.fetch_game_player(conn, game_id, 7)["alive"]
    assert db.fetch_game_player(conn, game_id, 6)["alive"]
    # RNG повторно не применялся: у сервиса перезапуска своих бросков нет.
    assert after.rng.random_calls == 0
    assert db.fetch_game(conn, game_id)["phase"] == "day"
