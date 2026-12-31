"""Проверка Chess-Ray, Крамника и маскировки Папика."""
from __future__ import annotations

import random

import pytest

from bot import roles
from bot.abilities import (
    GameState,
    InvalidRoleError,
    NightAttacks,
    PlayerEliminatedError,
    PlayerNotFoundError,
    collect_cheater_attacks,
    papik_choose,
    polemic_protect,
    resolve_morning,
    vandal_attack,
)
from bot.checks import CheckResult, chess_ray_check, kramnik_check


def test_chess_ray_sees_regular_cheater_as_cheater():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.CHEATER})

    assert chess_ray_check(state, 1, 2) is CheckResult.CHEATER


def test_chess_ray_sees_joseph_as_honest():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.JOSEPH})

    assert chess_ray_check(state, 1, 2) is CheckResult.HONEST


@pytest.mark.parametrize(
    "target_role",
    [
        roles.HONEST,
        roles.LOVER,
        roles.POLEMIC,
        roles.CHESS_RAY,
        roles.KRAMNIK,
        roles.PAPIK,
        roles.VANDAL,
        roles.PROVOCATOR,
    ],
)
def test_chess_ray_sees_non_cheaters_as_honest(target_role):
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: target_role})

    assert chess_ray_check(state, 1, 2) is CheckResult.HONEST


def test_chess_ray_hidden_cheater_is_honest():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.CHEATER})

    assert chess_ray_check(state, 1, 2, hidden_target=2) is CheckResult.HONEST


def test_kramnik_sees_regular_cheater_as_cheater_without_rng():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.CHEATER})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng) is CheckResult.CHEATER
    assert rng.getstate() == before


def test_kramnik_sees_joseph_as_cheater_without_rng():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.JOSEPH})
    rng = random.Random(1)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng) is CheckResult.CHEATER
    assert rng.getstate() == before


def test_kramnik_sees_provocator_as_cheater_without_rng():
    # Провокатор нейтрал, но Крамник видит его читером всегда.
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.PROVOCATOR})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng) is CheckResult.CHEATER
    assert rng.getstate() == before


@pytest.mark.parametrize(
    "target_role",
    [
        roles.HONEST,
        roles.LOVER,
        roles.POLEMIC,
        roles.CHESS_RAY,
        roles.KRAMNIK,
    ],
)
def test_kramnik_random_on_civilian(target_role):
    state = GameState.from_roles({1: roles.KRAMNIK, 2: target_role})

    # Random(1).random() < 0.5, Random(0).random() >= 0.5.
    assert kramnik_check(state, 1, 2, random.Random(1)) is CheckResult.HONEST
    assert kramnik_check(state, 1, 2, random.Random(0)) is CheckResult.CHEATER


def test_kramnik_sees_papik_as_cheater_without_rng():
    # Папик — сторона читеров: Крамник видит его читером всегда.
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.PAPIK})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng) is CheckResult.CHEATER
    assert rng.getstate() == before


def test_kramnik_sees_vandal_as_honest_without_rng():
    # Вандал не входит ни в одну сторону: честный, RNG не тратится.
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.VANDAL})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng) is CheckResult.HONEST
    assert rng.getstate() == before


def test_kramnik_is_reproducible_with_same_seed():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.HONEST})
    first_rng = random.Random(42)
    second_rng = random.Random(42)

    first = [kramnik_check(state, 1, 2, first_rng) for _ in range(20)]
    second = [kramnik_check(state, 1, 2, second_rng) for _ in range(20)]

    assert first == second
    assert set(first) == {CheckResult.HONEST, CheckResult.CHEATER}


def test_kramnik_random_has_roughly_equal_outcomes():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.HONEST})
    rng = random.Random(2026)

    honest = sum(
        1 for _ in range(4000) if kramnik_check(state, 1, 2, rng) is CheckResult.HONEST
    )

    assert 1800 <= honest <= 2200


def test_kramnik_masked_joseph_is_honest_without_rng():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.JOSEPH})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 2, rng, hidden_target=2) is CheckResult.HONEST
    assert rng.getstate() == before


def test_papik_hides_cheater_from_both_checks():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.CHESS_RAY, 3: roles.KRAMNIK, 4: roles.CHEATER}
    )
    papik = papik_choose(state, 1, 4)
    rng = random.Random(0)
    before = rng.getstate()

    assert papik.hidden_target_id == 4
    assert chess_ray_check(state, 2, 4, hidden_target=papik.hidden_target_id) is CheckResult.HONEST
    assert kramnik_check(
        state, 3, 4, rng, hidden_target=papik.hidden_target_id
    ) is CheckResult.HONEST
    assert rng.getstate() == before


def test_papik_hiding_joseph_lets_kramnik_see_honest():
    state = GameState.from_roles({1: roles.PAPIK, 2: roles.KRAMNIK, 3: roles.JOSEPH})
    papik = papik_choose(state, 1, 3)

    assert papik.hidden_target_id == 3
    assert kramnik_check(
        state, 2, 3, random.Random(1), hidden_target=papik.hidden_target_id
    ) is CheckResult.HONEST


def test_papik_targeting_honest_does_not_mask():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.CHESS_RAY, 3: roles.KRAMNIK, 4: roles.HONEST}
    )
    papik = papik_choose(state, 1, 4)

    assert papik.hidden_target_id is None
    assert chess_ray_check(state, 2, 4, hidden_target=papik.hidden_target_id) is CheckResult.HONEST
    assert kramnik_check(
        state, 3, 4, random.Random(0), hidden_target=papik.hidden_target_id
    ) is CheckResult.CHEATER


def test_full_night_actions_are_collected_until_morning():
    state = GameState.from_roles(
        {
            1: roles.VANDAL,
            2: roles.PAPIK,
            3: roles.POLEMIC,
            4: roles.CHESS_RAY,
            5: roles.KRAMNIK,
            6: roles.CHEATER,
            7: roles.CHEATER,
            8: roles.JOSEPH,
            9: roles.LOVER,
            10: roles.HONEST,
        }
    )
    rng = random.Random(0)
    before = rng.getstate()

    vandal = vandal_attack(state, 1, 10)
    papik = papik_choose(state, 2, 8)
    attacks = collect_cheater_attacks(state, {6: 3, 7: 9})
    save = polemic_protect(state, 3, 9)
    attacks = NightAttacks(cheater_visits=attacks.cheater_visits, polemic_save=save)

    assert vandal.target_id == 10
    assert all(player.alive for player in state.players.values())
    assert chess_ray_check(state, 4, 6) is CheckResult.CHEATER
    assert kramnik_check(
        state, 5, 8, rng, hidden_target=papik.hidden_target_id
    ) is CheckResult.HONEST
    assert rng.getstate() == before

    outcome = resolve_morning(state, attacks)

    assert outcome.vandal is not None
    assert outcome.vandal.eliminated_id == 10
    assert outcome.killed == frozenset({3})
    assert outcome.saved == frozenset({9})
    assert outcome.lover_rolls == frozenset()
    assert not state.players[3].alive
    assert not state.players[10].alive
    assert state.players[9].alive
    assert state.players[9].role_id == roles.LOVER
    assert state.lover_rolls == {}


def test_cheater_victim_can_be_checked_before_morning():
    state = GameState.from_roles(
        {1: roles.CHESS_RAY, 2: roles.KRAMNIK, 3: roles.CHEATER, 4: roles.HONEST}
    )
    attacks = collect_cheater_attacks(state, {3: 4})

    assert chess_ray_check(state, 1, 4) is CheckResult.HONEST
    assert kramnik_check(state, 2, 4, random.Random(1)) is CheckResult.HONEST

    outcome = resolve_morning(state, attacks)

    assert outcome.killed == frozenset({4})
    assert not state.players[4].alive


def test_papik_targeted_same_night_still_masks():
    # Мафия не убивает мафию: визит читеров на Папика не действует,
    # но его маскировка работает в эту ночь.
    state = GameState.from_roles(
        {
            1: roles.PAPIK,
            2: roles.CHEATER,
            3: roles.CHESS_RAY,
            4: roles.KRAMNIK,
            5: roles.CHEATER,
        }
    )
    papik = papik_choose(state, 1, 5)
    attacks = collect_cheater_attacks(state, {2: 1})
    rng = random.Random(0)
    before = rng.getstate()

    assert chess_ray_check(
        state, 3, 5, hidden_target=papik.hidden_target_id
    ) is CheckResult.HONEST
    assert kramnik_check(
        state, 4, 5, rng, hidden_target=papik.hidden_target_id
    ) is CheckResult.HONEST
    assert rng.getstate() == before

    outcome = resolve_morning(state, attacks)

    assert outcome.killed == frozenset()
    assert state.players[1].alive


def test_chess_ray_killed_same_night_still_checks():
    state = GameState.from_roles(
        {1: roles.CHESS_RAY, 2: roles.CHEATER, 3: roles.HONEST}
    )
    attacks = collect_cheater_attacks(state, {2: 1})

    assert chess_ray_check(state, 1, 3) is CheckResult.HONEST

    outcome = resolve_morning(state, attacks)

    assert outcome.killed == frozenset({1})
    assert not state.players[1].alive
    assert state.players[3].alive


def test_kramnik_killed_same_night_still_checks():
    state = GameState.from_roles(
        {1: roles.KRAMNIK, 2: roles.CHEATER, 3: roles.JOSEPH}
    )
    attacks = collect_cheater_attacks(state, {2: 1})
    rng = random.Random(0)
    before = rng.getstate()

    assert kramnik_check(state, 1, 3, rng) is CheckResult.CHEATER
    assert rng.getstate() == before

    outcome = resolve_morning(state, attacks)

    assert outcome.killed == frozenset({1})
    assert not state.players[1].alive
    assert state.players[3].alive


def test_chess_ray_rejects_dead_target():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.HONEST})
    state.players[2].alive = False

    with pytest.raises(PlayerEliminatedError):
        chess_ray_check(state, 1, 2)


def test_kramnik_rejects_dead_target():
    state = GameState.from_roles({1: roles.KRAMNIK, 2: roles.HONEST})
    state.players[2].alive = False

    with pytest.raises(PlayerEliminatedError):
        kramnik_check(state, 1, 2, random.Random(0))


def test_checks_reject_unknown_target():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.KRAMNIK, 3: roles.HONEST})

    with pytest.raises(PlayerNotFoundError):
        chess_ray_check(state, 1, 999)
    with pytest.raises(PlayerNotFoundError):
        kramnik_check(state, 2, 999, random.Random(0))


def test_checks_reject_dead_checker():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.KRAMNIK, 3: roles.HONEST})
    state.players[1].alive = False
    state.players[2].alive = False

    with pytest.raises(PlayerEliminatedError):
        chess_ray_check(state, 1, 3)
    with pytest.raises(PlayerEliminatedError):
        kramnik_check(state, 2, 3, random.Random(0))


def test_checks_require_own_role():
    state = GameState.from_roles({1: roles.CHESS_RAY, 2: roles.KRAMNIK, 3: roles.HONEST})

    with pytest.raises(InvalidRoleError):
        chess_ray_check(state, 2, 3)
    with pytest.raises(InvalidRoleError):
        kramnik_check(state, 1, 3, random.Random(0))


def test_vandal_target_cannot_be_checked_before_morning():
    state = GameState.from_roles(
        {1: roles.VANDAL, 2: roles.CHESS_RAY, 3: roles.KRAMNIK, 4: roles.HONEST}
    )
    vandal_attack(state, 1, 4)
    assert state.players[4].alive

    with pytest.raises(PlayerEliminatedError):
        chess_ray_check(state, 2, 4)
    with pytest.raises(PlayerEliminatedError):
        kramnik_check(state, 3, 4, random.Random(0))
