import logging
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import List, Optional, Dict

import openpyxl

from domain.entities.price_item import PriceItem
from domain.interfaces.parser import IParser

logger = logging.getLogger(__name__)

# Ключевые слова для поиска нужных колонок (приоритет: основные → альтернативы)
_COLUMN_KEYWORDS = {
    'article': ['артикул'],
    'description': ['полное описание', 'описание', 'наименование'],
    'storage': ['складской статус', 'статус'],
    'price': ['тариф', 'без ндс'],
}


def _find_column(headers: List[str], keywords: List[str]) -> Optional[int]:
    """Возвращает индекс первой колонки, название которой содержит хотя бы одно ключевое слово."""
    for idx, header in enumerate(headers):
        if header is None:
            continue
        h = str(header).strip().lower()
        if any(kw in h for kw in keywords):
            return idx
    return None


def _is_price_on_request(raw) -> bool:
    """Проверяет, является ли сырое значение цены 'по запросу'."""
    if raw is None:
        return False
    return 'запрос' in str(raw).strip().lower()


def _clean_price(raw) -> Optional[Decimal]:
    """Конвертирует сырое значение цены в Decimal. Возвращает None если не получилось."""
    if raw is None:
        return None
    try:
        value = str(raw).strip().replace(' ', '').replace(',', '.')
        d = Decimal(value)
        return d if d >= 0 else None
    except (InvalidOperation, ValueError):
        return None


class AkelParser(IParser):
    """Парсер многолистового Excel прайса AKEL.

    Логика:
    - Заголовки ищутся динамически среди первых 5 строк.
    - Обязательные колонки: article (артикул) + description (полное описание/описание/наименование) + price (тариф/без НДС).
    - Колонки определяются с приоритетом: основные имена → альтернативы.
    - Листы без обязательных колонок пропускаются.
    - Строки без описания пропускаются.
    - Дубликаты артикулов дедуплицируются (берётся первый встреченный).
    """

    def __init__(self, config: Optional[Dict] = None, normalizer=None):
        """Сигнатура под контракт VendorRegistry.create_parser().

        Реестр создаёт кастомные парсеры как `parser_class(parser_config,
        normalizer)`. AKEL работает на захардкоженных ключевых словах колонок
        и не нуждается ни в конфиге, ни в нормализаторе — но параметры принять
        обязан, иначе реестр роняет парсер с «AkelParser() takes no arguments».
        Артикулы сохраняются ровно как в файле (без нормализации).
        """
        self.config = config or {}
        self.normalizer = normalizer

    def parse(self, file_path: Path, vendor: str) -> List[PriceItem]:
        logger.info("[FIX] AkelParser.parse: vendor=%s file=%s", vendor, file_path)

        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        items: List[PriceItem] = []
        seen_articles: set = set()
        total_sheets = len(wb.sheetnames)
        sheets_with_headers = 0

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            sheet_items, has_headers = self._parse_sheet(ws, sheet_name, vendor, seen_articles)
            if has_headers:
                sheets_with_headers += 1
            items.extend(sheet_items)

        wb.close()
        self._last_stats = {'total': total_sheets, 'with_headers': sheets_with_headers}
        logger.info(
            "[FIX] AkelParser: итого распознано %d позиций, листов: %d всего, %d с заголовками",
            len(items), total_sheets, sheets_with_headers,
        )
        return items

    def _find_header_row(self, rows: list, max_scan: int = 5) -> Optional[int]:
        """Ищет строку-заголовок среди первых max_scan строк.

        Ищет строку, содержащую и 'артикул', и ('тариф' или 'без ндс').
        Возвращает индекс строки или None.
        """
        for idx in range(min(max_scan, len(rows))):
            cells = [str(c).strip().lower() if c is not None else '' for c in rows[idx]]
            has_article = any('артикул' in c for c in cells)
            has_price = any(('тариф' in c) or ('без ндс' in c) for c in cells)
            if has_article and has_price:
                return idx
        return None

    def _parse_sheet(self, ws, sheet_name: str, vendor: str, seen_articles: set):
        """Возвращает (items, has_headers) где has_headers — найдены ли обязательные колонки."""
        rows = list(ws.iter_rows(values_only=True))

        if len(rows) < 2:
            logger.debug("[FIX] AkelParser: лист '%s' содержит < 2 строк — пропускаем", sheet_name)
            return [], False

        header_idx = self._find_header_row(rows)
        if header_idx is None:
            logger.debug("[FIX] AkelParser: лист '%s' — строка заголовков не найдена (сканировано %d строк) — пропускаем",
                         sheet_name, min(len(rows), 5))
            return [], False

        header_row = [str(h).strip().lower() if h is not None else '' for h in rows[header_idx]]

        col_map = self._map_columns(header_row)

        # Обязательные колонки: article + description + price
        missing = []
        if col_map.get('article') is None:
            missing.append('article')
        if col_map.get('description') is None:
            missing.append('description')
        if col_map.get('price') is None:
            missing.append('price')

        if missing:
            logger.debug(
                "[FIX] AkelParser: лист '%s' — не найдены обязательные колонки %s — пропускаем",
                sheet_name, missing
            )
            return [], False

        logger.debug("[FIX] AkelParser: лист '%s' заголовки на строке %d, col_map=%s", sheet_name, header_idx + 1, col_map)

        items: List[PriceItem] = []
        for row in rows[header_idx + 1:]:
            item = self._parse_row(row, col_map, vendor, sheet_name, seen_articles)
            if item is not None:
                items.append(item)

        logger.debug("[FIX] AkelParser: лист '%s' → %d позиций", sheet_name, len(items))
        return items, True

    def _map_columns(self, headers: List[str]) -> Dict[str, Optional[int]]:
        """Маппинг колонок с приоритетом: основные имена → альтернативы.

        Важно: индекс 0 — валидный результат, поэтому варианты выбираются
        через явную проверку `is not None`, а не через `or` (иначе колонка
        под индексом 0 молча терялась бы).
        """
        def pick(*alternatives: List[str]) -> Optional[int]:
            for keywords in alternatives:
                idx = _find_column(headers, keywords)
                if idx is not None:
                    return idx
            return None

        return {
            # Артикул: ищем "артикул"
            'article': pick(['артикул']),

            # Описание: "полное описание" → "описание" → "наименование"
            'description': pick(['полное описание'], ['описание'], ['наименование']),

            # Статус: "складской статус" → "статус"
            'storage': pick(['складской статус'], ['статус']),

            # Цена: "тариф" → "без ндс"
            'price': pick(['тариф'], ['без ндс']),
        }

    def _parse_row(self, row, col_map: Dict[str, Optional[int]], vendor: str, sheet_name: str, seen_articles: set) -> Optional[PriceItem]:
        def get(col_key) -> Optional[str]:
            idx = col_map.get(col_key)
            if idx is None or idx >= len(row):
                return None
            val = row[idx]
            return str(val).strip() if val is not None else None

        article = get('article')
        if not article:
            return None

        if article in seen_articles:
            return None
        seen_articles.add(article)

        raw_price_idx = col_map.get('price')
        raw_price_val = row[raw_price_idx] if raw_price_idx is not None and raw_price_idx < len(row) else None
        price_val = _clean_price(raw_price_val)
        if price_val is None:
            if _is_price_on_request(raw_price_val):
                price_val = Decimal(0)
            else:
                return None

        description = get('description') or ''
        storage = get('storage') or ''

        # Пропускаем строки без описания
        if not description:
            return None

        try:
            return PriceItem(
                vendor=vendor,
                article=article,
                description=description,
                price=price_val,
                units='шт',
                storage=storage,
            )
        except ValueError as e:
            logger.debug("[FIX] AkelParser: пропускаем строку sheet='%s' article=%s: %s", sheet_name, article, e)
            return None
