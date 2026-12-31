"""Базовая проверка каркаса: конфигурация, БД, тексты, сборка бота."""
from __future__ import annotations

import sqlite3

import pytest
from aiogram import Bot, Dispatcher

from bot import handlers, main
from bot.config import Config, load_config
from bot.db import init_db
from bot.texts import TEXTS, get_text


def test_config_from_env_file(tmp_path, monkeypatch):
    for key in ("BOT_TOKEN", "OWNER_USER_ID", "GROUP_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "BOT_TOKEN=123456:TEST\nOWNER_USER_ID=111\nGROUP_CHAT_ID=-100222\n",
        encoding="utf-8",
    )

    config = load_config(env)

    assert config == Config(
        bot_token="123456:TEST",
        owner_user_id=111,
        channel_link="https://t.me/ChessMafiaOff",
        official_group_link="https://t.me/OfficialChessMafia",
    )
    assert config.is_owner(111)
    assert not config.is_owner(222)


def test_config_accepts_multiple_owners(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("OWNER_USER_ID", "111, 222")
    monkeypatch.setenv("GROUP_CHAT_ID", "-100222")

    config = load_config(None)

    assert config.owner_user_id == 111
    assert config.co_owner_user_ids == (222,)
    assert config.is_owner(111)
    assert config.is_owner(222)
    assert not config.is_owner(333)


def test_legacy_group_chat_id_does_not_limit_groups(monkeypatch):
    for key in ("BOT_TOKEN", "OWNER_USER_ID", "GROUP_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("OWNER_USER_ID", "111")
    monkeypatch.setenv("GROUP_CHAT_ID", "-100222")

    config = load_config(None)

    assert config.group_chat_id is None


def test_config_durations_from_env_and_validation(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("OWNER_USER_ID", "111")
    monkeypatch.setenv("GROUP_CHAT_ID", "-100222")
    monkeypatch.setenv("NIGHT_DURATION_SECONDS", "30")
    monkeypatch.setenv("DAY_DURATION_SECONDS", "90")

    config = load_config(None)
    assert config.night_duration_seconds == 30
    assert config.day_duration_seconds == 90

    monkeypatch.setenv("NIGHT_DURATION_SECONDS", "0")
    with pytest.raises(RuntimeError, match="больше нуля"):
        load_config(None)

    monkeypatch.setenv("NIGHT_DURATION_SECONDS", "abc")
    with pytest.raises(RuntimeError, match="целым числом"):
        load_config(None)


def test_config_missing_env(monkeypatch):
    for key in ("BOT_TOKEN", "OWNER_USER_ID", "GROUP_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        load_config(None)


def test_init_db_creates_tables(tmp_path):
    db_path = tmp_path / "test.db"

    init_db(db_path)

    conn = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"rooms", "players"} <= tables


def test_welcome_text():
    text = get_text("private.welcome")

    assert "Start" in text


def test_lobby_onboarding_variants_explain_join_and_start_steps():
    for text in TEXTS["public.room_created"]:
        assert "Start" in text
        assert "▶️ Вступить" in text
        assert "4–30" in text or "от 4 до 30" in text
        assert "▶️ Запустить" in text
        assert "личку" in text


def test_vote_rules_text_matches_nomination_and_final_flow():
    text = get_text("private.rule_vote")

    assert "переголос" in text
    assert "Последнее слово" in text
    assert "👎 больше, чем 👍" in text
    assert "изменить нельзя" in text


def test_bot_and_router_build_without_network():
    Bot(token="123456:TEST")
    dp = Dispatcher()
    dp.include_router(handlers.router)

    assert handlers.router.name

    # run() не вызывается: сеть и реальный токен не нужны
    assert callable(main.run)


def test_example_env_contains_required_and_timer_keys():
    from pathlib import Path

    example = Path(".env.example").read_text(encoding="utf-8")
    for key in (
        "BOT_TOKEN=",
        "OWNER_USER_ID=",
        "NIGHT_DURATION_SECONDS=60",
        "DAY_DURATION_SECONDS=120",
    ):
        assert key in example
