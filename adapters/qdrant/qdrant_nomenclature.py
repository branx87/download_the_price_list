"""Поиск кодов 1С по артикулу в векторной БД (Qdrant).

Зачем: в 1С бывает два элемента с ОДНИМ артикулом — рабочий и помеченный
(## не использовать, ДУБЛЬ, ПометкаУдаления). Рабочий элемент может не
попасть в выгрузку Nomenklatura (окно 7 дней по версиям + остатки), и тогда
строка прайса остаётся с кодом «мусорного» элемента. Удалять её нельзя —
позиция живая, просто код в базе устарел.

Векторный индекс (Qdrant, коллекция nomenklatura) помнит оба элемента:
по нему находим второй код той же позиции и перепривязываем ArticlePC.

Обращаемся по REST (без qdrant-client — в проекте его нет, нужен один POST
/points/scroll по фильтру article).
"""
import logging

import requests

logger = logging.getLogger(__name__)

#: Основной адрес и запасной (если Qdrant живёт на хосте Docker).
DEFAULT_URL = 'http://192.168.10.19:6333'
FALLBACK_URL = 'http://host.docker.internal:6333'


class QdrantNomenclature:
    """Доступ к коллекции номенклатуры в Qdrant по REST."""

    def __init__(self, url: str = '', collection: str = 'nomenklatura', timeout: int = 10):
        self.collection = collection
        self.timeout = timeout
        self._urls = list(dict.fromkeys([u for u in (url, DEFAULT_URL, FALLBACK_URL) if u]))
        self._session = requests.Session()
        self._working_url = None
        self._cache = {}

    def _base_url(self) -> str:
        """Рабочий адрес: пробуем по очереди, первый доступный запоминаем."""
        if self._working_url:
            return self._working_url
        for base in self._urls:
            try:
                resp = self._session.get(f'{base}/collections', timeout=self.timeout)
                if resp.status_code == 200:
                    self._working_url = base
                    return base
            except Exception as e:
                logger.debug("[QDRANT] %s недоступен: %s", base, e)
        raise RuntimeError('Qdrant недоступен: ' + ', '.join(self._urls))

    def _scroll_by_article(self, article: str, manufacturer: str) -> list:
        """Точки коллекции по точному артикулу (и производителю, если задан)."""
        base = self._base_url()
        must = [{'key': 'article', 'match': {'value': article}}]
        if manufacturer:
            must.append({'key': 'manufacturer', 'match': {'value': manufacturer}})

        body = {
            'limit': 50,
            'with_payload': True,
            'with_vector': False,
            'filter': {'must': must},
        }
        resp = self._session.post(
            f'{base}/collections/{self.collection}/points/scroll',
            json=body, timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json().get('result', {}).get('points', [])

    def find_codes(self, article: str, manufacturer: str = '', exclude=()) -> list:
        """Коды 1С по артикулу позиции.

        exclude — коды, которые не подходят (например, отозванный).
        Возвращает [] и поднимает исключение, если Qdrant недоступен —
        вызывающий обязан отличать «не нашлось» от «не спросили».
        """
        article = (article or '').strip()
        manufacturer = (manufacturer or '').strip()
        if not article:
            return []

        cache_key = (article, manufacturer.upper())
        if cache_key in self._cache:
            return self._cache[cache_key]

        excluded = {c for c in exclude if c}

        def _codes_of(points):
            codes = []
            for point in points:
                payload = point.get('payload') or {}
                code = (payload.get('code') or '').strip()
                if code and code not in excluded and code not in codes:
                    codes.append(code)
            return codes

        points = self._scroll_by_article(article, manufacturer)
        codes = _codes_of(points)

        if not codes and manufacturer:
            # Производитель в индексе может отличаться написанием (ИЭК / IEK) —
            # тогда ищем только по артикулу и сверяем производителя сами.
            points = self._scroll_by_article(article, '')
            wanted = manufacturer.upper()
            for point in points:
                payload = point.get('payload') or {}
                mfr = (payload.get('manufacturer') or '').strip().upper()
                code = (payload.get('code') or '').strip()
                if code and code not in excluded and code not in codes and mfr == wanted:
                    codes.append(code)

        self._cache[cache_key] = codes
        return codes
