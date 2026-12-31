"""Общие фикстуры тестов."""
from __future__ import annotations

import itertools
import random
from dataclasses import dataclass
from pathlib import Path

import pytest

from bot import db
from bot.messenger import Keyboard


@dataclass(frozen=True)
class SentMessage:
    chat_id: int
    text: str
    buttons: Keyboard | None
    message_id: int = 0


class RecordingMessenger:
    def __init__(self) -> None:
        self.attempted: list[SentMessage] = []
        self.sent: list[SentMessage] = []
        self.photos: list[tuple[int, str]] = []
        self.animations: list[tuple[int, str]] = []
        self.fail_chats: set[int] = set()
        self.fail_animations: set[int] = set()
        self.not_admin_chats: set[int] = set()
        self.edits: list[tuple[int, int, str]] = []
        self.restricted: list[tuple[int, int]] = []
        self.unrestricted: list[tuple[int, int]] = []
        self.member_statuses: dict[tuple[int, int], str] = {}
        self._message_ids = itertools.count(1)

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> int | None:
        message_id = next(self._message_ids)
        message = SentMessage(
            chat_id=chat_id,
            text=text,
            buttons=buttons,
            message_id=message_id,
        )
        self.attempted.append(message)
        if chat_id in self.fail_chats:
            return None
        self.sent.append(message)
        return message_id

    async def send_animation(
        self,
        chat_id: int,
        animation: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        if chat_id in self.fail_chats or chat_id in self.fail_animations:
            return None
        message_id = next(self._message_ids)
        self.animations.append((chat_id, animation.name))
        if caption is not None:
            self.sent.append(
                SentMessage(
                    chat_id=chat_id,
                    text=caption,
                    buttons=buttons,
                    message_id=message_id,
                )
            )
        return message_id

    async def send_photo(
        self,
        chat_id: int,
        photo: Path,
        *,
        caption: str | None = None,
        buttons: Keyboard | None = None,
    ) -> int | None:
        if chat_id in self.fail_chats:
            return None
        message_id = next(self._message_ids)
        self.photos.append((chat_id, photo.name))
        if caption is not None:
            # Подпись игрок видит как обычное сообщение.
            self.sent.append(
                SentMessage(
                    chat_id=chat_id,
                    text=caption,
                    buttons=buttons,
                    message_id=message_id,
                )
            )
        return message_id

    async def bot_has_admin(self, chat_id: int) -> bool:
        return chat_id not in self.not_admin_chats

    async def edit(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> bool:
        if chat_id in self.fail_chats:
            return False
        self.edits.append((chat_id, message_id, text))
        return True

    async def restrict(self, chat_id: int, user_id: int, until_date: int) -> bool:
        self.restricted.append((chat_id, user_id))
        return True

    async def unrestrict(self, chat_id: int, user_id: int) -> bool:
        self.unrestricted.append((chat_id, user_id))
        return True

    def to(self, chat_id: int) -> list[SentMessage]:
        return [message for message in self.sent if message.chat_id == chat_id]

    def texts(self, chat_id: int | None = None) -> list[str]:
        source = self.sent if chat_id is None else self.to(chat_id)
        return [message.text for message in source]


@pytest.fixture
def rng() -> random.Random:
    return random.Random(42)


class ScriptedRng(random.Random):
    """Random с заранее заданными значениями random(); остальное — обычный Random."""

    def __init__(self, seed, values):
        super().__init__(seed)
        self._values = list(values)
        self.random_calls = 0

    def random(self):
        self.random_calls += 1
        if self._values:
            return self._values.pop(0)
        return super().random()

    def getrandbits(self, k):
        # Нужен в __dict__ подкласса: иначе Python выбирает _randbelow без
        # getrandbits, и choice/range начинают потреблять scripted значения.
        return super().getrandbits(k)


@pytest.fixture
def messenger() -> RecordingMessenger:
    return RecordingMessenger()


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "game.db"
    db.init_db(db_path)
    connection = db.connect(db_path)
    try:
        yield connection
    finally:
        connection.close()
