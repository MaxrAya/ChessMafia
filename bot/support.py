"""Тестовая поддержка: темы обращений и состояние диалога. Без Telegram."""
from __future__ import annotations

from dataclasses import dataclass

# id темы → (эмодзи, подпись, ключ текста ответа в texts.py)
TOPICS: dict[str, tuple[str, str, str]] = {
    "game": ("🛠", "Игра и комнаты", "support.topic.game"),
    "roles": ("🎭", "Роли и правила", "support.topic.roles"),
    "vote": ("🗳️", "Голосование", "support.topic.vote"),
    "dm": ("🔔", "Личные сообщения", "support.topic.dm"),
    "phases": ("🌙", "Фазы и таймеры", "support.topic.phases"),
}

OTHER_TOPIC = "other"
OTHER_LABEL = "💬 Другой вопрос"


@dataclass
class SupportState:
    """Состояние одного пользователя в диалоге поддержки."""

    # Тема будущего обращения: id из TOPICS, "other" или None (нет диалога).
    awaiting_topic: str | None = None
    tickets: int = 0

    def open_ticket(self) -> int:
        """Зарегистрировать обращение, вернуть его номер."""
        self.tickets += 1
        return self.tickets


_states: dict[int, SupportState] = {}

# message_id сообщения-обращения в чате владельца → (автор, номер обращения).
# Нужно, чтобы владелец мог ответить реплаем на сообщение обращения.
_ticket_messages: dict[int, tuple[int, int]] = {}


def state_for(user_id: int) -> SupportState:
    return _states.setdefault(user_id, SupportState())


def register_ticket_message(message_id: int, user_id: int, number: int) -> None:
    """Запомнить, какому автору и номеру обращения соответствует сообщение владельцу."""
    _ticket_messages[message_id] = (user_id, number)


def ticket_for(message_id: int | None) -> tuple[int, int] | None:
    """(автор, номер обращения) для ответа владельца. None — не обращение."""
    if message_id is None:
        return None
    return _ticket_messages.get(message_id)


def is_awaiting(user_id: int) -> bool:
    return state_for(user_id).awaiting_topic is not None


def topic_label(topic_id: str) -> str:
    """Подпись темы для номера обращения."""
    if topic_id == OTHER_TOPIC:
        return OTHER_LABEL
    emoji, label, _ = TOPICS[topic_id]
    return f"{emoji} {label}"


def reset() -> None:
    """Очистить состояние (нужно тестам)."""
    _states.clear()
    _ticket_messages.clear()
