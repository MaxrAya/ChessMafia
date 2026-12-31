"""Реестр ролей: идентификаторы, эмодзи, стороны и пороги появления."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Side(str, Enum):
    CIVILIANS = "civilians"
    CHEATERS = "cheaters"
    VANDAL = "vandal"
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    emoji: str
    side: Side
    min_players: int | None = None


HONEST = "honest"
LOVER = "lover"
POLEMIC = "polemic"
CHESS_RAY = "chess_ray"
KRAMNIK = "kramnik"
PAPIK = "papik"
JOSEPH = "joseph"
CHEATER = "cheater"
VANDAL = "vandal"
PROGRAMMER = "programmer"
RECRUITER = "recruiter"
PROVOCATOR = "provocator"

ROLES: dict[str, Role] = {
    HONEST: Role(HONEST, "Честный игрок", "👤", Side.CIVILIANS),
    LOVER: Role(LOVER, "Любитель", "❤️", Side.CIVILIANS),
    POLEMIC: Role(POLEMIC, "Полемик", "🛡️", Side.CIVILIANS, min_players=4),
    CHESS_RAY: Role(CHESS_RAY, "Chess-Ray", "📈", Side.CIVILIANS, min_players=6),
    KRAMNIK: Role(KRAMNIK, "Крамник", "📝", Side.CIVILIANS, min_players=9),
    PAPIK: Role(PAPIK, "Папик", "👸", Side.CHEATERS, min_players=12),
    JOSEPH: Role(JOSEPH, "Йозеф Тахер", "👺", Side.CHEATERS, min_players=4),
    CHEATER: Role(CHEATER, "Читер", "🤖", Side.CHEATERS),
    VANDAL: Role(VANDAL, "Вандал", "🗡️", Side.VANDAL, min_players=15),
    PROGRAMMER: Role(PROGRAMMER, "Программист", "💻", Side.CIVILIANS, min_players=18),
    RECRUITER: Role(RECRUITER, "Вербовщик", "🐍", Side.CHEATERS, min_players=21),
    PROVOCATOR: Role(PROVOCATOR, "Провокатор", "🎭", Side.NEUTRAL, min_players=13),
}


def get_role(role_id: str) -> Role:
    return ROLES[role_id]
