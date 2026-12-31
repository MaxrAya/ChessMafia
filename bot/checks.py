"""Проверки Chess-Ray и Крамника. Без Telegram и БД."""
from __future__ import annotations

import random
from enum import Enum

from bot import abilities, roles
from bot.abilities import GameState
from bot.roles import Side


class CheckResult(str, Enum):
    HONEST = "honest"
    CHEATER = "cheater"


def chess_ray_check(
    state: GameState,
    checker_id: int,
    target_id: int,
    *,
    hidden_target: int | None = None,
) -> CheckResult:
    """Chess-Ray: обычный Читер — читер, Йозеф Тахер — честный.

    Папик и Вандал по правилам ТЗ видятся честными; Провокатор тоже честный.
    Маскировка Папика также даёт честный результат.
    """
    abilities.require_alive_actor(state, checker_id, roles.CHESS_RAY)
    target = abilities.validate_target(state, checker_id, target_id)
    if hidden_target == target_id:
        return CheckResult.HONEST
    if target.role_id == roles.CHEATER:
        return CheckResult.CHEATER
    return CheckResult.HONEST


def kramnik_check(
    state: GameState,
    checker_id: int,
    target_id: int,
    rng: random.Random,
    *,
    hidden_target: int | None = None,
) -> CheckResult:
    """Крамник: сторона читеров — читер 100%, мирные — 50/50, Вандал — честный.

    Провокатор видится читером. RNG тратится только на мирных игроках.
    Маскировка Папика даёт честный результат независимо от роли цели.
    """
    abilities.require_alive_actor(state, checker_id, roles.KRAMNIK)
    target = abilities.validate_target(state, checker_id, target_id)
    if hidden_target == target_id:
        return CheckResult.HONEST
    if target.side is Side.CHEATERS:
        return CheckResult.CHEATER
    if target.role_id == roles.PROVOCATOR:
        return CheckResult.CHEATER
    if target.side is Side.VANDAL:
        return CheckResult.HONEST
    if rng.random() < 0.5:
        return CheckResult.HONEST
    return CheckResult.CHEATER
