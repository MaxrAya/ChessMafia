"""Glicko-2 рейтинг (стандарт Lichess) и эффективность партии S. Без Telegram.

Требования владельца (скриншты 30.12.2026):
- R0 = 1500, RD0 = 350, sigma0 = 0.06, tau = 0.5; при RD > 110 показываем «?».
- Виртуальные оппоненты — все участники враждебных фракций этой партии.
- E = 1 / (1 + exp(-g(phi_j) * (mu + dmu_role - mu_j))): dmu_role
  применяется к собственному рейтингу игрока.
- Пять шагов пересчёта, Illinois-волатильность на базе phi^2
  (валидировано на эталонном пакете glicko2 2.1.0: 1500/200/0.06 против
  [(1400,30),(1550,100),(1700,300)] даёт 1464.05 / 151.52 / 0.06).
- Защита: сторона победила (S >= 0.895) — минимальный профит +1 пункт.
- Вход в рейтинг: 5 побед в обычных (нерейтинговых) партиях.
"""
from __future__ import annotations

import math
from collections import Counter

from bot import db, roles
from bot.roles import Side

# --- Константы Glicko-2 ------------------------------------------------------
SCALE = 173.7178
RATING_START = 1500
RD_START = 350
SIGMA_START = 0.06
TAU = 0.5
RD_DISPLAY_MAX = 110       # больше — в интерфейсе показываем «?».
UNRATED_WINS_REQUIRED = 5  # побед без рейтинга до входа в рейтинг.
PROTECTION_MIN_GAIN = 1.0  # победа не может дать меньше +1.

# --- Таблица P_base (Ч:М:Н = мирные:читеры:вандал) ---------------------------
# Перенос со скринштов владельца. На 4–14 игроков Вандала нет.
P_BASE_EXACT: dict[int, tuple[float, float, float]] = {
    4: (0.40, 0.60, 0.00),
    5: (0.55, 0.45, 0.00),
    6: (0.65, 0.35, 0.00),
    7: (0.45, 0.55, 0.00),
    8: (0.49, 0.51, 0.00),
    9: (0.57, 0.43, 0.00),
    10: (0.44, 0.56, 0.00),
    11: (0.51, 0.49, 0.00),
    12: (0.43, 0.57, 0.00),
    13: (0.49, 0.51, 0.00),
    14: (0.41, 0.59, 0.00),
    15: (0.38, 0.52, 0.10),
}
# 16–30 (утверждено): мирные 0.34–0.46 с понижением и осцилляцией,
# Вандал 0.10, читеры — остаток до 1.0.
CIVILIAN_P_16_30 = (
    0.46, 0.43, 0.45, 0.42, 0.44, 0.41, 0.43, 0.40,
    0.42, 0.39, 0.41, 0.38, 0.40, 0.36, 0.34,
)
VANDAL_P_16_30 = 0.10

# --- Эффективность S: база + личные бонусы -----------------------------------
SCORE_WIN = 0.895
SCORE_LOSS = 0.000
# Кому принадлежит бонус (по финальной роли игрока).
BONUS_OWNERS: dict[str, frozenset[str]] = {
    "vote_cheater": frozenset({roles.HONEST}),
    "chess_ray_find": frozenset({roles.CHESS_RAY}),
    "kramnik_find": frozenset({roles.KRAMNIK}),
    "polemic_save": frozenset({roles.POLEMIC}),
    "cheater_kill": frozenset({roles.CHEATER, roles.JOSEPH}),
    "papik_hide": frozenset({roles.PAPIK}),
    "vandal_kill": frozenset({roles.VANDAL}),
    "site_launch": frozenset({roles.PROGRAMMER}),
    "recruit": frozenset({roles.RECRUITER}),
}
BONUS_VALUES: dict[str, float] = {
    "vote_cheater": 0.015,   # честный: финальный голос против читерской семьи.
    "chess_ray_find": 0.030, # Chess-Ray: найден читер.
    "kramnik_find": 0.040,   # Крамник: найден настоящий читер (не 50/50).
    "polemic_save": 0.030,   # Полемик: спасение ночью.
    "cheater_kill": 0.020,   # Читер/Йозеф: успешное ночное убийство.
    "papik_hide": 0.050,     # Папик: успешная маскировка читера.
    "vandal_kill": 0.035,    # Вандал: успешное ночное убийство.
    "site_launch": 0.065,    # Программист: запуск античит-сайта.
    "recruit": 0.050,        # Вербовщик: успешная вербовка.
}
BONUS_CAPS: dict[str, int] = {"vote_cheater": 3}
# Кого считает «читерской семьёй» бонус за финальный голос.
VOTE_BONUS_TARGETS = frozenset(
    {roles.CHEATER, roles.JOSEPH, roles.PAPIK, roles.VANDAL}
)


# --- Таблицы вероятностей и смещение фракции ---------------------------------

def p_base(player_count: int) -> tuple[float, float, float]:
    """Вероятности сторон (мирные, читеры, Вандал) по числу участников."""
    if player_count < 4:
        raise ValueError("P_base определён от 4 участников")
    if player_count in P_BASE_EXACT:
        return P_BASE_EXACT[player_count]
    # 16 и выше: утверждённый коридор, выше 30 партии не собираются.
    civ = CIVILIAN_P_16_30[min(player_count, 30) - 16]
    return (civ, round(1.0 - civ - VANDAL_P_16_30, 2), VANDAL_P_16_30)


def delta_mu(side: Side, player_count: int) -> float:
    """Смещение ожидания игрока своей фракции: ln(P / (1 - P))."""
    if side is Side.NEUTRAL:
        # Нейтральная роль (Провокатор): фракционного смещения нет.
        return 0.0
    if player_count < 4:
        # Таблица P_base определена от 4 участников; меньше партии не бывают.
        return 0.0
    civ, cheater, vandal = p_base(player_count)
    p = {Side.CIVILIANS: civ, Side.CHEATERS: cheater, Side.VANDAL: vandal}[side]
    if not 0.0 < p < 1.0:
        return 0.0
    return math.log(p / (1.0 - p))


# --- Ядро Glicko-2 ------------------------------------------------------------

def g(phi: float) -> float:
    return 1.0 / math.sqrt(1.0 + 3.0 * phi * phi / (math.pi**2))


def expected(mu: float, opp_mu: float, opp_phi: float, dmu: float) -> float:
    """E = 1 / (1 + exp(-g(phi_j) * (mu + dmu - mu_j)))."""
    return 1.0 / (1.0 + math.exp(-g(opp_phi) * (mu + dmu - opp_mu)))


def glicko_update(
    rating: float,
    rd: float,
    sigma: float,
    opponents: list[tuple[float, float]],
    scores: list[float],
    dmu: float,
) -> tuple[float, float, float]:
    """Один пересчёт Glicko-2. opponents: [(рейтинг, RD) враждебных участников].

    scores[i] — эффективность S против оппонента i (обычно одинакова).
    Шаги 1–5 из стандарта; волатильность — Illinois-итерация с базой phi^2.
    """
    if not opponents:
        # Нет с кем сравниваться: только рост неопределённости.
        return rating, math.sqrt(rd * rd + sigma * sigma), sigma

    mu = (rating - RATING_START) / SCALE
    phi = rd / SCALE
    opps = [((r - RATING_START) / SCALE, o_rd / SCALE) for r, o_rd in opponents]

    v_inv = 0.0
    delta_sum = 0.0
    for (o_mu, o_phi), score in zip(opps, scores, strict=True):
        e = expected(mu, o_mu, o_phi, dmu)
        g_o = g(o_phi)
        v_inv += g_o * g_o * e * (1.0 - e)
        delta_sum += g_o * (score - e)
    if v_inv <= 0.0:
        return rating, rd, sigma
    v = 1.0 / v_inv
    delta = v * delta_sum

    # Шаг 4: Illinois-итерация волатильности, база — phi^2.
    a = math.log(sigma * sigma)
    A = a
    base = phi * phi

    def f(x: float) -> float:
        ex = math.exp(x)
        num = ex * (delta * delta - base - v - ex)
        denom = 2.0 * (base + v + ex) ** 2
        return (num / denom) - ((x - a) / (TAU * TAU))

    if delta * delta > base + v:
        B = math.log(delta * delta - base - v)
    else:
        k = 1
        while f(a - k * math.sqrt(TAU * TAU)) < 0.0:
            k += 1
        B = a - k * math.sqrt(TAU * TAU)

    eps = 0.000001
    f_a = f(A)
    f_b = f(B)
    while abs(B - A) > eps and f_b - f_a != 0.0:
        c = A + ((A - B) * f_a) / (f_b - f_a)
        f_c = f(c)
        if f_c * f_b <= 0.0:
            A, f_a = B, f_b
        else:
            f_a = f_a / 2.0
        B, f_b = c, f_c
    sigma_new = math.exp(A / 2.0)

    # Шаги 2–3: обновление mu и RD.
    phi_star_sq = phi * phi + sigma_new * sigma_new
    phi_new = 1.0 / math.sqrt(1.0 / phi_star_sq + 1.0 / v)
    mu_new = mu + phi_new * phi_new * delta_sum
    return (
        RATING_START + SCALE * mu_new,
        SCALE * phi_new,
        sigma_new,
    )


# --- Эффективность S ----------------------------------------------------------

def efficiency(
    kind_counts: Counter[str],
    final_role: str,
    *,
    won: bool,
) -> float:
    """S = база победы/поражения + личные бонусы, максимум 1.0."""
    score = SCORE_WIN if won else SCORE_LOSS
    for kind, count in kind_counts.items():
        if final_role not in BONUS_OWNERS.get(kind, frozenset()):
            continue
        cap = BONUS_CAPS.get(kind)
        used = min(count, cap) if cap is not None else count
        score += BONUS_VALUES[kind] * used
    return min(score, 1.0)


def format_rd(rd: float) -> str:
    """RD для интерфейса: «?» пока неопределённость выше порога."""
    if rd > RD_DISPLAY_MAX:
        return "?"
    return str(int(round(rd)))


# --- Применение пересчёта к партии --------------------------------------------

def apply_ratings(conn, game_id: int, winner: str) -> None:
    """Пересчитать Glicko-2 всех участников завершённой партии (обычный «win»).

    Вызывается внутри транзакции завершения партии. До 5 побед без рейтинга
    партия идёт в зачёт unrated_wins и рейтинг не трогается.
    """
    game = db.fetch_game(conn, game_id)
    players = db.fetch_game_players(conn, game_id)
    if game is None or not players or winner is None:
        return

    # Провокатор выполнил цель: добавочный победитель в этой партии.
    provoked = bool(game["provoked"])
    player_count = len(players)
    events = db.fetch_rating_events(conn, game_id)
    per_player: dict[int, Counter[str]] = {}
    for event in events:
        per_player.setdefault(event["user_id"], Counter())[event["kind"]] += 1

    ratings: dict[int, object] = {}
    for row in players:
        stored = db.fetch_rating(conn, row["user_id"])
        if stored is not None:
            ratings[row["user_id"]] = stored

    for row in players:
        user_id = row["user_id"]
        side = roles.ROLES[row["role_id"]].side
        if winner == roles.PROVOCATOR:
            # Провокатор победил один: выиграл только он.
            won = row["role_id"] == roles.PROVOCATOR
        elif row["role_id"] == roles.PROVOCATOR:
            # Нейтраль: победа только при выполненной цели.
            won = provoked
        else:
            won = side.value == winner
        stored = ratings.get(user_id)
        rating = float(stored["rating"]) if stored is not None else float(RATING_START)
        rd = float(stored["rd"]) if stored is not None else float(RD_START)
        sigma = float(stored["sigma"]) if stored is not None else SIGMA_START
        games = int(stored["games"]) if stored is not None else 0
        unrated_wins = int(stored["unrated_wins"]) if stored is not None else 0

        if unrated_wins < UNRATED_WINS_REQUIRED:
            # Ещё не прошёл входные 5 побед: партия нерейтинговая.
            if won:
                unrated_wins += 1
            db.upsert_rating(
                conn,
                user_id,
                rating=rating,
                rd=rd,
                sigma=sigma,
                games=games,
                unrated_wins=unrated_wins,
                username=row["username"],
                name=row["name"],
            )
            continue

        score = efficiency(
            per_player.get(user_id, Counter()),
            row["role_id"],
            won=won,
        )
        opponents = [
            (
                float(ratings[opp["user_id"]]["rating"])
                if opp["user_id"] in ratings
                else float(RATING_START),
                float(ratings[opp["user_id"]]["rd"])
                if opp["user_id"] in ratings
                else float(RD_START),
            )
            for opp in players
            if roles.ROLES[opp["role_id"]].side is not side
            # Нейтральный Провокатор не враждебен никому: в оппоненты
            # он идёт только самому себе.
            and (
                side is Side.NEUTRAL
                or roles.ROLES[opp["role_id"]].side is not Side.NEUTRAL
            )
        ]
        new_rating, new_rd, new_sigma = glicko_update(
            rating,
            rd,
            sigma,
            opponents,
            [score] * len(opponents),
            delta_mu(side, player_count),
        )
        if won and new_rating - rating < PROTECTION_MIN_GAIN:
            # Защита победителя: минимум +1 пункт.
            new_rating = rating + PROTECTION_MIN_GAIN
        db.upsert_rating(
            conn,
            user_id,
            rating=round(new_rating, 2),
            rd=round(new_rd, 2),
            sigma=new_sigma,
            games=games + 1,
            unrated_wins=unrated_wins,
            username=row["username"],
            name=row["name"],
        )
