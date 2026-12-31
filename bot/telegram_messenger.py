"""Отправка сообщений через Telegram. Ошибки доставки не ломают партию."""
from __future__ import annotations

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    ChatPermissions,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from bot.messenger import Keyboard

logger = logging.getLogger(__name__)

# Разрешённые права обычного участника: снимаем мьют призраков полным набором.
_FULL_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
    can_change_info=True,
    can_invite_users=True,
    can_pin_messages=True,
    can_manage_topics=True,
)
_MUTE_PERMISSIONS = ChatPermissions()


def _markup(buttons: Keyboard | None) -> InlineKeyboardMarkup | None:
    if buttons is None:
        return None

    def button_style(data: str) -> str:
        if data.startswith("f:"):
            choice = data.rsplit(":", 1)[-1]
            if choice == "keep":
                return "success"
            if choice == "kick":
                return "danger"
        if data in {"g:join", "r:start", "m:find"} or data.startswith("sup:take:"):
            return "success"
        if (
            data.startswith(("r:end", "r:close"))
            or (data.startswith("r:kickid") and data.endswith(":yes"))
        ):
            return "danger"
        return "primary"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=data,
                    style=button_style(data),
                )
                for label, data in row
            ]
            for row in buttons
        ]
    )


class TelegramMessenger:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> int | None:
        try:
            message = await self.bot.send_message(
                chat_id, text, reply_markup=_markup(buttons)
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось отправить сообщение в чат %s: %s",
                chat_id,
                type(exc).__name__,
            )
            return None
        return message.message_id

    async def send_photo(
        self,
        chat_id: int,
        photo: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        try:
            message = await self.bot.send_photo(
                chat_id, FSInputFile(photo), caption=caption,
                reply_markup=_markup(buttons),
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось отправить картинку в чат %s: %s",
                chat_id,
                type(exc).__name__,
            )
            return None
        return message.message_id

    async def send_animation(
        self,
        chat_id: int,
        animation: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        try:
            message = await self.bot.send_animation(
                chat_id,
                FSInputFile(animation),
                caption=caption,
                reply_markup=_markup(buttons),
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось отправить анимацию в чат %s: %s",
                chat_id,
                type(exc).__name__,
            )
            return None
        return message.message_id

    async def edit(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> bool:
        try:
            await self.bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=_markup(buttons),
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось отредактировать сообщение %s в чате %s: %s",
                message_id,
                chat_id,
                type(exc).__name__,
            )
            return False
        return True

    async def restrict(self, chat_id: int, user_id: int, until_date: int) -> bool:
        try:
            await self.bot.restrict_chat_member(
                chat_id,
                user_id,
                permissions=_MUTE_PERMISSIONS,
                until_date=until_date,
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось заглушить %s в чате %s: %s",
                user_id,
                chat_id,
                type(exc).__name__,
            )
            return False
        return True

    async def unrestrict(self, chat_id: int, user_id: int) -> bool:
        try:
            await self.bot.restrict_chat_member(
                chat_id,
                user_id,
                permissions=_FULL_PERMISSIONS,
            )
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось снять мьют с %s в чате %s: %s",
                user_id,
                chat_id,
                type(exc).__name__,
            )
            return False
        return True

    async def bot_has_admin(self, chat_id: int) -> bool:
        """Проверить, что бот — админ с правом ограничивать участников (мьют призраков)."""
        try:
            member = await self.bot.get_chat_member(chat_id, self.bot.id)
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось проверить права бота в чате %s: %s",
                chat_id,
                type(exc).__name__,
            )
            return False
        if member.status == "creator":
            return True
        if member.status != "administrator":
            return False
        # У тестовых и урезанных моделей поля может не быть: считаем правом.
        return bool(getattr(member, "can_restrict_members", True))
