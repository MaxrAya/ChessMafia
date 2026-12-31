"""Игровой цикл партии: состояние, ночь, день и победа. Без Telegram и SQL."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass

from bot import abilities, checks, db, distribution, elo, photos, roles, rooms, win
from bot.abilities import GameState
from bot.checks import CheckResult
from bot.config import Config
from bot.distribution import MIN_PLAYERS
from bot.messenger import Keyboard, Messenger
from bot.roles import Side
from bot.texts import ROLE_DESCRIPTIONS, get_text
from bot.win import Winner

logger = logging.getLogger(__name__)

STAGE_ORDER = (
    "vandal",
    "papik",
    "recruiter",
    "cheaters",
    "polemic",
    "chess_ray",
    "kramnik",
    "programmer",
)
STAGE_ROLES: dict[str, set[str]] = {
    "vandal": {roles.VANDAL},
    "papik": {roles.PAPIK},
    "cheaters": {roles.JOSEPH, roles.CHEATER},
    "polemic": {roles.POLEMIC},
    "chess_ray": {roles.CHESS_RAY},
    "kramnik": {roles.KRAMNIK},
    "programmer": {roles.PROGRAMMER},
    "recruiter": {roles.RECRUITER},
}
ROLE_STAGE: dict[str, str] = {
    roles.VANDAL: "vandal",
    roles.PAPIK: "papik",
    roles.JOSEPH: "cheaters",
    roles.CHEATER: "cheaters",
    roles.POLEMIC: "polemic",
    roles.CHESS_RAY: "chess_ray",
    roles.KRAMNIK: "kramnik",
    roles.PROGRAMMER: "programmer",
    roles.RECRUITER: "recruiter",
}
PROMPT_KEYS: dict[str, str] = {
    roles.VANDAL: "private.prompt_vandal",
    roles.PAPIK: "private.prompt_papik",
    roles.CHEATER: "private.prompt_cheater",
    roles.JOSEPH: "private.prompt_joseph",
    roles.LOVER: "private.prompt_lover",
    roles.POLEMIC: "private.prompt_polemic",
    roles.CHESS_RAY: "private.prompt_chess_ray",
    roles.KRAMNIK: "private.prompt_kramnik",
    roles.PROGRAMMER: "private.prompt_programmer",
    roles.RECRUITER: "private.prompt_recruiter",
}
# Глагол на кнопке ночного действия: игрок видит, что именно делает роль.
ROLE_VERBS: dict[str, str] = {
    roles.VANDAL: "🗡 Убрать с доски",
    roles.PAPIK: "🛡 Скрыть",
    roles.CHEATER: "☠️ Снять с доски",
    roles.JOSEPH: "☠️ Снять с доски",
    roles.POLEMIC: "💚 Спасить",
    roles.CHESS_RAY: "📈 Проверить",
    roles.KRAMNIK: "📝 Проверить",
    roles.PROGRAMMER: "📡 Раскрыть фракцию",
    roles.RECRUITER: "🐍 Вербовать",
}
# Фракция для ночной проверки Программиста: честный / читер / нейтрал.
FACTION_NAMES: dict[Side, str] = {
    Side.CIVILIANS: "честный",
    Side.CHEATERS: "читер",
    Side.VANDAL: "нейтрал",
    Side.NEUTRAL: "нейтрал",
}
WINNER_TEXT_KEYS: dict[Winner, str] = {
    Winner.CIVILIANS: "public.win_civilians",
    Winner.CHEATERS: "public.win_cheaters",
    Winner.VANDAL: "public.win_vandal",
    Winner.PROVOCATOR: "public.win_provocator",
}
WINNER_NAMES: dict[Winner, str] = {
    Winner.CIVILIANS: "мирные",
    Winner.CHEATERS: "читеры",
    Winner.VANDAL: "Вандал",
    Winner.PROVOCATOR: "Провокатор",
}
# Цель Провокатора: эти роли, повешенные днём, засчитывают его победу.
PROVOCATOR_TARGETS = (roles.CHESS_RAY, roles.KRAMNIK, roles.POLEMIC)

# Под-фазы дня: номинация → последнее слово → финал 👍/👎.
DAY_NOMINATION = "nomination"
DAY_LAST_WORD = "last_word"
DAY_FINAL = "final"
# Пауза между личными рассылками: не долбить Telegram API и не ловить 429.
DM_SEND_DELAY = 0.05
DAY_STAGES: tuple[str, ...] = (DAY_NOMINATION, DAY_LAST_WORD, DAY_FINAL)
DAY_STAGE_INDEX: dict[str, int] = {
    DAY_NOMINATION: 0,
    DAY_LAST_WORD: 1,
    DAY_FINAL: 2,
}
# Мьют призрака: до конца партии, но не дольше месяца.
GHOST_MUTE_SECONDS = 30 * 24 * 60 * 60
LAST_WORD_LIMIT = 500


def day_stage_of(row) -> str:
    """Под-фаза дня из строки партии; старые строки — номинация."""
    try:
        stage = row["day_stage"]
    except (KeyError, IndexError):
        return DAY_NOMINATION
    return stage if stage in DAY_STAGE_INDEX else DAY_NOMINATION


def day_serial(row) -> str:
    """Ключ таймера дня: у каждой под-фазы и переголосования свой дедлайн."""
    columns = set(row.keys())
    return (
        f"{row['day_number']}-{row['day_round'] if 'day_round' in columns else 1}"
        f"-{day_stage_of(row)}"
    )


class GameError(Exception):
    """Понятная игроку ошибка игрового действия."""


class GameStartError(GameError):
    pass


class GamePermissionError(GameError):
    pass


@dataclass(frozen=True)
class GameStartResult:
    started: bool
    game_id: int | None = None
    failed_user_ids: tuple[int, ...] = ()


def resolve_cheater_votes(
    votes: dict[int, int] | Counter[int],
    rng: random.Random,
) -> int | None:
    """Временное правило: большинство голосов Читеров, при равенстве — RNG."""
    if not votes:
        return None
    counts = Counter(votes.values())
    best = max(counts.values())
    leaders = sorted(target for target, count in counts.items() if count == best)
    if len(leaders) == 1:
        return leaders[0]
    return rng.choice(leaders)


def resolve_day_votes(votes: dict[int, int]) -> tuple[int | None, bool, bool]:
    """Вернуть (исключённый, равенство, голосов не было)."""
    if not votes:
        return None, False, True
    counts = Counter(votes.values())
    best = max(counts.values())
    leaders = [target for target, count in counts.items() if count == best]
    if len(leaders) != 1:
        return None, True, False
    return leaders[0], False, False


def _stage_actors(state: GameState, stage: str) -> list[int]:
    wanted = STAGE_ROLES[stage]
    return sorted(
        user_id
        for user_id, player in state.players.items()
        if player.alive
        and user_id != state.pending_vandal_target
        and player.role_id in wanted
        # Программист выходит на этап только после запуска сайта.
        and (player.role_id != roles.PROGRAMMER or state.site_launched)
    )


def initial_stage(state: GameState) -> str:
    for stage in STAGE_ORDER:
        if _stage_actors(state, stage):
            return stage
    return "done"


def next_stage(state: GameState, current: str) -> str:
    start = STAGE_ORDER.index(current) + 1 if current in STAGE_ORDER else 0
    for stage in STAGE_ORDER[start:]:
        if _stage_actors(state, stage):
            return stage
    return "done"


class GameService:
    def __init__(
        self,
        conn,
        config: Config,
        messenger: Messenger,
        rng: random.Random | None = None,
    ) -> None:
        self.conn = conn
        self.config = config
        self.messenger = messenger
        self.rng = rng if rng is not None else random.Random()
        # Игроки, заглушённые в группе как призраки: снимаем мьют в конце партии.
        self._muted: set[int] = set()

    # --- Вспомогательные функции -------------------------------------------

    def _text(self, key: str, **values: object) -> str:
        return get_text(key, self.rng).format(**values)

    @staticmethod
    def _night_prompt(state: GameState, actor, rows) -> str:
        """Текст ночного запроса: у Вандала видна его цель."""
        text = get_text(PROMPT_KEYS[actor.role_id])
        if actor.role_id == roles.VANDAL and state.pending_vandal_target is not None:
            victim = GameService._label(rows[state.pending_vandal_target])
            text = text.format(victim=victim)
        return text

    async def _send_photo_event(
        self,
        chat_id: int,
        key: str,
        text: str,
        *,
        buttons: Keyboard | None = None,
    ) -> None:
        """Анимация или картинка с подписью; текст — надёжный резерв."""
        animation = photos.animation_for(key)
        if animation is not None:
            message_id = await self.messenger.send_animation(
                chat_id, animation, caption=text, buttons=buttons
            )
            if message_id is not None:
                return
        path = photos.photo_for(key)
        if path is not None:
            message_id = await self.messenger.send_photo(
                chat_id, path, caption=text, buttons=buttons
            )
            if message_id is not None:
                return
        await self.messenger.send(chat_id, text, buttons=buttons)

    def _phase_text(self, key: str) -> str:
        """Текст объявления фазы с указанием длительности таймера."""
        seconds = (
            self.config.night_duration_seconds
            if key == "public.night_start"
            else self.config.day_duration_seconds
        )
        return f"{self._text(key)}\n\n⏳ Таймер фазы: {seconds} с."

    @staticmethod
    def _label(row) -> str:
        try:
            username = row["username"]
        except (KeyError, IndexError):
            username = None
        if username:
            return f"@{username}"
        try:
            name = row["name"]
        except (KeyError, IndexError):
            name = None
        if name:
            return name
        return str(row["user_id"])

    @staticmethod
    def _mention(row) -> str:
        label = html.escape(GameService._label(row))
        return f'<a href="tg://user?id={row["user_id"]}">{label}</a>'

    def _mentions(self, rows) -> str:
        return ", ".join(self._mention(row) for row in rows)

    def _mention_list(self, rows) -> str:
        return "\n".join(f"• {self._mention(row)}" for row in rows)

    def _alive_roster(self, game_id: int) -> str:
        """Список живых игроков с составом ролей — сообщение для группы."""
        rows = [
            row
            for row in db.fetch_game_players(self.conn, game_id)
            if row["alive"]
        ]
        rows.sort(key=lambda row: row["user_id"])
        names = "\n".join(
            f"{index}. {self._mention(row)}"
            for index, row in enumerate(rows, start=1)
        )
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["role_id"]] = counts.get(row["role_id"], 0) + 1
        composition = ", ".join(
            f"{role.emoji} {role.name} - {counts[role.id]}"
            for role in roles.ROLES.values()
            if counts.get(role.id)
        )
        return self._text(
            "public.alive_roster",
            names=names,
            composition=composition,
            count=len(rows),
        )

    def _hydrate(self, game_row) -> tuple[GameState, dict[int, object]]:
        player_rows = db.fetch_game_players(self.conn, game_row["id"])
        state = GameState.from_roles(
            {row["user_id"]: row["role_id"] for row in player_rows}
        )
        for row in player_rows:
            player = state.players[row["user_id"]]
            player.alive = bool(row["alive"])
        state.papik_last_target = game_row["papik_last_target"]
        state.polemic_self_protect_used = bool(game_row["polemic_self_protect_used"])
        state.pending_vandal_target = game_row["pending_vandal_target"]
        state.cheaters_lost = bool(game_row["cheaters_lost"])
        state.site_launched = bool(game_row["site_launched"])
        state.recruiter_last_night = game_row["recruiter_last_night"]
        state.night_number = game_row["night_number"]
        return state, {row["user_id"]: row for row in player_rows}

    def _valid_targets(self, state: GameState, actor_id: int, role_id: str) -> list[int]:
        # Программист действует только после запуска сайта и только если
        # есть живой честный игрок, который получит информацию.
        if role_id == roles.PROGRAMMER:
            if not state.site_launched:
                return []
            if not any(
                player.alive and player.role_id == roles.HONEST
                for player in state.players.values()
            ):
                return []
        # Вербовщик: кулдаун 3 ночи после успешной вербовки.
        if (
            role_id == roles.RECRUITER
            and state.night_number is not None
            and state.recruiter_last_night is not None
            and state.night_number - state.recruiter_last_night
            < abilities.RECRUIT_COOLDOWN_NIGHTS
        ):
            return []

        result: list[int] = []
        # Читеры и Йозеф не выбирают свою сторону: мафия не убивает мафию.
        actor_side = (
            roles.ROLES[role_id].side
            if role_id in {roles.CHEATER, roles.JOSEPH}
            else None
        )
        for target_id in sorted(state.players):
            if (
                role_id == roles.POLEMIC
                and target_id == actor_id
                and state.polemic_self_protect_used
            ):
                continue
            if role_id == roles.PAPIK and target_id == state.papik_last_target:
                continue
            if (
                actor_side is roles.Side.CHEATERS
                and state.players[target_id].side is roles.Side.CHEATERS
            ):
                continue
            # Вербовщик вербует только мирных: Вандал, Папик, Йозеф и читеры нет.
            if (
                role_id == roles.RECRUITER
                and state.players[target_id].side is not roles.Side.CIVILIANS
            ):
                continue
            try:
                abilities.validate_target(
                    state,
                    actor_id,
                    target_id,
                    # Полемик может спасать цель Вандала: лечит ото всех.
                    allow_pending_vandal_target=role_id == roles.POLEMIC,
                )
            except abilities.AbilityError:
                continue
            result.append(target_id)
        return result

    def _stage_complete(self, state: GameState, stage: str, acted_ids: set[int]) -> bool:
        """Этап закрыт, если все его доступные акторы сделали ход или не имеют целей."""
        for actor_id in _stage_actors(state, stage):
            if actor_id in acted_ids:
                continue
            actor = state.players[actor_id]
            if self._valid_targets(state, actor_id, actor.role_id):
                return False
        return True

    def _role_title(self, role_id: str) -> str:
        role = roles.ROLES[role_id]
        return f"{role.emoji} {role.name}"

    async def _send_stage_prompts(self, game_id: int) -> None:
        while True:
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active" or row["phase"] != "night":
                return
            night = row["night_number"]
            if db.fetch_night_result(self.conn, game_id, night) is not None:
                return
            stage = row["stage"]
            if stage not in STAGE_ROLES:
                return
            state, rows = self._hydrate(row)
            actions = db.fetch_night_actions(self.conn, game_id, night)
            acted_ids = {action["user_id"] for action in actions}

            promptable: list[tuple[int, object, list[int]]] = []
            for actor_id in _stage_actors(state, stage):
                if actor_id in acted_ids:
                    continue
                actor = state.players[actor_id]
                targets = self._valid_targets(state, actor_id, actor.role_id)
                if targets:
                    promptable.append((actor_id, actor, targets))

            if promptable:
                for actor_id, actor, targets in promptable:
                    verb = ROLE_VERBS[actor.role_id]
                    buttons: Keyboard = [
                        [
                            (
                                f"{verb} {self._label(rows[target_id])}",
                                f"a:{game_id}:{night}:{target_id}",
                            )
                        ]
                        for target_id in targets
                    ]
                    await self.messenger.send(
                        actor_id,
                        self._night_prompt(state, actor, rows),
                        buttons=buttons,
                    )
                    await asyncio.sleep(DM_SEND_DELAY)
                return

            # На этапе не осталось игроков с доступными целями.
            # Закрываем этап атомарно и переходим к следующему.
            new_stage = next_stage(state, stage)
            with db.transaction(self.conn):
                current = db.fetch_game(self.conn, game_id)
                if (
                    current is None
                    or current["status"] != "active"
                    or current["phase"] != "night"
                    or current["night_number"] != night
                    or current["stage"] != stage
                    or db.fetch_night_result(self.conn, game_id, night) is not None
                ):
                    return
                db.update_game(self.conn, game_id, stage=new_stage)
            for actor_id in _stage_actors(state, stage):
                if actor_id not in acted_ids:
                    await self.messenger.send(
                        actor_id, self._text("private.no_targets")
                    )
            if new_stage == "done":
                await self.finalize_night(game_id)
                return

    async def _send_vote_prompts(self, game_id: int) -> None:
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active" or row["phase"] != "day":
            return
        if day_stage_of(row) != DAY_NOMINATION:
            return
        state, rows = self._hydrate(row)
        voted = {
            vote["voter_id"]
            for vote in db.fetch_day_votes(self.conn, game_id, row["day_number"])
        }
        alive_ids = sorted(uid for uid, player in state.players.items() if player.alive)
        for voter_id in alive_ids:
            if voter_id in voted:
                continue
            targets = [uid for uid in alive_ids if uid != voter_id]
            if not targets:
                await self.messenger.send(
                    voter_id, self._text("private.no_targets")
                )
                continue
            buttons: Keyboard = [
                [
                    (
                        f"🗳 Выдвинуть {self._label(rows[target_id])}",
                        f"v:{game_id}:{row['day_number']}:{target_id}",
                    )
                ]
                for target_id in targets
            ]
            await self._send_photo_event(
                voter_id,
                "private.vote_prompt",
                self._text("private.vote_prompt"),
                buttons=buttons,
            )
            await asyncio.sleep(DM_SEND_DELAY)

    async def _send_role_dms(self, game_id: int) -> tuple[int, ...]:
        failed_user_ids = []
        for row in db.fetch_game_players(self.conn, game_id):
            role_id = row["role_id"]
            text = self._text(
                "private.role_assigned",
                emoji=roles.ROLES[role_id].emoji,
                role=roles.ROLES[role_id].name,
                description=ROLE_DESCRIPTIONS[role_id],
            )
            if not await self.messenger.send(row["user_id"], text):
                logger.warning("Не доставлена роль игроку %s", row["user_id"])
                failed_user_ids.append(row["user_id"])
            await asyncio.sleep(DM_SEND_DELAY)
        return tuple(failed_user_ids)

    async def _send_eliminated_dms(self, rows: list, chat_id: int | None = None) -> None:
        for row in rows:
            await self.messenger.send(
                row["user_id"],
                self._text("private.you_eliminated"),
            )
            if chat_id:
                await self._mute_ghost(chat_id, row["user_id"])
            await asyncio.sleep(DM_SEND_DELAY)

    async def _mute_ghost(self, chat_id: int, user_id: int) -> None:
        """Заглушить призрака в группе до конца партии."""
        until = int(time.time()) + GHOST_MUTE_SECONDS
        if await self.messenger.restrict(chat_id, user_id, until):
            self._muted.add(user_id)
        else:
            logger.warning(
                "Не удалось заглушить призрака %s в чате %s", user_id, chat_id
            )

    async def _unmute_ghosts(self, chat_id: int, game_id: int) -> None:
        """Снять мьют со всех выбывших: партия закончилась."""
        user_ids = {row["user_id"] for row in db.fetch_game_players(self.conn, game_id)
                    if not row["alive"]}
        user_ids.update(self._muted)
        self._muted.clear()
        for user_id in sorted(user_ids):
            await self.messenger.unrestrict(chat_id, user_id)

    def _event(self, game_id: int, kind: str, text: str) -> None:
        """Записать строку в журнал партии (история для владельца)."""
        db.insert_event(self.conn, game_id, kind, text)

    async def _send_final_dms(
        self,
        game_id: int,
        winner: Winner | None,
        *,
        owner_ended: bool = False,
    ) -> None:
        rows = db.fetch_game_players(self.conn, game_id)
        game_row = db.fetch_game(self.conn, game_id)
        provoked = game_row is not None and bool(game_row["provoked"])
        for row in rows:
            # Коротко: победитель и своя роль. Расклад уже ушёл в группу.
            if owner_ended:
                text = self._text(
                    "private.game_over_owner",
                    role=self._role_title(row["role_id"]),
                )
            elif row["role_id"] == roles.PROVOCATOR and (
                winner is Winner.PROVOCATOR or provoked
            ):
                # Провокатор выполнил цель — его личная победа.
                text = self._text(
                    "private.game_over_provocator",
                    role=self._role_title(row["role_id"]),
                )
            else:
                text = self._text(
                    "private.game_over_winner",
                    winner=WINNER_NAMES[winner] if winner else "нет",
                    role=self._role_title(row["role_id"]),
                )
            await self.messenger.send(
                row["user_id"],
                text,
                buttons=[[("🎲 Сыграть ещё раз", "m:find")]],
            )
            await asyncio.sleep(DM_SEND_DELAY)

    # --- Запуск партии ------------------------------------------------------

    async def start_game(self, chat_id: int) -> GameStartResult:
        if db.fetch_active_game_by_chat(self.conn, chat_id) is not None:
            raise GameStartError(self._text("public.game_already_active"))
        # Без админских прав бот не сможет мьютить выбывших (призраков).
        if not await self.messenger.bot_has_admin(chat_id):
            raise GameStartError(self._text("public.bot_not_admin"))
        room = rooms.find_open_room(self.conn, chat_id)
        if room is None:
            latest = rooms.find_latest_room(self.conn, chat_id)
            key = (
                "public.room_closed_error"
                if latest is not None and latest.status == rooms.STATUS_CLOSED
                else "public.room_not_found"
            )
            raise GameStartError(self._text(key))
        members = rooms.get_members(self.conn, room.id)
        if len(members) < MIN_PLAYERS:
            raise GameStartError(
                self._text(
                    "public.not_enough_players",
                    count=len(members),
                    min=MIN_PLAYERS,
                )
            )
        user_ids = [member.user_id for member in members]
        if len(user_ids) != len(set(user_ids)):
            raise GameStartError("В комнате есть повторяющиеся участники.")
        for member in members:
            if db.fetch_active_game_for_user(self.conn, member.user_id) is not None:
                raise GameStartError(
                    "Один из участников уже находится в активной партии."
                )

        failed = []
        for member in members:
            probe = {
                "user_id": member.user_id,
                "username": member.username,
                "name": member.name,
            }
            delivered = await self.messenger.send(
                member.user_id, self._text("private.dm_check")
            )
            if not delivered:
                failed.append(probe)
            await asyncio.sleep(DM_SEND_DELAY)
        if failed:
            await self.messenger.send(
                chat_id,
                self._text(
                    "public.dm_check_failed",
                    names=self._mentions(failed),
                ),
            )
            return GameStartResult(
                started=False,
                failed_user_ids=tuple(item["user_id"] for item in failed),
            )

        with db.transaction(self.conn):
            room_row = db.fetch_room(self.conn, room.id)
            if room_row is None or room_row["status"] != rooms.STATUS_OPEN:
                raise GameStartError(self._text("public.room_closed_error"))
            if db.fetch_active_game_by_chat(self.conn, chat_id) is not None:
                raise GameStartError(self._text("public.game_already_active"))
            current_members = db.fetch_room_members(self.conn, room.id)
            if [member_row["user_id"] for member_row in current_members] != user_ids:
                raise GameStartError(
                    "Состав комнаты изменился. Нажмите «▶️ Запустить» ещё раз."
                )
            if len(current_members) > rooms.MAX_PLAYERS:
                raise GameStartError(
                    f"В комнате больше {rooms.MAX_PLAYERS} игроков — партия не стартует."
                )
            if len(current_members) < MIN_PLAYERS:
                raise GameStartError(
                    self._text(
                        "public.not_enough_players",
                        count=len(current_members),
                        min=MIN_PLAYERS,
                    )
                )
            for member_row in current_members:
                if db.fetch_active_game_for_user(
                    self.conn, member_row["user_id"]
                ) is not None:
                    raise GameStartError(
                        "Один из участников уже находится в активной партии."
                    )
            role_map = distribution.distribute_roles(
                [row["user_id"] for row in current_members], self.rng
            )
            stage = initial_stage(GameState.from_roles(role_map))
            game_id = db.insert_game(
                self.conn, room.id, chat_id, stage=stage, night_number=1
            )
            for member_row in current_members:
                db.insert_game_player(
                    self.conn,
                    game_id,
                    member_row["user_id"],
                    member_row["username"],
                    role_map[member_row["user_id"]],
                    name=member_row["name"],
                )
            db.update_room_status(self.conn, room.id, rooms.STATUS_CLOSED)
            db.update_room_phase(self.conn, room.id, "night")

        failed_role_user_ids = await self._send_role_dms(game_id)
        if failed_role_user_ids:
            with db.transaction(self.conn):
                db.delete_game(self.conn, game_id)
                db.update_room_status(self.conn, room.id, rooms.STATUS_OPEN)
                db.update_room_phase(self.conn, room.id, "lobby")
            for member in members:
                await self.messenger.send(
                    member.user_id,
                    self._text("private.role_delivery_cancelled"),
                )
                await asyncio.sleep(DM_SEND_DELAY)
            await self.messenger.send(
                chat_id, self._text("public.role_delivery_failed")
            )
            return GameStartResult(
                started=False,
                failed_user_ids=failed_role_user_ids,
            )
        await self.messenger.send(
            chat_id,
            self._text("public.game_started", count=len(current_members)),
        )
        await self._send_photo_event(
            chat_id, "public.night_start", self._phase_text("public.night_start")
        )
        await self.messenger.send(chat_id, self._alive_roster(game_id))
        if stage == "done":
            await self.finalize_night(game_id)
        else:
            await self._send_stage_prompts(game_id)
        return GameStartResult(started=True, game_id=game_id)

    # --- Ночные действия ----------------------------------------------------

    async def accept_night_action(
        self,
        game_id: int,
        user_id: int,
        target_id: int,
        *,
        night_number: int | None = None,
    ) -> CheckResult | None:
        check_result: CheckResult | None = None
        target_label = str(target_id)
        stage_before = ""
        stage_after = ""

        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active":
                raise GameError("Партия уже завершена.")
            if row["phase"] != "night":
                raise GameError("Сейчас не ночная фаза.")
            if night_number is not None and row["night_number"] != night_number:
                raise GameError("Кнопка устарела: эта ночь уже прошла.")
            night = row["night_number"]
            if db.fetch_night_result(self.conn, game_id, night) is not None:
                raise GameError("Ночь уже обработана.")
            player_row = db.fetch_game_player(self.conn, game_id, user_id)
            if player_row is None:
                raise GameError("Вы не участвуете в этой партии.")

            state, rows_by_id = self._hydrate(row)
            actor = state.players[user_id]
            role_id = actor.role_id
            expected_stage = ROLE_STAGE.get(role_id)
            if expected_stage is None:
                raise GameError("У вашей роли нет ночного действия.")
            if not actor.alive:
                raise GameError("Вы выбыли и не можете действовать.")
            if db.fetch_night_action(self.conn, game_id, night, user_id) is not None:
                raise GameError("Действие уже принято. Изменить его нельзя.")
            if row["stage"] != expected_stage:
                raise GameError("Сейчас не ваш шаг ночи или кнопка устарела.")

            fields: dict[str, object] = {}
            action_result: str | None = None
            try:
                if role_id == roles.VANDAL:
                    abilities.vandal_attack(state, user_id, target_id)
                    fields["pending_vandal_target"] = state.pending_vandal_target
                elif role_id == roles.PAPIK:
                    abilities.papik_choose(state, user_id, target_id)
                    fields["papik_last_target"] = state.papik_last_target
                elif role_id in {roles.CHEATER, roles.JOSEPH}:
                    abilities.require_alive_cheater_side_actor(state, user_id)
                    abilities.validate_target(state, user_id, target_id)
                elif role_id == roles.POLEMIC:
                    abilities.polemic_protect(state, user_id, target_id)
                    fields["polemic_self_protect_used"] = int(
                        state.polemic_self_protect_used
                    )
                elif role_id in {roles.CHESS_RAY, roles.KRAMNIK}:
                    hidden_target = self._hidden_target(
                        state, db.fetch_night_actions(self.conn, game_id, night)
                    )
                    if role_id == roles.CHESS_RAY:
                        check_result = checks.chess_ray_check(
                            state,
                            user_id,
                            target_id,
                            hidden_target=hidden_target,
                        )
                    else:
                        check_result = checks.kramnik_check(
                            state,
                            user_id,
                            target_id,
                            self.rng,
                            hidden_target=hidden_target,
                        )
                    action_result = check_result.value
                elif role_id == roles.PROGRAMMER:
                    # Сайт запущен: цель — игрок, чью фракцию узнает мирный.
                    abilities.require_alive_actor(state, user_id, roles.PROGRAMMER)
                    abilities.validate_target(state, user_id, target_id)
                elif role_id == roles.RECRUITER:
                    abilities.recruit(state, user_id, target_id)
                    fields["recruiter_last_night"] = night
            except abilities.AbilityError as exc:
                raise GameError(str(exc)) from exc

            db.insert_night_action(
                self.conn,
                game_id,
                night,
                user_id,
                role_id,
                target_id,
                action_result,
            )
            # События эффективности S: находки, маскировки и вербовка.
            if role_id == roles.CHESS_RAY and action_result == CheckResult.CHEATER.value:
                db.insert_rating_event(self.conn, game_id, user_id, "chess_ray_find")
            elif (
                role_id == roles.KRAMNIK
                and action_result == CheckResult.CHEATER.value
                and roles.ROLES[rows_by_id[target_id]["role_id"]].side
                is Side.CHEATERS
            ):
                db.insert_rating_event(self.conn, game_id, user_id, "kramnik_find")
            elif role_id == roles.PAPIK and state.players[target_id].side is Side.CHEATERS:
                db.insert_rating_event(self.conn, game_id, user_id, "papik_hide")
            elif role_id == roles.RECRUITER:
                db.insert_rating_event(self.conn, game_id, user_id, "recruit")
                db.update_game_player_role(self.conn, game_id, target_id, roles.CHEATER)
                self._event(
                    game_id,
                    "night",
                    f"Вербовка: {self._label(rows_by_id[target_id])} перешёл к читерам",
                )
            target_label = self._label(rows_by_id[target_id])
            stage_before = row["stage"]
            stage_after = stage_before
            acted_ids = {
                action["user_id"]
                for action in db.fetch_night_actions(self.conn, game_id, night)
            }
            if self._stage_complete(state, stage_before, acted_ids):
                stage_after = next_stage(state, stage_before)
            if stage_after != stage_before:
                fields["stage"] = stage_after
            db.update_game(self.conn, game_id, **fields)

        if check_result is not None:
            key = (
                "private.check_result_civilian"
                if check_result is CheckResult.HONEST
                else "private.check_result_cheater"
            )
            await self.messenger.send(
                user_id, self._text(key, target=html.escape(target_label))
            )
        elif role_id == roles.RECRUITER:
            await self.messenger.send(
                user_id,
                self._text("private.recruit_ok", target=html.escape(target_label)),
            )
            await self.messenger.send(target_id, self._text("private.recruited"))
        else:
            await self.messenger.send(
                user_id,
                self._text(
                    "private.night_action_confirmed",
                    target=html.escape(target_label),
                ),
            )
        if role_id == roles.PROGRAMMER:
            await self._send_faction_info(game_id, target_id, target_label)
        if stage_after == "done":
            await self.finalize_night(game_id)
        elif stage_after != stage_before:
            await self._send_stage_prompts(game_id)
        return check_result

    async def _send_faction_info(
        self, game_id: int, target_id: int, target_label: str
    ) -> None:
        """Проверка сайта: один живой честный игрок узнаёт фракцию цели.

        Маскировка Папика действует и здесь: спрятанный читер видится честным.
        """
        row = db.fetch_game(self.conn, game_id)
        if row is None:
            return
        state, _ = self._hydrate(row)
        target = state.players.get(target_id)
        if target is None:
            return
        actions = db.fetch_night_actions(self.conn, game_id, row["night_number"])
        if self._hidden_target(state, actions) == target_id:
            faction = FACTION_NAMES[Side.CIVILIANS]
        else:
            faction = FACTION_NAMES[target.side]
        recipients = [
            player.user_id
            for player in state.players.values()
            if player.alive and player.role_id == roles.HONEST
        ]
        if not recipients:
            return
        await self.messenger.send(
            self.rng.choice(recipients),
            self._text(
                "private.faction_info",
                target=html.escape(target_label),
                faction=faction,
            ),
        )
        await asyncio.sleep(DM_SEND_DELAY)

    @staticmethod
    def _hidden_target(state: GameState, actions: list) -> int | None:
        for action in actions:
            if action["action_type"] == roles.PAPIK:
                target = state.players.get(action["target_id"])
                if target is not None and target.side is Side.CHEATERS:
                    return action["target_id"]
        return None

    # --- Утро и ночные итоги ------------------------------------------------

    async def finalize_night(self, game_id: int) -> Winner | None:
        resolved = False
        winner: Winner | None = None
        eliminated_rows: list = []
        site_programmer_id: int | None = None

        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active" or row["phase"] != "night":
                return None
            night = row["night_number"]
            if db.fetch_night_result(self.conn, game_id, night) is not None:
                return None
            state, rows_by_id = self._hydrate(row)
            actions = db.fetch_night_actions(self.conn, game_id, night)
            cheater_votes = {
                action["user_id"]: action["target_id"]
                for action in actions
                if action["action_type"] in abilities.CHEATER_SIDE_ROLES
            }
            cheater_target = resolve_cheater_votes(cheater_votes, self.rng)
            # Большинство может пасть на члена своей стороны (голосовать за
            # своего можно): самовыбор исключается, визит остальных на своего
            # же по правилам не действует.
            visits = (
                {
                    user_id: cheater_target
                    for user_id in cheater_votes
                    if user_id != cheater_target
                }
                if cheater_target is not None
                else {}
            )
            polemic_action = next(
                (action for action in actions if action["action_type"] == roles.POLEMIC),
                None,
            )
            polemic_save = (
                abilities.PolemicOutcome(
                    polemic_id=polemic_action["user_id"],
                    saved_id=polemic_action["target_id"],
                )
                if polemic_action is not None
                else None
            )
            try:
                attacks = abilities.collect_cheater_side_attacks(
                    state, visits, polemic_save=polemic_save
                )
                outcome = abilities.resolve_morning(state, attacks, rng=self.rng)
            except abilities.AbilityError as exc:
                raise GameError(f"Не удалось обработать ночь: {exc}") from exc

            eliminated_ids = set(outcome.killed)
            if outcome.vandal is not None:
                eliminated_ids.add(outcome.vandal.eliminated_id)
            # Кого Вандал атаковал: при встрече с Папиком он сам и погиб.
            vandal_target_id = None
            if outcome.vandal is not None:
                vandal_target_id = (
                    outcome.vandal.papik_survived_id
                    if outcome.vandal.papik_survived_id is not None
                    else outcome.vandal.eliminated_id
                )
            # Жертвы Любителя и Йозефа Тахера для личных уведомлений утром.
            failed_lover_ids: list[int] = []
            for victim_id, survived in state.lover_rolls.items():
                if not survived and victim_id in eliminated_ids:
                    failed_lover_ids.append(victim_id)
            for user_id in eliminated_ids:
                db.mark_game_player_dead(self.conn, game_id, user_id)
            db.update_game(
                self.conn,
                game_id,
                pending_vandal_target=None,
                cheaters_lost=int(state.cheaters_lost),
            )
            db.insert_night_result(
                self.conn,
                game_id,
                night,
                vandal_target_id=vandal_target_id,
                cheater_target_id=cheater_target,
                killed_ids=json.dumps(sorted(eliminated_ids)),
                saved_ids=json.dumps(sorted(outcome.saved)),
                lover_ids=json.dumps(sorted(state.lover_rolls)),
                joseph_destroyed=bool(
                    outcome.vandal is not None and outcome.vandal.joseph_destroyed
                ),
            )
            # События эффективности S за ночь: спасения и убийства.
            if attacks.polemic_save is not None and outcome.saved:
                for _saved_id in outcome.saved:
                    db.insert_rating_event(
                        self.conn,
                        game_id,
                        attacks.polemic_save.polemic_id,
                        "polemic_save",
                    )
            if cheater_target is not None and cheater_target in outcome.killed:
                for action in actions:
                    if action["action_type"] in abilities.CHEATER_SIDE_ROLES:
                        db.insert_rating_event(
                            self.conn, game_id, action["user_id"], "cheater_kill"
                        )
            if (
                outcome.vandal is not None
                and outcome.vandal.papik_survived_id is None
            ):
                vandal_action = next(
                    (a for a in actions if a["action_type"] == roles.VANDAL),
                    None,
                )
                if vandal_action is not None:
                    db.insert_rating_event(
                        self.conn, game_id, vandal_action["user_id"], "vandal_kill"
                    )
            # Античит-сайт Программиста: сторона читеров потеряла троих
            # (Читер, Йозеф, Папик, Вербовщик — счёт ведётся по стороне).
            if not bool(row["site_launched"]):
                programmer = next(
                    (
                        player
                        for player in state.players.values()
                        if player.role_id == roles.PROGRAMMER
                    ),
                    None,
                )
                dead_cheaters = sum(
                    1
                    for player in state.players.values()
                    if player.side is Side.CHEATERS and not player.alive
                )
                if programmer is not None and programmer.alive and dead_cheaters >= 3:
                    db.update_game(self.conn, game_id, site_launched=1)
                    db.insert_event(
                        self.conn,
                        game_id,
                        "night",
                        "Программист запустил античит-сайт",
                    )
                    db.insert_rating_event(
                        self.conn, game_id, programmer.user_id, "site_launch"
                    )
                    site_programmer_id = programmer.user_id
            living_roles = [
                player.role_id
                for player in state.players.values()
                if player.alive
            ]
            winner = win.check_winner(living_roles)
            eliminated_rows = [
                rows_by_id[user_id] for user_id in sorted(eliminated_ids)
            ]
            if winner is not None:
                db.finish_game(
                    self.conn, game_id, row["room_id"], winner.value, "win"
                )
                elo.apply_ratings(self.conn, game_id, winner.value)
            else:
                day_number = row["day_number"] + 1
                db.update_game(
                    self.conn,
                    game_id,
                    phase="day",
                    stage="day",
                    day_number=day_number,
                    day_stage=DAY_NOMINATION,
                    day_nominee=None,
                    day_round=1,
                    day_final_message_id=None,
                )
                db.update_room_phase(self.conn, row["room_id"], "day")
            resolved = True

        if not resolved:
            return None
        self._event(
            game_id,
            "night",
            f"Ночь {row['night_number']}: "
            + (
                "выбыли " + ", ".join(self._label(item) for item in eliminated_rows)
                if eliminated_rows
                else "никто не выбыл"
            ),
        )
        if site_programmer_id is not None:
            await self.messenger.send(
                site_programmer_id, self._text("private.site_launched")
            )
            await asyncio.sleep(DM_SEND_DELAY)
        morning_day = row["day_number"] + 1
        if eliminated_rows:
            morning_text = self._text(
                "public.morning_eliminated",
                names=self._mentions(eliminated_rows),
                day=morning_day,
            )
        else:
            morning_text = self._text("public.morning_nobody", day=morning_day)
        if winner is None:
            # Рассвет уходит картинкой с утренним итогом подписью.
            await self._send_photo_event(
                row["chat_id"], "public.day_start", morning_text
            )
        else:
            await self.messenger.send(row["chat_id"], morning_text)
        await self._send_eliminated_dms(eliminated_rows, row["chat_id"])
        # Личные причины выбытия: бросок Любителя.
        for victim_id in failed_lover_ids:
            await self.messenger.send(
                victim_id, self._text("private.morning_lover_failed")
            )
            await asyncio.sleep(DM_SEND_DELAY)
        if winner is not None:
            await self._announce_winner(game_id, row["chat_id"], winner)
        else:
            await self.messenger.send(
                row["chat_id"], self._alive_roster(game_id)
            )
            await self.messenger.send(
                row["chat_id"], self._phase_text("public.day_start")
            )
            await self._send_vote_prompts(game_id)
        return winner

    async def _announce_winner(
        self, game_id: int, chat_id: int, winner: Winner
    ) -> None:
        await self._send_photo_event(
            chat_id,
            WINNER_TEXT_KEYS[winner],
            self._text(WINNER_TEXT_KEYS[winner]),
        )
        game_row = db.fetch_game(self.conn, game_id)
        provoked = game_row is not None and bool(game_row["provoked"])
        if provoked and winner is not Winner.PROVOCATOR:
            # Провокатор выполнил цель: побеждает вместе с фракцией.
            await self.messenger.send(
                chat_id, self._text("public.provocator_won")
            )
        lines = self._reveal_lines(game_id)
        await self.messenger.send(
            chat_id,
            self._text("public.final_reveal", lines="\n".join(lines)),
            buttons=[[("🎲 Сыграть ещё раз", "g:again")]],
        )
        self._event(game_id, "end", f"Победа: {WINNER_NAMES[winner]}")
        if provoked and winner is not Winner.PROVOCATOR:
            self._event(game_id, "end", "Провокатор выполнил цель и победил")
        await self._unmute_ghosts(chat_id, game_id)
        await self._send_final_dms(game_id, winner)

    def _reveal_lines(self, game_id: int) -> list[str]:
        """Полный расклад партии: роль и раунд выбытия каждого игрока."""
        eliminated: dict[int, str] = {}
        for row in db.fetch_night_results(self.conn, game_id):
            for user_id in json.loads(row["killed_ids"] or "[]"):
                eliminated[user_id] = f"ночь {row['night_number']}"
        for row in db.fetch_day_results(self.conn, game_id):
            if row["eliminated_id"] is not None:
                eliminated[row["eliminated_id"]] = f"день {row['day_number']}"
        lines: list[str] = []
        for row in sorted(
            db.fetch_game_players(self.conn, game_id),
            key=lambda item: item["user_id"],
        ):
            when = eliminated.get(row["user_id"])
            if when is not None:
                status = f"выбыл: {when}"
            else:
                status = "в живых" if row["alive"] else "выбыл"
            lines.append(
                f"{self._label(row)} — {self._role_title(row['role_id'])} — {status}"
            )
        return lines

    # --- День и голосование -------------------------------------------------

    async def accept_day_vote(
        self,
        game_id: int,
        voter_id: int,
        target_id: int,
        *,
        day_number: int | None = None,
    ) -> None:
        all_voted = False
        target_label = str(target_id)

        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active":
                raise GameError("Партия уже завершена.")
            if row["phase"] != "day":
                if day_number is not None:
                    raise GameError("Кнопка устарела: этот день уже прошёл.")
                raise GameError("Сейчас не фаза голосования.")
            if day_number is not None and row["day_number"] != day_number:
                raise GameError("Кнопка устарела: этот день уже прошёл.")
            day = row["day_number"]
            if day_stage_of(row) != DAY_NOMINATION:
                raise GameError(
                    "Номинация уже закрыта: идёт последнее слово или финал."
                )
            if db.fetch_day_result(self.conn, game_id, day) is not None:
                raise GameError("Голосование уже завершено.")
            player_row = db.fetch_game_player(self.conn, game_id, voter_id)
            if player_row is None:
                raise GameError("Вы не участвуете в этой партии.")
            if not player_row["alive"]:
                raise GameError("Выбывшие игроки не голосуют.")
            if db.fetch_day_vote(self.conn, game_id, day, voter_id) is not None:
                raise GameError("Вы уже проголосовали. Изменить голос нельзя.")
            target_row = db.fetch_game_player(self.conn, game_id, target_id)
            if target_row is None:
                raise GameError("Игрок не найден.")
            if target_id == voter_id:
                raise GameError("Нельзя голосовать за себя.")
            if not target_row["alive"]:
                raise GameError("Цель уже выбыла из партии.")
            db.insert_day_vote(self.conn, game_id, day, voter_id, target_id)
            target_label = self._label(target_row)
            alive_ids = {
                player["user_id"]
                for player in db.fetch_game_players(self.conn, game_id)
                if player["alive"]
            }
            voted_ids = {
                vote["voter_id"]
                for vote in db.fetch_day_votes(self.conn, game_id, day)
            }
            all_voted = alive_ids.issubset(voted_ids)

        await self.messenger.send(
            voter_id,
            self._text("private.vote_confirmed", target=html.escape(target_label)),
        )
        # Каждый голос публикуется в группе: «Костя → Максим».
        await self.messenger.send(
            row["chat_id"],
            self._text(
                "public.nomination_vote",
                voter=self._mention(player_row),
                target=self._mention(target_row),
            ),
        )
        self._event(
            game_id,
            "day",
            f"Номинация: {self._label(player_row)} → {self._label(target_row)}",
        )
        if all_voted:
            await self._resolve_nomination(game_id)

    async def finalize_day(self, game_id: int) -> Winner | None:
        """Дедлайн дня: закрывает текущую под-фазу, при необходимости — всю.

        Номинация → последнее слово → финал 👍/👎. Каждый вызов продвигает
        одну под-фазу, чтобы у каждой был свой дедлайн.
        """
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active" or row["phase"] != "day":
            return None
        stage = day_stage_of(row)
        if stage == DAY_NOMINATION:
            return await self._resolve_nomination(game_id)
        if stage == DAY_LAST_WORD:
            # Кандидат не прислал слово к дедлайну: идём в финал.
            await self._open_final(game_id)
            return None
        if stage == DAY_FINAL:
            return await self._close_day(game_id)
        return None

    async def _resolve_nomination(self, game_id: int) -> Winner | None:
        """Итог номинации: переголосование при ничье, кандидат или закрытие дня."""
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active" or row["phase"] != "day":
            return None
        if day_stage_of(row) != DAY_NOMINATION:
            return None
        day = row["day_number"]
        if db.fetch_day_result(self.conn, game_id, day) is not None:
            return None
        vote_rows = db.fetch_day_votes(self.conn, game_id, day)
        votes = {vote["voter_id"]: vote["target_id"] for vote in vote_rows}
        eliminated_id, tied, no_votes = resolve_day_votes(votes)
        if tied and not no_votes and row["day_round"] < 2:
            # Утверждённое правило: ничья в номинации → переголосование один раз.
            with db.transaction(self.conn):
                current = db.fetch_game(self.conn, game_id)
                if (
                    current is None
                    or current["status"] != "active"
                    or current["phase"] != "day"
                    or current["day_number"] != day
                    or day_stage_of(current) != DAY_NOMINATION
                    or current["day_round"] != row["day_round"]
                ):
                    return None
                db.delete_day_votes(self.conn, game_id, day)
                db.update_game(self.conn, game_id, day_round=row["day_round"] + 1)
            await self.messenger.send(
                row["chat_id"], self._text("public.nomination_tie")
            )
            self._event(game_id, "day", "Ничья в номинации: переголосование")
            await self._send_vote_prompts(game_id)
            return None
        if eliminated_id is None:
            # Голосов нет или ничья во второй раз: день закрывается без исключения.
            return await self._close_day(game_id)
        candidate = db.fetch_game_player(self.conn, game_id, eliminated_id)
        if candidate is None:
            return await self._close_day(game_id)
        with db.transaction(self.conn):
            current = db.fetch_game(self.conn, game_id)
            if (
                current is None
                or current["status"] != "active"
                or current["phase"] != "day"
                or current["day_number"] != day
                or day_stage_of(current) != DAY_NOMINATION
            ):
                return None
            db.update_game(
                self.conn,
                game_id,
                day_stage=DAY_LAST_WORD,
                day_nominee=eliminated_id,
            )
        self._event(
            game_id, "day", f"Кандидат на исключение: {self._label(candidate)}"
        )
        await self.messenger.send(
            row["chat_id"], self._text("public.nominee", name=self._mention(candidate))
        )
        await self.messenger.send(
            eliminated_id, self._text("private.last_word_prompt")
        )
        return None

    async def _open_final(self, game_id: int) -> None:
        """Открыть финальное голосование 👍/👎 в группе."""
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active" or row["phase"] != "day":
            return
        if day_stage_of(row) not in (DAY_LAST_WORD, DAY_FINAL):
            return
        if row["day_final_message_id"] is not None:
            return
        nominee = (
            db.fetch_game_player(self.conn, game_id, row["day_nominee"])
            if row["day_nominee"]
            else None
        )
        if nominee is None:
            return
        with db.transaction(self.conn):
            current = db.fetch_game(self.conn, game_id)
            if (
                current is None
                or current["status"] != "active"
                or current["phase"] != "day"
                or day_stage_of(current) not in (DAY_LAST_WORD, DAY_FINAL)
                or current["day_final_message_id"] is not None
            ):
                return
            db.update_game(self.conn, game_id, day_stage=DAY_FINAL)
        message_id = await self.messenger.send(
            row["chat_id"],
            self._text(
                "public.final_start", name=self._mention(nominee), up=0, down=0
            ),
            buttons=self._final_buttons(game_id, row["day_number"]),
        )
        if message_id is not None:
            db.update_game(self.conn, game_id, day_final_message_id=message_id)

    @staticmethod
    def _final_buttons(game_id: int, day_number: int) -> Keyboard:
        return [
            [
                ("👍 Оставить", f"f:{game_id}:{day_number}:keep"),
                ("👎 Исключить", f"f:{game_id}:{day_number}:kick"),
            ]
        ]

    async def accept_last_word(
        self, game_id: int, user_id: int, text: str
    ) -> None:
        """Кандидат прислал последнее слово: публикуем его и открываем финал."""
        clean = (text or "").strip()
        if not clean:
            raise GameError("Последнее слово не может быть пустым.")
        clean = clean[:LAST_WORD_LIMIT]
        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active" or row["phase"] != "day":
                raise GameError("Партия уже завершена.")
            if day_stage_of(row) != DAY_LAST_WORD:
                raise GameError("Сейчас не время для последнего слова.")
            if row["day_nominee"] != user_id:
                raise GameError("Последнее слово сейчас не ваше.")
            nominee = db.fetch_game_player(self.conn, game_id, user_id)
        await self.messenger.send(
            row["chat_id"],
            self._text(
                "public.last_word",
                name=self._mention(nominee),
                text=html.escape(clean),
            ),
        )
        self._event(game_id, "day", f"Последнее слово: {self._label(nominee)}")
        await self._open_final(game_id)

    async def accept_final_vote(
        self,
        game_id: int,
        voter_id: int,
        keep: bool,
        *,
        day_number: int | None = None,
    ) -> None:
        """Финальный голос 👍 оставить / 👎 исключить."""
        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active":
                raise GameError("Партия уже завершена.")
            if row["phase"] != "day" or day_stage_of(row) != DAY_FINAL:
                raise GameError("Финальное голосование ещё не открыто.")
            if day_number is not None and row["day_number"] != day_number:
                raise GameError("Кнопка устарела: этот день уже прошёл.")
            day = row["day_number"]
            player_row = db.fetch_game_player(self.conn, game_id, voter_id)
            if player_row is None:
                raise GameError("Вы не участвуете в этой партии.")
            if not player_row["alive"]:
                raise GameError("Выбывшие игроки не голосуют.")
            if db.fetch_day_final_vote(self.conn, game_id, day, voter_id) is not None:
                raise GameError("Вы уже проголосовали. Изменить голос нельзя.")
            db.insert_day_final_vote(
                self.conn, game_id, day, voter_id, 1 if keep else 0
            )
            # Бонус эффективности S: финальный голос 👎 против читерской семьи.
            if not keep and row["day_nominee"] is not None:
                nominee = db.fetch_game_player(
                    self.conn, game_id, row["day_nominee"]
                )
                if (
                    nominee is not None
                    and nominee["role_id"] in elo.VOTE_BONUS_TARGETS
                ):
                    db.insert_rating_event(
                        self.conn, game_id, voter_id, "vote_cheater"
                    )
            vote_rows = db.fetch_day_final_votes(self.conn, game_id, day)
            up = sum(1 for vote in vote_rows if vote["keep"])
            down = len(vote_rows) - up
            alive_count = sum(
                1
                for player in db.fetch_game_players(self.conn, game_id)
                if player["alive"]
            )
            # Большинство уже собрано или голосовали все: день закрывается.
            decided = (
                up > alive_count / 2
                or down > alive_count / 2
                or up + down >= alive_count
            )

        await self.messenger.send(
            voter_id,
            self._text(
                "private.final_vote_confirmed",
                choice="👍 оставить" if keep else "👎 исключить",
            ),
        )
        await self._refresh_final_message(row, up, down)
        if decided:
            await self._close_day(game_id)

    async def _refresh_final_message(self, row, up: int, down: int) -> None:
        message_id = row["day_final_message_id"]
        if message_id is None:
            return
        nominee = (
            db.fetch_game_player(self.conn, row["id"], row["day_nominee"])
            if row["day_nominee"]
            else None
        )
        await self.messenger.edit(
            row["chat_id"],
            message_id,
            self._text(
                "public.final_start",
                name=self._mention(nominee) if nominee else "—",
                up=up,
                down=down,
            ),
            buttons=self._final_buttons(row["id"], row["day_number"]),
        )

    async def _close_day(self, game_id: int) -> Winner | None:
        """Закрыть день: записать итог, вывести призрака, открыть ночь или конец."""
        winner: Winner | None = None
        eliminated_row = None
        tied = False
        no_votes = False
        final_votes: list = []
        nominee_row = None
        day_stage = DAY_NOMINATION
        day = 0
        up = 0
        stage = "done"
        chat_id = 0
        night_started = False
        provoked_now = False

        with db.transaction(self.conn):
            row = db.fetch_game(self.conn, game_id)
            if row is None or row["status"] != "active" or row["phase"] != "day":
                return None
            day = row["day_number"]
            if db.fetch_day_result(self.conn, game_id, day) is not None:
                return None
            chat_id = row["chat_id"]
            day_stage = day_stage_of(row)
            state, rows_by_id = self._hydrate(row)
            if day_stage == DAY_FINAL:
                # Исключает только явное большинство 👎: ничья или 0 голосов → остаётся.
                final_votes = db.fetch_day_final_votes(self.conn, game_id, day)
                up = sum(1 for vote in final_votes if vote["keep"])
                eliminated_id = (
                    row["day_nominee"]
                    if final_votes and len(final_votes) - up > up
                    else None
                )
                no_votes = not final_votes
                nominee_row = (
                    rows_by_id.get(row["day_nominee"]) if row["day_nominee"] else None
                )
                if eliminated_id is not None:
                    db.mark_game_player_dead(self.conn, game_id, eliminated_id)
                    state.players[eliminated_id].alive = False
                    eliminated_row = rows_by_id[eliminated_id]
            else:
                # Номинация или последнее слово не дошли до финала: без исключения.
                vote_rows = db.fetch_day_votes(self.conn, game_id, day)
                votes = {vote["voter_id"]: vote["target_id"] for vote in vote_rows}
                _ignored, tied, no_votes = resolve_day_votes(votes)
                eliminated_id = None
            db.insert_day_result(
                self.conn,
                game_id,
                day,
                eliminated_id=eliminated_id,
                tied=tied,
                no_votes=no_votes,
            )
            # Цель Провокатора: повешен Chess-Ray, Крамник или Полемик днём,
            # пока Провокатор жив. Ночные смерти не считаются.
            if (
                eliminated_id is not None
                and rows_by_id[eliminated_id]["role_id"] in PROVOCATOR_TARGETS
                and not bool(row["provoked"])
            ):
                provocator = next(
                    (
                        player
                        for player in state.players.values()
                        if player.role_id == roles.PROVOCATOR
                    ),
                    None,
                )
                if provocator is not None and provocator.alive:
                    db.update_game(self.conn, game_id, provoked=1)
                    provoked_now = True
            living_roles = [
                player.role_id
                for player in state.players.values()
                if player.alive
            ]
            winner = win.check_winner(living_roles)
            if winner is not None:
                db.finish_game(
                    self.conn, game_id, row["room_id"], winner.value, "win"
                )
                elo.apply_ratings(self.conn, game_id, winner.value)
            else:
                stage = initial_stage(state)
                db.update_game(
                    self.conn,
                    game_id,
                    phase="night",
                    stage=stage,
                    night_number=row["night_number"] + 1,
                    pending_vandal_target=None,
                    day_stage=DAY_NOMINATION,
                    day_nominee=None,
                    day_round=1,
                    day_final_message_id=None,
                )
                db.update_room_phase(self.conn, row["room_id"], "night")
                night_started = True

        if provoked_now:
            self._event(
                game_id, "day", f"День {day}: цель Провокатора выполнена"
            )
        if eliminated_row is not None:
            role = roles.get_role(eliminated_row["role_id"])
            await self.messenger.send(
                chat_id,
                self._text(
                    "public.vote_eliminated",
                    name=self._mention(eliminated_row),
                    up=up,
                    down=len(final_votes) - up,
                    role=f"{role.emoji} {role.name}",
                ),
            )
            await self._send_eliminated_dms([eliminated_row], chat_id)
            self._event(
                game_id,
                "day",
                f"День {day}: исключён {self._label(eliminated_row)}",
            )
        elif day_stage == DAY_FINAL:
            name = self._mention(nominee_row) if nominee_row is not None else "—"
            if final_votes:
                await self.messenger.send(
                    chat_id,
                    self._text(
                        "public.final_result_stay",
                        name=name,
                        up=up,
                        down=len(final_votes) - up,
                    ),
                )
                self._event(game_id, "day", f"День {day}: остался в партии")
            else:
                await self.messenger.send(
                    chat_id, self._text("public.final_no_votes", name=name)
                )
                self._event(game_id, "day", f"День {day}: без финальных голосов")
        elif no_votes:
            await self.messenger.send(chat_id, self._text("public.vote_no_votes"))
            self._event(game_id, "day", f"День {day}: голосов не было")
        else:
            await self.messenger.send(chat_id, self._text("public.vote_tie"))
            self._event(game_id, "day", f"День {day}: ничья, без исключения")
        if winner is not None:
            await self._announce_winner(game_id, chat_id, winner)
        elif night_started:
            await self._send_photo_event(
                chat_id, "public.night_start", self._phase_text("public.night_start")
            )
            await self.messenger.send(chat_id, self._alive_roster(game_id))
            if stage == "done":
                await self.finalize_night(game_id)
            else:
                await self._send_stage_prompts(game_id)
        return winner

    # --- Завершение, восстановление, статус --------------------------------

    async def end_game(self, chat_id: int) -> int:
        row = db.fetch_active_game_by_chat(self.conn, chat_id)
        if row is None:
            raise GameError(self._text("public.no_active_game"))
        game_id = row["id"]
        with db.transaction(self.conn):
            current = db.fetch_active_game_by_chat(self.conn, chat_id)
            if current is None:
                raise GameError(self._text("public.no_active_game"))
            game_id = current["id"]
            db.finish_game(
                self.conn, game_id, current["room_id"], None, "owner"
            )
        await self.messenger.send(
            chat_id, self._text("public.game_ended_by_owner")
        )
        await self._unmute_ghosts(chat_id, game_id)
        await self._send_final_dms(game_id, None, owner_ended=True)
        self._event(game_id, "end", "Партия остановлена владельцем")
        return game_id

    async def resume_game(self, game_id: int) -> None:
        row = db.fetch_game(self.conn, game_id)
        if row is None or row["status"] != "active":
            return
        if row["phase"] == "night":
            if row["stage"] == "done":
                await self.finalize_night(game_id)
            else:
                await self._send_stage_prompts(game_id)
        elif row["phase"] == "day":
            stage = day_stage_of(row)
            if stage == DAY_LAST_WORD:
                # Кандидат должен прислать последнее слово в ЛС.
                if row["day_nominee"]:
                    await self.messenger.send(
                        row["day_nominee"], self._text("private.last_word_prompt")
                    )
                return
            if stage == DAY_FINAL:
                if row["day_final_message_id"] is None:
                    await self._open_final(game_id)
                return
            alive_ids = {
                player["user_id"]
                for player in db.fetch_game_players(self.conn, game_id)
                if player["alive"]
            }
            voted_ids = {
                vote["voter_id"]
                for vote in db.fetch_day_votes(
                    self.conn, game_id, row["day_number"]
                )
            }
            if alive_ids and alive_ids.issubset(voted_ids):
                await self._resolve_nomination(game_id)
            else:
                await self._send_vote_prompts(game_id)

    async def status_text(self, chat_id: int) -> str:
        row = db.fetch_active_game_by_chat(self.conn, chat_id)
        if row is not None:
            player_rows = db.fetch_game_players(self.conn, row["id"])
            alive = [item for item in player_rows if item["alive"]]
            dead = [item for item in player_rows if not item["alive"]]
            phase_label = "🌙 Ночь" if row["phase"] == "night" else "☀️ День"
            if row["phase"] == "day":
                stage_label = {
                    DAY_NOMINATION: "🗳️ Номинация",
                    DAY_LAST_WORD: "🗣️ Последнее слово",
                    DAY_FINAL: "⚖️ Финальное голосование",
                }[day_stage_of(row)]
            else:
                stage_label = "🤫 Тайные ходы в личных сообщениях"
            return self._text(
                "public.status_game",
                phase=phase_label,
                night=row["night_number"],
                day=row["day_number"],
                stage=stage_label,
                alive_count=len(alive),
                dead_count=len(dead),
                alive=self._mention_list(alive) if alive else "—",
                dead=self._mention_list(dead) if dead else "—",
            )
        room = rooms.find_open_room(self.conn, chat_id)
        if room is not None:
            members = rooms.get_members(self.conn, room.id)
            rows = [
                {"user_id": member.user_id, "username": member.username}
                for member in members
            ]
            return self._text(
                "public.status_lobby",
                count=len(rows),
                progress="🟩" * min(len(rows), MIN_PLAYERS)
                + "⬜" * max(0, MIN_PLAYERS - len(rows)),
                readiness=(
                    "✅ Минимум собран — можно запускать."
                    if len(rows) >= MIN_PLAYERS
                    else f"⏳ Для старта нужно ещё {MIN_PLAYERS - len(rows)}."
                ),
                names=self._mention_list(rows) if rows else "—",
            )
        return self._text("public.status_none")
