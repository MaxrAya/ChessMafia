"""Проверка распределения ролей по утверждённым правилам."""
from __future__ import annotations

import random

import pytest

from bot import roles
from bot.distribution import (
    EXTRA_CHEATER_THRESHOLDS,
    distribute_roles,
    role_counts,
)


def test_minimum_players():
    for count in range(0, 4):
        with pytest.raises(ValueError, match="Минимум игроков"):
            role_counts(count)
        with pytest.raises(ValueError, match="Минимум игроков"):
            distribute_roles(range(count))

    counts = role_counts(4)
    assert sum(counts.values()) == 4


def test_distribution_at_four_players():
    # Исключение для N = 4: без дополнительного Читера, Йозеф Тахер один.
    counts = role_counts(4)
    assert counts == {
        roles.HONEST: 2,
        roles.LOVER: 0,
        roles.POLEMIC: 1,
        roles.CHESS_RAY: 0,
        roles.KRAMNIK: 0,
        roles.PAPIK: 0,
        roles.JOSEPH: 1,
        roles.CHEATER: 0,
        roles.VANDAL: 0,
        roles.PROGRAMMER: 0,
        roles.RECRUITER: 0,
        roles.PROVOCATOR: 0,
    }


@pytest.mark.parametrize(
    ("role_id", "threshold"),
    [
        (roles.POLEMIC, 4),
        (roles.CHESS_RAY, 6),
        (roles.KRAMNIK, 9),
        (roles.PAPIK, 12),
        (roles.VANDAL, 15),
        (roles.JOSEPH, 4),
    ],
)
def test_single_role_threshold(role_id, threshold):
    if threshold - 1 >= 4:
        assert role_counts(threshold - 1)[role_id] == 0
    assert role_counts(threshold)[role_id] == 1
    assert role_counts(threshold + 5)[role_id] == 1


@pytest.mark.parametrize(
    ("player_count", "special", "extra_cheaters"),
    [
        (4, 1, 0),  # 4–6: единственный читер — Йозеф Тахер
        (5, 1, 0),
        (6, 2, 0),
        (7, 2, 1),  # первый порог обычных Читеров
        (8, 2, 1),
        (9, 3, 1),
        (10, 3, 2),  # второй порог
        (12, 4, 2),  # Папик включён с 12 игроков
        (13, 4, 2),
        (14, 4, 3),  # третий порог
        (15, 5, 3),
        (17, 5, 3),
        (18, 5, 4),  # четвёртый порог
        (20, 5, 4),
        (21, 5, 4),
        (22, 5, 5),  # пятый порог
        (26, 5, 6),  # шестой порог
        (30, 5, 7),  # седьмой порог
    ],
)
def test_extra_cheaters_by_threshold(player_count, special, extra_cheaters):
    counts = role_counts(player_count)
    actual_special = sum(
        counts[role_id]
        for role_id in (
            roles.POLEMIC,
            roles.CHESS_RAY,
            roles.KRAMNIK,
            roles.PAPIK,
            roles.VANDAL,
        )
    )
    assert actual_special == special
    assert counts[roles.JOSEPH] == 1
    assert counts[roles.CHEATER] == extra_cheaters


@pytest.mark.parametrize(
    ("player_count", "lovers", "honest"),
    [
        (4, 0, 2),  # пул 2 → 25% вниз = 0 Любителей
        (10, 1, 3),  # пул 4 → 1 Любитель
        (11, 1, 4),  # пул 5 → 1 Любитель
        (14, 1, 4),  # пул 5 (слот Провокатора с 13) → 1 Любитель
        (20, 2, 6),  # пул 8 (слоты Программиста и Провокатора) → 2 Любителя
        (21, 2, 6),  # пул 8 (слоты Программиста, Вербовщика, Провокатора)
    ],
)
def test_lovers_quarter_of_honest(player_count, lovers, honest):
    counts = role_counts(player_count)
    assert counts[roles.LOVER] == lovers
    assert counts[roles.HONEST] == honest


@pytest.mark.parametrize("player_count", [4, 5, 6, 10, 11, 13, 14, 21, 50, 100])
def test_full_distribution_no_loss_or_duplicates(player_count):
    player_ids = list(range(1000, 1000 + player_count))
    result = distribute_roles(player_ids, random.Random(7))

    assert set(result) == set(player_ids)
    assert len(result) == player_count
    assert set(result.values()) <= set(roles.ROLES)
    assert sum(1 for role_id in result.values() if role_id == roles.JOSEPH) == 1

    actual = {role_id: 0 for role_id in roles.ROLES}
    for role_id in result.values():
        actual[role_id] += 1
    assert actual == role_counts(player_count)


def test_distribution_is_reproducible_with_seed():
    player_ids = list(range(1, 21))

    first = distribute_roles(player_ids, random.Random(123))
    second = distribute_roles(player_ids, random.Random(123))
    assert first == second


def test_distribution_is_random_without_fixed_seed():
    player_ids = list(range(1, 21))
    first = distribute_roles(player_ids, random.Random(1))
    second = distribute_roles(player_ids, random.Random(2))
    assert first != second


def test_duplicate_player_ids_rejected():
    with pytest.raises(ValueError, match="уникальными"):
        distribute_roles([1, 2, 3, 3])


# --- Таблица составов 4–30 (утверждённая) ------------------------------------

# Порядок кортежа: Йозеф, Читер, Папик, Вандал, Крамник, Chess-Ray,
# Полемик, Любитель, Честный игрок, Программист, Вербовщик, Провокатор.
TABLE_ORDER = (
    roles.JOSEPH,
    roles.CHEATER,
    roles.PAPIK,
    roles.VANDAL,
    roles.KRAMNIK,
    roles.CHESS_RAY,
    roles.POLEMIC,
    roles.LOVER,
    roles.HONEST,
    roles.PROGRAMMER,
    roles.RECRUITER,
    roles.PROVOCATOR,
)

COMPOSITION_TABLE_4_30 = {
    4: (1, 0, 0, 0, 0, 0, 1, 0, 2, 0, 0, 0),
    5: (1, 0, 0, 0, 0, 0, 1, 0, 3, 0, 0, 0),
    6: (1, 0, 0, 0, 0, 1, 1, 0, 3, 0, 0, 0),
    7: (1, 1, 0, 0, 0, 1, 1, 0, 3, 0, 0, 0),
    8: (1, 1, 0, 0, 0, 1, 1, 1, 3, 0, 0, 0),
    9: (1, 1, 0, 0, 1, 1, 1, 1, 3, 0, 0, 0),
    10: (1, 2, 0, 0, 1, 1, 1, 1, 3, 0, 0, 0),
    11: (1, 2, 0, 0, 1, 1, 1, 1, 4, 0, 0, 0),
    12: (1, 2, 1, 0, 1, 1, 1, 1, 4, 0, 0, 0),
    # С 13 слот Провокатора (нейтрал): забирает место у пула честных.
    13: (1, 2, 1, 0, 1, 1, 1, 1, 4, 0, 0, 1),
    14: (1, 3, 1, 0, 1, 1, 1, 1, 4, 0, 0, 1),
    15: (1, 3, 1, 1, 1, 1, 1, 1, 4, 0, 0, 1),
    16: (1, 3, 1, 1, 1, 1, 1, 1, 5, 0, 0, 1),
    17: (1, 3, 1, 1, 1, 1, 1, 1, 6, 0, 0, 1),
    # С 18 слот Программиста, с 21 — Вербовщик: оба забирают место у пула
    # честных, состав читеров не меняется.
    18: (1, 4, 1, 1, 1, 1, 1, 1, 5, 1, 0, 1),
    19: (1, 4, 1, 1, 1, 1, 1, 1, 6, 1, 0, 1),
    20: (1, 4, 1, 1, 1, 1, 1, 2, 6, 1, 0, 1),
    21: (1, 4, 1, 1, 1, 1, 1, 2, 6, 1, 1, 1),
    22: (1, 5, 1, 1, 1, 1, 1, 2, 6, 1, 1, 1),
    23: (1, 5, 1, 1, 1, 1, 1, 2, 7, 1, 1, 1),
    24: (1, 5, 1, 1, 1, 1, 1, 2, 8, 1, 1, 1),
    25: (1, 5, 1, 1, 1, 1, 1, 2, 9, 1, 1, 1),
    26: (1, 6, 1, 1, 1, 1, 1, 2, 9, 1, 1, 1),
    27: (1, 6, 1, 1, 1, 1, 1, 3, 9, 1, 1, 1),
    28: (1, 6, 1, 1, 1, 1, 1, 3, 10, 1, 1, 1),
    29: (1, 6, 1, 1, 1, 1, 1, 3, 11, 1, 1, 1),
    30: (1, 7, 1, 1, 1, 1, 1, 3, 11, 1, 1, 1),
}


def test_composition_table_4_to_30():
    assert set(COMPOSITION_TABLE_4_30) == set(range(4, 31))

    for player_count, expected in COMPOSITION_TABLE_4_30.items():
        counts = role_counts(player_count)
        actual = tuple(counts[role_id] for role_id in TABLE_ORDER)
        assert actual == expected, f"N={player_count}: {actual} != {expected}"
        assert sum(counts.values()) == player_count

        # Пороги: роль появляется ровно на своём пороге.
        for role_id, count in counts.items():
            threshold = roles.ROLES[role_id].min_players
            if threshold is None or role_id == roles.JOSEPH:
                continue
            if player_count < threshold:
                assert count == 0, f"N={player_count}: {role_id} раньше порога"
            else:
                assert count == 1, f"N={player_count}: {role_id} должен быть один"

        # Утверждённая схема: обычные Читеры — только на своих порогах.
        expected_extra = sum(
            1
            for threshold in EXTRA_CHEATER_THRESHOLDS
            if player_count >= threshold
        )
        assert counts[roles.CHEATER] == expected_extra
