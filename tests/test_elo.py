"""Glicko-2: константы, таблица P_base, эффективность S, вход в рейтинг."""
from __future__ import annotations

import math
from collections import Counter

from bot import db, elo, roles, rooms
from bot.roles import Side


def test_p_base_exact_table():
    assert elo.p_base(4) == (0.40, 0.60, 0.00)
    assert elo.p_base(5) == (0.55, 0.45, 0.00)
    assert elo.p_base(6) == (0.65, 0.35, 0.00)
    assert elo.p_base(7) == (0.45, 0.55, 0.00)
    assert elo.p_base(8) == (0.49, 0.51, 0.00)
    assert elo.p_base(9) == (0.57, 0.43, 0.00)
    assert elo.p_base(10) == (0.44, 0.56, 0.00)
    assert elo.p_base(11) == (0.51, 0.49, 0.00)
    assert elo.p_base(12) == (0.43, 0.57, 0.00)
    assert elo.p_base(13) == (0.49, 0.51, 0.00)
    assert elo.p_base(14) == (0.41, 0.59, 0.00)
    assert elo.p_base(15) == (0.38, 0.52, 0.10)


def test_p_base_pattern_sums_to_one():
    for player_count in range(16, 31):
        civ, cheater, vandal = elo.p_base(player_count)
        assert vandal == 0.10
        assert 0.34 <= civ <= 0.46
        assert abs(civ + cheater + vandal - 1.0) < 1e-9


def test_delta_mu_follows_faction_strength():
    # На 6 игроков мирные — фавориты (P = 0.65), читеры — аутсайдеры.
    assert elo.delta_mu(Side.CIVILIANS, 6) > 0
    assert elo.delta_mu(Side.CHEATERS, 6) < 0
    # Вандал на 15 игроков: P = 0.10 → сильное отрицательное смещение.
    assert elo.delta_mu(Side.VANDAL, 15) < -2


def test_glicko_reference_vector():
    # Эталон пакета glicko2 2.1.0: 1500/200/0.06 против
    # [(1400,30),(1550,100),(1700,300)], исходы [1,0,0].
    rating, rd, sigma = elo.glicko_update(
        1500,
        200,
        0.06,
        [(1400, 30), (1550, 100), (1700, 300)],
        [1.0, 0.0, 0.0],
        dmu=0.0,
    )
    assert round(rating, 2) == 1464.05
    assert round(rd, 2) == 151.52
    assert round(sigma, 3) == 0.060


def test_glicko_reference_vector_rd350():
    rating, rd, _sigma = elo.glicko_update(
        1500,
        350,
        0.06,
        [(1400, 30), (1550, 100), (1700, 300)],
        [1.0, 0.0, 0.0],
        dmu=0.0,
    )
    assert round(rating, 2) == 1441.53
    assert round(rd, 2) == 193.23


def test_without_opponents_only_rd_grows():
    rating, rd, sigma = elo.glicko_update(1500, 350, 0.06, [], [], dmu=0.0)
    assert rating == 1500
    assert rd > 350
    assert sigma == 0.06


def test_efficiency_base_and_vote_cap():
    assert elo.efficiency(Counter(), roles.HONEST, won=True) == 0.895
    assert elo.efficiency(Counter(), roles.HONEST, won=False) == 0.0
    # Голоса против читерской семьи: максимум 3 × 0.015.
    votes = Counter({"vote_cheater": 5})
    assert math.isclose(
        elo.efficiency(votes, roles.HONEST, won=True), 0.895 + 3 * 0.015
    )
    # Бонус не засчитывается чужой роли.
    assert elo.efficiency(votes, roles.CHEATER, won=True) == 0.895


def test_efficiency_role_bonuses_and_cap():
    # Вербовщик: 0.895 + 2 × 0.05.
    recruits = Counter({"recruit": 2})
    assert math.isclose(
        elo.efficiency(recruits, roles.RECRUITER, won=True), 0.895 + 0.10
    )
    # Программист: 0.895 + 0.065.
    site = Counter({"site_launch": 1})
    assert math.isclose(
        elo.efficiency(site, roles.PROGRAMMER, won=True), 0.895 + 0.065
    )
    # Потолок S = 1.0.
    assert elo.efficiency(Counter({"recruit": 3}), roles.RECRUITER, won=True) == 1.0


def test_format_rd_shows_question_above_threshold():
    assert elo.format_rd(150) == "?"
    assert elo.format_rd(111) == "?"
    assert elo.format_rd(110) == "110"
    assert elo.format_rd(45.4) == "45"


def _make_game(conn):
    room = rooms.create_room(conn, -100)
    game_id = db.insert_game(conn, room.id, -100, stage="done", night_number=1)
    db.insert_game_player(conn, game_id, 1, "u1", roles.HONEST, name="One")
    db.insert_game_player(conn, game_id, 2, "u2", roles.CHEATER, name="Two")
    return game_id


def test_gate_first_five_wins_are_unrated(conn):
    game_id = _make_game(conn)

    elo.apply_ratings(conn, game_id, "civilians")

    winner = db.fetch_rating(conn, 1)
    loser = db.fetch_rating(conn, 2)
    assert winner is not None and loser is not None
    assert winner["games"] == 0
    assert winner["unrated_wins"] == 1
    assert winner["rating"] == 1500
    assert loser["games"] == 0
    assert loser["unrated_wins"] == 0


def test_rating_starts_after_five_wins(conn):
    game_id = _make_game(conn)
    for user_id in (1, 2):
        db.upsert_rating(
            conn,
            user_id,
            rating=1500,
            rd=350,
            sigma=0.06,
            games=0,
            unrated_wins=5,
            username=f"u{user_id}",
            name=f"User {user_id}",
        )

    elo.apply_ratings(conn, game_id, "civilians")

    winner = db.fetch_rating(conn, 1)
    loser = db.fetch_rating(conn, 2)
    assert winner["games"] == 1
    assert loser["games"] == 1
    # Защита победителя: минимум +1 пункт.
    assert winner["rating"] >= 1501
    # Проигравший не получает профита.
    assert loser["rating"] <= 1500


def test_rating_board_orders_by_rating(conn):
    db.upsert_rating(conn, 1, rating=1400, rd=80, sigma=0.06, games=5,
                     unrated_wins=5, username="low", name="Low")
    db.upsert_rating(conn, 2, rating=1600, rd=80, sigma=0.06, games=5,
                     unrated_wins=5, username="high", name="High")
    db.upsert_rating(conn, 3, rating=1550, rd=80, sigma=0.06, games=0,
                     unrated_wins=0, username="unrated", name="Unrated")

    board = db.fetch_rating_board(conn)

    assert [row["user_id"] for row in board] == [2, 1]


def test_delta_mu_neutral_is_zero():
    # Провокатор нейтрал: фракционного смещения нет.
    assert elo.delta_mu(Side.NEUTRAL, 15) == 0.0
    assert elo.delta_mu(Side.NEUTRAL, 3) == 0.0


def _make_provocator_game(conn, *, provoked: int = 0) -> int:
    room = rooms.create_room(conn, -100)
    game_id = db.insert_game(conn, room.id, -100, stage="done", night_number=1)
    db.insert_game_player(conn, game_id, 1, "u1", roles.PROVOCATOR, name="Prov")
    db.insert_game_player(conn, game_id, 2, "u2", roles.CHEATER, name="Two")
    db.insert_game_player(conn, game_id, 3, "u3", roles.HONEST, name="Three")
    if provoked:
        db.update_game(conn, game_id, provoked=1)
    return game_id


def test_provocator_wins_with_faction_when_goal_done(conn):
    game_id = _make_provocator_game(conn, provoked=1)

    elo.apply_ratings(conn, game_id, "cheaters")

    # Цель выполнена: Провокатор в победителях, хотя его фракция чужая.
    assert db.fetch_rating(conn, 1)["unrated_wins"] == 1
    assert db.fetch_rating(conn, 2)["unrated_wins"] == 1
    assert db.fetch_rating(conn, 3)["unrated_wins"] == 0


def test_provocator_loses_without_goal(conn):
    game_id = _make_provocator_game(conn, provoked=0)

    elo.apply_ratings(conn, game_id, "cheaters")

    assert db.fetch_rating(conn, 1)["unrated_wins"] == 0
    assert db.fetch_rating(conn, 2)["unrated_wins"] == 1


def test_provocator_sole_winner_rating(conn):
    game_id = _make_provocator_game(conn)

    elo.apply_ratings(conn, game_id, "provocator")

    # Провокатор победил один: только он в победителях.
    assert db.fetch_rating(conn, 1)["unrated_wins"] == 1
    assert db.fetch_rating(conn, 2)["unrated_wins"] == 0
    assert db.fetch_rating(conn, 3)["unrated_wins"] == 0
