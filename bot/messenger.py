"""Интерфейс отправки сообщений. Без aiogram и без сети."""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

Button = tuple[str, str]
Keyboard = list[list[Button]]


class Messenger(Protocol):
    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> int | None:
        """Отправить сообщение. None означает, что доставка не удалась."""

    async def send_photo(
        self,
        chat_id: int,
        photo: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        """Отправить картинку с подписью. None означает, что доставка не удалась."""

    async def send_animation(
        self,
        chat_id: int,
        animation: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        """Отправить зацикленную анимацию с подписью."""

    async def bot_has_admin(self, chat_id: int) -> bool:
        """Бот — администратор чата с правом ограничивать участников."""

    async def edit(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> bool:
        """Отредактировать сообщение. False означает, что не удалось."""

    async def restrict(self, chat_id: int, user_id: int, until_date: int) -> bool:
        """Заглушить участника в группе до until_date (unix-время)."""

    async def unrestrict(self, chat_id: int, user_id: int) -> bool:
        """Снять мьют участника в группе."""
