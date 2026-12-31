"""Игровые комнаты и лобби. Без Telegram и без игровых ролей."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from bot import db

MIN_PLAYERS = 4
MAX_PLAYERS = 30

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"


class RoomError(Exception):
    """Ошибка операции с комнатой."""


class RoomNotFoundError(RoomError):
    pass


class RoomClosedError(RoomError):
    pass


class RoomAlreadyExistsError(RoomError):
    pass


class AlreadyInRoomError(RoomError):
    pass


class PlayerInAnotherRoomError(RoomError):
    pass


class NotEnoughPlayersError(RoomError):
    pass


class RoomFullError(RoomError):
    pass


@dataclass(frozen=True)
class Room:
    id: int
    chat_id: int
    status: str
    phase: str
    owner_user_id: int | None = None
    title: str | None = None


@dataclass(frozen=True)
class Member:
    user_id: int
    username: str | None
    name: str | None = None


def _to_room(row: sqlite3.Row) -> Room:
    columns = set(row.keys())
    return Room(
        id=row["id"],
        chat_id=row["chat_id"],
        status=row["status"],
        phase=row["phase"],
        owner_user_id=row["owner_user_id"] if "owner_user_id" in columns else None,
        title=row["title"] if "title" in columns else None,
    )


def get_room(conn: sqlite3.Connection, room_id: int) -> Room:
    row = db.fetch_room(conn, room_id)
    if row is None:
        raise RoomNotFoundError(f"Комната {room_id} не найдена")
    return _to_room(row)


def find_open_room(conn: sqlite3.Connection, chat_id: int) -> Room | None:
    """Найти открытую комнату в чате. Если её нет — None."""
    row = db.fetch_open_room(conn, chat_id, STATUS_OPEN)
    return _to_room(row) if row is not None else None


def find_latest_room(conn: sqlite3.Connection, chat_id: int) -> Room | None:
    """Найти последнюю комнату чата в любом статусе. Если комнат нет — None."""
    row = db.fetch_latest_room(conn, chat_id)
    return _to_room(row) if row is not None else None


def create_room(
    conn: sqlite3.Connection,
    chat_id: int,
    *,
    owner_user_id: int | None = None,
    title: str | None = None,
) -> Room:
    """Создать комнату в чате. В одном чате — одна активная комната или партия."""
    if db.has_active_game_in_chat(conn, chat_id):
        raise RoomAlreadyExistsError(f"В чате {chat_id} уже идёт активная партия")
    try:
        room_id = db.insert_room(conn, chat_id, owner_user_id, title)
    except sqlite3.IntegrityError as exc:
        raise RoomAlreadyExistsError(f"В чате {chat_id} уже есть активная комната") from exc
    return get_room(conn, room_id)


def get_members(conn: sqlite3.Connection, room_id: int) -> list[Member]:
    get_room(conn, room_id)
    rows = db.fetch_room_members(conn, room_id)
    columns = set(rows[0].keys()) if rows else set()
    return [
        Member(
            user_id=row["user_id"],
            username=row["username"],
            name=row["name"] if "name" in columns else None,
        )
        for row in rows
    ]


def join_room(
    conn: sqlite3.Connection,
    room_id: int,
    user_id: int,
    username: str | None = None,
    *,
    name: str | None = None,
) -> None:
    """Добавить игрока в открытую комнату. Повторное вступление запрещено."""
    with db.transaction(conn):
        row = db.fetch_room(conn, room_id)
        if row is None:
            raise RoomNotFoundError(f"Комната {room_id} не найдена")
        if row["status"] != STATUS_OPEN:
            raise RoomClosedError(f"Комната {room_id} закрыта")
        if db.fetch_member(conn, room_id, user_id) is not None:
            raise AlreadyInRoomError(f"Игрок {user_id} уже в комнате {room_id}")
        if len(db.fetch_room_members(conn, room_id)) >= MAX_PLAYERS:
            raise RoomFullError(
                f"В комнате {room_id} уже {MAX_PLAYERS} игроков"
            )
        active = db.fetch_active_room_for_user(conn, user_id, STATUS_OPEN)
        if active is not None:
            raise PlayerInAnotherRoomError(
                f"Игрок {user_id} уже находится в активной комнате {active['id']}"
            )
        active_game = db.fetch_active_game_for_user(conn, user_id)
        if active_game is not None:
            raise PlayerInAnotherRoomError(
                f"Игрок {user_id} уже участвует в активной партии {active_game['id']}"
            )
        db.insert_member(conn, room_id, user_id, username, name)


def close_room(conn: sqlite3.Connection, room_id: int) -> Room:
    """Закрыть комнату. Повторное закрытие безопасно."""
    room = get_room(conn, room_id)
    if room.status == STATUS_CLOSED:
        return room
    db.update_room_status(conn, room_id, STATUS_CLOSED)
    return get_room(conn, room_id)


def remove_member(conn: sqlite3.Connection, room_id: int, user_id: int) -> None:
    """Удалить игрока из открытой комнаты до старта партии."""
    room = get_room(conn, room_id)
    if room.status != STATUS_OPEN:
        raise RoomClosedError(f"Комната {room_id} закрыта")
    with db.transaction(conn):
        if db.fetch_member(conn, room_id, user_id) is None:
            raise RoomNotFoundError(f"Игрок {user_id} не в комнате {room_id}")
        conn.execute(
            "DELETE FROM players WHERE room_id = ? AND user_id = ?",
            (room_id, user_id),
        )


def find_joinable_rooms(conn: sqlite3.Connection) -> list[Room]:
    """Открытые комнаты групп, чьи владельцы разрешили внешнее присоединение."""
    return [
        Room(
            id=row["id"],
            chat_id=row["chat_id"],
            status=STATUS_OPEN,
            phase="lobby",
            title=row["title"],
        )
        for row in db.fetch_joinable_rooms(conn)
    ]


def check_min_players(conn: sqlite3.Connection, room_id: int) -> None:
    """Проверить, что в комнате достаточно игроков для старта."""
    members = get_members(conn, room_id)
    if len(members) < MIN_PLAYERS:
        raise NotEnoughPlayersError(
            f"В комнате {len(members)} игроков, нужно минимум {MIN_PLAYERS}"
        )
