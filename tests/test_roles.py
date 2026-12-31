"""Проверка реестра ролей: состав, стороны, эмодзи, пороги."""
from __future__ import annotations

from bot import roles


def test_registry_has_twelve_roles():
    assert len(roles.ROLES) == 12


def test_sides():
    civilians = {r.id for r in roles.ROLES.values() if r.side is roles.Side.CIVILIANS}
    cheaters = {r.id for r in roles.ROLES.values() if r.side is roles.Side.CHEATERS}
    vandal = {r.id for r in roles.ROLES.values() if r.side is roles.Side.VANDAL}
    neutral = {r.id for r in roles.ROLES.values() if r.side is roles.Side.NEUTRAL}

    assert civilians == {
        roles.HONEST,
        roles.LOVER,
        roles.POLEMIC,
        roles.CHESS_RAY,
        roles.KRAMNIK,
        roles.PROGRAMMER,
    }
    assert cheaters == {
        roles.JOSEPH,
        roles.CHEATER,
        roles.PAPIK,
        roles.RECRUITER,
    }
    assert vandal == {roles.VANDAL}
    assert neutral == {roles.PROVOCATOR}


def test_emojis_are_fixed():
    emojis = {role_id: role.emoji for role_id, role in roles.ROLES.items()}
    assert emojis == {
        roles.HONEST: "👤",
        roles.LOVER: "❤️",
        roles.POLEMIC: "🛡️",
        roles.CHESS_RAY: "📈",
        roles.KRAMNIK: "📝",
        roles.PAPIK: "👸",
        roles.JOSEPH: "👺",
        roles.CHEATER: "🤖",
        roles.VANDAL: "🗡️",
        roles.PROGRAMMER: "💻",
        roles.RECRUITER: "🐍",
        roles.PROVOCATOR: "🎭",
    }


def test_thresholds():
    thresholds = {role_id: role.min_players for role_id, role in roles.ROLES.items()}
    assert thresholds == {
        roles.HONEST: None,
        roles.LOVER: None,
        roles.POLEMIC: 4,
        roles.CHESS_RAY: 6,
        roles.KRAMNIK: 9,
        roles.PAPIK: 12,
        roles.JOSEPH: 4,
        roles.CHEATER: None,
        roles.VANDAL: 15,
        roles.PROGRAMMER: 18,
        roles.RECRUITER: 21,
        roles.PROVOCATOR: 13,
    }
