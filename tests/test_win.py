"""Условия победы сторон: win.py без Telegram и БД."""
from __future__ import annotations

import pytest

from bot import roles
from bot.win import Winner, check_winner


def test_civilians_win_when_no_cheaters_left():
    assert check_winner([roles.HONEST, roles.LOVER, roles.POLEMIC]) is Winner.CIVILIANS


def test_cheaters_win_at_equal_numbers():
    assert check_winner([roles.HONEST, roles.CHEATER]) is Winner.CHEATERS


def test_cheaters_win_when_more_cheaters_than_civilians():
    assert (
        check_winner([roles.HONEST, roles.CHEATER, roles.CHEATER, roles.JOSEPH])
        is Winner.CHEATERS
    )


def test_vandal_alive_blocks_side_wins():
    # Вандал жив: подсчёт сторон не даёт победы читерам.
    assert check_winner([roles.CHEATER, roles.HONEST, roles.VANDAL]) is None
    # Вандал мёртв: 1 читер ≥ 1 мирного — читеры побеждают.
    assert check_winner([roles.CHEATER, roles.HONEST]) is Winner.CHEATERS


def test_no_winner_while_civilians_outnumber_cheaters():
    assert check_winner([roles.HONEST, roles.HONEST, roles.CHEATER]) is None
    assert (
        check_winner([roles.HONEST, roles.HONEST, roles.POLEMIC, roles.CHEATER])
        is None
    )


def test_vandal_wins_one_on_one_with_cheater():
    assert check_winner([roles.VANDAL, roles.CHEATER]) is Winner.VANDAL
    assert check_winner([roles.VANDAL, roles.JOSEPH]) is Winner.VANDAL


def test_vandal_wins_one_on_one_with_civilian():
    # Сценарий 3: победа Вандала в положении «один на один» с честным.
    assert check_winner([roles.VANDAL, roles.HONEST]) is Winner.VANDAL
    assert check_winner([roles.VANDAL, roles.LOVER]) is Winner.VANDAL


def test_papik_counted_on_cheater_side():
    # Сценарий 2: Папик учитывается на стороне мафии.
    assert check_winner([roles.HONEST, roles.PAPIK]) is Winner.CHEATERS
    assert check_winner([roles.PAPIK]) is Winner.CHEATERS
    # Вандал не считается и пока жив блокирует победу читеров.
    assert check_winner([roles.HONEST, roles.PAPIK, roles.VANDAL]) is None
    assert check_winner([roles.VANDAL, roles.PAPIK]) is Winner.VANDAL


def test_civilians_win_only_after_vandal_dead():
    # Вандал жив — мирные не побеждают, даже когда читеров нет.
    assert check_winner([roles.VANDAL, roles.HONEST, roles.HONEST]) is None
    # Вандал мёртв — мирные побеждают.
    assert check_winner([roles.HONEST, roles.HONEST]) is Winner.CIVILIANS


def test_vandal_wins_when_only_vandal_left():
    assert check_winner([roles.VANDAL]) is Winner.VANDAL


def test_joseph_death_does_not_end_game():
    # Йозеф гибнет как обычный читер: читеры побеждают при паритете.
    assert (
        check_winner([roles.HONEST, roles.JOSEPH, roles.CHEATER])
        is Winner.CHEATERS
    )
    # Без Йозефа в живых читер тоже выигрывает при паритете.
    assert check_winner([roles.HONEST, roles.CHEATER]) is Winner.CHEATERS


def test_provocator_alone_wins():
    assert check_winner([roles.PROVOCATOR]) is Winner.PROVOCATOR


def test_provocator_not_counted_in_faction_parity():
    # Провокатор нейтрал: не считается ни мирным, ни читером.
    # 1 читер против 1 мирного + Провокатор → читеры побеждают по паритету.
    assert (
        check_winner([roles.HONEST, roles.PROVOCATOR, roles.CHEATER])
        is Winner.CHEATERS
    )
    # Мирные побеждают, когда читеров нет, даже с живым Провокатором.
    assert (
        check_winner([roles.HONEST, roles.PROVOCATOR]) is Winner.CIVILIANS
    )


def test_vandal_one_on_one_with_provocator_wins():
    assert check_winner([roles.VANDAL, roles.PROVOCATOR]) is Winner.VANDAL


def test_empty_alive_list_has_no_winner():
    assert check_winner([]) is None


@pytest.mark.parametrize(
    ("alive", "expected"),
    [
        ([roles.HONEST, roles.CHEATER], Winner.CHEATERS),
        ([roles.HONEST], Winner.CIVILIANS),
        ([roles.VANDAL, roles.CHEATER], Winner.VANDAL),
        ([roles.VANDAL, roles.HONEST], Winner.VANDAL),
        ([roles.VANDAL], Winner.VANDAL),
        ([roles.HONEST, roles.PAPIK], Winner.CHEATERS),
        ([roles.HONEST, roles.HONEST, roles.CHEATER], None),
    ],
)
def test_check_winner_table(alive, expected):
    assert check_winner(alive) is expected
