"""Проверка комнат и лобби: создание, вступление, закрытие, лимиты."""
from __future__ import annotations

import pytest

from bot import db, rooms
from bot.rooms import (
    AlreadyInRoomError,
    NotEnoughPlayersError,
    PlayerInAnotherRoomError,
    RoomAlreadyExistsError,
    RoomClosedError,
    RoomNotFoundError,
    STATUS_CLOSED,
    STATUS_OPEN,
)


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "rooms.db"
    db.init_db(db_path)
    connection = db.connect(db_path)
    try:
        yield connection
    finally:
        connection.close()


def test_create_room_has_unique_id_and_open_status(conn):
    first = rooms.create_room(conn, chat_id=-1001)
    second = rooms.create_room(conn, chat_id=-1002)

    assert first.id != second.id
    assert first.status == STATUS_OPEN
    assert first.phase == "lobby"
    assert first.chat_id == -1001
    assert rooms.get_room(conn, first.id) == first


def test_second_active_room_in_same_chat_rejected(conn):
    rooms.create_room(conn, chat_id=-1001)

    with pytest.raises(RoomAlreadyExistsError):
        rooms.create_room(conn, chat_id=-1001)

    assert conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 1


def test_join_and_list_members(conn):
    room = rooms.create_room(conn, chat_id=-1001)
    rooms.join_room(conn, room.id, 10, "alice")
    rooms.join_room(conn, room.id, 20, None)

    members = rooms.get_members(conn, room.id)

    assert members == [
        rooms.Member(user_id=10, username="alice"),
        rooms.Member(user_id=20, username=None),
    ]


def test_repeated_join_rejected(conn):
    room = rooms.create_room(conn, chat_id=-1001)
    rooms.join_room(conn, room.id, 10, "alice")

    with pytest.raises(AlreadyInRoomError):
        rooms.join_room(conn, room.id, 10, "alice")

    assert len(rooms.get_members(conn, room.id)) == 1


def test_player_cannot_be_in_two_active_rooms(conn):
    first = rooms.create_room(conn, chat_id=-1001)
    second = rooms.create_room(conn, chat_id=-1002)
    rooms.join_room(conn, first.id, 10, "alice")

    with pytest.raises(PlayerInAnotherRoomError):
        rooms.join_room(conn, second.id, 10, "alice")

    assert rooms.get_members(conn, second.id) == []


def test_joining_closed_room_rejected(conn):
    room = rooms.create_room(conn, chat_id=-1001)
    rooms.close_room(conn, room.id)

    with pytest.raises(RoomClosedError):
        rooms.join_room(conn, room.id, 10, "alice")

    assert rooms.get_members(conn, room.id) == []


def test_close_room_changes_status_and_is_idempotent(conn):
    room = rooms.create_room(conn, chat_id=-1001)

    closed = rooms.close_room(conn, room.id)
    again = rooms.close_room(conn, room.id)

    assert closed.status == STATUS_CLOSED
    assert again == closed
    assert rooms.get_room(conn, room.id).status == STATUS_CLOSED


def test_closed_room_does_not_block_new_room_in_same_chat(conn):
    old = rooms.create_room(conn, chat_id=-1001)
    rooms.join_room(conn, old.id, 10, "alice")
    rooms.close_room(conn, old.id)

    new = rooms.create_room(conn, chat_id=-1001)

    assert new.id != old.id
    assert new.status == STATUS_OPEN
    assert [m.user_id for m in rooms.get_members(conn, old.id)] == [10]


def test_closed_room_does_not_block_player_in_other_room(conn):
    first = rooms.create_room(conn, chat_id=-1001)
    second = rooms.create_room(conn, chat_id=-1002)
    rooms.join_room(conn, first.id, 10, "alice")
    rooms.close_room(conn, first.id)

    rooms.join_room(conn, second.id, 10, "alice")

    assert [m.user_id for m in rooms.get_members(conn, second.id)] == [10]


def test_min_players_boundary(conn):
    room = rooms.create_room(conn, chat_id=-1001)
    for user_id in (10, 20, 30):
        rooms.join_room(conn, room.id, user_id)

    with pytest.raises(NotEnoughPlayersError):
        rooms.check_min_players(conn, room.id)

    rooms.join_room(conn, room.id, 40)
    rooms.check_min_players(conn, room.id)


def test_unknown_room_errors(conn):
    with pytest.raises(RoomNotFoundError):
        rooms.get_room(conn, 999)
    with pytest.raises(RoomNotFoundError):
        rooms.get_members(conn, 999)
    with pytest.raises(RoomNotFoundError):
        rooms.join_room(conn, 999, 10)
    with pytest.raises(RoomNotFoundError):
        rooms.close_room(conn, 999)
    with pytest.raises(RoomNotFoundError):
        rooms.check_min_players(conn, 999)


def test_state_persists_in_sqlite(tmp_path):
    db_path = tmp_path / "persist.db"
    db.init_db(db_path)

    writer = db.connect(db_path)
    try:
        room = rooms.create_room(writer, chat_id=-1001)
        rooms.join_room(writer, room.id, 10, "alice")
        rooms.join_room(writer, room.id, 20, "bob")
    finally:
        writer.close()

    reader = db.connect(db_path)
    try:
        stored = rooms.get_room(reader, room.id)
        members = rooms.get_members(reader, room.id)
        rooms.close_room(reader, room.id)
    finally:
        reader.close()

    assert stored == rooms.Room(id=room.id, chat_id=-1001, status=STATUS_OPEN, phase="lobby")
    assert members == [
        rooms.Member(user_id=10, username="alice"),
        rooms.Member(user_id=20, username="bob"),
    ]

    reader = db.connect(db_path)
    try:
        assert rooms.get_room(reader, room.id).status == STATUS_CLOSED
    finally:
        reader.close()
