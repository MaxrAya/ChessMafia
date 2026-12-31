"""Проверка Telegram-команд: комнаты, права владельца, уведомления в ЛС."""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetChatMember,
    SendAnimation,
    SendPhoto,
    SendMessage,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberMember,
    Message,
    Update,
    User,
)

from bot import db, handlers, rooms, support
from bot.config import Config

BOT_TOKEN = "123456:TEST"
BOT_ID = int(BOT_TOKEN.split(":")[0])
OWNER_ID = 111
OTHER_USER_ID = 222
GROUP_ID = -100777
OTHER_GROUP_ID = -100888

_update_ids = itertools.count(1)
_message_ids = itertools.count(1)
_callback_ids = itertools.count(1)


def _visible_text(method) -> str | None:
    """Текст, который игрок реально видит: у сообщения text, у картинки caption."""
    return getattr(method, "text", None) or getattr(method, "caption", None)


class FakeSession(BaseSession):
    """Сессия без сети: запоминает исходящие сообщения и умеет имитировать закрытые ЛС."""

    def __init__(self) -> None:
        super().__init__()
        self.attempted: list[SendMessage] = []
        self.sent: list[SendMessage | SendPhoto | SendAnimation] = []
        self.animations: list[SendAnimation] = []
        self.fail_animations: set[int] = set()
        self.photos: list[SendPhoto] = []
        self.answers: list[AnswerCallbackQuery] = []
        # Сообщения, которые Telegram реально вернул (с message_id).
        self.delivered: list[Message] = []
        self.dm_errors: dict[int, type[Exception]] = {}
        # Статусы участников для get_chat_member: по умолчанию обычный игрок.
        self.member_statuses: dict[tuple[int, int], str] = {}

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot: Bot, method, timeout: int | None = None):
        if isinstance(method, GetChatMember):
            default_status = "administrator" if method.user_id == BOT_ID else "member"
            status = self.member_statuses.get(
                (method.chat_id, method.user_id), default_status
            )
            user = User(
                id=method.user_id,
                is_bot=False,
                first_name=f"Player{method.user_id}",
            )
            if status in ("administrator", "creator"):
                member = ChatMemberMember(status="member", user=user).model_copy(
                    update={"status": status}
                )
            else:
                member = ChatMemberMember(status="member", user=user)
            return member.as_(bot)
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            return True
        if isinstance(method, EditMessageText):
            # Экраны меню: редактирование вместо нового сообщения.
            self.sent.append(method)
            return True
        if not isinstance(method, (SendMessage, SendPhoto, SendAnimation)):
            raise TypeError(f"Неожиданный метод Telegram API: {method!r}")

        if isinstance(method, (SendPhoto, SendAnimation)):
            if isinstance(method, SendAnimation):
                self.animations.append(method)
                if method.chat_id in self.fail_animations:
                    raise TelegramBadRequest(
                        method=method, message="Bad Request: animation unavailable"
                    )
            else:
                self.photos.append(method)
            self.sent.append(method)
            media_message = Message(
                message_id=next(_message_ids),
                date=datetime.now(timezone.utc),
                chat=Chat(
                    id=method.chat_id,
                    type="private" if method.chat_id > 0 else "supergroup",
                ),
            ).as_(bot)
            self.delivered.append(media_message)
            return media_message

        self.attempted.append(method)
        error_type = self.dm_errors.get(method.chat_id)
        if error_type is TelegramForbiddenError:
            raise TelegramForbiddenError(
                method=method,
                message="Forbidden: bot was blocked by the user",
            )
        if error_type is TelegramBadRequest:
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")

        self.sent.append(method)
        reply_message = Message(
            message_id=next(_message_ids),
            date=datetime.now(timezone.utc),
            chat=Chat(
                id=method.chat_id,
                type="private" if method.chat_id > 0 else "supergroup",
            ),
            text=method.text,
        ).as_(bot)
        self.delivered.append(reply_message)
        return reply_message


@dataclass
class Harness:
    dp: Dispatcher
    bot: Bot
    session: FakeSession
    conn: object
    config: Config

    def send(self, message: Message) -> None:
        update = Update(update_id=next(_update_ids), message=message)
        asyncio.run(self.dp.feed_update(self.bot, update))

    def group(
        self,
        user_id: int,
        text: str,
        *,
        chat_id: int = GROUP_ID,
        username: str | None = "player",
        first_name: str = "Player",
    ) -> None:
        message = Message(
            message_id=next(_message_ids),
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup"),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=first_name,
                username=username,
            ),
            text=text,
        )
        self.send(message)

    def private(
        self,
        user_id: int,
        text: str,
        *,
        username: str | None = "player",
        first_name: str = "Player",
        reply_to: int | None = None,
        reply_to_bot: bool = True,
    ) -> None:
        reply_message = None
        if reply_to is not None:
            reply_message = Message(
                message_id=reply_to,
                date=datetime.now(timezone.utc),
                chat=Chat(id=user_id, type="private"),
                from_user=User(
                    id=BOT_ID if reply_to_bot else user_id,
                    is_bot=reply_to_bot,
                    first_name="Bot" if reply_to_bot else first_name,
                ),
                text="original",
            )
        message = Message(
            message_id=next(_message_ids),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=first_name,
                username=username,
            ),
            text=text,
            reply_to_message=reply_message,
        )
        self.send(message)

    def press(
        self,
        user_id: int,
        data: str,
        *,
        chat_id: int | None = None,
        private: bool = False,
        username: str | None = "player",
        first_name: str = "Player",
    ) -> None:
        """Нажать callback-кнопку: в группе или в личном чате."""
        if private:
            chat = Chat(id=user_id, type="private")
        else:
            group = chat_id if chat_id is not None else GROUP_ID
            chat = Chat(id=group, type="supergroup")
        callback = CallbackQuery(
            id=str(next(_callback_ids)),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=first_name,
                username=username,
            ),
            chat_instance="test-chat-instance",
            data=data,
            message=Message(
                message_id=next(_message_ids),
                date=datetime.now(timezone.utc),
                chat=chat,
                from_user=User(id=99, is_bot=True, first_name="Bot"),
                text="prompt",
            ),
        )
        update = Update(update_id=next(_update_ids), callback_query=callback)
        asyncio.run(self.dp.feed_update(self.bot, update))

    def last_answer(self) -> AnswerCallbackQuery:
        assert self.session.answers, "Не было ответов на нажатия"
        return self.session.answers[-1]

    def texts(self) -> list[str]:
        return [
            text
            for text in (_visible_text(message) for message in self.session.sent)
            if text is not None
        ]

    def reset_messages(self) -> None:
        self.session.attempted.clear()
        self.session.sent.clear()


@pytest.fixture
def app(tmp_path):
    db_path = tmp_path / "bot.db"
    db.init_db(db_path)
    conn = db.connect(db_path)

    config = Config(
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_ID,
        group_chat_id=GROUP_ID,
    )
    session = FakeSession()
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp["conn"] = conn
    dp["config"] = config
    dp.include_router(handlers.create_router())

    yield Harness(dp=dp, bot=bot, session=session, conn=conn, config=config)

    conn.close()


def create_room(app: Harness, chat_id: int = GROUP_ID) -> rooms.Room:
    return rooms.create_room(app.conn, chat_id)


def join_many(app: Harness, room_id: int, user_ids) -> None:
    for user_id in user_ids:
        rooms.join_room(app.conn, room_id, user_id, f"user{user_id}")


# --- /start -----------------------------------------------------------------


def test_start_private_sends_welcome(app):
    app.private(OWNER_ID, "/start", first_name="Alice")

    texts = app.texts()
    assert len(texts) == 1
    assert "Шахматная мафия" in texts[0]
    assert "Start" in texts[0]
    assert app.session.sent[0].chat_id == OWNER_ID
    labels = [
        button.text
        for row in app.session.sent[0].reply_markup.inline_keyboard
        for button in row
    ]
    assert labels == [
        "🎮 Как начать",
        "📜 Правила и роли",
        "🎲 Найти игру",
        "🏆 Рейтинг",
        "🛟 Поддержка",
        "📣 Канал",
        "👥 Группа",
    ]


def test_welcome_animation_falls_back_to_original_artwork(app):
    app.session.fail_animations.add(OWNER_ID)

    app.private(OWNER_ID, "/start")

    assert len(app.session.animations) == 1
    assert len(app.session.photos) == 1
    assert "Первая игра" in _visible_text(app.session.photos[0])


def test_group_commands_in_private_return_menu(app):
    app.private(OWNER_ID, "/newroom")
    app.private(OWNER_ID, "/join")

    # Команд в ЛС нет: любая команда возвращает главное меню.
    texts = app.texts()
    assert len(texts) == 2
    assert all("Шахматная мафия" in text for text in texts)
    assert rooms.find_latest_room(app.conn, GROUP_ID) is None


def test_start_in_group_explains_how_to_open_lobby(app):
    app.group(OWNER_ID, "/start")

    assert len(app.texts()) == 1
    assert "/newroom" in app.texts()[0]
    assert "Privacy Mode" in app.texts()[0]


# --- /newroom ---------------------------------------------------------------


def test_bot_works_in_any_group_even_with_legacy_group_setting(app):
    app.dp["config"] = Config(
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_ID,
        group_chat_id=GROUP_ID,
    )

    app.group(OWNER_ID, "/newroom", chat_id=OTHER_GROUP_ID)

    assert rooms.find_open_room(app.conn, OTHER_GROUP_ID) is not None


def test_newroom_creates_open_room_in_lobby(app):
    app.group(OWNER_ID, "/newroom")

    texts = app.texts()
    assert len(texts) == 1
    assert "Комната создана" in texts[0] or "Лобби открыто" in texts[0]
    room = rooms.find_open_room(app.conn, GROUP_ID)
    assert room is not None
    assert room.status == rooms.STATUS_OPEN
    assert room.phase == "lobby"


def test_newroom_sends_lobby_buttons_not_commands(app):
    app.group(OWNER_ID, "/newroom")

    buttons = {
        button.callback_data: button
        for row in app.session.sent[0].reply_markup.inline_keyboard
        for button in row
    }
    assert set(buttons) == {"g:join", "g:status", "r:panel"}
    assert buttons["g:join"].style == "success"
    assert buttons["g:status"].style == "primary"


def test_newroom_repeated_returns_error_and_keeps_single_room(app):
    app.group(OWNER_ID, "/newroom")
    app.reset_messages()

    app.group(OWNER_ID, "/newroom")

    texts = app.texts()
    assert len(texts) == 1
    assert "Лобби уже открыто" in texts[0]
    assert {
        button.callback_data
        for row in app.session.sent[0].reply_markup.inline_keyboard
        for button in row
    } == {"g:join", "g:status", "r:panel"}
    assert app.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 1


# --- /join ------------------------------------------------------------------


def test_join_without_room_reports_not_found(app):
    app.press(OTHER_USER_ID, "g:join")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "Открытой комнаты нет" in answer or "нет активной комнаты" in answer
    assert app.session.attempted == app.session.sent


def test_join_adds_player_sends_group_notice_and_dm(app):
    create_room(app)

    app.press(
        OTHER_USER_ID, "g:join", username="alice", first_name="Alice"
    )

    texts = app.texts()
    assert len(texts) == 2
    assert "присоединился" in texts[0] or "занял место" in texts[0]
    assert "Сейчас в комнате: 1" in texts[0] or "Участников: 1" in texts[0]
    assert "tg://user?id=222" in texts[0]
    assert "присоединились к комнате" in texts[1] or "Место в комнате занято" in texts[1]
    assert app.session.sent[0].chat_id == GROUP_ID
    assert app.session.sent[1].chat_id == OTHER_USER_ID

    members = rooms.get_members(app.conn, rooms.find_open_room(app.conn, GROUP_ID).id)
    assert [(m.user_id, m.username) for m in members] == [(OTHER_USER_ID, "alice")]

    room = rooms.find_open_room(app.conn, GROUP_ID)
    assert room.phase == "lobby"


def test_join_twice_is_rejected_without_duplicate_member_or_second_dm(app):
    create_room(app)
    app.press(OTHER_USER_ID, "g:join", username="alice")
    app.reset_messages()

    app.press(OTHER_USER_ID, "g:join", username="alice")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "уже в этой комнате" in answer or "Место за вами уже закреплено" in answer
    room = rooms.find_open_room(app.conn, GROUP_ID)
    assert len(rooms.get_members(app.conn, room.id)) == 1
    assert app.session.attempted == []


def test_join_when_player_in_another_active_room(app):
    first = create_room(app, GROUP_ID)
    rooms.join_room(app.conn, first.id, OTHER_USER_ID, "alice")
    create_room(app, OTHER_GROUP_ID)

    app.press(OTHER_USER_ID, "g:join", chat_id=OTHER_GROUP_ID)
    first_answer = app.last_answer().text or ""
    app.press(OTHER_USER_ID, "g:join", chat_id=OTHER_GROUP_ID)

    second = rooms.find_open_room(app.conn, OTHER_GROUP_ID)
    assert rooms.get_members(app.conn, second.id) == []
    assert app.texts() == []
    for answer in (first_answer, app.last_answer().text or ""):
        assert "другой активной комнате" in answer or "в двух активных комнатах" in answer


def test_join_closed_room_reports_closed(app):
    room = create_room(app)
    rooms.close_room(app.conn, room.id)

    app.press(OTHER_USER_ID, "g:join")

    assert app.texts() == []
    assert "Комната уже закрыта" in (app.last_answer().text or "")
    assert rooms.get_members(app.conn, room.id) == []


@pytest.mark.parametrize(
    "error_type",
    [TelegramForbiddenError, TelegramBadRequest],
)
def test_join_when_dm_unavailable_notifies_in_group_and_does_not_exclude(app, error_type):
    create_room(app)
    app.session.dm_errors[OTHER_USER_ID] = error_type

    app.press(
        OTHER_USER_ID, "g:join", username="alice", first_name="Alice"
    )

    texts = app.texts()
    assert len(texts) == 2
    assert "присоединился" in texts[0] or "занял место" in texts[0]
    assert "откройте личный чат" in texts[1]
    assert "Start" in texts[1]
    assert "tg://user?id=222" in texts[1]
    assert all(message.chat_id == GROUP_ID for message in app.session.sent)
    assert [message.chat_id for message in app.session.attempted] == [
        GROUP_ID,
        OTHER_USER_ID,
        GROUP_ID,
    ]

    room = rooms.find_open_room(app.conn, GROUP_ID)
    members = rooms.get_members(app.conn, room.id)
    assert [member.user_id for member in members] == [OTHER_USER_ID]


# --- /members ---------------------------------------------------------------


def test_members_without_room_reports_not_found(app):
    app.press(OWNER_ID, "r:members")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "Открытой комнаты нет" in answer or "нет активной комнаты" in answer


def test_members_empty_room_and_not_enough_players(app):
    create_room(app)

    app.press(OWNER_ID, "r:members")

    texts = app.texts()
    assert len(texts) == 2
    assert "пока нет участников" in texts[0] or "никто не сел" in texts[0]
    assert "4" in texts[1]


def test_members_lists_players_and_warns_when_less_than_four(app):
    room = create_room(app)
    join_many(app, room.id, [10, 20, 30])

    app.press(OWNER_ID, "r:members")

    texts = app.texts()
    assert len(texts) == 2
    assert "3" in texts[0]
    assert "@user10" in texts[0]
    assert "@user20" in texts[0]
    assert "@user30" in texts[0]
    assert "3" in texts[1] and "4" in texts[1]


def test_members_with_four_players_has_no_warning_and_game_not_started(app):
    room = create_room(app)
    join_many(app, room.id, [10, 20, 30, 40])

    app.press(OWNER_ID, "r:members")

    texts = app.texts()
    assert len(texts) == 1
    assert "4" in texts[0]
    assert "минимум" not in texts[0]
    assert "мало игроков" not in texts[0]
    assert "Ночь" not in texts[0]
    assert rooms.find_open_room(app.conn, GROUP_ID).phase == "lobby"


# --- /closeroom -------------------------------------------------------------


def test_closeroom_denied_for_non_owner(app):
    room = create_room(app)

    app.press(OTHER_USER_ID, "r:close")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "админ" in answer and "владел" in answer
    assert rooms.get_room(app.conn, room.id).status == rooms.STATUS_OPEN


def test_closeroom_allowed_for_owner(app):
    room = create_room(app)

    app.press(OWNER_ID, "r:close")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "Комната закрыта" in answer or "Лобби закрыто" in answer
    assert rooms.get_room(app.conn, room.id).status == rooms.STATUS_CLOSED
    assert rooms.find_open_room(app.conn, GROUP_ID) is None


def test_closeroom_without_room_reports_not_found(app):
    app.press(OWNER_ID, "r:close")

    assert app.texts() == []
    answer = app.last_answer().text or ""
    assert "Открытой комнаты нет" in answer or "нет активной комнаты" in answer


def test_closeroom_twice_reports_closed_and_keeps_single_room(app):
    room = create_room(app)
    app.press(OWNER_ID, "r:close")
    app.reset_messages()

    app.press(OWNER_ID, "r:close")

    assert app.texts() == []
    assert "Комната уже закрыта" in (app.last_answer().text or "")
    assert rooms.get_room(app.conn, room.id).status == rooms.STATUS_CLOSED
    assert app.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 1


def test_closed_room_allows_creating_new_room_in_same_group(app):
    old = create_room(app)
    rooms.join_room(app.conn, old.id, 10, "alice")
    app.press(OWNER_ID, "r:close")
    app.reset_messages()

    app.group(OWNER_ID, "/newroom")

    texts = app.texts()
    assert len(texts) == 1
    assert "Комната создана" in texts[0] or "Лобби открыто" in texts[0]
    new = rooms.find_open_room(app.conn, GROUP_ID)
    assert new is not None
    assert new.id != old.id
    assert rooms.get_room(app.conn, old.id).status == rooms.STATUS_CLOSED
    assert [member.user_id for member in rooms.get_members(app.conn, old.id)] == [10]


# --- Поддержка (тестовый режим) ----------------------------------------------


def test_support_opens_only_from_menu_button(app):
    """Команды в ЛС нет: /support возвращает главное меню."""
    support.reset()
    app.private(OWNER_ID, "/support")

    assert not any("поддержка ChessMafia" in text for text in app.texts())
    assert "Шахматная мафия" in app.texts()[-1]
    support.reset()


def test_support_ticket_forwarded_to_owner(app):
    support.reset()
    support.state_for(OWNER_ID).awaiting_topic = "game"

    app.private(OWNER_ID, "Не приходит роль")

    owner_texts = [
        text
        for text in (_visible_text(method) for method in app.session.sent)
        if text and "📩 Обращение #1" in text
    ]
    assert owner_texts
    assert "Не приходит роль" in owner_texts[0]
    assert any("Обращение создано" in text for text in app.texts())
    assert not support.is_awaiting(OWNER_ID)
    support.reset()


def test_support_without_state_ignored(app):
    support.reset()
    app.private(OWNER_ID, "просто сообщение")

    assert app.texts() == []
    support.reset()


def test_owner_reply_to_ticket_returns_to_user(app):
    """Реплей владельца на сообщение обращения уходит автору обращения."""
    support.reset()
    support.state_for(OTHER_USER_ID).awaiting_topic = "game"

    app.private(OTHER_USER_ID, "Не приходит роль")

    ticket = next(
        message
        for message in app.session.delivered
        if "📩 Обращение #1" in (message.text or "")
    )
    app.reset_messages()
    app.private(OWNER_ID, "Проверьте, открыт ли ЛС", reply_to=ticket.message_id)

    user_texts = [
        text
        for text in app.texts()
        if "обращение #1" in text.lower()
    ]
    assert user_texts
    assert "Проверьте, открыт ли ЛС" in user_texts[0]
    assert app.session.sent[0].chat_id == OTHER_USER_ID
    assert any("отправлен" in text for text in app.texts())
    support.reset()


def test_owner_reply_to_non_ticket_ignored(app):
    """Реплей на сообщение бота без обращения даёт подсказку, а не тишину."""
    support.reset()
    app.reset_messages()
    # Ответ на сообщение бота, которого нет в реестре обращений.
    app.private(OWNER_ID, "что это?", reply_to=999999)

    assert any("не обращение" in text.lower() for text in app.texts())
    support.reset()
