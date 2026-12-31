"""Работа с SQLite. Единственное место, где пишется SQL."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path("data/chess_mafia.db")
DB_PATH.parent.mkdir(exist_ok=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    phase TEXT NOT NULL DEFAULT 'lobby',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_one_open_per_chat
    ON rooms(chat_id) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS players (
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    username TEXT,
    name TEXT,
    joined_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (room_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_players_user ON players(user_id);

CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'finished')),
    phase TEXT NOT NULL DEFAULT 'night' CHECK (phase IN ('night', 'day', 'finished')),
    stage TEXT NOT NULL DEFAULT 'vandal',
    night_number INTEGER NOT NULL DEFAULT 1,
    day_number INTEGER NOT NULL DEFAULT 0,
    day_stage TEXT NOT NULL DEFAULT 'nomination',
    day_nominee INTEGER,
    day_round INTEGER NOT NULL DEFAULT 1,
    day_final_message_id INTEGER,
    pending_vandal_target INTEGER,
    papik_last_target INTEGER,
    polemic_self_protect_used INTEGER NOT NULL DEFAULT 0,
    cheaters_lost INTEGER NOT NULL DEFAULT 0,
    winner TEXT,
    end_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_games_one_active_chat
    ON games(chat_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS game_players (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    username TEXT,
    name TEXT,
    role_id TEXT NOT NULL,
    alive INTEGER NOT NULL DEFAULT 1,
    lover_life_used INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_game_players_user ON game_players(user_id);

CREATE TABLE IF NOT EXISTS night_actions (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    night_number INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    result TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (game_id, night_number, user_id)
);

CREATE TABLE IF NOT EXISTS night_results (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    night_number INTEGER NOT NULL,
    vandal_target_id INTEGER,
    cheater_target_id INTEGER,
    killed_ids TEXT NOT NULL,
    saved_ids TEXT NOT NULL,
    lover_ids TEXT NOT NULL,
    joseph_destroyed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (game_id, night_number)
);

CREATE TABLE IF NOT EXISTS day_votes (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    day_number INTEGER NOT NULL,
    voter_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (game_id, day_number, voter_id)
);

CREATE TABLE IF NOT EXISTS day_results (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    day_number INTEGER NOT NULL,
    eliminated_id INTEGER,
    tied INTEGER NOT NULL DEFAULT 0,
    no_votes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (game_id, day_number)
);

CREATE TABLE IF NOT EXISTS day_final_votes (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    day_number INTEGER NOT NULL,
    voter_id INTEGER NOT NULL,
    keep INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (game_id, day_number, voter_id)
);

CREATE TABLE IF NOT EXISTS game_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_game_events_game ON game_events(game_id, id);

CREATE TABLE IF NOT EXISTS group_settings (
    chat_id INTEGER PRIMARY KEY,
    allow_external INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ratings (
    user_id INTEGER PRIMARY KEY,
    rating REAL NOT NULL DEFAULT 1500,
    rd REAL NOT NULL DEFAULT 350,
    sigma REAL NOT NULL DEFAULT 0.06,
    games INTEGER NOT NULL DEFAULT 0,
    unrated_wins INTEGER NOT NULL DEFAULT 0,
    username TEXT,
    name TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS rating_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_rating_events_game ON rating_events(game_id);
"""


class DuplicateRecordError(Exception):
    """Попытка повторно записать действие или голос."""


def connect(db_path: str | Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Колонки, добавленные в существующие таблицы позже: безопасная миграция
# старой базы без её удаления. Новые таблицы создаёт SCHEMA.
_COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "rooms": {
        "status": "TEXT NOT NULL DEFAULT 'open'",
        "phase": "TEXT NOT NULL DEFAULT 'lobby'",
        "created_at": "TEXT NOT NULL DEFAULT ''",
        "owner_user_id": "INTEGER",
        "title": "TEXT",
    },
    "players": {
        "username": "TEXT",
        "name": "TEXT",
        "joined_at": "TEXT NOT NULL DEFAULT ''",
    },
    "game_players": {
        "name": "TEXT",
    },
    "games": {
        "day_stage": "TEXT NOT NULL DEFAULT 'nomination'",
        "day_nominee": "INTEGER",
        "day_round": "INTEGER NOT NULL DEFAULT 1",
        "day_final_message_id": "INTEGER",
        "site_launched": "INTEGER NOT NULL DEFAULT 0",
        "recruiter_last_night": "INTEGER",
        "provoked": "INTEGER NOT NULL DEFAULT 0",
    },
}


def _migrate_columns(conn: sqlite3.Connection) -> None:
    for table, columns in _COLUMN_MIGRATIONS.items():
        existing = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                )


def init_db(db_path: str | Path = DB_PATH) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _migrate_columns(conn)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def insert_room(
    conn: sqlite3.Connection,
    chat_id: int,
    owner_user_id: int | None = None,
    title: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO rooms (chat_id, owner_user_id, title) VALUES (?, ?, ?)",
        (chat_id, owner_user_id, title),
    )
    return int(cur.lastrowid)


def fetch_room(conn: sqlite3.Connection, room_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rooms WHERE id = ?",
        (room_id,),
    ).fetchone()


def fetch_open_room(
    conn: sqlite3.Connection,
    chat_id: int,
    active_status: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rooms WHERE chat_id = ? AND status = ?",
        (chat_id, active_status),
    ).fetchone()


def fetch_latest_room(conn: sqlite3.Connection, chat_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rooms WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
        (chat_id,),
    ).fetchone()


def fetch_joinable_rooms(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Открытые комнаты групп, разрешивших внешнее присоединение."""
    return conn.execute(
        "SELECT r.id, r.chat_id, r.title, COUNT(p.user_id) AS member_count "
        "FROM rooms r "
        "JOIN group_settings gs ON gs.chat_id = r.chat_id AND gs.allow_external = 1 "
        "LEFT JOIN players p ON p.room_id = r.id "
        "WHERE r.status = 'open' "
        "GROUP BY r.id ORDER BY r.id"
    ).fetchall()


def fetch_room_member_count(conn: sqlite3.Connection, room_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM players WHERE room_id = ?", (room_id,)
        ).fetchone()[0]
    )


def update_room_status(conn: sqlite3.Connection, room_id: int, status: str) -> None:
    conn.execute("UPDATE rooms SET status = ? WHERE id = ?", (status, room_id))


def fetch_member(conn: sqlite3.Connection, room_id: int, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT user_id, username FROM players WHERE room_id = ? AND user_id = ?",
        (room_id, user_id),
    ).fetchone()


def fetch_room_members(conn: sqlite3.Connection, room_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT user_id, username, name FROM players WHERE room_id = ? ORDER BY joined_at, rowid",
        (room_id,),
    ).fetchall()


def insert_member(
    conn: sqlite3.Connection,
    room_id: int,
    user_id: int,
    username: str | None = None,
    name: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO players (room_id, user_id, username, name) VALUES (?, ?, ?, ?)",
        (room_id, user_id, username, name),
    )


def fetch_active_room_for_user(
    conn: sqlite3.Connection,
    user_id: int,
    active_status: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT r.id, r.chat_id, r.status, r.phase "
        "FROM rooms r JOIN players p ON p.room_id = r.id "
        "WHERE p.user_id = ? AND r.status = ? "
        "ORDER BY r.id LIMIT 1",
        (user_id, active_status),
    ).fetchone()


def update_room_phase(conn: sqlite3.Connection, room_id: int, phase: str) -> None:
    conn.execute("UPDATE rooms SET phase = ? WHERE id = ?", (phase, room_id))


# --- Партии -----------------------------------------------------------------

GAME_MUTABLE_FIELDS = frozenset(
    {
        "stage",
        "phase",
        "status",
        "night_number",
        "day_number",
        "day_stage",
        "day_nominee",
        "day_round",
        "day_final_message_id",
        "pending_vandal_target",
        "papik_last_target",
        "polemic_self_protect_used",
        "cheaters_lost",
        "winner",
        "end_reason",
        "site_launched",
        "recruiter_last_night",
        "provoked",
    }
)


def insert_game(
    conn: sqlite3.Connection,
    room_id: int,
    chat_id: int,
    stage: str,
    night_number: int = 1,
) -> int:
    cur = conn.execute(
        "INSERT INTO games (room_id, chat_id, stage, night_number) VALUES (?, ?, ?, ?)",
        (room_id, chat_id, stage, night_number),
    )
    return int(cur.lastrowid)


def delete_game(conn: sqlite3.Connection, game_id: int) -> None:
    conn.execute("DELETE FROM games WHERE id = ?", (game_id,))


def fetch_game(conn: sqlite3.Connection, game_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()


def fetch_active_game_by_chat(conn: sqlite3.Connection, chat_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM games WHERE chat_id = ? AND status = 'active' ORDER BY id LIMIT 1",
        (chat_id,),
    ).fetchone()


def fetch_active_games(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM games WHERE status = 'active' ORDER BY id"
    ).fetchall()


def has_active_game_in_chat(conn: sqlite3.Connection, chat_id: int) -> bool:
    return fetch_active_game_by_chat(conn, chat_id) is not None


def fetch_active_game_for_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT g.* FROM games g JOIN game_players gp ON gp.game_id = g.id "
        "WHERE gp.user_id = ? AND g.status = 'active' ORDER BY g.id LIMIT 1",
        (user_id,),
    ).fetchone()


def update_game(conn: sqlite3.Connection, game_id: int, **fields: object) -> None:
    unknown = set(fields) - GAME_MUTABLE_FIELDS
    if unknown:
        raise ValueError(f"Недопустимые поля партии: {sorted(unknown)}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(
        f"UPDATE games SET {assignments} WHERE id = ?",
        (*fields.values(), game_id),
    )


def finish_game(
    conn: sqlite3.Connection,
    game_id: int,
    room_id: int,
    winner: str | None,
    end_reason: str,
) -> None:
    conn.execute(
        "UPDATE games SET status = 'finished', phase = 'finished', winner = ?, "
        "end_reason = ?, finished_at = datetime('now') WHERE id = ?",
        (winner, end_reason, game_id),
    )
    update_room_phase(conn, room_id, "finished")


def insert_game_player(
    conn: sqlite3.Connection,
    game_id: int,
    user_id: int,
    username: str | None,
    role_id: str,
    name: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO game_players (game_id, user_id, username, name, role_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (game_id, user_id, username, name, role_id),
    )


def fetch_game_players(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM game_players WHERE game_id = ? ORDER BY rowid",
        (game_id,),
    ).fetchall()


def fetch_game_player(
    conn: sqlite3.Connection, game_id: int, user_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM game_players WHERE game_id = ? AND user_id = ?",
        (game_id, user_id),
    ).fetchone()


def mark_game_player_dead(conn: sqlite3.Connection, game_id: int, user_id: int) -> None:
    conn.execute(
        "UPDATE game_players SET alive = 0 WHERE game_id = ? AND user_id = ?",
        (game_id, user_id),
    )


def update_game_player_role(
    conn: sqlite3.Connection, game_id: int, user_id: int, role_id: str
) -> None:
    """Смена роли в ходе партии: вербовка делает мирного читером."""
    conn.execute(
        "UPDATE game_players SET role_id = ? WHERE game_id = ? AND user_id = ?",
        (role_id, game_id, user_id),
    )


# Колонка game_players.lover_life_used осталась от отменённой доп. жизни
# Любителя и больше не обновляется: правило заменено на бросок 50/50.


# --- Ночные действия и результаты -------------------------------------------


def insert_night_action(
    conn: sqlite3.Connection,
    game_id: int,
    night_number: int,
    user_id: int,
    action_type: str,
    target_id: int,
    result: str | None = None,
) -> None:
    try:
        conn.execute(
            "INSERT INTO night_actions "
            "(game_id, night_number, user_id, action_type, target_id, result) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (game_id, night_number, user_id, action_type, target_id, result),
        )
    except sqlite3.IntegrityError as exc:
        raise DuplicateRecordError("Действие уже записано") from exc


def fetch_night_actions(
    conn: sqlite3.Connection, game_id: int, night_number: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM night_actions WHERE game_id = ? AND night_number = ? ORDER BY rowid",
        (game_id, night_number),
    ).fetchall()


def fetch_night_action(
    conn: sqlite3.Connection, game_id: int, night_number: int, user_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM night_actions WHERE game_id = ? AND night_number = ? AND user_id = ?",
        (game_id, night_number, user_id),
    ).fetchone()


def insert_night_result(
    conn: sqlite3.Connection,
    game_id: int,
    night_number: int,
    *,
    vandal_target_id: int | None,
    cheater_target_id: int | None,
    killed_ids: str,
    saved_ids: str,
    lover_ids: str,
    joseph_destroyed: bool,
) -> None:
    conn.execute(
        "INSERT INTO night_results "
        "(game_id, night_number, vandal_target_id, cheater_target_id, killed_ids, "
        "saved_ids, lover_ids, joseph_destroyed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            game_id,
            night_number,
            vandal_target_id,
            cheater_target_id,
            killed_ids,
            saved_ids,
            lover_ids,
            int(joseph_destroyed),
        ),
    )


def fetch_night_result(
    conn: sqlite3.Connection, game_id: int, night_number: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM night_results WHERE game_id = ? AND night_number = ?",
        (game_id, night_number),
    ).fetchone()


def fetch_night_results(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM night_results WHERE game_id = ? ORDER BY night_number",
        (game_id,),
    ).fetchall()


def fetch_day_results(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM day_results WHERE game_id = ? ORDER BY day_number",
        (game_id,),
    ).fetchall()


# --- Дневное голосование ----------------------------------------------------


def insert_day_vote(
    conn: sqlite3.Connection,
    game_id: int,
    day_number: int,
    voter_id: int,
    target_id: int,
) -> None:
    try:
        conn.execute(
            "INSERT INTO day_votes (game_id, day_number, voter_id, target_id) "
            "VALUES (?, ?, ?, ?)",
            (game_id, day_number, voter_id, target_id),
        )
    except sqlite3.IntegrityError as exc:
        raise DuplicateRecordError("Голос уже записан") from exc


def fetch_day_votes(
    conn: sqlite3.Connection, game_id: int, day_number: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM day_votes WHERE game_id = ? AND day_number = ? ORDER BY rowid",
        (game_id, day_number),
    ).fetchall()


def fetch_day_vote(
    conn: sqlite3.Connection, game_id: int, day_number: int, voter_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM day_votes WHERE game_id = ? AND day_number = ? AND voter_id = ?",
        (game_id, day_number, voter_id),
    ).fetchone()


def insert_day_result(
    conn: sqlite3.Connection,
    game_id: int,
    day_number: int,
    *,
    eliminated_id: int | None,
    tied: bool,
    no_votes: bool,
) -> None:
    conn.execute(
        "INSERT INTO day_results (game_id, day_number, eliminated_id, tied, no_votes) "
        "VALUES (?, ?, ?, ?, ?)",
        (game_id, day_number, eliminated_id, int(tied), int(no_votes)),
    )


def fetch_day_result(
    conn: sqlite3.Connection, game_id: int, day_number: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM day_results WHERE game_id = ? AND day_number = ?",
        (game_id, day_number),
    ).fetchone()


def delete_day_votes(conn: sqlite3.Connection, game_id: int, day_number: int) -> None:
    """Сбросить голоса номинации (переголосование)."""
    conn.execute(
        "DELETE FROM day_votes WHERE game_id = ? AND day_number = ?",
        (game_id, day_number),
    )


# --- Финальное голосование 👍/👎 --------------------------------------------


def insert_day_final_vote(
    conn: sqlite3.Connection,
    game_id: int,
    day_number: int,
    voter_id: int,
    keep: bool,
) -> None:
    try:
        conn.execute(
            "INSERT INTO day_final_votes (game_id, day_number, voter_id, keep) "
            "VALUES (?, ?, ?, ?)",
            (game_id, day_number, voter_id, int(keep)),
        )
    except sqlite3.IntegrityError as exc:
        raise DuplicateRecordError("Голос уже записан") from exc


def fetch_day_final_votes(
    conn: sqlite3.Connection, game_id: int, day_number: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM day_final_votes WHERE game_id = ? AND day_number = ? "
        "ORDER BY rowid",
        (game_id, day_number),
    ).fetchall()


def fetch_day_final_vote(
    conn: sqlite3.Connection, game_id: int, day_number: int, voter_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM day_final_votes WHERE game_id = ? AND day_number = ? "
        "AND voter_id = ?",
        (game_id, day_number, voter_id),
    ).fetchone()


# --- Журнал партии -----------------------------------------------------------


def insert_event(
    conn: sqlite3.Connection, game_id: int, kind: str, text: str
) -> None:
    conn.execute(
        "INSERT INTO game_events (game_id, kind, text) VALUES (?, ?, ?)",
        (game_id, kind, text),
    )


def fetch_events(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT kind, text, created_at FROM game_events "
        "WHERE game_id = ? ORDER BY id",
        (game_id,),
    ).fetchall()


# --- Настройки групп ---------------------------------------------------------


def get_allow_external(conn: sqlite3.Connection, chat_id: int) -> bool:
    row = conn.execute(
        "SELECT allow_external FROM group_settings WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    return bool(row and row["allow_external"])


def set_allow_external(conn: sqlite3.Connection, chat_id: int, value: bool) -> None:
    conn.execute(
        "INSERT INTO group_settings (chat_id, allow_external) VALUES (?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET allow_external = excluded.allow_external",
        (chat_id, int(value)),
    )


# --- Последняя партия чата ---------------------------------------------------


def fetch_latest_game_by_chat(conn: sqlite3.Connection, chat_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM games WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
        (chat_id,),
    ).fetchone()


def fetch_latest_game_for_user(
    conn: sqlite3.Connection, user_id: int
) -> sqlite3.Row | None:
    """Последняя партия, в которой игрок участвовал (для «Истории» в ЛС)."""
    return conn.execute(
        """
        SELECT g.* FROM games g
        JOIN game_players p ON p.game_id = g.id
        WHERE p.user_id = ?
        ORDER BY g.id DESC LIMIT 1
        """,
        (user_id,),
    ).fetchone()


# --- Рейтинг Glicko-2 ---------------------------------------------------------


def fetch_rating(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ratings WHERE user_id = ?", (user_id,)
    ).fetchone()


def upsert_rating(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    rating: float,
    rd: float,
    sigma: float,
    games: int,
    unrated_wins: int,
    username: str | None = None,
    name: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ratings "
        "(user_id, rating, rd, sigma, games, unrated_wins, username, name) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "rating = excluded.rating, rd = excluded.rd, sigma = excluded.sigma, "
        "games = excluded.games, unrated_wins = excluded.unrated_wins, "
        "username = COALESCE(excluded.username, ratings.username), "
        "name = COALESCE(excluded.name, ratings.name), "
        "updated_at = datetime('now')",
        (user_id, rating, rd, sigma, games, unrated_wins, username, name),
    )


def fetch_rating_board(
    conn: sqlite3.Connection, limit: int = 10
) -> list[sqlite3.Row]:
    """Топ игроков с рейтинговыми партиями."""
    return conn.execute(
        "SELECT user_id, username, name, rating, rd, games FROM ratings "
        "WHERE games > 0 ORDER BY rating DESC, user_id ASC LIMIT ?",
        (limit,),
    ).fetchall()


def insert_rating_event(
    conn: sqlite3.Connection, game_id: int, user_id: int, kind: str
) -> None:
    conn.execute(
        "INSERT INTO rating_events (game_id, user_id, kind) VALUES (?, ?, ?)",
        (game_id, user_id, kind),
    )


def fetch_rating_events(
    conn: sqlite3.Connection, game_id: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT user_id, kind FROM rating_events WHERE game_id = ? ORDER BY id",
        (game_id,),
    ).fetchall()
