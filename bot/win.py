"""Условия победы сторон. Чистая логика без Telegram и БД."""
from __future__ import annotations

from collections.abc import Iterable
from enum import Enum

from bot import roles
from bot.roles import Side


class Winner(str, Enum):
    CIVILIANS = Side.CIVILIANS.value
    CHEATERS = Side.CHEATERS.value
    VANDAL = Side.VANDAL.value
    PROVOCATOR = roles.PROVOCATOR


def check_winner(living_roles: Iterable[str]) -> Winner | None:
    """Определить победителя по живым ролям.

    Папик и Вербовщик считаются читерами: сторона читеров включает Йозефа
    Тахера, обычных Читеров, Папика и Вербовщика. Вандал и Провокатор при
    подсчёте сторон не учитывается (Провокатор — нейтрал).

    Правила владельца (30.12.2026):
    - мирные побеждают, когда убиты все читеры и Вандал;
    - читеры побеждают, когда Вандал мёртв и их числом не меньше мирных;
    - пока Вандал жив, побеждают только его собственные ветки
      «остался последним» и «один на один»;
    - если одновременно выполняются условия мирных и читеров — побеждают
      мирные;
    - Провокатор (нейтрал) — единственный живой: победа Провокатора.
    """
    role_ids = list(living_roles)
    civilians = sum(1 for role_id in role_ids if roles.ROLES[role_id].side is Side.CIVILIANS)
    cheaters = sum(1 for role_id in role_ids if roles.ROLES[role_id].side is Side.CHEATERS)
    vandal = sum(1 for role_id in role_ids if roles.ROLES[role_id].side is Side.VANDAL)
    total = len(role_ids)

    if total == 0:
        return None

    # Провокатор остался один: нейтральная победа.
    if total == 1 and role_ids[0] == roles.PROVOCATOR:
        return Winner.PROVOCATOR

    # Временное решение вопроса 8: Вандал один в живых.
    if vandal == 1 and total == 1:
        return Winner.VANDAL

    # Вандал один на один с честным игроком или с читером (Папик — читер).
    # Провокатор занимает слот мирного: ветка срабатывает и против него.
    if vandal == 1 and total == 2:
        return Winner.VANDAL

    # Вандал жив: ни мирные, ни читеры не могут победить.
    if vandal > 0:
        return None

    # Приоритет мирных: читеров не осталось.
    if civilians > 0 and cheaters == 0:
        return Winner.CIVILIANS

    if cheaters > 0 and cheaters >= civilians:
        return Winner.CHEATERS

    if cheaters == 0 and civilians > 0:
        return Winner.CIVILIANS

    return None
