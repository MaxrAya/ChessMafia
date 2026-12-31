"""Настройки бота из переменных окружения."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

REQUIRED_ENV = ("BOT_TOKEN", "OWNER_USER_ID")
DEFAULT_NIGHT_DURATION = 60
DEFAULT_DAY_DURATION = 120


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_user_id: int
    group_chat_id: int | None = None
    night_duration_seconds: int = DEFAULT_NIGHT_DURATION
    day_duration_seconds: int = DEFAULT_DAY_DURATION
    co_owner_user_ids: tuple[int, ...] = ()
    channel_link: str = ""
    official_group_link: str = ""

    @property
    def owner_user_ids(self) -> tuple[int, ...]:
        return (self.owner_user_id, *self.co_owner_user_ids)

    def is_owner(self, user_id: int) -> bool:
        return user_id in self.owner_user_ids


def _int_value(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Переменная {name} должна быть целым числом") from exc


def _int_values(name: str, raw: str) -> list[int]:
    parts = [part for part in raw.replace(",", " ").split() if part]
    if not parts:
        raise RuntimeError(f"Переменная {name} должна быть целым числом")
    return [_int_value(name, part) for part in parts]


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    value = _int_value(name, raw)
    if value <= 0:
        raise RuntimeError(f"Переменная {name} должна быть больше нуля")
    return value


def load_config(env_file: str | None = ".env") -> Config:
    if env_file is not None:
        load_dotenv(env_file)

    missing = [
        name for name in REQUIRED_ENV if not os.getenv(name, "").strip()
    ]
    if missing:
        raise RuntimeError("Не заданы переменные окружения: " + ", ".join(missing))

    owner_ids = list(
        dict.fromkeys(
            _int_values("OWNER_USER_ID", os.environ["OWNER_USER_ID"])
        )
    )
    raw_group = os.getenv("GROUP_CHAT_ID", "").strip()
    group_chat_id = (
        _int_value("GROUP_CHAT_ID", raw_group) if raw_group else None
    )
    # Ссылки проекта по умолчанию: пустой env не оставляет меню без кнопок.
    channel_link = (
        os.getenv("CHANNEL_LINK", "").strip() or "https://t.me/ChessMafiaOff"
    )
    official_group_link = (
        os.getenv("OFFICIAL_GROUP_LINK", "").strip()
        or "https://t.me/ChessMafiaGroup"
    )
    return Config(
        bot_token=os.environ["BOT_TOKEN"].strip(),
        owner_user_id=owner_ids[0],
        co_owner_user_ids=tuple(owner_ids[1:]),
        group_chat_id=group_chat_id,
        night_duration_seconds=_positive_int(
            "NIGHT_DURATION_SECONDS", DEFAULT_NIGHT_DURATION
        ),
        day_duration_seconds=_positive_int(
            "DAY_DURATION_SECONDS", DEFAULT_DAY_DURATION
        ),
        channel_link=channel_link,
        official_group_link=official_group_link,
    )
