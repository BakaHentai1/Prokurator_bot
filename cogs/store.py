"""Мелкие настройки новых модулей: ключ → значение в data/extras.json (не модуль бота, а библиотека).

Базы бота ради них не меняются. Файл попадает в ежедневную копию (cogs/backup.py) вместе с остальной папкой data.
"""
import json
import logging

import config

log = logging.getLogger("store")
FILE = config.DATA_DIR / "extras.json"
_data = None


def _load() -> dict:
    global _data
    if _data is None:
        try:
            _data = json.loads(FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _data = {}
        except ValueError:   # испорчен — сохранить рядом и начать заново, а не упасть
            log.error("extras.json испорчен, прежний — extras.broken.json")
            FILE.replace(FILE.with_suffix(".broken.json"))
            _data = {}
    return _data


def get(key: str, default=None):
    return _load().get(key, default)


def put(key: str, value) -> None:
    """value=None — удалить."""
    data = _load()
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(FILE)   # целиком: выключенный посреди записи телефон не портит файл


def forget_cache() -> None:
    """Для автопроверок."""
    global _data
    _data = None
