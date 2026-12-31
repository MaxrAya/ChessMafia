"""Распределение ролей по порогам. Без Telegram и БД."""
from __future__ import annotations

import random
from collections.abc import Iterable

from bot import roles

MIN_PLAYERS = 4
# Утверждённая схема владельца: обычные Читеры появляются на этих числах
# игроков. На 4–6 игроках единственный читер — Йозеф Тахер.
EXTRA_CHEATER_THRESHOLDS = (7, 10, 14, 18, 22, 26, 30)
# Любитель — 25% честных игроков: каждый четвёртый, округление вниз.
LOVER_EVERY = 4

# Уникальные специальные роли, которые занимают по одному слоту при достижении порога.
# Вербовщик идёт отдельным слотом и не входит в счётчик обычных Читеров:
# на 22 игроков состав читеров — Йозеф, 5 Читеров, Папик и Вербовщик.
# Провокатор (нейтрал, от 13) занимает слот у пула честных — заменяет
# одного пассивного мирного.
SINGLE_SPECIAL_ROLES = (
    roles.POLEMIC,
    roles.CHESS_RAY,
    roles.KRAMNIK,
    roles.PAPIK,
    roles.VANDAL,
    roles.PROGRAMMER,
    roles.RECRUITER,
    roles.PROVOCATOR,
)


def role_counts(player_count: int) -> dict[str, int]:
    """Количество ролей каждого типа при заданном числе игроков."""
    if player_count < MIN_PLAYERS:
        raise ValueError(f"Минимум игроков для начала игры — {MIN_PLAYERS}")

    counts = {role_id: 0 for role_id in roles.ROLES}

    special = 0
    for role_id in SINGLE_SPECIAL_ROLES:
        threshold = roles.ROLES[role_id].min_players
        if threshold is not None and player_count >= threshold:
            counts[role_id] = 1
            special += 1

    # Остаток после распределения остальных специальных ролей.
    remainder = player_count - special
    # Обычные Читеры приходят строго на своих порогах; Йозеф Тахер занимает
    # один слот остатка и считается первым читером.
    extra_cheaters = sum(
        1 for threshold in EXTRA_CHEATER_THRESHOLDS
        if player_count >= threshold
    )
    # Из остатка — Йозеф, читеры и пул честных (включая Любителя).
    honest_pool = remainder - 1 - extra_cheaters

    counts[roles.JOSEPH] = 1
    counts[roles.CHEATER] = extra_cheaters
    counts[roles.LOVER] = honest_pool // LOVER_EVERY
    counts[roles.HONEST] = honest_pool - counts[roles.LOVER]

    assert sum(counts.values()) == player_count
    return counts


def distribute_roles(
    player_ids: Iterable[int],
    rng: random.Random | None = None,
) -> dict[int, str]:
    """Случайно распределить роли. При переданном rng результат воспроизводим."""
    ids = list(player_ids)
    if len(ids) != len(set(ids)):
        raise ValueError("Идентификаторы игроков должны быть уникальными")

    counts = role_counts(len(ids))

    deck = [role_id for role_id, count in counts.items() for _ in range(count)]
    randomizer = rng if rng is not None else random.Random()
    randomizer.shuffle(ids)
    randomizer.shuffle(deck)

    return dict(zip(ids, deck, strict=True))
