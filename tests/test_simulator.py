"""Симулятор партий: ≥1000 игр разных размеров без автобаланса.

Играет чистой логикой (distribution + abilities + win + day votes):
распределение случайное, решения игроков случайные, правило побед —
как в продакшене. Падений и незавершённых партий быть не должно.
Статистика пишется в docs/SIMULATION_STATS.md.
"""
from __future__ import annotations

import random
from collections import Counter
from pathlib import Path

from bot import roles
from bot.abilities import GameState, collect_cheater_side_attacks, resolve_morning
from bot.checks import chess_ray_check, kramnik_check
from bot.distribution import distribute_roles
from bot.game import resolve_cheater_votes, resolve_day_votes
from bot.roles import Side
from bot.win import Winner, check_winner

SIZES = [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 16, 18, 20, 24, 30]
GAMES = 1200
MAX_NIGHTS = 60
SEED = 20261226
REPORT_PATH = Path(__file__).resolve().parent.parent / "docs" / "SIMULATION_STATS.md"


class SimulationError(AssertionError):
    """Партия не завершилась или логика нарушена."""


def _alive(state: GameState) -> list[int]:
    return [uid for uid, player in state.players.items() if player.alive]


def _alive_roles(state: GameState) -> list[str]:
    return [p.role_id for p in state.players.values() if p.alive]


def _play_night(state: GameState, rng: random.Random) -> None:
    living = _alive(state)

    # Вандал выбирает цель первой.
    pending_vandal = None
    if state.players and any(p.role_id == roles.VANDAL and p.alive for p in state.players.values()):
        vandal = next(uid for uid in living if state.players[uid].role_id == roles.VANDAL)
        targets = [uid for uid in living if uid != vandal]
        if targets:
            from bot.abilities import vandal_attack

            vandal_attack(state, vandal, rng.choice(targets))
    # Цель Вандала исключена из акторов и целей последующих этапов.
    pending_vandal = state.pending_vandal_target
    available = [uid for uid in living if uid != pending_vandal]

    # Папик скрывает цель (не себя, не повтор прошлой ночи).
    papik = next(
        (uid for uid in available if state.players[uid].role_id == roles.PAPIK), None
    )
    if papik is not None:
        from bot.abilities import papik_choose

        targets = [
            uid
            for uid in available
            if uid != papik and uid != state.papik_last_target
        ]
        if targets:
            papik_choose(state, papik, rng.choice(targets))

    # Голосование стороны читеров: у всех общая цель по большинству.
    cheaters = [
        uid for uid in available if state.players[uid].role_id in {"cheater", "joseph"}
    ]
    visits: dict[int, int] = {}
    if cheaters:
        votes = {
            uid: rng.choice([t for t in available if t != uid]) for uid in cheaters
        }
        target = resolve_cheater_votes(votes, rng)
        if target is not None:
            visits = {uid: target for uid in cheaters if uid != target}

    # Полемик выбирает, кого спасает.
    polemic_save = None
    polemic = next(
        (uid for uid in available if state.players[uid].role_id == roles.POLEMIC), None
    )
    if polemic is not None:
        from bot.abilities import polemic_protect

        targets = [uid for uid in available if uid != polemic]
        if targets:
            polemic_save = polemic_protect(state, polemic, rng.choice(targets))

    # Проверки Chess-Ray и Крамника (на результат не влияют, но тратят RNG).
    for checker_role in (roles.CHESS_RAY, roles.KRAMNIK):
        checker = next(
            (uid for uid in available if state.players[uid].role_id == checker_role),
            None,
        )
        if checker is None:
            continue
        target = rng.choice([uid for uid in available if uid != checker])
        # Маскировка работает, только если Папик скрыл сторону читеров.
        hidden = None
        if (
            state.papik_last_target in living
            and state.players[state.papik_last_target].side is Side.CHEATERS
        ):
            hidden = state.papik_last_target
        if checker_role == roles.CHESS_RAY:
            chess_ray_check(state, checker, target, hidden_target=hidden)
        else:
            kramnik_check(state, checker, target, rng, hidden_target=hidden)

    attacks = collect_cheater_side_attacks(
        state, visits, polemic_save=polemic_save
    )
    resolve_morning(state, attacks, rng=rng)


def _play_day(state: GameState, rng: random.Random) -> None:
    living = _alive(state)
    if len(living) < 2:
        return
    votes = {
        uid: rng.choice([t for t in living if t != uid]) for uid in living
    }
    eliminated, _tie, _empty = resolve_day_votes(votes)
    if eliminated is not None:
        state.players[eliminated].alive = False


def simulate_game(size: int, rng: random.Random) -> tuple[Winner, int]:
    """Сыграть одну партию. Вернуть (победитель, число ночей)."""
    ids = list(range(1, size + 1))
    role_map = distribute_roles(ids, rng)
    state = GameState.from_roles(role_map)

    for night in range(1, MAX_NIGHTS + 1):
        _play_night(state, rng)
        winner = check_winner(_alive_roles(state))
        if winner is not None:
            return winner, night

        _play_day(state, rng)
        winner = check_winner(_alive_roles(state))
        if winner is not None:
            return winner, night

    raise SimulationError(
        f"Партия на {size} игроков не завершилась за {MAX_NIGHTS} ночей: "
        f"живы {_alive_roles(state)}"
    )


def run_simulation(games: int = GAMES, seed: int = SEED) -> dict:
    rng = random.Random(seed)
    winners: Counter[str] = Counter()
    by_size: dict[int, Counter[str]] = {size: Counter() for size in SIZES}
    nights: list[int] = []
    errors: list[str] = []

    for index in range(games):
        size = SIZES[index % len(SIZES)]
        try:
            winner, night = simulate_game(size, rng)
        except Exception as exc:  # noqa: BLE001 - фиксируем любую ошибку симуляции
            errors.append(f"game={index} size={size}: {type(exc).__name__}: {exc}")
            continue
        winners[winner.value] += 1
        by_size[size][winner.value] += 1
        nights.append(night)

    return {
        "games": games,
        "seed": seed,
        "winners": winners,
        "by_size": by_size,
        "nights": nights,
        "errors": errors,
    }


def render_report(result: dict) -> str:
    winners: Counter = result["winners"]
    nights: list[int] = result["nights"]
    finished = sum(winners.values())

    lines = [
        "# Статистика симуляции партий",
        "",
        f"- Партий: {result['games']} (сыграно: {finished}, ошибок: {len(result['errors'])})",
        f"- Seed: `{result['seed']}` (воспроизводимо)",
        f"- Размеры: {', '.join(str(size) for size in SIZES)}",
        "- Автобаланса нет: роли распределяются `distribute_roles` без подкрутки.",
        f"- Длительность: средняя {sum(nights) / len(nights):.1f} ночей, "
        f"минимум {min(nights)}, максимум {max(nights)}",
        "",
        "## Победы по размерам",
        "",
        "| N | Партий | Мирные | Читеры | Вандал |",
        "|---|--------|--------|--------|--------|",
    ]
    for size in SIZES:
        counter = result["by_size"][size]
        total = sum(counter.values())
        lines.append(
            f"| {size} | {total} | {counter[Winner.CIVILIANS.value]} "
            f"| {counter[Winner.CHEATERS.value]} | {counter[Winner.VANDAL.value]} |"
        )

    lines += [
        "",
        "## Итого",
        "",
        "| Победа | Партий | Доля |",
        "|--------|--------|------|",
    ]
    for winner in (Winner.CIVILIANS, Winner.CHEATERS, Winner.VANDAL):
        count = winners[winner.value]
        lines.append(
            f"| {winner.value} | {count} | {count / finished:.1%} |"
        )

    if result["errors"]:
        lines += ["", "## Ошибки", ""]
        lines += [f"- {error}" for error in result["errors"]]

    lines.append("")
    return "\n".join(lines)


def test_simulator_runs_over_1000_games():
    result = run_simulation()

    # Ошибок нет, все партии завершились победой.
    assert result["errors"] == [], result["errors"][:5]
    finished = sum(result["winners"].values())
    assert finished == result["games"]
    assert finished >= 1000

    # Разные размеры представлены, победитель только из трёх.
    assert set(result["by_size"]) == set(SIZES)
    for size, counter in result["by_size"].items():
        assert sum(counter.values()) > 0, f"размер {size} не сыгран"
        assert set(counter) <= {w.value for w in Winner}

    # Длительность в разумных пределах.
    assert min(result["nights"]) >= 1
    assert max(result["nights"]) <= MAX_NIGHTS

    REPORT_PATH.write_text(render_report(result), encoding="utf-8")
