"""Картинки Колизея (assets/colosseum; просьба Павла, 2026-12-29). Не модуль бота, просто библиотека.

Картинка едет в том же сообщении, что и карточка: отдельных сообщений ради неё не бывает.
Файл прикладывается один раз при отправке; правка карточки или кнопок его не трогает.
"""
import logging
from pathlib import Path

import discord

log = logging.getLogger("pictures")
ART = Path(__file__).resolve().parent.parent / "assets" / "colosseum"


def pic(name: str, where) -> dict:
    """{"file": …} для send(). Нет файла или права «Прикреплять файлы» — {}: бой важнее картинки."""
    path = ART / f"{name}.jpg"
    me = getattr(getattr(where, "guild", None), "me", None)
    try:
        if not path.exists() or (me is not None and not where.permissions_for(me).attach_files):
            return {}
        return {"file": discord.File(path)}
    except (discord.ClientException, AttributeError, OSError) as e:
        log.warning("Картинка %s: %s", name, e)
        return {}


def framed(name: str, where, embed: discord.Embed) -> dict:
    """То же, но картинка внутри карточки. Только для карточек, которые потом не правятся."""
    kw = pic(name, where)
    if kw:
        embed.set_image(url=f"attachment://{name}.jpg")
    return kw
