"""Telegram-обработчики. Игровых правил здесь нет."""
from __future__ import annotations

import html
import logging
import sqlite3
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, Filter
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

from bot import db, elo, photos, roles, rooms, support
from bot.config import Config
from bot.game import GameError, day_stage_of, DAY_LAST_WORD
from bot.rooms import (
    AlreadyInRoomError,
    PlayerInAnotherRoomError,
    RoomAlreadyExistsError,
    RoomClosedError,
    RoomError,
    RoomNotFoundError,
)
from bot.runtime import GameRuntime
from bot.texts import ROLE_DESCRIPTIONS, TEXTS, get_text

logger = logging.getLogger(__name__)
GROUP_ONLY = F.chat.type.in_({"group", "supergroup"})
# Папулярность ночного предупреждения: раз в 60 секунд на чат.
NIGHT_WARN_INTERVAL = 60.0
_night_warned: dict[int, float] = {}


async def _answer_event(
    message: Message, key: str, *, reply_markup=None
) -> None:
    """Ответ картинкой с подписью и кнопками; нет файла — обычное сообщение."""
    text = get_text(key)
    animation = photos.animation_for(key)
    if animation is not None:
        try:
            await message.answer_animation(
                FSInputFile(animation), caption=text, reply_markup=reply_markup
            )
            return
        except TelegramAPIError:
            logger.warning(
                "Не удалось отправить анимацию %s в чат %s",
                key,
                message.chat.id,
            )
    path = photos.photo_for(key)
    if path is not None:
        try:
            await message.answer_photo(
                FSInputFile(path), caption=text, reply_markup=reply_markup
            )
            return
        except TelegramAPIError:
            logger.warning(
                "Не удалось отправить картинку %s в чат %s",
                key,
                message.chat.id,
            )
    await _safe_answer(message, text, reply_markup=reply_markup)


async def _delete_quiet(message: Message) -> None:
    """Удалить старое сообщение меню; сбой удаления не ломает обработку."""
    try:
        await message.delete()
    except TelegramAPIError:
        logger.warning(
            "Не удалось удалить сообщение %s в чате %s",
            message.message_id,
            message.chat.id,
        )


def _mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def _member_label(member: rooms.Member) -> str:
    if member.username:
        return f"@{member.username}"
    if member.name:
        return member.name
    return str(member.user_id)


def _room_error_text(exc: rooms.RoomError) -> str:
    """Игрокочитаемый текст вместо внутренних сообщений RoomError."""
    if isinstance(exc, rooms.RoomNotFoundError):
        return get_text("public.room_not_found")
    if isinstance(exc, rooms.RoomClosedError):
        return get_text("public.room_closed_error")
    if isinstance(exc, rooms.AlreadyInRoomError):
        return get_text("public.join_already")
    if isinstance(exc, rooms.PlayerInAnotherRoomError):
        return get_text("public.join_other_room")
    if isinstance(exc, rooms.RoomFullError):
        return get_text("public.room_full")
    return get_text("public.room_action_failed")


def _room_title(room: rooms.Room) -> str:
    return room.title or f"Комната #{room.id}"


def _no_open_room_text(conn: sqlite3.Connection, chat_id: int) -> str:
    latest = rooms.find_latest_room(conn, chat_id)
    if latest is not None and latest.status == rooms.STATUS_CLOSED:
        return get_text("public.room_closed_error")
    return get_text("public.room_not_found")


async def _safe_answer(
    message: Message, text: str, reply_markup=None
) -> None:
    try:
        await message.answer(text, reply_markup=reply_markup)
    except TelegramAPIError:
        logger.warning("Не удалось ответить в чат %s", message.chat.id)


async def _safe_callback_answer(
    callback: CallbackQuery, text: str = "", *, alert: bool = False
) -> None:
    try:
        await callback.answer(text or None, show_alert=alert)
    except TelegramAPIError:
        logger.warning("Не удалось ответить на нажатие кнопки")


async def _notify_player(message: Message, user: User) -> None:
    """Личное уведомление о вступлении. Если ЛС не открыт — зовём в группе."""
    try:
        await message.bot.send_message(chat_id=user.id, text=get_text("private.room_joined"))
    except TelegramAPIError:
        name = user.full_name or user.username or str(user.id)
        await _safe_answer(
            message,
            f"{_mention(user.id, name)} {get_text('public.dm_required')}",
        )


async def _can_manage(message: Message, config: Config) -> bool:
    """Владелец бота или администратор этой группы."""
    user = message.from_user
    if user is None:
        return False
    if config.is_owner(user.id):
        return True
    try:
        member = await message.bot.get_chat_member(message.chat.id, user.id)
    except TelegramAPIError:
        logger.warning(
            "Не удалось проверить права %s в чате %s", user.id, message.chat.id
        )
        return False
    return member.status in ("creator", "administrator")


async def _can_manage_callback(callback: CallbackQuery, config: Config) -> bool:
    user = callback.from_user
    if config.is_owner(user.id):
        return True
    chat = callback.message.chat if callback.message is not None else None
    if chat is None:
        return False
    try:
        member = await callback.bot.get_chat_member(chat.id, user.id)
    except TelegramAPIError:
        return False
    return member.status in ("creator", "administrator")


class NightGuard(Filter):
    """Ночью чат в группе молчит: обычные сообщения без команд получают предупреждение."""

    async def __call__(self, message: Message, conn, config) -> bool:
        if message.from_user is not None and message.from_user.is_bot:
            return False
        text = message.text or message.caption or ""
        if text.startswith("/"):
            return False
        game = db.fetch_active_game_by_chat(conn, message.chat.id)
        return game is not None and game["phase"] == "night"


class SupportAwaiting(Filter):
    """Текст пользователя, когда поддержка ждёт описание обращения."""

    async def __call__(self, message: Message) -> bool:
        if message.from_user is None:
            return False
        text = message.text or ""
        if text.startswith("/"):
            return False
        return support.is_awaiting(message.from_user.id)


def menu_keyboard() -> InlineKeyboardMarkup:
    """Главное меню с быстрым стартом и короткими разделами."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎮 Как начать", callback_data="m:howto", style="success"
                ),
                InlineKeyboardButton(
                    text="📜 Правила и роли", callback_data="m:rules", style="primary"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🎲 Найти игру", callback_data="m:find", style="success"
                ),
                InlineKeyboardButton(
                    text="🏆 Рейтинг", callback_data="m:elo", style="primary"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🛟 Поддержка", callback_data="m:support", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📣 Канал", callback_data="m:channel", style="primary"
                ),
                InlineKeyboardButton(
                    text="👥 Группа", callback_data="m:group", style="primary"
                ),
            ],
        ]
    )


def _howto_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📜 Правила и роли", callback_data="m:rules", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="◀️ В главное меню", callback_data="m:back", style="primary"
                )
            ],
        ]
    )


def _menu_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="◀️ Назад в меню", callback_data="m:back", style="primary"
                )
            ]
        ]
    )


def _main_menu_back_button() -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(
            text="◀️ В главное меню", callback_data="m:back", style="primary"
        )
    ]


def _rules_keyboard() -> InlineKeyboardMarkup:
    """Разделы правил: каждый открывает свой короткий экран."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📖 Как играть", callback_data="m:rule:play", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗳️ Голосование", callback_data="m:rule:vote", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🌙 Ночь и день", callback_data="m:rule:phases", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏆 Как победить", callback_data="m:rule:win", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎭 Роли и стороны", callback_data="m:rule:roles", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="◀️ Назад в меню", callback_data="m:back", style="primary"
                )
            ],
        ]
    )


def _rules_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="◀️ Назад к правилам",
                    callback_data="m:rules",
                    style="primary",
                )
            ]
        ]
    )


def _support_topics_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"{emoji} {label}",
                callback_data=f"sup:topic:{topic_id}",
                style="primary",
            )
        ]
        for topic_id, (emoji, label, _) in support.TOPICS.items()
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=support.OTHER_LABEL,
                callback_data="sup:other",
                style="primary",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🏠 В меню", callback_data="m:back", style="primary"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _support_actions_keyboard(topic_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📝 Новое обращение",
                    callback_data=f"sup:take:{topic_id}",
                    style="success",
                )
            ],
            [
                InlineKeyboardButton(
                    text=support.OTHER_LABEL,
                    callback_data="sup:other",
                    style="primary",
                )
            ],
            [
                InlineKeyboardButton(
                    text="◀️ Назад", callback_data="sup:start", style="primary"
                ),
                InlineKeyboardButton(
                    text="🏠 В меню", callback_data="m:back", style="primary"
                ),
            ],
        ]
    )


def _support_back_keyboard() -> InlineKeyboardMarkup:
    """Экран описания обращения: назад к темам или в главное меню."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="◀️ Назад", callback_data="sup:start", style="primary"
                ),
                InlineKeyboardButton(
                    text="🏠 В меню", callback_data="m:back", style="primary"
                ),
            ]
        ]
    )


async def _menu_edit(
    callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup
) -> None:
    """Показать экран меню: текст редактируется, с картинки — заменой сообщения."""
    message = callback.message
    if message is None:
        return
    if getattr(message, "photo", None):
        # Фото-сообщение не превращается в текст: шлём новое, старое удаляем.
        await _safe_answer(message, text, reply_markup=reply_markup)
        await _delete_quiet(message)
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramAPIError:
        logger.warning(
            "Не удалось обновить меню в чате %s", message.chat.id
        )


def _link_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть", url=url, style="primary")],
            _main_menu_back_button(),
        ]
    )


def _room_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔓 Открыть", callback_data="r:open", style="success"
                ),
                InlineKeyboardButton(
                    text="🔒 Закрыть", callback_data="r:close", style="danger"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="👥 Участники", callback_data="r:members"
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить игрока", callback_data="r:kick", style="danger"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="▶️ Запустить", callback_data="r:start", style="success"
                ),
                InlineKeyboardButton(
                    text="⏹ Завершить", callback_data="r:end", style="danger"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔍 Внешний доступ", callback_data="r:allow"
                )
            ],
            [
                InlineKeyboardButton(
                    text="◀️ Скрыть панель", callback_data="r:hide"
                )
            ],
        ]
    )


def _room_lobby_keyboard() -> InlineKeyboardMarkup:
    """Кнопки на сообщении комнаты: вступить, статус, управление для админа."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ Вступить", callback_data="g:join", style="success"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📊 Статус", callback_data="g:status", style="primary"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ Управление", callback_data="r:panel", style="primary"
                )
            ],
        ]
    )


def _room_panel_hidden_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚙️ Показать панель", callback_data="r:panel"
                )
            ]
        ]
    )


def _roles_text() -> str:
    """Роли по сторонам: короткий список без перегруза."""
    groups = [
        (roles.Side.CIVILIANS, "🤝 Мирные"),
        (roles.Side.CHEATERS, "👺 Читеры"),
        (roles.Side.VANDAL, "🗡️ Вандал"),
        (roles.Side.NEUTRAL, "🎭 Провокатор (нейтрал)"),
    ]
    blocks: list[str] = []
    for side, title in groups:
        lines = [
            f"<b>{role.emoji} {role.name}</b>: {ROLE_DESCRIPTIONS[role_id]}"
            for role_id, role in roles.ROLES.items()
            if role.side is side
        ]
        blocks.append(f"<b>{title}</b>\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def create_router() -> Router:
    router = Router()

    @router.message(CommandStart(), F.chat.type == "private")
    async def cmd_start(message: Message) -> None:
        await _answer_event(message, "private.welcome", reply_markup=menu_keyboard())

    @router.message(CommandStart(), GROUP_ONLY)
    async def cmd_start_in_group(message: Message) -> None:
        await _safe_answer(message, get_text("public.group_start"))

    # Ночью чат в группе молчит: обычные сообщения получают предупреждение.
    @router.message(GROUP_ONLY, NightGuard())
    async def night_silence(message: Message) -> None:
        # Не спамим: одно предупреждение на чат в течение 60 секунд.
        now = time.monotonic()
        last = _night_warned.get(message.chat.id, 0.0)
        if now - last < NIGHT_WARN_INTERVAL:
            return
        _night_warned[message.chat.id] = now
        try:
            await message.reply(get_text("public.night_silence"))
        except TelegramAPIError:
            logger.warning(
                "Не удалось отправить ночное предупреждение в чат %s",
                message.chat.id,
            )

    @router.message(Command("newroom", ignore_case=True), GROUP_ONLY)
    async def cmd_newroom(
        message: Message,
        conn: sqlite3.Connection,
        config: Config,
    ) -> None:
        if not await _can_manage(message, config):
            await _safe_answer(message, get_text("public.manage_denied"))
            return
        try:
            rooms.create_room(conn, message.chat.id)
        except RoomAlreadyExistsError:
            await _safe_answer(
                message,
                get_text("public.room_exists"),
                reply_markup=_room_lobby_keyboard(),
            )
            return
        # Сразу кнопки: вступить, статус и панель для админа.
        await _answer_event(
            message, "public.room_created", reply_markup=_room_lobby_keyboard()
        )

    # Бот только что добавлен в группу — подсказка про /newroom.
    @router.my_chat_member()
    async def on_bot_added(event: ChatMemberUpdated, bot: Bot) -> None:
        if event.new_chat_member.user.id != bot.id:
            return
        if event.new_chat_member.status not in ("member", "administrator"):
            return
        if event.old_chat_member.status in ("member", "administrator", "creator"):
            return  # Повышение или понижение, а не первое добавление.
        try:
            await bot.send_message(event.chat.id, get_text("public.bot_added"))
        except TelegramAPIError:
            logger.warning(
                "Не удалось отправить подсказку в чат %s", event.chat.id
            )

    # --- Кнопки группы: вступить и статус (команды убраны) --------------------

    @router.callback_query(F.data.startswith("g:"))
    async def on_group_button(
        callback: CallbackQuery,
        conn: sqlite3.Connection,
        runtime: GameRuntime | None = None,
    ) -> None:
        if callback.message is None or callback.message.chat.type not in (
            "group",
            "supergroup",
        ):
            await _safe_callback_answer(
                callback, get_text("public.panel_group_only"), alert=True
            )
            return
        data = callback.data or ""
        chat_id = callback.message.chat.id
        user = callback.from_user

        if data == "g:join":
            room = rooms.find_open_room(conn, chat_id)
            if room is None:
                await _safe_callback_answer(
                    callback, _no_open_room_text(conn, chat_id), alert=True
                )
                return
            try:
                rooms.join_room(
                    conn, room.id, user.id, user.username, name=user.full_name
                )
            except RoomError as exc:
                await _safe_callback_answer(
                    callback, _room_error_text(exc), alert=True
                )
                return
            name = user.full_name or user.username or str(user.id)
            count = len(rooms.get_members(conn, room.id))
            await _safe_callback_answer(callback)
            await _safe_answer(
                callback.message,
                get_text("public.join_ok").format(
                    name=_mention(user.id, name), count=count
                ),
            )
            await _notify_player(callback.message, user)
            return

        if data == "g:status":
            if runtime is None:
                text = get_text("public.status_failed")
            else:
                try:
                    text = await runtime.status_text(chat_id)
                except Exception:
                    logger.exception("Ошибка чтения статуса в чате %s", chat_id)
                    text = get_text("public.status_failed")
            await _safe_callback_answer(callback)
            await _safe_answer(callback.message, text)
            return

        if data == "g:again":
            # «Сыграть ещё раз» с итогового сообщения: лобби открывается снова.
            if db.has_active_game_in_chat(conn, chat_id):
                await _safe_callback_answer(
                    callback, get_text("public.game_already_active"), alert=True
                )
                return
            room = rooms.find_open_room(conn, chat_id)
            if room is None:
                room = rooms.find_latest_room(conn, chat_id)
            if room is None:
                await _safe_callback_answer(
                    callback, get_text("public.room_not_found"), alert=True
                )
                return
            if room.status != rooms.STATUS_OPEN:
                db.update_room_status(conn, room.id, rooms.STATUS_OPEN)
            try:
                rooms.join_room(
                    conn, room.id, user.id, user.username, name=user.full_name
                )
            except rooms.AlreadyInRoomError:
                # Участники прошлой партии уже за столом.
                pass
            except RoomError as exc:
                await _safe_callback_answer(
                    callback, _room_error_text(exc), alert=True
                )
                return
            await _safe_callback_answer(callback)
            await _answer_event(
                callback.message,
                "public.room_created",
                reply_markup=_room_lobby_keyboard(),
            )
            await _notify_player(callback.message, user)
            return

        await _safe_callback_answer(
            callback, get_text("public.callback_stale"), alert=True
        )

    def _parse_button_data(data: str | None, prefix: str) -> tuple[int, int, int] | None:
        if not data or not data.startswith(prefix + ":"):
            return None
        parts = data.split(":")
        if len(parts) != 4:
            return None
        try:
            return int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            return None

    def _callback_in_private(callback: CallbackQuery) -> bool:
        return (
            callback.message is not None
            and callback.message.chat.type == "private"
        )

    @router.callback_query(F.data.startswith("a:"))
    async def on_night_action(
        callback: CallbackQuery,
        runtime: GameRuntime,
    ) -> None:
        if not _callback_in_private(callback):
            await _safe_callback_answer(
                callback,
                get_text("private.night_action_dm"),
                alert=True,
            )
            return
        parsed = _parse_button_data(callback.data, "a")
        if parsed is None:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        game_id, night_number, target_id = parsed
        try:
            await runtime.accept_night_action(
                game_id,
                callback.from_user.id,
                target_id,
                night_number=night_number,
            )
        except GameError as exc:
            await _safe_callback_answer(callback, str(exc), alert=True)
        except Exception:
            logger.exception("Ошибка ночного действия в партии %s", game_id)
            await _safe_callback_answer(
                callback,
                get_text("private.night_action_failed"),
                alert=True,
            )
        else:
            await _safe_callback_answer(callback, get_text("private.action_accepted"))

    @router.callback_query(F.data.startswith("v:"))
    async def on_day_vote(
        callback: CallbackQuery,
        runtime: GameRuntime,
    ) -> None:
        if not _callback_in_private(callback):
            await _safe_callback_answer(
                callback,
                get_text("private.vote_dm"),
                alert=True,
            )
            return
        parsed = _parse_button_data(callback.data, "v")
        if parsed is None:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        game_id, day_number, target_id = parsed
        try:
            await runtime.accept_day_vote(
                game_id,
                callback.from_user.id,
                target_id,
                day_number=day_number,
            )
        except GameError as exc:
            await _safe_callback_answer(callback, str(exc), alert=True)
        except Exception:
            logger.exception("Ошибка голосования в партии %s", game_id)
            await _safe_callback_answer(
                callback,
                get_text("private.vote_failed"),
                alert=True,
            )
        else:
            await _safe_callback_answer(callback, get_text("private.vote_accepted"))

    # --- Финальное голосование дня (👍/👎 в группе) --------------------------

    @router.callback_query(F.data.startswith("f:"))
    async def on_final_vote(
        callback: CallbackQuery,
        conn: sqlite3.Connection,
        runtime: GameRuntime,
    ) -> None:
        if callback.message is None or callback.message.chat.type not in (
            "group",
            "supergroup",
        ):
            await _safe_callback_answer(
                callback,
                get_text("private.final_vote_group"),
                alert=True,
            )
            return
        parts = (callback.data or "").split(":")
        if len(parts) != 4:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        try:
            game_id = int(parts[1])
            day_number = int(parts[2])
        except ValueError:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        choice = parts[3]
        if choice not in {"keep", "kick"}:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        game = db.fetch_game(conn, game_id)
        if game is None or game["chat_id"] != callback.message.chat.id:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        try:
            await runtime.accept_final_vote(
                game_id,
                callback.from_user.id,
                choice == "keep",
                day_number=day_number,
            )
        except GameError as exc:
            await _safe_callback_answer(callback, str(exc), alert=True)
        except Exception:
            logger.exception("Ошибка финального голоса в партии %s", game_id)
            await _safe_callback_answer(
                callback,
                get_text("public.final_vote_failed"),
                alert=True,
            )
        else:
            await _safe_callback_answer(
                callback, get_text("private.final_vote_accepted")
            )

    # --- Стартовое меню ------------------------------------------------------

    @router.callback_query(F.data.startswith("m:"))
    async def on_menu(
        callback: CallbackQuery,
        conn: sqlite3.Connection,
        config: Config,
    ) -> None:
        if not _callback_in_private(callback):
            await _safe_callback_answer(
                callback, get_text("private.menu_dm"), alert=True
            )
            return
        data = callback.data or ""
        known = data in (
            "m:howto",
            "m:rules",
            "m:channel",
            "m:group",
            "m:find",
            "m:elo",
            "m:support",
            "m:back",
        ) or data.startswith("m:rule:")
        if known:
            await _safe_callback_answer(callback)
        else:
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
            return
        if data == "m:rules":
            await _menu_edit(
                callback,
                get_text("private.rules_menu"),
                _rules_keyboard(),
            )
            return
        if data == "m:howto":
            await _menu_edit(
                callback,
                get_text("private.howto"),
                _howto_keyboard(),
            )
            return
        if data.startswith("m:rule:"):
            topic = data.split(":", 2)[2]
            if topic == "roles":
                await _menu_edit(
                    callback, _roles_text(), _rules_back_keyboard()
                )
                return
            key = f"private.rule_{topic}"
            if key not in TEXTS:
                await _safe_callback_answer(
                    callback, get_text("public.callback_stale"), alert=True
                )
                return
            await _menu_edit(
                callback,
                get_text(key).format(
                    night=config.night_duration_seconds,
                    day=config.day_duration_seconds,
                ),
                _rules_back_keyboard(),
            )
            return
        if data == "m:back":
            await _menu_edit(callback, get_text("private.welcome"), menu_keyboard())
            return
        if data == "m:support":
            await _safe_callback_answer(callback)
            # Одно сообщение: картинка с подписью и темами, старое меню удаляется.
            await _answer_event(
                callback.message,
                "support.greeting",
                reply_markup=_support_topics_keyboard(),
            )
            await _delete_quiet(callback.message)
            return
        if data in ("m:channel", "m:group"):
            link = (
                config.channel_link
                if data == "m:channel"
                else config.official_group_link
            )
            if link:
                await _menu_edit(
                    callback,
                    f"🔗 {link}",
                    _link_keyboard(link),
                )
            else:
                await _menu_edit(
                    callback,
                    get_text("private.link_pending"),
                    InlineKeyboardMarkup(
                        inline_keyboard=[_main_menu_back_button()]
                    ),
                )
            return
        if data == "m:find":
            await _send_find_rooms(callback, conn)
            return
        if data == "m:elo":
            stored = db.fetch_rating(conn, callback.from_user.id)
            board_rows = db.fetch_rating_board(conn)
            if stored is None or int(stored["games"]) == 0:
                wins = int(stored["unrated_wins"]) if stored is not None else 0
                left = elo.UNRATED_WINS_REQUIRED - wins
                body = (
                    get_text("private.rating_gate").format(left=max(left, 0))
                    + "\n\n"
                    + get_text("private.rating_board_empty")
                )
            else:
                lines = [
                    get_text("private.rating_board_line").format(
                        place=place,
                        name=html.escape(
                            row["username"] or row["name"] or str(row["user_id"])
                        ),
                        rating=round(float(row["rating"])),
                    )
                    for place, row in enumerate(board_rows, start=1)
                ]
                board = (
                    "\n".join(lines)
                    if lines
                    else get_text("private.rating_board_empty")
                )
                body = get_text("private.rating_card").format(
                    rating=round(float(stored["rating"])),
                    rd=elo.format_rd(float(stored["rd"])),
                    games=int(stored["games"]),
                    wins=int(stored["unrated_wins"]),
                    board=board,
                )
            await _menu_edit(callback, body, menu_keyboard())
            return

    # --- Поддержка: темы и обращения ----------------------------------------

    @router.callback_query(F.data.startswith("sup:"))
    async def on_support(callback: CallbackQuery, config: Config) -> None:
        if not _callback_in_private(callback):
            await _safe_callback_answer(
                callback, get_text("private.menu_dm"), alert=True
            )
            return
        data = callback.data or ""
        user_id = callback.from_user.id
        state = support.state_for(user_id)

        if data == "sup:start":
            state.awaiting_topic = None
            await _safe_callback_answer(callback)
            await _answer_event(
                callback.message,
                "support.greeting",
                reply_markup=_support_topics_keyboard(),
            )
            await _delete_quiet(callback.message)
            return

        if data.startswith("sup:topic:"):
            topic_id = data.split(":", 2)[2]
            if topic_id not in support.TOPICS:
                await _safe_callback_answer(
                    callback, get_text("public.callback_stale"), alert=True
                )
                return
            state.awaiting_topic = None
            await _safe_callback_answer(callback)
            _, _, text_key = support.TOPICS[topic_id]
            await _menu_edit(
                callback,
                get_text(text_key).format(
                    night=config.night_duration_seconds,
                    day=config.day_duration_seconds,
                ),
                _support_actions_keyboard(topic_id),
            )
            return

        if data == "sup:other":
            state.awaiting_topic = support.OTHER_TOPIC
            await _safe_callback_answer(callback)
            await _menu_edit(
                callback,
                get_text("support.prompt"),
                _support_back_keyboard(),
            )
            return

        if data.startswith("sup:take:"):
            topic_id = data.split(":", 2)[2]
            if topic_id not in support.TOPICS:
                await _safe_callback_answer(
                    callback, get_text("public.callback_stale"), alert=True
                )
                return
            state.awaiting_topic = topic_id
            await _safe_callback_answer(callback)
            await _menu_edit(
                callback,
                get_text("support.prompt"),
                _support_back_keyboard(),
            )
            return

        await _safe_callback_answer(
            callback, get_text("public.callback_stale"), alert=True
        )

    async def _send_find_rooms(
        callback: CallbackQuery, conn: sqlite3.Connection
    ) -> None:
        joinable = rooms.find_joinable_rooms(conn)
        if not joinable:
            await _menu_edit(
                callback, get_text("private.find_none"), _menu_back_keyboard()
            )
            return
        buttons: list[list[InlineKeyboardButton]] = []
        lines = []
        for room in joinable[:10]:
            title = _room_title(room)
            count = db.fetch_room_member_count(conn, room.id)
            lines.append(f"• {title} — участников: {count}")
            buttons.append(
                [InlineKeyboardButton(text=title, callback_data=f"j:{room.id}")]
            )
        buttons.append(
            [
                InlineKeyboardButton(
                    text="◀️ Назад в меню", callback_data="m:back"
                )
            ]
        )
        await _menu_edit(
            callback,
            get_text("private.find_rooms").format(rooms="\n".join(lines)),
            InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.callback_query(F.data.startswith("j:"))
    async def on_find_join(
        callback: CallbackQuery,
        conn: sqlite3.Connection,
    ) -> None:
        if not _callback_in_private(callback):
            await _safe_callback_answer(
                callback, get_text("private.find_join_dm"),
                alert=True,
            )
            return
        try:
            room_id = int((callback.data or "").split(":")[1])
        except (IndexError, ValueError):
            await _safe_callback_answer(
                callback, get_text("public.find_room_missing"), alert=True
            )
            return
        try:
            room = rooms.get_room(conn, room_id)
        except RoomNotFoundError:
            await _safe_callback_answer(
                callback, get_text("public.find_room_missing"), alert=True
            )
            return
        if room.status != rooms.STATUS_OPEN or not db.get_allow_external(
            conn, room.chat_id
        ):
            await _safe_callback_answer(
                callback, get_text("public.room_closed_external"), alert=True
            )
            return
        user = callback.from_user
        try:
            rooms.join_room(conn, room_id, user.id, user.username, name=user.full_name)
        except AlreadyInRoomError:
            await _safe_callback_answer(
                callback, get_text("public.join_already"), alert=True
            )
            return
        except PlayerInAnotherRoomError:
            await _safe_callback_answer(
                callback, get_text("public.join_other_room"), alert=True
            )
            return
        except RoomClosedError:
            await _safe_callback_answer(
                callback, get_text("public.room_closed_error"), alert=True
            )
            return
        await _safe_callback_answer(callback, get_text("private.find_seat"))
        await callback.message.answer(
            get_text("private.find_joined").format(title=_room_title(room))
        )
        name = user.full_name or user.username or str(user.id)
        count = len(rooms.get_members(conn, room_id))
        try:
            await callback.bot.send_message(
                room.chat_id,
                get_text("public.join_ok").format(
                    name=_mention(user.id, name), count=count
                ),
            )
        except TelegramAPIError:
            logger.warning("Не удалось объявить о вступлении в чат %s", room.chat_id)

    # --- Панель управления комнатой -----------------------------------------

    @router.callback_query(F.data.startswith("r:"))
    async def on_room_control(
        callback: CallbackQuery,
        conn: sqlite3.Connection,
        config: Config,
        runtime: GameRuntime | None = None,
    ) -> None:
        if callback.message is None or callback.message.chat.type not in (
            "group",
            "supergroup",
        ):
            await _safe_callback_answer(
                callback, get_text("public.panel_group_only"), alert=True
            )
            return
        if not await _can_manage_callback(callback, config):
            await _safe_callback_answer(
                callback, get_text("public.manage_denied"), alert=True
            )
            return
        chat_id = callback.message.chat.id
        data = callback.data or ""
        try:
            if data == "r:panel":
                await _safe_callback_answer(callback)
                await callback.message.answer(
                    get_text("public.room_panel"),
                    reply_markup=_room_panel_keyboard(),
                )
                return
            if data == "r:hide":
                await _safe_callback_answer(callback)
                try:
                    await callback.message.edit_text(
                        get_text("public.room_panel_hidden"),
                        reply_markup=_room_panel_hidden_keyboard(),
                    )
                except TelegramAPIError:
                    logger.warning(
                        "Не удалось скрыть панель в чате %s", chat_id
                    )
                return
            if data == "r:allow":
                enabled = not db.get_allow_external(conn, chat_id)
                db.set_allow_external(conn, chat_id, enabled)
                key = "public.allowjoin_on" if enabled else "public.allowjoin_off"
                await _safe_callback_answer(callback, get_text(key))
                return
            if data == "r:open":
                room = rooms.find_latest_room(conn, chat_id)
                if room is None:
                    await _safe_callback_answer(
                        callback, get_text("public.room_not_found"), alert=True
                    )
                    return
                db.update_room_status(conn, room.id, rooms.STATUS_OPEN)
                await _safe_callback_answer(
                    callback, get_text("public.room_opened")
                )
                return
            if data == "r:close":
                room = rooms.find_open_room(conn, chat_id)
                if room is None:
                    await _safe_callback_answer(
                        callback, _no_open_room_text(conn, chat_id), alert=True
                    )
                    return
                rooms.close_room(conn, room.id)
                await _safe_callback_answer(
                    callback, get_text("public.room_closed")
                )
                return
            if data == "r:members":
                room = rooms.find_open_room(conn, chat_id)
                if room is None:
                    await _safe_callback_answer(
                        callback, _no_open_room_text(conn, chat_id), alert=True
                    )
                    return
                members = rooms.get_members(conn, room.id)
                if not members:
                    text = get_text("public.members_empty")
                else:
                    names = ", ".join(
                        html.escape(_member_label(member)) for member in members
                    )
                    text = get_text("public.members_list").format(
                        count=len(members), names=names
                    )
                await _safe_callback_answer(callback)
                await _safe_answer(callback.message, text)
                try:
                    rooms.check_min_players(conn, room.id)
                except rooms.NotEnoughPlayersError:
                    await _safe_answer(
                        callback.message,
                        get_text("public.not_enough_players").format(
                            count=len(members),
                            min=rooms.MIN_PLAYERS,
                        ),
                    )
                return
            if data == "r:kick":
                room = rooms.find_open_room(conn, chat_id)
                members = (
                    rooms.get_members(conn, room.id) if room is not None else []
                )
                if not members:
                    await _safe_callback_answer(
                        callback, get_text("public.room_no_members"), alert=True
                    )
                    return
                buttons = [
                    [
                        InlineKeyboardButton(
                            text=_member_label(member),
                            callback_data=f"r:kickid:{member.user_id}",
                        )
                    ]
                    for member in members
                ]
                await _safe_callback_answer(callback)
                await callback.message.answer(
                    get_text("public.room_kick_pick"),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                )
                return
            if data.startswith("r:kickid:"):
                parts = data.split(":")
                user_id = int(parts[2])
                room = rooms.find_open_room(conn, chat_id)
                if room is None:
                    await _safe_callback_answer(
                        callback, get_text("public.room_not_found"), alert=True
                    )
                    return
                members = rooms.get_members(conn, room.id)
                member = next(
                    (m for m in members if m.user_id == user_id), None
                )
                label = _member_label(member) if member else str(user_id)
                if len(parts) < 4 or parts[3] != "yes":
                    # Первое нажатие — только подтверждение, удаление по «Да».
                    await _safe_callback_answer(callback)
                    await callback.message.answer(
                        get_text("public.kick_confirm").format(
                            name=html.escape(label)
                        ),
                        reply_markup=InlineKeyboardMarkup(
                            inline_keyboard=[
                                [
                                    InlineKeyboardButton(
                                        text="✅ Удалить",
                                        callback_data=f"r:kickid:{user_id}:yes",
                                    ),
                                    InlineKeyboardButton(
                                        text="❌ Отмена",
                                        callback_data="r:cancel",
                                    ),
                                ]
                            ]
                        ),
                    )
                    return
                rooms.remove_member(conn, room.id, user_id)
                await _safe_callback_answer(
                    callback,
                    get_text("public.room_kicked").format(name=label),
                )
                return
            if data == "r:start":
                await _safe_callback_answer(callback)
                if runtime is None:
                    await callback.message.answer(get_text("public.start_failed"))
                    return
                try:
                    await runtime.start_game(chat_id)
                except GameError as exc:
                    await callback.message.answer(str(exc))
                return
            if data == "r:end":
                # Опасное действие: сначала подтверждение, потом завершение.
                await _safe_callback_answer(callback)
                await callback.message.answer(
                    get_text("public.end_confirm"),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="✅ Да, завершить",
                                    callback_data="r:end:yes",
                                ),
                                InlineKeyboardButton(
                                    text="❌ Отмена",
                                    callback_data="r:cancel",
                                ),
                            ]
                        ]
                    ),
                )
                return
            if data == "r:end:yes":
                await _safe_callback_answer(callback)
                if runtime is None:
                    await callback.message.answer(get_text("public.end_failed"))
                    return
                try:
                    await runtime.end_game(chat_id)
                except GameError as exc:
                    await callback.message.answer(str(exc))
                return
            if data == "r:cancel":
                await _safe_callback_answer(callback, get_text("public.cancelled"))
                return
            await _safe_callback_answer(
                callback, get_text("public.room_unknown_button"), alert=True
            )
        except RoomError as exc:
            await _safe_callback_answer(callback, _room_error_text(exc), alert=True)
        except (ValueError, IndexError):
            await _safe_callback_answer(
                callback, get_text("public.callback_stale"), alert=True
            )
        except TelegramAPIError:
            logger.warning("Ошибка панели комнаты в чате %s", chat_id)

    # --- Внешнее присоединение ----------------------------------------------

    # --- Последнее слово кандидата (текст в ЛС) ------------------------------

    # --- Обращение в поддержку: описание после выбора темы -------------------

    @router.message(F.chat.type == "private", SupportAwaiting())
    async def on_support_ticket(
        message: Message,
        config: Config,
        bot: Bot,
    ) -> None:
        user = message.from_user
        state = support.state_for(user.id)
        topic_id = state.awaiting_topic or support.OTHER_TOPIC
        state.awaiting_topic = None
        number = state.open_ticket()
        label = user.full_name or str(user.id)
        if user.username:
            label = f"{label} (@{user.username})"
        topic_name = support.topic_label(topic_id)
        # Текст пользователя уходит владельцам как есть, но экранируется для HTML.
        # Реплей владельца на это сообщение вернёт ответ автору.
        for owner_id in config.owner_user_ids:
            try:
                sent = await bot.send_message(
                    owner_id,
                    get_text("support.ticket_to_owner").format(
                        number=number,
                        user=html.escape(label),
                        topic=topic_name,
                        text=html.escape(message.text or ""),
                    ),
                )
            except TelegramAPIError:
                logger.warning(
                    "Не удалось переслать обращение #%s владельцу %s",
                    number,
                    owner_id,
                )
                continue
            support.register_ticket_message(sent.message_id, user.id, number)
        await _safe_answer(
            message,
            get_text("support.ticket_created").format(
                number=number,
                topic=topic_name,
            ),
        )

    @router.message(F.chat.type == "private", F.text)
    async def on_private_text(
        message: Message,
        conn: sqlite3.Connection,
        config: Config,
        bot: Bot,
        runtime: GameRuntime | None = None,
    ) -> None:
        text = message.text or ""
        # Ответ владельца реплаем на сообщение обращения уходит автору.
        reply = message.reply_to_message
        if (
            reply is not None
            and reply.from_user is not None
            and reply.from_user.id == bot.id
            and config.is_owner(message.from_user.id)
        ):
            ticket = support.ticket_for(reply.message_id)
            if ticket is None:
                await _safe_answer(message, get_text("support.not_a_ticket"))
                return
            user_id, number = ticket
            try:
                await bot.send_message(
                    user_id,
                    get_text("support.answer_to_user").format(
                        number=number,
                        text=html.escape(text),
                    ),
                )
            except TelegramAPIError:
                logger.warning(
                    "Не удалось доставить ответ на обращение #%s пользователю %s",
                    number,
                    user_id,
                )
                await _safe_answer(message, get_text("support.answer_failed"))
                return
            await _safe_answer(
                message, get_text("support.answer_sent").format(number=number)
            )
            return
        if text.startswith("/"):
            # Команд в ЛС нет: любая команда возвращает главное меню.
            await _safe_answer(
                message, get_text("private.welcome"), reply_markup=menu_keyboard()
            )
            return
        if runtime is None:
            return
        user_id = message.from_user.id
        game = db.fetch_active_game_for_user(conn, user_id)
        if game is None:
            return
        row = db.fetch_game(conn, game["id"])
        if (
            row is None
            or row["phase"] != "day"
            or day_stage_of(row) != DAY_LAST_WORD
            or row["day_nominee"] != user_id
        ):
            return
        try:
            await runtime.accept_last_word(row["id"], user_id, text)
        except GameError as exc:
            await _safe_answer(message, str(exc))
        except Exception:
            logger.exception("Ошибка последнего слова в партии %s", row["id"])
            await _safe_answer(message, get_text("private.last_word_failed"))

    return router


router = create_router()
