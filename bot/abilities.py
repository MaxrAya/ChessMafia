"""Ночные способности: чистая игровая логика без Telegram и БД."""
from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass, field

from bot import roles
from bot.roles import Side


class AbilityError(Exception):
    """Ошибка ночного действия."""


class PlayerNotFoundError(AbilityError):
    pass


class PlayerEliminatedError(AbilityError):
    pass


class InvalidRoleError(AbilityError):
    pass


class InvalidTargetError(AbilityError):
    pass


# Эти роли не могут выбирать себя целью (открытый вопрос 3 закрыт).
# Йозеф — на стороне читеров: самовыбор ему тоже запрещён.
SELF_TARGET_FORBIDDEN = frozenset(
    {roles.PAPIK, roles.CHEATER, roles.VANDAL, roles.JOSEPH,
     roles.PROGRAMMER, roles.RECRUITER}
)

# Ночное голосование стороны читеров: Йозеф Тахер и обычные Читеры.
# Папик и Вербовщик не голосуют: у них собственный этап ночи.
CHEATER_SIDE_ROLES = frozenset({roles.CHEATER, roles.JOSEPH})

# Роли, на которых нападение Читеров не действует: своя сторона (включая
# Папика — мафия не убивает мафию) и Вандал. Папик по-прежнему уязвим для
# Вандала: путь Вандала отдельный и этот набор не использует.
ATTACK_IMMUNE_ROLES = frozenset(
    {roles.CHEATER, roles.JOSEPH, roles.VANDAL, roles.PAPIK, roles.RECRUITER}
)

# Вербовщик: кулдаун между успешными вербовками — 3 ночи.
RECRUIT_COOLDOWN_NIGHTS = 3

# RNG для resolve_morning, если вызывающий не передал свой.
_DEFAULT_RNG = random.Random()


@dataclass
class PlayerState:
    user_id: int
    role_id: str
    alive: bool = True

    def __post_init__(self) -> None:
        if self.role_id not in roles.ROLES:
            raise ValueError(f"Неизвестная роль: {self.role_id}")

    @property
    def side(self) -> Side:
        return roles.ROLES[self.role_id].side


@dataclass
class GameState:
    players: dict[int, PlayerState]
    papik_last_target: int | None = None
    polemic_self_protect_used: bool = False
    pending_vandal_target: int | None = None
    cheaters_lost: bool = False
    # Античит-сайт Программиста запущен (гейт для его ночного действия).
    site_launched: bool = False
    # Ночь последней успешной вербовки Вербовщика (кулдаун 3 ночи).
    recruiter_last_night: int | None = None
    # Текущий номер ночи — нужен для кулдауна Вербовщика.
    night_number: int | None = None
    # Броски 50/50 Любителя за текущую ночь: user_id -> выжил.
    # Хранятся в состоянии, чтобы повторный вызов resolve_morning
    # не перебрасывал RNG. В продаже состояние собирается заново каждый день.
    lover_rolls: dict[int, bool] = field(default_factory=dict)

    @classmethod
    def from_roles(cls, role_by_player: Mapping[int, str]) -> GameState:
        return cls(
            players={
                user_id: PlayerState(user_id=user_id, role_id=role_id)
                for user_id, role_id in role_by_player.items()
            }
        )


def get_player(state: GameState, user_id: int) -> PlayerState:
    player = state.players.get(user_id)
    if player is None:
        raise PlayerNotFoundError(f"Игрок {user_id} не найден")
    return player


def require_alive_actor(state: GameState, actor_id: int, role_id: str) -> PlayerState:
    actor = get_player(state, actor_id)
    if actor.role_id != role_id:
        raise InvalidRoleError(
            f"Игрок {actor_id} с ролью {actor.role_id} не может действовать как {role_id}"
        )
    if not actor.alive or state.pending_vandal_target == actor_id:
        raise PlayerEliminatedError(
            f"Игрок {actor_id} выбыл или исключён из ночных действий"
        )
    return actor


def validate_target(
    state: GameState,
    actor_id: int,
    target_id: int,
    *,
    allow_pending_vandal_target: bool = False,
) -> PlayerState:
    actor = get_player(state, actor_id)
    if not actor.alive or state.pending_vandal_target == actor_id:
        raise PlayerEliminatedError(
            f"Игрок {actor_id} выбыл или исключён из ночных действий"
        )
    target = get_player(state, target_id)
    if (
        not target.alive
        or (
            state.pending_vandal_target == target_id
            and not allow_pending_vandal_target
        )
    ):
        raise PlayerEliminatedError(f"Игрок {target_id} уже выбыл или недоступен")
    if actor_id == target_id and actor.role_id in SELF_TARGET_FORBIDDEN:
        raise InvalidTargetError(f"Роль {actor.role_id} не может выбирать себя целью")
    return target


@dataclass(frozen=True)
class VandalAction:
    vandal_id: int
    target_id: int


@dataclass(frozen=True)
class VandalOutcome:
    eliminated_id: int
    joseph_destroyed: bool
    # Заполнено, если цель Вандала оказалась Папиком: Вандал погиб, Папик жив.
    papik_survived_id: int | None = None


def vandal_attack(state: GameState, vandal_id: int, target_id: int) -> VandalAction:
    """Вандал первым выбирает цель; её выбывание применяется утром."""
    require_alive_actor(state, vandal_id, roles.VANDAL)
    if state.pending_vandal_target is not None:
        raise AbilityError("Вандал уже выбрал цель в эту ночь")
    target = validate_target(state, vandal_id, target_id)
    state.pending_vandal_target = target.user_id
    return VandalAction(vandal_id=vandal_id, target_id=target_id)


@dataclass(frozen=True)
class PolemicOutcome:
    polemic_id: int
    saved_id: int


def polemic_protect(state: GameState, polemic_id: int, target_id: int) -> PolemicOutcome:
    """Полемик выбирает игрока, которого спасает от любой ночной атаки в эту ночь.

    Спасение работает и против Вандала: цель Вандала доступна для выбора.
    """
    require_alive_actor(state, polemic_id, roles.POLEMIC)
    target = validate_target(
        state,
        polemic_id,
        target_id,
        allow_pending_vandal_target=True,
    )
    if target.user_id == polemic_id:
        if state.polemic_self_protect_used:
            raise InvalidTargetError("Полемик может защитить себя только один раз за всю игру")
        state.polemic_self_protect_used = True
    return PolemicOutcome(polemic_id=polemic_id, saved_id=target_id)


@dataclass(frozen=True)
class NightAttacks:
    """Собранные визиты Читеров и защита Полемика до обработки утром."""

    cheater_visits: tuple[tuple[int, int], ...]
    polemic_save: PolemicOutcome | None = None


@dataclass(frozen=True)
class MorningOutcome:
    """Итоги ночи, применённые утром."""

    vandal: VandalOutcome | None
    killed: frozenset[int]
    saved: frozenset[int]
    # Кто из Любителей бросал 50/50 в эту ночь (выжил или нет — в state.lover_rolls).
    lover_rolls: frozenset[int]


def collect_cheater_attacks(
    state: GameState,
    visits: Mapping[int, int],
    *,
    polemic_save: PolemicOutcome | None = None,
) -> NightAttacks:
    """Проверяет и собирает визиты Читеров; итоги применяются утром."""
    collected: list[tuple[int, int]] = []
    for cheater_id, target_id in visits.items():
        require_alive_actor(state, cheater_id, roles.CHEATER)
        validate_target(state, cheater_id, target_id)
        collected.append((cheater_id, target_id))

    if polemic_save is not None:
        require_alive_actor(state, polemic_save.polemic_id, roles.POLEMIC)
        # Цель Вандала можно спасать: Полемик лечит ото всех.
        validate_target(
            state,
            polemic_save.polemic_id,
            polemic_save.saved_id,
            allow_pending_vandal_target=True,
        )

    return NightAttacks(cheater_visits=tuple(collected), polemic_save=polemic_save)


def require_alive_cheater_side_actor(state: GameState, actor_id: int) -> PlayerState:
    """Участник стороны читеров (Йозеф или обычный Читер), доступный ночью."""
    actor = get_player(state, actor_id)
    if actor.role_id not in CHEATER_SIDE_ROLES:
        raise InvalidRoleError(
            f"Игрок {actor_id} с ролью {actor.role_id} не относится к стороне читеров"
        )
    if not actor.alive or state.pending_vandal_target == actor_id:
        raise PlayerEliminatedError(
            f"Игрок {actor_id} выбыл или исключён из ночных действий"
        )
    return actor


def collect_cheater_side_attacks(
    state: GameState,
    visits: Mapping[int, int],
    *,
    polemic_save: PolemicOutcome | None = None,
) -> NightAttacks:
    """Собрать ночные визиты стороны читеров: Йозеф и обычные Читеры."""
    collected: list[tuple[int, int]] = []
    for cheater_id, target_id in visits.items():
        require_alive_cheater_side_actor(state, cheater_id)
        validate_target(state, cheater_id, target_id)
        collected.append((cheater_id, target_id))

    if polemic_save is not None:
        require_alive_actor(state, polemic_save.polemic_id, roles.POLEMIC)
        # Цель Вандала можно спасать: Полемик лечит ото всех.
        validate_target(
            state,
            polemic_save.polemic_id,
            polemic_save.saved_id,
            allow_pending_vandal_target=True,
        )

    return NightAttacks(cheater_visits=tuple(collected), polemic_save=polemic_save)


def resolve_morning(
    state: GameState,
    attacks: NightAttacks,
    *,
    rng: random.Random | None = None,
) -> MorningOutcome:
    """Применяет убийства, спасения и выбывания после сбора ночных действий.

    Идемпотентно при повторном утре: уже выбывшие игроки пропускаются,
    броски 50/50 не перебрасываются (результат хранится в state.lover_rolls),
    применённый Вандал повторно не действует (pending_vandal_target очищен).
    Валидация проверяет роли и существование участников, но не живость:
    мёртвый участник означает уже применённый итог.
    """
    for cheater_id, target_id in attacks.cheater_visits:
        actor = get_player(state, cheater_id)
        if actor.role_id not in CHEATER_SIDE_ROLES:
            raise InvalidRoleError(
                f"Игрок {cheater_id} с ролью {actor.role_id} не относится к стороне читеров"
            )
        get_player(state, target_id)
    if attacks.polemic_save is not None:
        polemic = get_player(state, attacks.polemic_save.polemic_id)
        if polemic.role_id != roles.POLEMIC:
            raise InvalidRoleError(
                f"Игрок {attacks.polemic_save.polemic_id} не Полемик"
            )
        get_player(state, attacks.polemic_save.saved_id)

    roll_rng = rng if rng is not None else _DEFAULT_RNG

    saved_id = attacks.polemic_save.saved_id if attacks.polemic_save is not None else None

    killed: set[int] = set()
    saved: set[int] = set()

    vandal_outcome: VandalOutcome | None = None
    if state.pending_vandal_target is not None:
        victim_id = state.pending_vandal_target
        victim = state.players[victim_id]
        if victim_id == saved_id:
            # Полемик лечит ото всех: спасение срывает удар Вандала.
            saved.add(victim_id)
            state.pending_vandal_target = None
        else:
            survived_lover_roll = False
            if victim.role_id == roles.LOVER:
                # Любитель: один бросок 50/50 за ночь против любой атаки.
                survived = state.lover_rolls.get(victim_id)
                if survived is None:
                    survived = roll_rng.random() < 0.5
                    state.lover_rolls[victim_id] = survived
                survived_lover_roll = survived
            if survived_lover_roll:
                # Выжил по броску: атака Вандала не состоялась.
                state.pending_vandal_target = None
            elif victim.role_id == roles.PAPIK:
                # Вандал выбрал Папика: Вандал погибает, Папик остаётся жив.
                vandal = next(
                    player
                    for player in state.players.values()
                    if player.role_id == roles.VANDAL
                )
                vandal.alive = False
                vandal_outcome = VandalOutcome(
                    eliminated_id=vandal.user_id,
                    joseph_destroyed=False,
                    papik_survived_id=victim.user_id,
                )
                state.pending_vandal_target = None
            else:
                victim.alive = False
                joseph_destroyed = victim.role_id == roles.JOSEPH
                if joseph_destroyed:
                    state.cheaters_lost = True
                vandal_outcome = VandalOutcome(
                    eliminated_id=victim_id,
                    joseph_destroyed=joseph_destroyed,
                )
                state.pending_vandal_target = None

    targets = [target_id for _, target_id in attacks.cheater_visits]

    for target_id in targets:
        target = state.players[target_id]
        if not target.alive:
            continue
        if target.role_id in ATTACK_IMMUNE_ROLES:
            continue
        if target_id == saved_id:
            saved.add(target_id)
            continue
        if target.role_id == roles.LOVER:
            # Любитель: один бросок 50/50 за событие, результат хранится в state.
            survived = state.lover_rolls.get(target_id)
            if survived is None:
                survived = roll_rng.random() < 0.5
                state.lover_rolls[target_id] = survived
            if survived:
                continue
        target.alive = False
        killed.add(target_id)

    return MorningOutcome(
        vandal=vandal_outcome,
        killed=frozenset(killed),
        saved=frozenset(saved),
        lover_rolls=frozenset(state.lover_rolls),
    )


@dataclass(frozen=True)
class PapikOutcome:
    target_id: int
    hidden_target_id: int | None


def papik_choose(state: GameState, papik_id: int, target_id: int) -> PapikOutcome:
    """Папик выбирает цель; читер скрывается от проверок этой ночью."""
    require_alive_actor(state, papik_id, roles.PAPIK)
    target = validate_target(state, papik_id, target_id)
    if state.papik_last_target == target_id:
        raise InvalidTargetError("Папик не может выбирать одного игрока две ночи подряд")

    state.papik_last_target = target_id
    hidden = target.side is Side.CHEATERS
    return PapikOutcome(
        target_id=target_id,
        hidden_target_id=target_id if hidden else None,
    )


@dataclass(frozen=True)
class RecruitOutcome:
    recruiter_id: int
    target_id: int


def recruit(state: GameState, recruiter_id: int, target_id: int) -> RecruitOutcome:
    """Вербовщик склоняет мирного: цель немедленно становится читером.

    Нельзя вербовать Вандала, Папика, Йозефа и обычных Читеров — только
    сторону мирных. Кулдаун: после вербовки следующая только через 3 ночи.
    Смена роли применяется вызывающим кодом (это состояние партии в БД).
    """
    require_alive_actor(state, recruiter_id, roles.RECRUITER)
    target = validate_target(state, recruiter_id, target_id)
    if target.side is not Side.CIVILIANS:
        raise InvalidTargetError("Вербовщик может вербовать только мирных игроков")
    if (
        state.night_number is not None
        and state.recruiter_last_night is not None
        and state.night_number - state.recruiter_last_night < RECRUIT_COOLDOWN_NIGHTS
    ):
        raise InvalidTargetError(
            "Вербовка доступна раз в 3 ночи: предыдущая ещё на кулдауне"
        )
    return RecruitOutcome(recruiter_id=recruiter_id, target_id=target_id)
