"""Проверка ночных способностей и подтверждённых взаимодействий."""
from __future__ import annotations

import pytest

from bot import roles
from bot.abilities import (
    AbilityError,
    GameState,
    InvalidRoleError,
    InvalidTargetError,
    NightAttacks,
    PapikOutcome,
    PlayerEliminatedError,
    PlayerNotFoundError,
    PlayerState,
    PolemicOutcome,
    VandalAction,
    VandalOutcome,
    collect_cheater_attacks,
    papik_choose,
    polemic_protect,
    recruit,
    resolve_morning,
    vandal_attack,
)
from bot.roles import Side


def resolve_attacks(state, visits=None, *, polemic_save=None, rng=None):
    attacks = collect_cheater_attacks(
        state,
        {} if visits is None else visits,
        polemic_save=polemic_save,
    )
    return resolve_morning(state, attacks, rng=rng)


class StubRng:
    """RNG с заданными значениями random() и подсчётом вызовов."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)
        self.calls = 0

    def random(self) -> float:
        if not self.values:
            raise AssertionError("RNG вызван чаще, чем ожидалось")
        value = self.values.pop(0)
        self.calls += 1
        return value


def test_state_marks_lover_and_sides():
    state = GameState.from_roles(
        {
            1: roles.LOVER,
            2: roles.HONEST,
            3: roles.CHEATER,
            4: roles.JOSEPH,
            5: roles.VANDAL,
            6: roles.PAPIK,
        }
    )

    assert state.players[1].side is Side.CIVILIANS
    assert not state.lover_rolls
    assert state.players[2].side is Side.CIVILIANS
    assert state.players[3].side is Side.CHEATERS
    assert state.players[4].side is Side.CHEATERS
    assert state.players[5].side is Side.VANDAL
    assert state.players[6].side is Side.CHEATERS
    assert not state.polemic_self_protect_used


def test_unknown_role_rejected():
    with pytest.raises(ValueError, match="Неизвестная роль"):
        PlayerState(1, "unknown")


# --- Вандал -----------------------------------------------------------------


def test_vandal_eliminates_target_in_morning():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.HONEST})

    action = vandal_attack(state, 1, 2)

    assert action == VandalAction(vandal_id=1, target_id=2)
    assert state.pending_vandal_target == 2
    assert state.players[2].alive

    outcome = resolve_attacks(state)

    assert outcome.vandal == VandalOutcome(eliminated_id=2, joseph_destroyed=False)
    assert state.pending_vandal_target is None
    assert not state.players[2].alive
    assert state.players[1].alive
    assert not state.cheaters_lost


def test_vandal_destroying_joseph_means_cheaters_lost():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.JOSEPH, 3: roles.HONEST})

    vandal_attack(state, 1, 2)
    assert not state.cheaters_lost
    assert state.players[2].alive

    outcome = resolve_attacks(state)

    assert outcome.vandal == VandalOutcome(eliminated_id=2, joseph_destroyed=True)
    assert state.cheaters_lost
    assert not state.players[2].alive


def test_vandal_attack_triggers_lover_roll():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.LOVER})

    vandal_attack(state, 1, 2)
    assert state.players[2].alive

    # Бросок 0.49 < 0.5: Любитель выживает, удар Вандала сорван.
    outcome = resolve_attacks(state, rng=StubRng(0.49))

    assert outcome.vandal is None
    assert state.players[2].alive
    assert state.pending_vandal_target is None
    assert state.lover_rolls == {2: True}
    assert outcome.lover_rolls == frozenset({2})

    # Бросок 0.5 >= 0.5: Любитель погибает от удара Вандала.
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.LOVER})
    vandal_attack(state, 1, 2)

    outcome = resolve_attacks(state, rng=StubRng(0.5))

    assert outcome.vandal == VandalOutcome(eliminated_id=2, joseph_destroyed=False)
    assert not state.players[2].alive
    assert state.players[2].role_id == roles.LOVER
    assert state.lover_rolls == {2: False}


def test_vandal_cannot_choose_self():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.HONEST})

    with pytest.raises(InvalidTargetError):
        vandal_attack(state, 1, 1)

    assert state.pending_vandal_target is None
    assert state.players[1].alive
    assert not state.cheaters_lost


def test_vandal_cannot_choose_two_targets_in_one_night():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.HONEST, 3: roles.LOVER})
    vandal_attack(state, 1, 2)

    with pytest.raises(AbilityError):
        vandal_attack(state, 1, 3)

    assert state.pending_vandal_target == 2
    assert state.players[2].alive
    assert state.players[3].alive


def test_vandal_can_act_again_next_night():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.HONEST, 3: roles.LOVER})
    vandal_attack(state, 1, 2)
    resolve_attacks(state, rng=StubRng(0.0))
    assert not state.players[2].alive

    action = vandal_attack(state, 1, 3)

    assert action == VandalAction(vandal_id=1, target_id=3)
    # Бросок 0.5 >= 0.5: Любитель погибает от удара Вандала.
    outcome = resolve_attacks(state, rng=StubRng(0.5))
    assert outcome.vandal == VandalOutcome(eliminated_id=3, joseph_destroyed=False)
    assert not state.players[3].alive


def test_vandal_target_is_excluded_from_later_actions():
    state = GameState.from_roles(
        {
            1: roles.VANDAL,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.PAPIK,
            5: roles.HONEST,
        }
    )
    vandal_attack(state, 1, 5)
    assert state.players[5].alive

    with pytest.raises(PlayerEliminatedError):
        collect_cheater_attacks(state, {2: 5})
    # Полемик лечит ото всех: цель Вандала можно спасать.
    assert polemic_protect(state, 3, 5).saved_id == 5
    with pytest.raises(PlayerEliminatedError):
        papik_choose(state, 4, 5)
    assert state.players[5].alive


def test_vandal_eliminates_cheater_before_cheater_acts():
    state = GameState.from_roles({1: roles.VANDAL, 2: roles.CHEATER, 3: roles.HONEST})
    vandal_attack(state, 1, 2)

    with pytest.raises(PlayerEliminatedError):
        collect_cheater_attacks(state, {2: 3})
    assert state.players[3].alive

    resolve_attacks(state)
    assert not state.players[2].alive
    assert state.players[3].alive


# --- Проверка целей и ролей ------------------------------------------------


def test_unknown_and_eliminated_targets_rejected():
    state = GameState.from_roles(
        {
            1: roles.VANDAL,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.PAPIK,
            5: roles.HONEST,
            6: roles.HONEST,
        }
    )
    state.players[5].alive = False

    with pytest.raises(PlayerNotFoundError):
        vandal_attack(state, 1, 999)
    with pytest.raises(PlayerNotFoundError):
        collect_cheater_attacks(state, {2: 999})
    with pytest.raises(PlayerEliminatedError):
        collect_cheater_attacks(state, {2: 5})
    with pytest.raises(PlayerEliminatedError):
        polemic_protect(state, 3, 5)
    with pytest.raises(PlayerEliminatedError):
        papik_choose(state, 4, 5)
    with pytest.raises(PlayerNotFoundError):
        collect_cheater_attacks(
            state,
            {},
            polemic_save=PolemicOutcome(polemic_id=3, saved_id=999),
        )
    assert state.papik_last_target is None
    assert state.players[6].alive


def test_dead_actor_cannot_act():
    state = GameState.from_roles(
        {
            1: roles.VANDAL,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.PAPIK,
            5: roles.HONEST,
        }
    )
    for actor_id in (1, 2, 3, 4):
        state.players[actor_id].alive = False

    with pytest.raises(PlayerEliminatedError):
        vandal_attack(state, 1, 5)
    with pytest.raises(PlayerEliminatedError):
        collect_cheater_attacks(state, {2: 5})
    with pytest.raises(PlayerEliminatedError):
        polemic_protect(state, 3, 5)
    with pytest.raises(PlayerEliminatedError):
        papik_choose(state, 4, 5)


def test_abilities_require_own_role():
    state = GameState.from_roles(
        {
            1: roles.JOSEPH,
            2: roles.CHEATER,
            3: roles.HONEST,
            4: roles.VANDAL,
        }
    )

    # Йозеф Тахер не получает способность обычного Читера.
    with pytest.raises(InvalidRoleError):
        collect_cheater_attacks(state, {1: 3})
    with pytest.raises(InvalidRoleError):
        vandal_attack(state, 2, 3)
    with pytest.raises(InvalidRoleError):
        polemic_protect(state, 2, 3)
    with pytest.raises(InvalidRoleError):
        papik_choose(state, 2, 3)
    assert state.players[3].alive


@pytest.mark.parametrize(
    ("role_id", "action"),
    [
        (roles.CHEATER, lambda state: collect_cheater_attacks(state, {1: 1})),
        (roles.PAPIK, lambda state: papik_choose(state, 1, 1)),
        (roles.VANDAL, lambda state: vandal_attack(state, 1, 1)),
    ],
    ids=["cheater", "papik", "vandal"],
)
def test_self_target_forbidden(role_id, action):
    state = GameState.from_roles({1: role_id, 2: roles.HONEST})

    with pytest.raises(InvalidTargetError):
        action(state)

    assert state.players[1].alive
    assert state.players[2].alive
    assert state.papik_last_target is None
    assert not state.cheaters_lost


def test_polemic_can_protect_self_once_per_game():
    state = GameState.from_roles(
        {1: roles.POLEMIC, 2: roles.CHEATER, 3: roles.HONEST}
    )
    save = polemic_protect(state, 1, 1)
    assert state.polemic_self_protect_used

    attacks = collect_cheater_attacks(state, {2: 1}, polemic_save=save)
    outcome = resolve_morning(state, attacks)

    assert outcome.saved == frozenset({1})
    assert outcome.killed == frozenset()
    assert state.players[1].alive
    with pytest.raises(InvalidTargetError, match="один раз"):
        polemic_protect(state, 1, 1)


def test_polemic_self_protection_is_spent_when_chosen():
    state = GameState.from_roles({1: roles.POLEMIC, 2: roles.HONEST})

    polemic_protect(state, 1, 1)

    assert state.polemic_self_protect_used
    with pytest.raises(InvalidTargetError, match="один раз"):
        polemic_protect(state, 1, 1)


def test_polemic_protecting_other_does_not_spend_self_protection():
    state = GameState.from_roles(
        {1: roles.POLEMIC, 2: roles.HONEST, 3: roles.CHEATER}
    )

    polemic_protect(state, 1, 2)

    assert not state.polemic_self_protect_used
    assert polemic_protect(state, 1, 1) == PolemicOutcome(polemic_id=1, saved_id=1)
    assert state.polemic_self_protect_used


# --- Читер ------------------------------------------------------------------


def test_cheater_attacks_are_collected_before_morning():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.CHEATER, 3: roles.HONEST, 4: roles.LOVER}
    )
    rng = StubRng(0.49)

    attacks = collect_cheater_attacks(state, {1: 3, 2: 4})

    assert attacks == NightAttacks(
        cheater_visits=((1, 3), (2, 4)),
        polemic_save=None,
    )
    assert state.players[3].alive
    assert state.players[4].alive
    assert state.players[4].role_id == roles.LOVER

    outcome = resolve_morning(state, attacks, rng=rng)

    assert outcome.killed == frozenset({3})
    assert outcome.lover_rolls == frozenset({4})
    assert rng.calls == 1
    assert not state.players[3].alive
    assert state.players[4].alive
    # Дополнительной жизни больше нет: Любитель остаётся Любителем.
    assert state.players[4].role_id == roles.LOVER


@pytest.mark.parametrize(
    "victim_role",
    [
        roles.HONEST,
        roles.POLEMIC,
        roles.CHESS_RAY,
        roles.KRAMNIK,
    ],
)
def test_cheater_kills_civilian(victim_role):
    state = GameState.from_roles({1: roles.CHEATER, 2: victim_role})

    outcome = resolve_attacks(state, {1: 2})

    assert outcome.killed == frozenset({2})
    assert outcome.saved == frozenset()
    assert outcome.lover_rolls == frozenset()
    assert not state.players[2].alive


@pytest.mark.parametrize(
    "target_role", [roles.JOSEPH, roles.CHEATER, roles.VANDAL, roles.PAPIK]
)
def test_cheater_visit_to_non_civilian_has_no_effect(target_role):
    state = GameState.from_roles({1: roles.CHEATER, 2: target_role})

    outcome = resolve_attacks(state, {1: 2})

    assert outcome.killed == frozenset()
    assert outcome.saved == frozenset()
    assert outcome.lover_rolls == frozenset()
    assert state.players[2].alive


def test_multiple_cheaters_kill_different_targets():
    state = GameState.from_roles(
        {
            1: roles.CHEATER,
            2: roles.CHEATER,
            3: roles.HONEST,
            4: roles.POLEMIC,
        }
    )

    outcome = resolve_attacks(state, {1: 3, 2: 4})

    assert outcome.killed == frozenset({3, 4})
    assert not state.players[3].alive
    assert not state.players[4].alive


def test_two_cheaters_on_same_target_kill_once():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.CHEATER, 3: roles.HONEST}
    )

    outcome = resolve_attacks(state, {1: 3, 2: 3})

    assert outcome.killed == frozenset({3})
    assert not state.players[3].alive


# --- Любитель ---------------------------------------------------------------


def test_lover_survives_when_50_50_roll_succeeds():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.LOVER})
    rng = StubRng(0.49)

    outcome = resolve_attacks(state, {1: 2}, rng=rng)

    assert outcome.killed == frozenset()
    assert outcome.lover_rolls == frozenset({2})
    assert rng.calls == 1
    assert state.players[2].alive
    assert state.players[2].role_id == roles.LOVER
    assert state.lover_rolls == {2: True}


def test_lover_dies_when_50_50_roll_fails():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.LOVER})
    rng = StubRng(0.5)

    outcome = resolve_attacks(state, {1: 2}, rng=rng)

    assert outcome.killed == frozenset({2})
    assert outcome.lover_rolls == frozenset({2})
    assert rng.calls == 1
    assert not state.players[2].alive
    assert state.lover_rolls == {2: False}


def test_two_cheaters_on_lover_in_one_night_use_one_roll():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.CHEATER, 3: roles.LOVER}
    )
    rng = StubRng(0.49)

    outcome = resolve_attacks(state, {1: 3, 2: 3}, rng=rng)

    # Один бросок за событие, даже если атакуют двое.
    assert rng.calls == 1
    assert outcome.lover_rolls == frozenset({3})
    assert outcome.killed == frozenset()
    assert state.players[3].alive
    assert state.players[3].role_id == roles.LOVER


def test_lover_roll_is_idempotent_on_repeated_morning():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.LOVER})
    rng = StubRng(0.49)
    attacks = collect_cheater_attacks(state, {1: 2})

    first = resolve_morning(state, attacks, rng=rng)
    snapshot = {uid: player.alive for uid, player in state.players.items()}
    second = resolve_morning(state, attacks, rng=rng)

    assert first.killed == frozenset()
    assert second.killed == frozenset()
    assert second.lover_rolls == first.lover_rolls
    assert {uid: player.alive for uid, player in state.players.items()} == snapshot
    # RNG переброшен не был: второй вызов не трогает random().
    assert rng.calls == 1


def test_lover_saved_by_polemic_does_not_roll():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.POLEMIC, 3: roles.LOVER}
    )
    save = polemic_protect(state, 2, 3)
    rng = StubRng()

    attacks = collect_cheater_attacks(state, {1: 3}, polemic_save=save)
    assert state.players[3].alive

    outcome = resolve_morning(state, attacks, rng=rng)

    # Спасение Полемиком — гарантированное выживание, броска нет.
    assert outcome.saved == frozenset({3})
    assert outcome.killed == frozenset()
    assert outcome.lover_rolls == frozenset()
    assert rng.calls == 0
    assert state.players[3].alive
    assert state.players[3].role_id == roles.LOVER
    assert state.lover_rolls == {}


# --- Полемик и Читер --------------------------------------------------------


def test_polemic_saves_target_from_cheater():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.POLEMIC, 3: roles.HONEST})
    save = polemic_protect(state, 2, 3)

    outcome = resolve_attacks(state, {1: 3}, polemic_save=save)

    assert outcome.saved == frozenset({3})
    assert outcome.killed == frozenset()
    assert outcome.lover_rolls == frozenset()
    assert state.players[3].alive


def test_polemic_saves_target_from_multiple_cheaters():
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.CHEATER, 3: roles.POLEMIC, 4: roles.HONEST}
    )
    save = polemic_protect(state, 3, 4)

    outcome = resolve_attacks(state, {1: 4, 2: 4}, polemic_save=save)

    assert outcome.saved == frozenset({4})
    assert outcome.killed == frozenset()
    assert state.players[4].alive


def test_polemic_saves_only_selected_target():
    state = GameState.from_roles(
        {
            1: roles.CHEATER,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.HONEST,
            5: roles.HONEST,
        }
    )
    save = polemic_protect(state, 3, 4)

    outcome = resolve_attacks(state, {1: 4, 2: 5}, polemic_save=save)

    assert outcome.saved == frozenset({4})
    assert outcome.killed == frozenset({5})
    assert state.players[4].alive
    assert not state.players[5].alive


def test_polemic_saves_lover_without_roll():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.POLEMIC, 3: roles.LOVER})
    save = polemic_protect(state, 2, 3)
    rng = StubRng()

    outcome = resolve_attacks(state, {1: 3}, polemic_save=save, rng=rng)

    assert outcome.saved == frozenset({3})
    assert outcome.killed == frozenset()
    assert outcome.lover_rolls == frozenset()
    assert rng.calls == 0
    assert state.players[3].alive
    assert state.players[3].role_id == roles.LOVER


def test_polemic_saving_other_does_not_block_lover_roll():
    state = GameState.from_roles(
        {
            1: roles.CHEATER,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.LOVER,
            5: roles.HONEST,
        }
    )
    save = polemic_protect(state, 3, 5)
    rng = StubRng(0.49)

    outcome = resolve_attacks(state, {1: 4, 2: 5}, polemic_save=save, rng=rng)

    assert outcome.saved == frozenset({5})
    assert outcome.lover_rolls == frozenset({4})
    assert rng.calls == 1
    assert outcome.killed == frozenset()
    assert state.players[4].alive
    assert state.players[4].role_id == roles.LOVER


def test_polemic_killed_same_night_still_saves_other():
    state = GameState.from_roles(
        {
            1: roles.CHEATER,
            2: roles.CHEATER,
            3: roles.POLEMIC,
            4: roles.HONEST,
        }
    )
    save = polemic_protect(state, 3, 4)

    attacks = collect_cheater_attacks(state, {1: 3, 2: 4}, polemic_save=save)
    assert all(player.alive for player in state.players.values())

    outcome = resolve_morning(state, attacks)

    assert outcome.saved == frozenset({4})
    assert outcome.killed == frozenset({3})
    assert state.players[4].alive
    assert not state.players[3].alive


def test_polemic_attacked_without_saving_visited_target_is_not_blocked():
    state = GameState.from_roles({1: roles.CHEATER, 2: roles.POLEMIC, 3: roles.HONEST})
    save = polemic_protect(state, 2, 3)

    outcome = resolve_attacks(state, {1: 2}, polemic_save=save)

    assert outcome.killed == frozenset({2})
    assert outcome.saved == frozenset()
    assert not state.players[2].alive
    assert state.players[3].alive


def test_polemic_save_outcome_fields():
    state = GameState.from_roles({1: roles.POLEMIC, 2: roles.HONEST})

    save = polemic_protect(state, 1, 2)

    assert save == PolemicOutcome(polemic_id=1, saved_id=2)


# --- Своя сторона под защитой ------------------------------------------------


def test_cheater_attack_cannot_kill_own_side():
    # Мафия не убивает мафию: Папик и Йозеф выживают под нападением Читера.
    state = GameState.from_roles(
        {1: roles.CHEATER, 2: roles.PAPIK, 3: roles.JOSEPH, 4: roles.HONEST}
    )

    against_papik = resolve_attacks(state, {1: 2})
    assert against_papik.killed == frozenset()
    assert state.players[2].alive

    against_joseph = resolve_attacks(state, {1: 3})
    assert against_joseph.killed == frozenset()
    assert state.players[3].alive

    against_honest = resolve_attacks(state, {1: 4})
    assert against_honest.killed == frozenset({4})
    assert not state.players[4].alive


# --- Папик ------------------------------------------------------------------


def test_papik_hides_cheater_and_joseph():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.CHEATER, 3: roles.JOSEPH, 4: roles.HONEST}
    )

    cheater = papik_choose(state, 1, 2)
    joseph = papik_choose(state, 1, 3)

    assert cheater == PapikOutcome(target_id=2, hidden_target_id=2)
    assert joseph == PapikOutcome(target_id=3, hidden_target_id=3)
    assert state.papik_last_target == 3


def test_papik_targeting_non_cheaters_hides_nobody():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.HONEST, 3: roles.LOVER, 4: roles.VANDAL}
    )

    for target_id in (2, 3, 4):
        outcome = papik_choose(state, 1, target_id)
        assert outcome == PapikOutcome(target_id=target_id, hidden_target_id=None)


def test_papik_cannot_choose_same_target_two_nights_in_row():
    state = GameState.from_roles(
        {1: roles.PAPIK, 2: roles.HONEST, 3: roles.CHEATER}
    )
    papik_choose(state, 1, 2)

    with pytest.raises(InvalidTargetError):
        papik_choose(state, 1, 2)
    assert state.papik_last_target == 2

    next_night = papik_choose(state, 1, 3)
    assert next_night.hidden_target_id == 3
    assert state.papik_last_target == 3

    later = papik_choose(state, 1, 2)
    assert later == PapikOutcome(target_id=2, hidden_target_id=None)
    assert state.papik_last_target == 2


def test_papik_invalid_choice_does_not_update_last_target():
    state = GameState.from_roles({1: roles.PAPIK, 2: roles.HONEST})
    papik_choose(state, 1, 2)

    with pytest.raises(PlayerNotFoundError):
        papik_choose(state, 1, 999)

    assert state.papik_last_target == 2


def test_recruit_converts_civilian_and_blocks_cheater_side():
    state = GameState.from_roles(
        {1: roles.RECRUITER, 2: roles.HONEST, 3: roles.CHEATER, 4: roles.VANDAL}
    )
    state.night_number = 1

    outcome = recruit(state, 1, 2)

    assert outcome.recruiter_id == 1
    assert outcome.target_id == 2
    # Читерскую сторону и Вандала вербовать нельзя.
    with pytest.raises(InvalidTargetError):
        recruit(state, 1, 3)
    with pytest.raises(InvalidTargetError):
        recruit(state, 1, 4)
    # Самовыбор запрещён.
    with pytest.raises(InvalidTargetError):
        recruit(state, 1, 1)


def test_recruit_cooldown_is_three_nights():
    state = GameState.from_roles(
        {1: roles.RECRUITER, 2: roles.HONEST, 3: roles.HONEST}
    )
    state.night_number = 1
    recruit(state, 1, 2)
    state.recruiter_last_night = 1

    state.night_number = 2
    with pytest.raises(InvalidTargetError, match="кулдаун"):
        recruit(state, 1, 3)
    state.night_number = 3
    with pytest.raises(InvalidTargetError, match="кулдаун"):
        recruit(state, 1, 3)

    state.night_number = 4
    recruit(state, 1, 3)


def test_recruit_cannot_target_provocator():
    # Провокатор нейтрал, а не мирный: вербовка только мирных.
    state = GameState.from_roles(
        {1: roles.RECRUITER, 2: roles.PROVOCATOR, 3: roles.HONEST}
    )
    state.night_number = 1

    with pytest.raises(InvalidTargetError):
        recruit(state, 1, 2)
    recruit(state, 1, 3)
