"""Точка входа: запуск бота через long polling."""
from __future__ import annotations

import asyncio
import logging
import random

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeDefault,
)

from bot.config import Config, load_config
from bot.db import DB_PATH, connect, init_db
from bot.handlers import router
from bot.runtime import GameRuntime
from bot.telegram_messenger import TelegramMessenger

logger = logging.getLogger(__name__)


async def run(config: Config) -> None:
    init_db(DB_PATH)
    conn = connect(DB_PATH)
    bot = Bot(token=config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    # Команды подсказываются в поле ввода: ЛС и группы отдельными скоупами.
    commands_private = [
        BotCommand(command="start", description="Меню и правила"),
        BotCommand(command="rules", description="Правила и роли"),
    ]
    commands_group = [
        BotCommand(command="newroom", description="Создать комнату"),
        BotCommand(command="status", description="Статус партии"),
    ]
    await bot.set_my_commands(commands_private, scope=BotCommandScopeDefault())
    await bot.set_my_commands(commands_group, scope=BotCommandScopeAllGroupChats())
    runtime = GameRuntime(
        conn,
        config,
        TelegramMessenger(bot),
        rng=random.Random(),
    )
    dp = Dispatcher()
    dp["conn"] = conn
    dp["config"] = config
    dp["runtime"] = runtime
    dp.include_router(router)
    try:
        await runtime.recover()
        await dp.start_polling(bot)
    finally:
        await runtime.shutdown()
        conn.close()
        await bot.session.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    try:
        config = load_config()
    except RuntimeError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        raise SystemExit(1) from None
    asyncio.run(run(config))


if __name__ == "__main__":
    main()
