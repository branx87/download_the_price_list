"""Хранилище меток отзывов 1С.

Лента отзывов (метод NomenklaturaDeleted в 1С) сообщает, какие позиции 1С
перестал отдавать: помечены удалением, содержат ## в наименовании/артикуле
или ДУБЛЬ. Основная выгрузка такие позиции молча выбрасывает, поэтому прайс
узнаёт об отзыве только отсюда.

Такие позиции — мусор: пользоваться ими нельзя, поэтому они удаляются из
Total_Price целиком (а не прячутся статусом «снято с производства» — такие
позиции у поставщика ещё можно купить). Если метку в 1С сняли, позиция
вернётся при следующей ERP-синхронизации.

Список кодов хранится отдельно от Total_Price, чтобы после вендорской
синхронизации снова убрать удалённые позиции: вендорский файл может вернуть
позицию в прайс, а 1С её уже отозвал.

Файл: JSON {код: {reason, date_modified, marked_at}}.
"""
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def load_marks(path) -> dict:
    """Читает метки отзывов. При ошибке возвращает пустой словарь."""
    path = Path(path)
    try:
        if path.exists():
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        logger.warning("Не удалось прочитать файл меток отзывов: %s", e)
    return {}


def save_marks(path, marks: dict) -> None:
    """Сохраняет метки отзывов."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(marks, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("Не удалось сохранить файл меток отзывов: %s", e)
