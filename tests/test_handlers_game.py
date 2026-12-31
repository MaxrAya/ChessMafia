"""Telegram-команды партии и кнопки: /startgame, /status, /endgame, callback."""
from __future__ import annotations

import asyncio
import itertools
import random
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
    DeleteMessage,
    EditMessageText,
    GetChatMember,
    RestrictChatMember,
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

from bot import db, distribution, handlers, roles, rooms, support
from bot.config import Config
from bot.runtime import GameRuntime
from bot.telegram_messenger import TelegramMessenger, _markup

BOT_TOKEN = "123456:TEST"
BOT_ID = int(BOT_TOKEN.split(":")[0])
OWNER_ID = 1
GROUP_ID = -100777
OTHER_GROUP_ID = -100888

_update_ids = itertools.count(1)
_message_ids = itertools.count(1)
_callback_ids = itertools.count(1)


def _visible_text(method) -> str | None:
    """Текст, который игрок реально видит: у сообщения text, у картинки caption."""
    return getattr(method, "text", None) or getattr(method, "caption", None)


def _without_composition(text: str) -> str:
    """Текст без строки состава ролей: «Из них: …» — счётчики, не привязка."""
    return "\n".join(
        line for line in text.splitlines() if not line.startswith("Из них:")
    )


class FakeSession(BaseSession):
    """Сессия без сети: пишет исходящие и умеет имитировать ошибки Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.attempted: list[SendMessage] = []
        self.sent: list[SendMessage] = []
        self.photos: list[SendPhoto] = []
        self.animations: list[SendAnimation] = []
        self.fail_animations: set[int] = set()
        self.answers: list[AnswerCallbackQuery] = []
        self.chat_errors: dict[int, type[Exception]] = {}
        self.answer_error: type[Exception] | None = None
        # Статусы участников для get_chat_member: по умолчанию обычный игрок.
        self.member_statuses: dict[tuple[int, int], str] = {}
        self.deleted: list[int] = []

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot: Bot, method, timeout: int | None = None):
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
            return Message(
                message_id=next(_message_ids),
                date=datetime.now(timezone.utc),
                chat=Chat(
                    id=method.chat_id,
                    type="private" if method.chat_id > 0 else "supergroup",
                ),
            ).as_(bot)
        if isinstance(method, SendMessage):
            self.attempted.append(method)
            error_type = self.chat_errors.get(method.chat_id)
            if error_type is TelegramForbiddenError:
                raise TelegramForbiddenError(
                    method=method,
                    message="Forbidden: bot was blocked by the user",
                )
            if error_type is TelegramBadRequest:
                raise TelegramBadRequest(
                    method=method, message="Bad Request: chat not found"
                )
            self.sent.append(method)
            return Message(
                message_id=next(_message_ids),
                date=datetime.now(timezone.utc),
                chat=Chat(
                    id=method.chat_id,
                    type="private" if method.chat_id > 0 else "supergroup",
                ),
                text=method.text,
            ).as_(bot)
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            if self.answer_error is TelegramBadRequest:
                raise TelegramBadRequest(
                    method=method, message="Bad Request: query is too old"
                )
            return True
        if isinstance(method, EditMessageText):
            self.sent.append(method)
            return True
        if isinstance(method, RestrictChatMember):
            return True
        if isinstance(method, DeleteMessage):
            self.deleted.append(method.message_id)
            return True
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
        raise AssertionError(f"Неожиданный метод Telegram API: {method!r}")


@dataclass
class App:
    dp: Dispatcher
    bot: Bot
    session: FakeSession
    conn: object
    config: Config
    runtime: GameRuntime

    async def feed(self, update: Update) -> None:
        await self.dp.feed_update(self.bot, update)

    async def group(
        self,
        user_id: int,
        text: str,
        *,
        chat_id: int = GROUP_ID,
    ) -> None:
        message = Message(
            message_id=next(_message_ids),
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup"),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=f"Player{user_id}",
                username=f"user{user_id}",
            ),
            text=text,
        )
        await self.feed(Update(update_id=next(_update_ids), message=message))

    async def private(self, user_id: int, text: str) -> None:
        message = Message(
            message_id=next(_message_ids),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=f"Player{user_id}",
                username=f"user{user_id}",
            ),
            text=text,
        )
        await self.feed(Update(update_id=next(_update_ids), message=message))

    async def press(
        self,
        user_id: int,
        data: str,
        *,
        in_private: bool = True,
        chat_id: int = GROUP_ID,
    ) -> None:
        chat = Chat(
            id=user_id if in_private else chat_id,
            type="private" if in_private else "supergroup",
        )
        callback = CallbackQuery(
            id=str(next(_callback_ids)),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name=f"Player{user_id}",
                username=f"user{user_id}",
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
        await self.feed(Update(update_id=next(_update_ids), callback_query=callback))

    def texts_to(self, chat_id: int) -> list[str]:
        return [
            text
            for text in (
                _visible_text(method)
                for method in self.session.sent
                if method.chat_id == chat_id
            )
            if text is not None
        ]

    def last_to(self, chat_id: int) -> str:
        texts = self.texts_to(chat_id)
        assert texts, f"Нет сообщений в чат {chat_id}"
        return texts[-1]

    def last_answer(self) -> AnswerCallbackQuery:
        assert self.session.answers, "Не было ответов на нажатия"
        return self.session.answers[-1]

    def buttons_for(self, chat_id: int) -> list[str]:
        for method in reversed(self.session.sent):
            if method.chat_id != chat_id or method.reply_markup is None:
                continue
            return [
                button.callback_data
                for row in method.reply_markup.inline_keyboard
                for button in row
            ]
        return []

    def reset(self) -> None:
        self.session.attempted.clear()
        self.session.sent.clear()
        self.session.answers.clear()
        self.session.deleted.clear()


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
    runtime = GameRuntime(
        conn,
        config,
        TelegramMessenger(bot),
        random.Random(42),
        timers_enabled=False,
    )
    dp = Dispatcher()
    dp["conn"] = conn
    dp["config"] = config
    dp["runtime"] = runtime
    dp.include_router(handlers.create_router())
    app = App(dp=dp, bot=bot, session=session, conn=conn, config=config, runtime=runtime)
    yield app
    conn.close()


def patch_roles(monkeypatch, role_map: dict[int, str]) -> None:
    monkeypatch.setattr(
        distribution,
        "distribute_roles",
        lambda ids, rng=None: dict(role_map),
    )


async def prepare_lobby(app: App, user_ids=(1, 2, 3, 4)) -> None:
    await app.group(OWNER_ID, "/newroom")
    for user_id in user_ids:
        await app.press(user_id, "g:join", in_private=False)
    app.reset()


def test_startgame_and_status_work_in_any_group(app, monkeypatch):
    patch_roles(
        monkeypatch,
        {
            1: roles.CHEATER,
            2: roles.POLEMIC,
            3: roles.HONEST,
            4: roles.HONEST,
            11: roles.CHEATER,
            12: roles.POLEMIC,
            13: roles.HONEST,
            14: roles.HONEST,
        },
    )

    async def scenario():
        await prepare_lobby(app)

        # Не владелец не может запустить партию.
        await app.press(2, "r:start", in_private=False)
        assert "владел" in (app.last_answer().text or "")
        assert db.fetch_active_game_by_chat(app.conn, GROUP_ID) is None

        # В каждой группе своё лобби; старый GROUP_CHAT_ID не ограничивает игру.
        await app.group(OWNER_ID, "/newroom", chat_id=OTHER_GROUP_ID)
        for user_id in (11, 12, 13, 14):
            await app.press(user_id, "g:join", in_private=False, chat_id=OTHER_GROUP_ID)
        await app.press(
            OWNER_ID, "r:start", in_private=False, chat_id=OTHER_GROUP_ID
        )
        assert db.fetch_active_game_by_chat(app.conn, OTHER_GROUP_ID) is not None

        # Статус доступен в любой группе с её собственным лобби/партией.
        await app.press(2, "g:status", in_private=False)
        assert "Открытое лобби" in app.last_to(GROUP_ID)

        await app.press(
            OWNER_ID, "g:status", in_private=False, chat_id=OTHER_GROUP_ID
        )
        assert "Фаза" in app.last_to(OTHER_GROUP_ID) or "Ночь" in app.last_to(OTHER_GROUP_ID)

        # Завершение без активной партии сообщает об этом владельцу.
        await app.press(OWNER_ID, "r:end", in_private=False)
        await app.press(OWNER_ID, "r:end:yes", in_private=False)
        assert "нет активной партии" in app.last_to(GROUP_ID)

        # Ошибка отправки ответа в Telegram не ломает обработку кнопки.
        app.reset()
        app.session.chat_errors[GROUP_ID] = TelegramBadRequest
        await app.press(2, "g:status", in_private=False)
        assert rooms.find_open_room(app.conn, GROUP_ID) is not None

    asyncio.run(scenario())


def test_startgame_blocks_when_dm_closed_then_owner_retries(app, monkeypatch):
    role_map = {
        1: roles.JOSEPH,
        2: roles.POLEMIC,
        3: roles.CHESS_RAY,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        await prepare_lobby(app)
        app.session.chat_errors[4] = TelegramForbiddenError

        await app.press(OWNER_ID, "r:start", in_private=False)

        assert db.fetch_active_game_by_chat(app.conn, GROUP_ID) is None
        assert rooms.find_open_room(app.conn, GROUP_ID) is not None
        group_texts = app.texts_to(GROUP_ID)
        assert any(
            "Не удалось написать в ЛС" in text and "@user4" in text
            for text in group_texts
        )

        # Владелец открыл ЛС и повторил запуск.
        app.session.chat_errors.pop(4)
        app.reset()
        await app.press(OWNER_ID, "r:start", in_private=False)

        active = db.fetch_active_game_by_chat(app.conn, GROUP_ID)
        assert active is not None
        assert app.config.is_owner(OWNER_ID)
        for user_id in (1, 2, 3, 4):
            role_texts = [
                text for text in app.texts_to(user_id) if "Ваша роль" in text
            ]
            assert len(role_texts) == 1
            assert "Ваша роль" not in app.last_to(GROUP_ID)
        # Отладочный список ролей владельцу больше не отправляется.
        owner_debug = [
            text for text in app.texts_to(OWNER_ID) if "Отладочный список ролей" in text
        ]
        assert owner_debug == []
        # Группа не получает список ролей и отладочный расклад;
        # строка состава «Из них: …» разрешена — это счётчики без привязки.
        for text in app.texts_to(GROUP_ID):
            visible = _without_composition(text)
            for secret in ("Йозеф", "Полемик", "Chess-Ray", "Отладочный"):
                assert secret not in visible
        assert any("Партия началась" in text for text in app.texts_to(GROUP_ID))
        assert any("Ночь" in text for text in app.texts_to(GROUP_ID))

    asyncio.run(scenario())


def test_callbacks_drive_full_game_and_reject_invalid_actions(app, monkeypatch):
    role_map = {
        1: roles.CHEATER,
        2: roles.POLEMIC,
        3: roles.HONEST,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        await prepare_lobby(app)
        await app.press(OWNER_ID, "r:start", in_private=False)
        game = db.fetch_active_game_by_chat(app.conn, GROUP_ID)
        assert game is not None
        game_id = game["id"]
        assert game["stage"] == "cheaters"

        cheater_buttons = app.buttons_for(1)
        assert set(cheater_buttons) == {
            f"a:{game_id}:1:2",
            f"a:{game_id}:1:3",
            f"a:{game_id}:1:4",
        }

        # Кнопка в группе отклоняется, действие не записывается.
        await app.press(1, f"a:{game_id}:1:3", in_private=False)
        assert "только в личном чате" in app.last_answer().text
        assert db.fetch_night_actions(app.conn, game_id, 1) == []

        # Кнопка чужой роли (Полемик ещё не ходит) отклоняется.
        await app.press(2, f"a:{game_id}:1:3")
        assert "не ваш шаг" in app.last_answer().text
        assert db.fetch_night_actions(app.conn, game_id, 1) == []

        # Читер выбирает цель; кнопка под ним больше не работает.
        await app.press(1, f"a:{game_id}:1:3")
        assert app.last_answer().text == "Принято"
        assert db.fetch_game(app.conn, game_id)["stage"] == "polemic"
        assert db.fetch_night_action(app.conn, game_id, 1, 1)["target_id"] == 3

        await app.press(1, f"a:{game_id}:1:4")
        assert "уже принято" in app.last_answer().text
        assert db.fetch_night_action(app.conn, game_id, 1, 1)["target_id"] == 3

        # Полемик спасает цель Читера.
        assert set(app.buttons_for(2)) == {
            f"a:{game_id}:1:1",
            f"a:{game_id}:1:2",
            f"a:{game_id}:1:3",
            f"a:{game_id}:1:4",
        }
        await app.press(2, f"a:{game_id}:1:3")
        assert app.last_answer().text == "Принято"

        # Утро: жертва спасена, партия перешла в день.
        game = db.fetch_game(app.conn, game_id)
        assert game["phase"] == "day"
        assert game["day_number"] == 1
        night_result = db.fetch_night_result(app.conn, game_id, 1)
        assert night_result["cheater_target_id"] == 3
        assert night_result["saved_ids"] == "[3]"
        assert night_result["killed_ids"] == "[]"
        group_texts = app.texts_to(GROUP_ID)
        # Утреннее объявление: никто не выбыл, и оно не раскрывает роль или цель ночи.
        morning = next(text for text in group_texts if "Утро" in text)
        assert "все остались в живых" in morning
        assert any("День" in text for text in group_texts)
        assert "Полемик" not in morning
        assert "@user3" not in morning

        # Голос за себя отклоняется, голос сохраняется один раз.
        vote_buttons = set(app.buttons_for(1))
        assert vote_buttons == {
            f"v:{game_id}:1:2",
            f"v:{game_id}:1:3",
            f"v:{game_id}:1:4",
        }
        await app.press(1, f"v:{game_id}:1:1")
        assert "за себя" in app.last_answer().text
        await app.press(1, f"v:{game_id}:1:2")
        assert app.last_answer().text == "Голос принят"
        await app.press(1, f"v:{game_id}:1:3")
        assert "уже проголосовали" in app.last_answer().text

        # Остальные голосуют против Читера 1 — номинация завершена.
        for voter_id in (2, 3, 4):
            await app.press(voter_id, f"v:{game_id}:1:1")
            assert app.last_answer().text == "Голос принят"

        game = db.fetch_game(app.conn, game_id)
        assert game["status"] == "active"
        assert game["day_stage"] == "last_word"
        assert game["day_nominee"] == 1
        assert db.fetch_day_result(app.conn, game_id, 1) is None

        # Кандидат пишет последнее слово в ЛС — оно публикуется в группе.
        await app.private(1, "Прощайте, шахматная доска.")
        assert any(
            "Прощайте, шахматная доска." in text for text in app.texts_to(GROUP_ID)
        )
        assert db.fetch_game(app.conn, game_id)["day_stage"] == "final"

        # Финал 👍/👎: кнопки в группе, большшинство 👎 исключает.
        final_buttons = app.buttons_for(GROUP_ID)
        assert f"f:{game_id}:1:keep" in final_buttons
        assert f"f:{game_id}:1:kick" in final_buttons
        for voter_id in (2, 3, 4):
            if db.fetch_game(app.conn, game_id)["phase"] != "day":
                break
            await app.press(voter_id, f"f:{game_id}:1:kick", in_private=False)
            assert app.last_answer().text == "Голос учтён"

        game = db.fetch_game(app.conn, game_id)
        assert game["status"] == "finished"
        assert game["phase"] == "finished"
        assert game["winner"] == "civilians"
        day_result = db.fetch_day_result(app.conn, game_id, 1)
        assert day_result["eliminated_id"] == 1

        group_texts = app.texts_to(GROUP_ID)
        assert any(
            "@user1" in text and ("выбывает" in text or "покидает" in text)
            for text in group_texts
        )
        assert any("Мирная сторона побеждает" in text for text in group_texts)
        for user_id in (1, 2, 3, 4):
            assert any(
                "Победитель: мирные" in text for text in app.texts_to(user_id)
            )
        assert any("выбыли из партии" in text for text in app.texts_to(1))

        # Устаревшие кнопки после конца партии отклоняются без изменения БД.
        await app.press(2, f"v:{game_id}:1:1")
        assert "Партия уже завершена" in app.last_answer().text
        await app.press(1, f"a:{game_id}:1:3")
        assert "Партия уже завершена" in app.last_answer().text
        assert db.fetch_game(app.conn, game_id)["status"] == "finished"

        # Ошибка ответа Telegram не ломает уже принятое состояние.
        app.session.answer_error = TelegramBadRequest
        await app.press(2, "неизвестный формат")
        assert db.fetch_game(app.conn, game_id)["winner"] == "civilians"

        # Меню работает и после конца партии.
        await app.private(1, "/start")
        await app.press(1, "m:rules")
        assert "Выберите раздел" in app.last_to(1)

    asyncio.run(scenario())


def test_final_vote_callback_rejects_stale_day_and_invalid_choice(app, monkeypatch):
    role_map = {
        1: roles.CHEATER,
        2: roles.HONEST,
        3: roles.HONEST,
        4: roles.HONEST,
    }
    patch_roles(monkeypatch, role_map)

    async def scenario():
        await prepare_lobby(app)
        result = await app.runtime.start_game(GROUP_ID)
        assert result.game_id is not None
        game_id = result.game_id
        db.update_game(
            app.conn,
            game_id,
            phase="day",
            stage="day",
            day_number=2,
            day_stage="final",
            day_nominee=2,
        )

        await app.press(1, f"f:{game_id}:1:kick", in_private=False)
        assert "устарела" in (app.last_answer().text or "")
        assert db.fetch_day_final_vote(app.conn, game_id, 2, 1) is None

        await app.press(1, f"f:{game_id}:2:unknown", in_private=False)
        assert "устарела" in (app.last_answer().text or "")
        assert db.fetch_day_final_vote(app.conn, game_id, 2, 1) is None

        await app.press(1, f"f:{game_id}:2:kick", in_private=False)
        assert app.last_answer().text == "Голос учтён"
        assert db.fetch_day_final_vote(app.conn, game_id, 2, 1)["keep"] == 0

    asyncio.run(scenario())


def test_status_and_endgame_by_owner(app, monkeypatch):
    patch_roles(
        monkeypatch,
        {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST},
    )

    async def scenario():
        await prepare_lobby(app)
        await app.press(OWNER_ID, "r:start", in_private=False)
        game = db.fetch_active_game_by_chat(app.conn, GROUP_ID)
        assert game is not None

        # /status показывает фазу и живых, без ролей.
        await app.press(2, "g:status", in_private=False)
        status = app.last_to(GROUP_ID)
        assert "Ночь" in status
        assert "@user1" in status
        assert "Йозеф" not in status and "Полемик" not in status

        # Не владелец не может завершить партию.
        await app.press(2, "r:end", in_private=False)
        assert "владел" in (app.last_answer().text or "")
        assert db.fetch_game(app.conn, game["id"])["status"] == "active"

        # Владелец завершает партию: блокировка действий и итоги в ЛС.
        app.reset()
        await app.press(OWNER_ID, "r:end", in_private=False)
        await app.press(OWNER_ID, "r:end:yes", in_private=False)
        game_row = db.fetch_game(app.conn, game["id"])
        assert game_row["status"] == "finished"
        assert game_row["winner"] is None
        assert game_row["end_reason"] == "owner"
        assert any(
            "остановлена владельцем" in text for text in app.texts_to(GROUP_ID)
        )
        for user_id in (1, 2, 3, 4):
            assert any(
                "остановлена владельцем" in text
                for text in app.texts_to(user_id)
            )

        # После завершения действия и голоса недоступны.
        await app.press(1, f"a:{game['id']}:1:3")
        assert "Партия уже завершена" in app.last_answer().text

        # /status после завершения сообщает об отсутствии партии.
        await app.press(2, "g:status", in_private=False)
        assert "нет" in app.last_to(GROUP_ID)
        # Повторное завершение сообщает, что активной партии нет.
        await app.press(OWNER_ID, "r:end", in_private=False)
        await app.press(OWNER_ID, "r:end:yes", in_private=False)
        assert "нет активной партии" in app.last_to(GROUP_ID)

    asyncio.run(scenario())


def test_night_guard_warns_but_keeps_group_text(app, monkeypatch):
    patch_roles(
        monkeypatch,
        {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST},
    )

    async def scenario():
        await prepare_lobby(app)
        await app.press(OWNER_ID, "r:start", in_private=False)
        assert db.fetch_active_game_by_chat(app.conn, GROUP_ID)["phase"] == "night"
        app.reset()
        handlers._night_warned.clear()

        # Обычный текст ночью остаётся, бот отвечает предупреждением.
        await app.group(2, "Обсуждаем вчерашнюю партию")
        assert app.session.deleted == []
        assert "Чат молчит" in app.last_to(GROUP_ID)

        # Второе сообщение сразу — без повторного предупреждения (троттлинг).
        texts_before = len(app.texts_to(GROUP_ID))
        await app.group(2, "Ещё раз обсуждаю")
        assert len(app.texts_to(GROUP_ID)) == texts_before
        assert app.session.deleted == []

        # Команды проходят и получают ответ.
        await app.press(2, "g:status", in_private=False)
        assert app.session.deleted == []
        assert "Ночь" in app.last_to(GROUP_ID)

        # Личные сообщения ночью не трогаются.
        await app.private(2, "Пишу боту в личку")
        assert app.session.deleted == []
        assert len(app.texts_to(GROUP_ID)) == texts_before + 1  # + ответ /status

    asyncio.run(scenario())


def test_start_menu_offers_buttons_and_pending_links(app):
    async def scenario():
        await app.private(OWNER_ID, "/start")
        assert set(app.buttons_for(OWNER_ID)) == {
            "m:howto",
            "m:rules",
            "m:channel",
            "m:find",
            "m:elo",
            "m:support",
            "m:group",
        }

        await app.press(OWNER_ID, "m:howto")
        howto = app.last_to(OWNER_ID)
        assert "/newroom" in howto
        assert "4 до 30 игроков" in howto
        assert "любой группе" in howto
        await app.press(OWNER_ID, "m:back")

        await app.press(OWNER_ID, "m:rules")
        assert "Выберите раздел" in app.last_to(OWNER_ID)

        # Каждый раздел правил открывается и возвращается назад.
        await app.press(OWNER_ID, "m:rule:play")
        assert "Как играть" in app.last_to(OWNER_ID)
        await app.press(OWNER_ID, "m:rules")
        assert "Выберите раздел" in app.last_to(OWNER_ID)
        await app.press(OWNER_ID, "m:rule:roles")
        assert "Йозеф Тахер" in app.last_to(OWNER_ID)
        await app.press(OWNER_ID, "m:rules")
        assert "Выберите раздел" in app.last_to(OWNER_ID)

        await app.press(OWNER_ID, "m:channel")
        assert "Ссылка появится скоро" in app.last_to(OWNER_ID)
        assert app.buttons_for(OWNER_ID) == ["m:back"]

        await app.press(OWNER_ID, "m:group")
        assert "Ссылка появится скоро" in app.last_to(OWNER_ID)

        await app.press(OWNER_ID, "m:find")
        assert "нет открытых комнат" in app.last_to(OWNER_ID)
        assert "отправить /newroom" in app.last_to(OWNER_ID)

        # Поддержка: приветствие и темы обращений.
        await app.press(OWNER_ID, "m:support")
        assert "поддержка ChessMafia" in app.last_to(OWNER_ID)

        # Из любого раздела — назад в главное меню.
        await app.press(OWNER_ID, "m:back")
        assert "Шахматная мафия" in app.last_to(OWNER_ID)

    asyncio.run(scenario())


def test_gameplay_buttons_use_consistent_action_colors():
    markup = _markup(
        [
            [("Вступить", "g:join"), ("Запустить", "r:start")],
            [("Завершить", "r:end:yes"), ("Выбрать цель", "n:42:7")],
            [
                ("Оставить", "f:42:7:keep"),
                ("Исключить", "f:42:7:kick"),
                ("Найти игру", "m:find"),
            ],
        ]
    )

    assert [button.style for row in markup.inline_keyboard for button in row] == [
        "success",
        "success",
        "danger",
        "primary",
        "success",
        "danger",
        "success",
    ]
    menu_buttons = {
        button.callback_data: button
        for row in handlers.menu_keyboard().inline_keyboard
        for button in row
    }
    assert menu_buttons["m:find"].style == "success"


def test_elo_menu_gate_and_rating_screen(app):
    async def scenario():
        await app.private(OWNER_ID, "/start")
        await app.press(OWNER_ID, "m:elo")
        # До 5 побед без рейтинга — только вентиль.
        assert "Рейтинговый режим" in app.last_to(OWNER_ID)

        db.upsert_rating(
            app.conn,
            OWNER_ID,
            rating=1512.4,
            rd=95.6,
            sigma=0.06,
            games=7,
            unrated_wins=5,
            username="owner",
            name="Owner",
        )
        await app.press(OWNER_ID, "m:elo")
        text = app.last_to(OWNER_ID)
        assert "Рейтинг Glicko-2" in text
        assert "1512" in text
        assert "RD 96" in text
        assert "1. owner — 1512" in text

    asyncio.run(scenario())


def test_configured_channel_link_replaces_menu_and_has_back_button(app):
    app.dp["config"] = Config(
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_ID,
        channel_link="https://t.me/example_channel",
    )

    async def scenario():
        await app.private(OWNER_ID, "/start")
        await app.press(OWNER_ID, "m:channel")

        edit = next(
            method
            for method in reversed(app.session.sent)
            if isinstance(method, EditMessageText)
        )
        buttons = edit.reply_markup.inline_keyboard
        assert buttons[0][0].url == "https://t.me/example_channel"
        assert buttons[-1][0].callback_data == "m:back"
        assert not any(
            isinstance(method, SendMessage) and method.text == "🔗 https://t.me/example_channel"
            for method in app.session.sent
        )

    asyncio.run(scenario())


def test_support_opens_from_menu_button(app):
    async def scenario():
        support.reset()
        await app.private(OWNER_ID, "/start")
        await app.press(OWNER_ID, "m:support")

        assert "поддержка ChessMafia" in app.last_to(OWNER_ID)
        last = app.session.sent[-1]
        labels = [
            button.text
            for row in last.reply_markup.inline_keyboard
            for button in row
        ]
        assert "🛠 Игра и комнаты" in labels
        assert "💬 Другой вопрос" in labels
        # Картинка поддержки с подписью и темами — одно сообщение.
        assert any(photo.chat_id == OWNER_ID for photo in app.session.photos)

        # Из поддержки — назад к приветствию с темами.
        await app.press(OWNER_ID, "sup:start")
        assert "поддержка ChessMafia" in app.last_to(OWNER_ID)

        # И из поддержки — в главное меню.
        await app.press(OWNER_ID, "m:back")
        assert "Шахматная мафия" in app.last_to(OWNER_ID)
        support.reset()

    asyncio.run(scenario())


def test_group_admin_gets_manage_rights_without_being_owner(app, monkeypatch):
    patch_roles(
        monkeypatch,
        {1: roles.JOSEPH, 2: roles.POLEMIC, 3: roles.HONEST, 4: roles.HONEST},
    )
    app.session.member_statuses[(GROUP_ID, 2)] = "administrator"

    async def scenario():
        await prepare_lobby(app)

        # Обычный участник без админки получает отказ.
        await app.press(3, "r:panel", in_private=False)
        assert "админ" in (app.last_answer().text or "")
        await app.press(3, "r:allow", in_private=False)
        assert "админ" in (app.last_answer().text or "")

        # Админ группы открывает панель управления комнатой.
        await app.press(2, "r:panel", in_private=False)
        assert "Управление комнатой" in app.last_to(GROUP_ID)
        assert set(app.buttons_for(GROUP_ID)) == {
            "r:open",
            "r:close",
            "r:members",
            "r:kick",
            "r:start",
            "r:end",
            "r:allow",
            "r:hide",
        }

        # Админ включает внешнее присоединение к комнатам группы.
        await app.press(2, "r:allow", in_private=False)
        assert "разрешено" in (app.last_answer().text or "")
        assert db.get_allow_external(app.conn, GROUP_ID)

        # Админ запускает партию без прав владельца бота.
        await app.press(2, "r:start", in_private=False)
        game = db.fetch_active_game_by_chat(app.conn, GROUP_ID)
        assert game is not None
        assert game["phase"] == "night"

    asyncio.run(scenario())
