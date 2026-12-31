"""Картинки событий: ключ сообщения → файл в папке фоточки."""
from __future__ import annotations

from pathlib import Path

# Папка лежит рядом с bot/ — путь не зависит от рабочей директории.
PHOTOS_DIR = Path(__file__).resolve().parent.parent / "фоточки"

# Ключ текста из texts.py → файл. Подписи к файлам проставлены владельцем.
EVENT_PHOTOS: dict[str, str] = {
    "private.welcome": "Главное меню_ шахматный король.png",
    "public.room_created": "Регистрация открыта_ шахматный вызов.png",
    "public.night_start": "Наступает ночь_ шахматная тьма.png",
    "public.day_start": "Рассвет на шахматной доске.png",
    "private.vote_prompt": "Время голосования_ шахматный выбор.png",
    "public.win_civilians": "Честная победа на шахматной доске.png",
    "public.win_cheaters": "Читеры победили_ шахматный триумф.png",
    "public.win_vandal": "Победа Вандала на шахматной доске.png",
    "support.greeting": "Шахматная атмосфера_ инструкции и поддержка.png",
}


def photo_for(key: str) -> Path | None:
    """Путь к картинке события. None — ключа нет или файла нет на диске."""
    name = EVENT_PHOTOS.get(key)
    if name is None:
        return None
    path = PHOTOS_DIR / name
    return path if path.is_file() else None
